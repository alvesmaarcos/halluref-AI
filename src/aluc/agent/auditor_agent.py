"""Auditoria bibliográfica local e investigação opcional em lote."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional
from google import genai

from aluc.agent.diagnosis import build_deterministic_explanation
from aluc.agent.investigation import (
    compatible_correction, investigate_references, make_correction, wrong_doi_review,
)
from aluc.agent.parser_agent import SemanticReferenceParser, expected_numbered_references
from aluc.agent.tools import ReferenceAuditToolkit
from aluc.clients.crossref import CrossrefClient
from aluc.clients.http_client import PoliteHttpClient, observe_requests
from aluc.clients.openalex import OpenAlexClient
from aluc.clients.semantic_scholar import SemanticScholarClient
from aluc.config import AlucConfig
from aluc.ingestion import extract_references_from_file
from aluc.rules.metrics import compute_comparison_metrics, evaluate_decision_matrix
from aluc.schemas import (
    AuditReport,
    HallucinationCategory,
    ParsedReference,
    ReferenceAuditResult,
    VerdictStatus,
)

class BibliographicAuditorAgent:
    """Orquestra a extração, a auditoria e a investigação bibliográfica."""

    def __init__(
        self,
        config: Optional[AlucConfig] = None,
        http_client: Optional[PoliteHttpClient] = None,
        crossref: Optional[CrossrefClient] = None,
        openalex: Optional[OpenAlexClient] = None,
        semantic_scholar: Optional[SemanticScholarClient] = None,
    ) -> None:
        self.config = config or AlucConfig.from_env()
        self.http_client = http_client or PoliteHttpClient(self.config)
        self.crossref = crossref or CrossrefClient(self.http_client)
        self.openalex = openalex or OpenAlexClient(self.http_client)
        self.semantic_scholar = semantic_scholar or SemanticScholarClient(
            self.http_client
        )
        self.parser = SemanticReferenceParser(self.config)

        self.genai_client: Optional[genai.Client] = None
        if self.config.gemini_api_key:
            self.genai_client = genai.Client(
                api_key=self.config.gemini_api_key,
                http_options=genai.types.HttpOptions(
                    timeout=30000,
                    retry_options=genai.types.HttpRetryOptions(attempts=1),
                ),
            )

    def _ensure_cascade_executed(self, toolkit: ReferenceAuditToolkit, notify: Callable[[str], None], failed_hosts: set[str]) -> None:
        def query(method, value):
            errors = set()

            def observe(host: str, status: int | None) -> None:
                if status is None:
                    notify(f"Aguardando resposta de {host}…")
                elif status >= 400:
                    failed_hosts.add(host)
                    errors.add(f"{host} HTTP {status}")
                    notify(f"Consulta a {host} falhou (HTTP {status}).")

            with observe_requests(observe):
                method(value)
            if errors:
                trace = toolkit.traces[-1]
                if not trace.candidates_found:
                    trace.summary_result = "Consulta incompleta."
                trace.summary_result += " Falha nesta operação: " + ", ".join(sorted(errors)) + "."

        if toolkit.reference.doi:
            notify("Resolvendo DOI no Crossref…")
            query(toolkit.resolve_doi_tool, toolkit.reference.doi)

        # RF04: Se ainda não encontrou correspondência forte (>= 85%) com autoria ALTA, segue a cascata
        def _needs_more_search() -> bool:
            if not toolkit.reference.titulo:
                return False
            if (
                toolkit.best_metrics.similaridade_titulo_pct >= 85.0
                and toolkit.best_metrics.correspondencia_autoria == "ALTA"
                and toolkit.best_metrics.ano_aceitavel is True
                and len(toolkit.tied_dois) <= 1
                and (not toolkit.reference.doi or toolkit.best_metrics.doi_resolvido)
            ):
                return False
            return True

        if _needs_more_search():
            notify("Buscando pelo título em Crossref…")
            query(toolkit.search_crossref_tool, toolkit.reference.titulo)
            if (_needs_more_search() and toolkit.reference.veiculo
                    and len(toolkit.reference.titulo.split()) <= 3
                    and len(toolkit.reference.veiculo.split()) >= 4):
                query(toolkit.search_crossref_tool, f"{toolkit.reference.titulo} {toolkit.reference.veiculo}")

        if _needs_more_search():
            notify("Buscando pelo título em OpenAlex…")
            query(toolkit.search_openalex_tool, toolkit.reference.titulo)

        if _needs_more_search():
            notify("Buscando pelo título em Semantic Scholar…")
            query(toolkit.search_semantic_scholar_tool, toolkit.reference.titulo)

    def audit_single_reference(
        self, index: int, ref: ParsedReference,
        notify: Callable[[str], None] = lambda _: None,
        *, from_pdf: bool = False,
    ) -> ReferenceAuditResult:
        """Audita uma referência consultando as bases acadêmicas e aplicando a matriz."""
        toolkit = ReferenceAuditToolkit(
            reference=ref,
            crossref=self.crossref,
            openalex=self.openalex,
            semantic_scholar=self.semantic_scholar,
        )

        failed_hosts: set[str] = set()

        self._ensure_cascade_executed(toolkit, notify, failed_hosts)

        metrics = toolkit.best_metrics
        official = toolkit.best_candidate or toolkit.doi_resolved_work
        correction = None
        if (toolkit.doi_resolution_status == "CRUZADO_HIJACKED" and toolkit.doi_resolved_work
                and metrics.doi_status != "VALIDO_CORRESPONDENTE"):
            if (official and official.doi_oficial and ref.doi
                    and official.doi_oficial.casefold() != ref.doi.casefold()
                    and compatible_correction(ref, official)):
                correction = make_correction(official, index)
            official = toolkit.doi_resolved_work
            metrics = compute_comparison_metrics(ref, official, "RESOLVIDO")
        ambiguous = len(toolkit.tied_dois) > 1 and toolkit.doi_resolution_status != "CRUZADO_HIJACKED"
        if ambiguous:
            official = None
            metrics = compute_comparison_metrics(ref, None, toolkit.doi_resolution_status)
        punctuation_error = False
        recovered_ocr = False
        if (
            metrics.doi_status == "INEXISTENTE_404"
            and official and official.doi_oficial and ref.doi
            and metrics.faixa_similaridade_titulo == "FORTE"
            and metrics.correspondencia_autoria == "ALTA"
        ):
            cited_doi = ref.doi.strip().lower()
            official_doi = official.doi_oficial.strip().lower()
            prefix, _, suffix = cited_doi.partition("/")
            other_prefix, _, other_suffix = official_doi.partition("/")
            shorter, longer = sorted((suffix, other_suffix), key=len)
            punctuation_error = (
                prefix == other_prefix and metrics.diferenca_ano == 0
                and abs(len(suffix) - len(other_suffix)) == 1
                and any(
                    longer[:i] + longer[i+1:] == shorter
                    for i, char in enumerate(longer) if char == "."
                )
            )
            if from_pdf and metrics.similaridade_titulo_pct >= 98 and metrics.diferenca_ano == 0 and len(cited_doi) == len(official_doi):
                differences = [
                    (left, right) for left, right in zip(cited_doi, official_doi) if left != right
                ]
                recovered_ocr = (
                    cited_doi.partition("/")[0] == official_doi.partition("/")[0]
                    and len(differences) == 1
                    and differences[0] in {("1", "i"), ("1", "l"), ("0", "o")}
                )
            if (cited_doi == official_doi and metrics.similaridade_titulo_pct >= 98) or recovered_ocr:
                metrics = metrics.model_copy(update={
                    "doi_status": "VALIDO_CORRESPONDENTE",
                    "doi_resolvido": True,
                })

        verdict, category, action = evaluate_decision_matrix(metrics)
        diagnosis = build_deterministic_explanation(ref, official, metrics, verdict, category)
        if ambiguous:
            diagnosis += " Candidatos com a mesma evidência possuem DOIs distintos: " + ", ".join(sorted(toolkit.tied_dois)) + "."
        if punctuation_error:
            correction = make_correction(official, index)
            diagnosis += f" Obra localizada em {official.fonte_api}. O DOI cadastrado ({official.doi_oficial}) difere por um ponto."
            action = "Confira a pontuação do DOI no documento original."
        if recovered_ocr:
            diagnosis += (
                f" O DOI extraído do PDF ({ref.doi}) difere do DOI cadastrado "
                f"({official.doi_oficial}) por um caractere visualmente semelhante. "
                "O registro oficial confirmou título, autoria e ano."
            )
            action = "Use o DOI cadastrado ao copiar a referência do PDF."
        if category == HallucinationCategory.DOI_HIJACKING and correction is not None:
            note, action = wrong_doi_review(ref, correction.registro)
            verdict = VerdictStatus.SUSPEITA
            diagnosis += note
        if failed_hosts:
            diagnosis += " Consultas incompletas em " + ", ".join(sorted(failed_hosts)) + "."

        linked_doi = official is not None and official == toolkit.doi_resolved_work
        confirmed = (linked_doi or correction is not None or (
            metrics.faixa_similaridade_titulo == "FORTE"
            and metrics.correspondencia_autoria == "ALTA" and metrics.ano_aceitavel is True
            and metrics.doi_status != "CANDIDATO_OUTRO_DOI"
        ))
        if official and not confirmed:
            diagnosis += f" Candidato sem confirmação: {official.titulo_oficial} ({official.doi_oficial or official.fonte_api})."
        return ReferenceAuditResult(
            indice=index,
            correcao_verificada=correction,
            estado_investigacao="Correção verificada" if correction else None,
            referencia_extraida=ref,
            status_final=verdict,
            categoria_taxonomia=category,
            diagnostico_explicativo=diagnosis,
            acao_recomendada=action,
            melhor_correspondencia_oficial=official if confirmed else None,
            candidato_nao_confirmado=official if not confirmed else None,
            dois_ambiguos=sorted(toolkit.tied_dois) if ambiguous else [],
            metricas=metrics,
            rastro_tools=toolkit.traces,
            falhas_consulta=sorted(failed_hosts),
        )

    def audit_file(
        self,
        file_path: str | Path,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
    ) -> AuditReport:
        """Executa o fluxo completo (RF01 -> RF06):
        1. Isola a seção de referências do arquivo (.pdf, .bib, .tex) respeitando RNF02.
        2. Estrutura as referências localmente, com auxílio opcional do Gemini.
        3. Audita em Python e investiga casos ambíguos em lote.
        4. Consolida o relatório final (RF06).
        """
        def progress(message: str, current: int = 0, total: int = 0) -> None:
            if progress_callback:
                progress_callback(current, total, message)

        path = Path(file_path)
        progress("Lendo o arquivo e localizando a bibliografia…")
        source_format, isolated_block = extract_references_from_file(path, notify=progress)
        warnings = []
        if not isolated_block.strip():
            warnings.append("Bibliografia não localizada. Forneça um arquivo .bib com as referências.")
        extraction_calls = 0

        def parsing_progress(message: str) -> None:
            nonlocal extraction_calls
            extraction_calls += 1
            progress(message)

        progress("Estruturando referências localmente…")
        parsed_refs = self.parser.parse_references(
            isolated_block,
            source_format=source_format,
            before_gemini=parsing_progress,
            notify=progress,
        )
        if isolated_block.strip() and not parsed_refs:
            warnings.append("Nenhuma referência pôde ser estruturada. Confira a bibliografia ou forneça um .bib.")

        if source_format == "PDF":
            expected = expected_numbered_references(isolated_block)
            if parsed_refs and expected and len(parsed_refs) < expected:
                warnings.append(
                    f"Bibliografia localizada. Foram separadas {len(parsed_refs)} de até "
                    f"{expected} referências numeradas. Alguns itens podem ter sido combinados."
                )

        results: List[ReferenceAuditResult] = []
        total = len(parsed_refs)
        for idx, ref in enumerate(parsed_refs, start=1):
            def reference_progress(message: str) -> None:
                progress(f"Referência {idx}/{total} · {message}", idx, total)

            reference_progress(f"Auditando {ref.titulo[:65] or 'referência sem título'}…")
            results.append(self.audit_single_reference(
                idx, ref, reference_progress, from_pdf=source_format == "PDF"
            ))

        investigation_calls = investigate_references(
            results, self.genai_client, self.config,
            {"Crossref": self.crossref, "OpenAlex": self.openalex,
             "Semantic Scholar": self.semantic_scholar},
            progress,
        )
        progress("Consolidando o relatório…")
        preview = isolated_block[:1500] + (
            "\n... [truncado na visualização]" if len(isolated_block) > 1500 else ""
        )

        report = AuditReport(
            arquivo_origem=path.name,
            formato_origem=source_format,
            data_hora_iso=datetime.now(timezone.utc).isoformat(),
            secao_referencias_isolada_preview=preview,
            resultados=results,
            chamadas_gemini_extracao=extraction_calls,
            chamadas_gemini_investigacao=investigation_calls,
            avisos=warnings,
        )
        report.recompute_totals()
        return report
