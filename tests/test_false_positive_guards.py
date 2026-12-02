"""Regressões para referências reais que eram classificadas como ALUCINADA por falhas do sistema."""

import pytest

from aluc.agent.diagnosis import build_deterministic_explanation
from aluc.agent.parser_agent import _heuristic_parse_plain_references
from aluc.rules.metrics import (
    assess_authors_quality,
    assess_title_quality,
    compute_comparison_metrics,
    evaluate_decision_matrix,
)
from aluc.schemas import (
    ComparisonMetrics,
    HallucinationCategory,
    OfficialWorkMetadata,
    ParsedReference,
    VerdictStatus,
)

RESNET_TITLE = "Deep residual learning for image recognition"
RESNET_AUTHORS = {"he", "zhang", "ren", "sun"}


@pytest.mark.parametrize("citation", [
    "[1] K. He, X. Zhang, S. Ren, and J. Sun. Deep residual learning for image recognition. In CVPR, 2016.",
    "[1] HE, K.; ZHANG, X.; REN, S.; SUN, J. Deep residual learning for image recognition. In: CVPR, 2016.",
    "[1] He K, Zhang X, Ren S, Sun J. Deep residual learning for image recognition. Proc CVPR. 2016;770-8.",
    "[1] He, K., Zhang, X., Ren, S. and Sun, J., 2016. Deep residual learning for image recognition. In: CVPR.",
    "[1] He, K., Zhang, X., Ren, S., & Sun, J. (2016). Deep residual learning for image recognition. In CVPR.",
])
def test_parser_separates_title_and_authors_across_citation_styles(citation):
    from aluc.rules.metrics import extract_surnames_list

    [ref] = _heuristic_parse_plain_references(citation)

    assert ref.titulo == RESNET_TITLE
    assert set(extract_surnames_list(ref.autores)[0]) == RESNET_AUTHORS
    assert ref.ano == 2016


def test_parser_keeps_middle_initials_and_compound_surnames():
    block = (
        "[1] Geoffrey E. Hinton and Ruslan R. Salakhutdinov. Reducing the dimensionality of data "
        "with neural networks. Science, 2006.\n"
        "[2] SILVA, J. A.; SOUZA, M. B. Aprendizado de máquina aplicado à saúde. "
        "Revista Brasileira de Computação, v. 10, 2020.\n"
        "[3] J. García López and M. Pérez. Sistemas de recomendación basados en grafos. Revista, 2018."
    )
    refs = _heuristic_parse_plain_references(block)

    assert [r.titulo for r in refs] == [
        "Reducing the dimensionality of data with neural networks",
        "Aprendizado de máquina aplicado à saúde",
        "Sistemas de recomendación basados en grafos",
    ]
    assert refs[0].autores == ["Geoffrey E. Hinton", "Ruslan R. Salakhutdinov"]
    assert refs[1].autores == ["SILVA, J. A.", "SOUZA, M. B"]
    assert refs[2].autores == ["J. García López", "M. Pérez"]


def test_extraction_quality_flags_fields_split_at_author_initials():
    assert assess_title_quality("A.; SOUZA, M")
    assert assess_title_quality("He, X")
    assert assess_title_quality("")
    assert assess_title_quality("Deep learning") is None
    assert assess_title_quality("BERT") is None
    assert assess_authors_quality(["K"])
    assert assess_authors_quality(["LeCun, Y., Bengio, Y., & Hinton, G"])
    assert assess_authors_quality(["SILVA, J", "Vaswani, A.", "et al"]) is None


def test_badly_extracted_title_is_not_reported_as_ghost():
    ref = ParsedReference(texto_original="SILVA, J. A.; SOUZA, M. B. ...", titulo="A.; SOUZA, M", autores=["SILVA, J"])
    unrelated = OfficialWorkMetadata(fonte_api="Crossref", titulo_oficial="Souza Museum Annual Report", autores_oficiais=["X Y"])

    verdict, category, _ = evaluate_decision_matrix(compute_comparison_metrics(ref, unrelated))

    assert verdict == VerdictStatus.INCONCLUSIVA
    assert category == HallucinationCategory.EXTRACAO_INCONCLUSIVA


def test_false_authorship_requires_reliable_authors():
    metrics = ComparisonMetrics(
        doi_informado="10.1/x", doi_resolvido=True, doi_status="VALIDO_CORRESPONDENTE",
        similaridade_titulo_pct=100, faixa_similaridade_titulo="FORTE",
        correspondencia_autoria="SEM_INTERSECAO", ano_aceitavel=True,
    )
    assert evaluate_decision_matrix(metrics)[1] == HallucinationCategory.FALSE_AUTHORSHIP

    metrics.autores_confiaveis = False
    assert evaluate_decision_matrix(metrics)[1] == HallucinationCategory.EXTRACAO_INCONCLUSIVA


def test_doi_hijacking_requires_reliable_title():
    metrics = ComparisonMetrics(
        doi_informado="10.1/x", doi_resolvido=True, doi_status="CRUZADO_HIJACKED",
        similaridade_titulo_pct=10, faixa_similaridade_titulo="BAIXA",
        correspondencia_autoria="SEM_INTERSECAO", ano_aceitavel=False,
    )
    assert evaluate_decision_matrix(metrics)[0] == VerdictStatus.ALUCINADA

    metrics.titulo_confiavel = False
    verdict, category, _ = evaluate_decision_matrix(metrics)
    assert verdict == VerdictStatus.INCONCLUSIVA
    assert category == HallucinationCategory.EXTRACAO_INCONCLUSIVA


def test_doi_with_translated_title_and_same_authors_is_not_hijacked():
    ref = ParsedReference(
        texto_original="...", titulo="Aprendizado profundo para diagnóstico de tuberculose",
        autores=["Silva, Ana", "Costa, Bruno"], ano=2021, doi="10.1590/x",
    )
    work = OfficialWorkMetadata(
        fonte_api="Crossref", titulo_oficial="Deep learning for tuberculosis diagnosis",
        autores_oficiais=["Ana Silva", "Bruno Costa"], ano_oficial=2021, doi_oficial="10.1590/x",
    )

    metrics = compute_comparison_metrics(ref, work, "RESOLVIDO")
    verdict, category, _ = evaluate_decision_matrix(metrics)
    assert metrics.doi_status == "RESOLVIDO_DIVERGENTE"
    assert verdict == VerdictStatus.INCONCLUSIVA
    assert "possível tradução" in build_deterministic_explanation(ref, work, metrics, verdict, category)

    other_work = work.model_copy(update={"autores_oficiais": ["Wei Zhang"], "ano_oficial": 1998})
    assert compute_comparison_metrics(ref, other_work, "RESOLVIDO").doi_status == "CRUZADO_HIJACKED"

    empty_record = work.model_copy(update={"titulo_oficial": "", "autores_oficiais": []})
    empty_metrics = compute_comparison_metrics(ref, empty_record, "RESOLVIDO")
    assert empty_metrics.doi_status != "CRUZADO_HIJACKED"
    assert evaluate_decision_matrix(empty_metrics)[0] == VerdictStatus.INCONCLUSIVA
