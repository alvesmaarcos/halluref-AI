"""Diagnósticos derivados dos campos efetivamente comparados."""

from typing import Optional
from aluc.schemas import (
    ComparisonMetrics, HallucinationCategory, OfficialWorkMetadata, ParsedReference, VerdictStatus,
)


def build_deterministic_explanation(
    ref: ParsedReference,
    official: Optional[OfficialWorkMetadata],
    metrics: ComparisonMetrics,
    verdict: VerdictStatus,
    category: HallucinationCategory,
) -> str:
    if category == HallucinationCategory.EXTRACAO_INCONCLUSIVA:
        authors = ", ".join(ref.autores) if ref.autores else "não informados"
        return (
            f"Extração inconclusiva: {metrics.motivo_extracao}. Título extraído: '{ref.titulo}'; "
            f"autores extraídos: [{authors}]. A falta de correspondência nas bases pode decorrer da "
            f"separação incorreta dos campos, e não de uma obra inexistente. "
            f"Trecho original: '{ref.texto_original[:300]}'."
        )
    if category == HallucinationCategory.UNVERIFIABLE_GREY_LITERATURE:
        return f"Verificação manual indicada pelo escopo da fonte. {metrics.motivo_rn05}."
    if category == HallucinationCategory.DOI_NAO_LOCALIZADO:
        return f"O DOI citado ({ref.doi}) não foi localizado no Crossref nem no registro Handle do doi.org."
    if official is None:
        return "As consultas disponíveis não identificaram um registro comparável para esta referência."
    if not ref.titulo or not official.titulo_oficial:
        title = "Título indisponível para comparação."
    else:
        title = f"Similaridade dos títulos de {metrics.similaridade_titulo_pct:.1f}%."
    year = ("Ano indisponível para comparação." if metrics.diferenca_ano is None
            else f"Diferença entre os anos de {metrics.diferenca_ano} ano(s).")
    evidence = (f"Registro em {official.fonte_api}: '{official.titulo_oficial}'. {title} "
                f"Correspondência de autoria: {metrics.correspondencia_autoria}. {year}")
    if metrics.correspondencia_autoria == "PARCIAL":
        missing = [name for name in metrics.sobrenomes_citados if name not in metrics.sobrenomes_em_comum]
        if missing:
            evidence += " Sobrenomes citados sem correspondência: " + ", ".join(missing) + "."
    if (metrics.doi_status == "RESOLVIDO_DIVERGENTE" and metrics.faixa_similaridade_titulo == "BAIXA"
            and metrics.primeiro_autor_coincide and metrics.ano_aceitavel is True):
        return (f"O DOI citado ({ref.doi}) corresponde a uma obra dos mesmos autores e ano, mas o título diverge "
                f"(possível tradução, subtítulo ou erro de extração). {evidence}")
    if category == HallucinationCategory.DOI_HIJACKING:
        return f"O DOI citado ({ref.doi}) identifica um registro com título, autoria e ano divergentes. {evidence}"
    if verdict == VerdictStatus.INCONCLUSIVA:
        return f"Evidência insuficiente para validar a citação. {evidence} Estado do DOI: {metrics.doi_status}."
    return evidence
