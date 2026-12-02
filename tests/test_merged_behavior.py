"""Validação da junção de fix/reduce-false-positives com refactor/reduce-response-problems.

Cada teste exercita um ponto em que as duas abordagens interagem: a matriz conservadora
(INCONCLUSIVA) com as guardas de extração, a correção de DOI cruzado na cascata e na
investigação, o parser local com a revisão via Flash-Lite e o cliente HTTP com repetição de 429.
"""

import json
from types import SimpleNamespace

import httpx
import pytest

from aluc.agent.auditor_agent import BibliographicAuditorAgent
from aluc.agent.parser_agent import SemanticReferenceParser, _heuristic_parse_plain_references
from aluc.clients.http_client import PoliteHttpClient, observe_requests
from aluc.config import AlucConfig
from aluc.exporters import export_report_to_markdown
from aluc.rules.metrics import (
    compute_comparison_metrics,
    evaluate_decision_matrix,
    extract_surnames_list,
)
from aluc.schemas import (
    AuditReport,
    ComparisonMetrics,
    HallucinationCategory,
    OfficialWorkMetadata,
    ParsedReference,
    VerdictStatus,
)

DEEP_LEARNING = OfficialWorkMetadata(
    fonte_api="Crossref",
    titulo_oficial="Deep learning",
    autores_oficiais=["Yann LeCun", "Yoshua Bengio", "Geoffrey Hinton"],
    ano_oficial=2015,
    doi_oficial="10.1038/nature14539",
)
UNRELATED = OfficialWorkMetadata(
    fonte_api="Crossref",
    titulo_oficial="Marine algae in the Amazon",
    autores_oficiais=["M. Souza"],
    ano_oficial=2004,
    doi_oficial="10.5555/swapped",
)


class StubCrossref:
    """Crossref configurável: DOI -> registro e predicado de consulta -> resultados."""

    def __init__(self, dois=None, search=lambda query: []):
        self.dois = dois or {}
        self.search = search
        self.queries = []

    def resolve_doi(self, doi):
        work = self.dois.get(doi.lower())
        return ("RESOLVIDO", work) if work else ("INEXISTENTE_404", None)

    def search_by_title(self, title, **kwargs):
        self.queries.append(title)
        return self.search(title)


class Empty:
    def resolve_doi(self, doi):
        return None

    def search_by_title(self, title, **kwargs):
        return []


class FakeGemini:
    def __init__(self, respond):
        self.interactions = self
        self.respond = respond
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(output_text=json.dumps(self.respond(kwargs, len(self.calls))))


def _agent(crossref):
    return BibliographicAuditorAgent(
        config=AlucConfig(), crossref=crossref, openalex=Empty(), semantic_scholar=Empty()
    )


def _ref(**fields):
    base = dict(texto_original="...", titulo="Deep learning",
                autores=["LeCun, Y.", "Bengio, Y.", "Hinton, G."], ano=2015)
    base.update(fields)
    return ParsedReference(**base)


# ---------------------------------------------------------------------------
# Guardas de extração sobre a matriz conservadora
# ---------------------------------------------------------------------------

def test_bad_extraction_is_reported_as_extraction_issue_end_to_end():
    ref = _ref(texto_original="SILVA, J. A.; SOUZA, M. B. Aprendizado...", titulo="A.; SOUZA, M",
               autores=["SILVA, J"], ano=2020)

    result = _agent(StubCrossref()).audit_single_reference(1, ref)

    assert result.status_final == VerdictStatus.INCONCLUSIVA
    assert result.categoria_taxonomia == HallucinationCategory.EXTRACAO_INCONCLUSIVA
    assert result.metricas.titulo_confiavel is False
    assert "lista de autores" in result.metricas.motivo_extracao
    assert "Extração inconclusiva" in result.diagnostico_explicativo
    assert ref.texto_original in result.diagnostico_explicativo


def test_well_extracted_missing_work_stays_consultation_inconclusive():
    """Sem falha de extração, o caso ausente continua na categoria da matriz do Marcos."""
    result = _agent(StubCrossref()).audit_single_reference(1, _ref(titulo="An unknown study on forests"))

    assert result.status_final == VerdictStatus.INCONCLUSIVA
    assert result.categoria_taxonomia == HallucinationCategory.CONSULTA_INCONCLUSIVA
    assert result.metricas.titulo_confiavel and result.metricas.autores_confiaveis


def _hijack_ref(**fields):
    return _ref(titulo="Quantum annealing of graphs", autores=["Zhang, Wei"], ano=2020,
                doi="10.5555/swapped", **fields)


def test_doi_hijacking_is_still_alucinada_with_reliable_extraction():
    result = _agent(StubCrossref(dois={"10.5555/swapped": UNRELATED})).audit_single_reference(1, _hijack_ref())

    assert result.metricas.doi_status == "CRUZADO_HIJACKED"
    assert result.status_final == VerdictStatus.ALUCINADA
    assert result.categoria_taxonomia == HallucinationCategory.DOI_HIJACKING


def test_doi_hijacking_with_author_like_title_is_downgraded():
    ref = _hijack_ref().model_copy(update={"titulo": "Zhang, W"})

    result = _agent(StubCrossref(dois={"10.5555/swapped": UNRELATED})).audit_single_reference(1, ref)

    assert result.status_final == VerdictStatus.INCONCLUSIVA
    assert result.categoria_taxonomia == HallucinationCategory.EXTRACAO_INCONCLUSIVA


@pytest.mark.parametrize("unreliable", ["titulo_confiavel", "autores_confiaveis"])
def test_extraction_guard_does_not_touch_valid_or_scope_verdicts(unreliable):
    valid = ComparisonMetrics(
        similaridade_titulo_pct=100, faixa_similaridade_titulo="FORTE",
        correspondencia_autoria="ALTA", ano_aceitavel=True, **{unreliable: False},
    )
    assert evaluate_decision_matrix(valid)[0] == VerdictStatus.VALIDA

    scope = ComparisonMetrics(excecao_escopo_rn05=True, **{unreliable: False})
    assert evaluate_decision_matrix(scope)[1] == HallucinationCategory.UNVERIFIABLE_GREY_LITERATURE

    partial = valid.model_copy(update={"correspondencia_autoria": "PARCIAL"})
    assert evaluate_decision_matrix(partial)[1] == HallucinationCategory.PARTIAL_TITLE_OR_METADATA


def test_extraction_inconclusive_counts_as_inconclusive_in_report_and_export():
    ref = _ref(titulo="He, X", autores=["K"])
    result = _agent(StubCrossref()).audit_single_reference(1, ref)
    report = AuditReport(arquivo_origem="x.pdf", formato_origem="PDF",
                         data_hora_iso="2026-12-02T00:00:00Z", resultados=[result])
    report.recompute_totals()

    assert report.total_inconclusivo == 1
    assert report.total_alucinado == 0
    assert HallucinationCategory.EXTRACAO_INCONCLUSIVA.value in export_report_to_markdown(report)


# ---------------------------------------------------------------------------
# DOI cruzado com obra verificada: SUSPEITA (regra unificada)
# ---------------------------------------------------------------------------

def _hijacked_deep_learning():
    return _ref(texto_original="LeCun, Bengio, Hinton. Deep learning. 2015. doi:10.5555/swapped",
                doi="10.5555/swapped")


def test_wrong_doi_corrected_by_local_cascade_is_suspeita():
    crossref = StubCrossref(dois={"10.5555/swapped": UNRELATED},
                            search=lambda q: [DEEP_LEARNING] if "deep learning" in q.lower() else [])

    result = _agent(crossref).audit_single_reference(1, _hijacked_deep_learning())

    assert result.status_final == VerdictStatus.SUSPEITA
    assert result.categoria_taxonomia == HallucinationCategory.DOI_HIJACKING
    assert result.correcao_verificada.registro.doi_oficial == "10.1038/nature14539"
    assert "10.5555/swapped" in result.acao_recomendada
    assert "10.1038/nature14539" in result.acao_recomendada
    assert "Marine algae in the Amazon" in result.diagnostico_explicativo


def test_wrong_doi_corrected_by_investigation_is_suspeita(tmp_path):
    """A cascata local não encontra a obra; a busca planejada pelo Gemini encontra."""
    crossref = StubCrossref(dois={"10.5555/swapped": UNRELATED},
                            search=lambda q: [DEEP_LEARNING] if q.startswith("assisted:") else [])
    agent = _agent(crossref)
    agent.genai_client = FakeGemini(lambda _, attempt: {"buscas": [
        {"indice": 1, "provedor": "Crossref", "consulta": "assisted: Deep learning LeCun"}
    ]} if attempt == 1 else {"escolhas": [{"indice": 1, "candidato": 1}]})
    path = tmp_path / "hijacked.bib"
    path.write_text("@article{x,title={Deep learning},author={Yann LeCun and Yoshua Bengio and "
                    "Geoffrey Hinton},year={2015},doi={10.5555/swapped}}", encoding="utf-8")

    report = agent.audit_file(path)
    result = report.resultados[0]

    assert len(agent.genai_client.calls) == 2
    assert result.estado_investigacao == "Correção verificada"
    assert result.status_final == VerdictStatus.SUSPEITA
    assert result.categoria_taxonomia == HallucinationCategory.DOI_HIJACKING
    assert result.correcao_verificada.registro.doi_oficial == "10.1038/nature14539"
    assert "10.1038/nature14539" in result.acao_recomendada
    assert "localizada em Crossref" in result.diagnostico_explicativo
    assert report.total_alucinado == 0
    assert report.total_suspeito == 1


def test_wrong_doi_without_verified_work_stays_alucinada(tmp_path):
    agent = _agent(StubCrossref(dois={"10.5555/swapped": UNRELATED}))
    agent.genai_client = FakeGemini(lambda _, attempt: {"buscas": [
        {"indice": 1, "provedor": "Crossref", "consulta": "nothing"}
    ]} if attempt == 1 else {"escolhas": []})
    path = tmp_path / "hijacked.bib"
    path.write_text("@article{x,title={Quantum annealing of graphs},author={Wei Zhang},"
                    "year={2020},doi={10.5555/swapped}}", encoding="utf-8")

    result = agent.audit_file(path).resultados[0]

    assert result.status_final == VerdictStatus.ALUCINADA
    assert result.correcao_verificada is None


# ---------------------------------------------------------------------------
# DOI correto com título traduzido
# ---------------------------------------------------------------------------

def test_translated_title_with_matching_doi_is_explained_end_to_end():
    work = OfficialWorkMetadata(
        fonte_api="Crossref", titulo_oficial="Deep learning for tuberculosis diagnosis",
        autores_oficiais=["Ana Silva", "Bruno Costa"], ano_oficial=2021, doi_oficial="10.1590/x",
    )
    ref = _ref(titulo="Aprendizado profundo para diagnóstico de tuberculose",
               autores=["Silva, Ana", "Costa, Bruno"], ano=2021, doi="10.1590/x")

    result = _agent(StubCrossref(dois={"10.1590/x": work})).audit_single_reference(1, ref)

    assert result.status_final == VerdictStatus.INCONCLUSIVA
    assert result.metricas.doi_status == "RESOLVIDO_DIVERGENTE"
    assert "possível tradução" in result.diagnostico_explicativo

    other_year = ref.model_copy(update={"ano": 2010})
    result = _agent(StubCrossref(dois={"10.1590/x": work})).audit_single_reference(1, other_year)
    assert "possível tradução" not in result.diagnostico_explicativo
    assert result.status_final != VerdictStatus.ALUCINADA


# ---------------------------------------------------------------------------
# Parser combinado e revisão via Flash-Lite
# ---------------------------------------------------------------------------

DEEP_LEARNING_SURNAMES = {"lecun", "bengio", "hinton"}


@pytest.mark.parametrize("citation", [
    "[1] LeCun, Y., Bengio, Y., & Hinton, G. (2015). Deep learning. Nature, 521, 436-444.",
    "[1] LECUN, Y.; BENGIO, Y.; HINTON, G. Deep learning. Nature, v. 521, p. 436-444, 2015.",
    '[1] Y. LeCun, Y. Bengio, and G. Hinton, "Deep learning," Nature, vol. 521, pp. 436-444, 2015.',
    "[1] LeCun Y, Bengio Y, Hinton G. Deep learning. Nature. 2015;521:436-44.",
    "[1] Yann LeCun, Yoshua Bengio, and Geoffrey Hinton (2015). Deep learning. Nature.",
    "[1] Yann LeCun, Yoshua Bengio and Geoffrey Hinton. Deep learning. Nature, 2015.",
])
def test_merged_parser_handles_citation_styles(citation):
    [ref] = _heuristic_parse_plain_references(citation)

    assert ref.titulo == "Deep learning"
    assert set(extract_surnames_list(ref.autores)[0]) == DEEP_LEARNING_SURNAMES
    assert ref.ano == 2015


@pytest.mark.parametrize("citation", [
    "[1] A. Vaswani, N. Shazeer, N. Parmar et al. Attention is all you need. In NeurIPS, 2017.",
    "[1] Vaswani A, Shazeer N, Parmar N, et al. Attention is all you need. Adv Neural Inf Process Syst. 2017;30.",
    "[1] Vaswani, A., Shazeer, N., Parmar, N., et al. Attention is all you need. In NeurIPS, 2017.",
])
def test_parser_keeps_et_al_in_author_list(citation):
    [ref] = _heuristic_parse_plain_references(citation)
    surnames, has_et_al = extract_surnames_list(ref.autores)

    assert ref.titulo == "Attention is all you need"
    assert surnames == ["vaswani", "shazeer", "parmar"]
    assert has_et_al


def test_clean_local_extraction_skips_flash_lite():
    gemini = FakeGemini(lambda *_: pytest.fail("Gemini não deveria ser chamado"))
    parser = SemanticReferenceParser(AlucConfig())
    parser.client = gemini

    refs = parser.parse_references(
        "[1] LeCun, Y., Bengio, Y., & Hinton, G. (2015). Deep learning. Nature, 521, 436-444.\n"
        "[2] He, K., Zhang, X., Ren, S., & Sun, J. (2016). Deep residual learning for image recognition. In CVPR."
    )

    assert [r.titulo for r in refs] == ["Deep learning", "Deep residual learning for image recognition"]
    assert not gemini.calls


def test_quality_flag_sends_only_uncertain_entry_to_flash_lite(monkeypatch):
    good = "[1] LeCun, Y., Bengio, Y., & Hinton, G. (2015). Deep learning. Nature, 521, 436-444."
    bad = "[2] SILVA, J. A.; SOUZA, M. B. Aprendizado de máquina aplicado à saúde. Revista, 2020."
    block = good + "\n" + bad
    real_parse = _heuristic_parse_plain_references

    def degraded(raw):
        refs = real_parse(raw)
        # Simula a falha de separação que as guardas de qualidade devem detectar.
        return [refs[0], refs[1].model_copy(update={"titulo": "A.; SOUZA, M", "autores": ["SILVA, J"]})]

    monkeypatch.setattr("aluc.agent.parser_agent._heuristic_parse_plain_references", degraded)
    revised = {"referencias": [{
        "texto_original": bad, "titulo": "Aprendizado de máquina aplicado à saúde",
        "autores": ["SILVA, J. A.", "SOUZA, M. B."], "ano": 2020, "veiculo": "Revista",
        "tipo_inferido": "article",
    }]}
    gemini = FakeGemini(lambda *_: revised)
    parser = SemanticReferenceParser(AlucConfig())
    parser.client = gemini

    refs = parser.parse_references(block)

    assert len(gemini.calls) == 1
    assert gemini.calls[0]["model"] == AlucConfig().gemini_parser_model
    assert "SILVA, J. A.; SOUZA" in gemini.calls[0]["input"]
    assert "LeCun" not in gemini.calls[0]["input"]
    assert refs[0].titulo == "Deep learning"
    assert refs[1].titulo == "Aprendizado de máquina aplicado à saúde"


def test_ungrounded_flash_lite_answer_is_rejected(monkeypatch):
    bad = "[1] SILVA, J. A.; SOUZA, M. B. Aprendizado de máquina aplicado à saúde. Revista, 2020."
    monkeypatch.setattr(
        "aluc.agent.parser_agent._heuristic_parse_plain_references",
        lambda raw: [ParsedReference(texto_original=bad, titulo="A.; SOUZA, M", autores=["SILVA, J"], ano=2020)],
    )
    invented = {"referencias": [{"texto_original": bad, "titulo": "Um título inventado pelo modelo",
                                 "autores": ["SILVA, J. A."], "ano": 2020}]}
    parser = SemanticReferenceParser(AlucConfig())
    parser.client = FakeGemini(lambda *_: invented)

    [ref] = parser.parse_references(bad)

    assert ref.titulo == "A.; SOUZA, M"  # Mantém a versão local, que a auditoria marcará como extração inconclusiva.


# ---------------------------------------------------------------------------
# HTTP: chave do Semantic Scholar e repetição de 429
# ---------------------------------------------------------------------------

def _http(respond, **cfg):
    config = AlucConfig(crossref_min_interval_sec=0, openalex_min_interval_sec=0,
                        semantic_scholar_min_interval_sec=0, **cfg)
    http = PoliteHttpClient(config)
    http.close()
    http._client = httpx.Client(transport=httpx.MockTransport(respond))
    return http


def test_persistent_429_is_retried_then_reported_as_failure(monkeypatch):
    sleeps, statuses, hits = [], [], []
    monkeypatch.setattr("aluc.clients.http_client.time.sleep", sleeps.append)

    def respond(request):
        hits.append(request.url.host)
        return httpx.Response(429, headers={"Retry-After": "999"})

    http = _http(respond, rate_limit_retries=2, rate_limit_max_wait_sec=5)
    with observe_requests(lambda host, status: statuses.append(status)):
        status, data = http.get_json("https://api.semanticscholar.org/graph/v1/paper/search")

    assert (status, data) == (429, None)
    assert len(hits) == 3
    assert [s for s in sleeps if s >= 1] == [5, 5]  # Retry-After limitado por rate_limit_max_wait_sec
    assert statuses.count(429) == 1


def test_429_without_retry_after_uses_exponential_backoff(monkeypatch):
    sleeps = []
    monkeypatch.setattr("aluc.clients.http_client.time.sleep", sleeps.append)
    http = _http(lambda request: httpx.Response(429), rate_limit_retries=2, rate_limit_backoff_sec=1.5)

    http.get_json("https://api.openalex.org/works")

    assert [s for s in sleeps if s >= 1] == [1.5, 3.0]


def test_recovered_429_does_not_mark_reference_as_failed(monkeypatch):
    monkeypatch.setattr("aluc.clients.http_client.time.sleep", lambda _: None)
    calls = {"n": 0}

    def respond(request):
        if request.url.host == "api.crossref.org":
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429)
        return httpx.Response(200, json={"message": {"items": []}, "results": [], "data": []})

    http = _http(respond, rate_limit_backoff_sec=0)
    agent = BibliographicAuditorAgent(AlucConfig(), http_client=http)
    result = agent.audit_single_reference(1, _ref(titulo="An unknown study on forests"))

    assert result.falhas_consulta == []
    assert result.categoria_taxonomia == HallucinationCategory.CONSULTA_INCONCLUSIVA


def test_both_new_environment_variables_are_read(monkeypatch):
    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", " s2 ")
    monkeypatch.setenv("ALUC_GEMINI_PARSER_MODEL", "parser-model")

    cfg = AlucConfig.from_env()

    assert cfg.semantic_scholar_api_key == "s2"
    assert cfg.gemini_parser_model == "parser-model"
