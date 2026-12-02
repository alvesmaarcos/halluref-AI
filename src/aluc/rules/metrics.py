"""Implementação das Regras de Negócio RN01 a RN05 e Matriz de Decisão (Seções 3 e 4 do DRS)."""

from __future__ import annotations

import re
import unicodedata
from typing import List, Optional, Tuple
from rapidfuzz import fuzz

from aluc.schemas import (
    ComparisonMetrics,
    HallucinationCategory,
    OfficialWorkMetadata,
    ParsedReference,
    ReferenceType,
    VerdictStatus,
)

# Sufixos familiares que não são o sobrenome principal quando isolados no fim do nome
SUFFIX_TOKENS = {"jr", "junior", "filho", "neto", "sobrinho", "ii", "iii", "iv", "sr"}
ET_AL_TOKENS = {"et al", "et al.", "others"}


def normalize_text(text: str) -> str:
    """Normaliza uma string conforme RN02:
    - remoção de acentos (decomposição NFKD)
    - conversão para minúsculas
    - remoção de pontuação/símbolos
    - colapso de espaços múltiplos
    """
    if not text:
        return ""
    # Decompõe caracteres acentuados e remove marcas diacríticas
    nfkd = unicodedata.normalize("NFKD", text)
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    lowered = without_accents.lower()
    # Substitui qualquer caractere não alfanumérico por espaço
    alnum_only = re.sub(r"[\W_]", " ", lowered, flags=re.UNICODE)
    return re.sub(r"\s+", " ", alnum_only).strip()


def calculate_title_similarity(cited_title: str, official_title: str) -> float:
    """Calcula a similaridade textual (0.0 a 100.0) entre dois títulos após normalização (RN01, RN02).

    Utiliza o máximo entre `fuzz.ratio` (ordem exata) e `fuzz.token_sort_ratio` (tolerante a
    inversões pontuais de termos), mantendo penalidade justa quando há truncamento ou palavras diferentes.
    """
    norm_cited = normalize_text(cited_title)
    norm_official = normalize_text(official_title)

    if not norm_cited or not norm_official:
        return 0.0

    score_ratio = fuzz.ratio(norm_cited, norm_official)
    score_token_sort = fuzz.token_sort_ratio(norm_cited, norm_official)
    return round(float(max(score_ratio, score_token_sort)), 2)


def classify_title_similarity(similarity_pct: float) -> str:
    """Classifica o percentual de similaridade nos limiares da RN02:
    - >= 85%: 'FORTE' (Título confirmado)
    - 60% a 84.99%: 'PARCIAL' (Título divergente ou truncado)
    - < 60%: 'BAIXA' (Título não encontrado / incompatível)
    """
    if similarity_pct >= 85.0:
        return "FORTE"
    if similarity_pct >= 60.0:
        return "PARCIAL"
    return "BAIXA"


def extract_surname(author_name: str) -> str:
    """Extrai o sobrenome principal normalizado de um autor.

    Suporta formatos:
    - 'Sobrenome, Nome Inicial.' -> 'sobrenome'
    - 'Nome Inicial. Sobrenome' -> 'sobrenome'
    - Trata sufixos como 'Jr.', 'Filho', 'Neto' (ex: 'Silva Filho, João' ou 'João Silva Filho').
    """
    if not author_name:
        return ""

    cleaned = re.sub(r"(?<=\w)-\s+(?=\w)", "", author_name.strip())
    cleaned = cleaned.translate(str.maketrans({"ø": "o", "Ø": "O", "ł": "l", "Ł": "L"}))
    if normalize_text(cleaned) in ET_AL_TOKENS:
        return ""

    # Caso 'Sobrenome, Nome'
    if "," in cleaned:
        surname_part = cleaned.split(",", 1)[0].strip()
        tokens = normalize_text(surname_part).split()
        if not tokens:
            return ""
        if len(tokens) > 1 and tokens[-1] in SUFFIX_TOKENS:
            return tokens[-2]
        return tokens[-1]

    # Caso Vancouver 'Sobrenome AB' (iniciais maiúsculas sem ponto após o sobrenome)
    raw_tokens = cleaned.split()
    if len(raw_tokens) > 1 and re.fullmatch(r"[A-ZÀ-Ý]{1,3}", raw_tokens[-1]):
        tokens = normalize_text(" ".join(raw_tokens[:-1])).split()
        if tokens:
            return tokens[-1]

    # Caso 'Nome Do Meio Sobrenome'
    tokens = normalize_text(cleaned).split()
    if not tokens:
        return ""
    if len(tokens) > 1 and tokens[-1] in SUFFIX_TOKENS:
        return tokens[-2]
    return tokens[-1]


def extract_surnames_list(authors: List[str]) -> Tuple[List[str], bool]:
    """Retorna a lista de sobrenomes extraídos e uma flag indicando se havia 'et al.'."""
    surnames: List[str] = []
    has_et_al = False

    for raw in authors:
        norm_raw = normalize_text(raw)
        if not norm_raw:
            continue
        if re.search(r"\bet al\b", norm_raw) or norm_raw == "others":
            has_et_al = True
            # Se o texto tiver "Vaswani et al.", ainda extrai "vaswani" antes do et al
            cleaned_before = re.sub(r"\bet\s+al\b.*", "", raw, flags=re.I).strip(" ,;") if norm_raw != "others" else ""
            if cleaned_before:
                s = extract_surname(cleaned_before)
                if s and s not in {"et", "al"}:
                    surnames.append(s)
            continue

        s = extract_surname(raw)
        if s:
            surnames.append(s)

    return surnames, has_et_al


def _surnames_match(s1: str, s2: str) -> bool:
    """Verifica se dois sobrenomes normalizados coincidem (exato ou distância de 1 caractere em nomes longos)."""
    if not s1 or not s2:
        return False
    if s1 == s2:
        return True
    if min(len(s1), len(s2)) >= 6 and s1.replace("rn", "m") == s2.replace("rn", "m"):
        return True
    if len(s1) >= 6 and len(s2) >= 6 and fuzz.ratio(s1, s2) >= 88.0:
        return True
    return False


def evaluate_author_intersection(
    cited_authors: List[str], official_authors: List[str]
) -> dict:
    """Avalia a interseção de autoria conforme RN03 (Anti-Quimera).

    Critérios RN03:
    - Correspondência Total/Alta ('ALTA'): O sobrenome do primeiro autor coincide E
      pelo menos 50% dos demais sobrenomes coincidem.
    - Correspondência Parcial ('PARCIAL'): Pelo menos um sobrenome coincide, mas o primeiro
      autor diverge ou há omissão/divergência de coautores (sem uso de et al.).
    - Sem Interseção ('SEM_INTERSECAO' / 0%): Nenhum sobrenome citado coincide com os autores
      reais do artigo encontrado -> Alucinação por Quimera / Atribuição Falsa.
    """
    cited_surnames, has_et_al = extract_surnames_list(cited_authors)
    official_surnames, _ = extract_surnames_list(official_authors)

    if not cited_surnames or not official_surnames:
        return {
            "correspondencia_autoria": "NAO_AVALIADO",
            "primeiro_autor_coincide": False,
            "intersecao_demais_autores_pct": 0.0,
            "sobrenomes_citados": cited_surnames,
            "sobrenomes_oficiais": official_surnames,
            "sobrenomes_em_comum": [],
        }

    # Verifica interseção global
    matched_cited: List[str] = []
    for cs in cited_surnames:
        if any(_surnames_match(cs, os_name) for os_name in official_surnames):
            matched_cited.append(cs)

    if not matched_cited:
        return {
            "correspondencia_autoria": "SEM_INTERSECAO",
            "primeiro_autor_coincide": False,
            "intersecao_demais_autores_pct": 0.0,
            "sobrenomes_citados": cited_surnames,
            "sobrenomes_oficiais": official_surnames,
            "sobrenomes_em_comum": [],
        }

    first_author_match = _surnames_match(cited_surnames[0], official_surnames[0])

    remaining_cited = cited_surnames[1:]
    remaining_official = official_surnames[1:]

    if not remaining_cited:
        # Apenas 1 autor citado no documento
        if len(official_surnames) == 1 or has_et_al:
            others_overlap_pct = 100.0
        else:
            # Omitiu coautores sem usar 'et al.' -> RN03 classifica como Correspondência Parcial
            others_overlap_pct = 0.0
    else:
        matched_remaining = sum(
            1
            for cs in remaining_cited
            if any(_surnames_match(cs, os_name) for os_name in official_surnames)
        )
        # Calcula proporção sobre os demais autores citados (e verifica se omitiu quase todos sem et al.)
        denominator = len(remaining_cited)
        if not has_et_al and len(remaining_official) > len(remaining_cited) * 2:
            denominator = len(remaining_official)
        others_overlap_pct = round((matched_remaining / max(1, denominator)) * 100.0, 2)

    if first_author_match and others_overlap_pct >= 50.0:
        tier = "ALTA"
    else:
        tier = "PARCIAL"

    return {
        "correspondencia_autoria": tier,
        "primeiro_autor_coincide": first_author_match,
        "intersecao_demais_autores_pct": others_overlap_pct,
        "sobrenomes_citados": cited_surnames,
        "sobrenomes_oficiais": official_surnames,
        "sobrenomes_em_comum": matched_cited,
    }


def evaluate_year_tolerance(
    cited_year: Optional[int], official_year: Optional[int]
) -> Tuple[Optional[int], Optional[bool]]:
    """Avalia a tolerância temporal de publicação conforme RN04.

    Retorna (diferenca_absoluta_anos, ano_aceitavel).
    - Diferença <= 2 anos: Aceitável (True)
    - Diferença > 2 anos: Suspeita (False)
    """
    if cited_year is None or official_year is None:
        return None, None
    diff = abs(int(cited_year) - int(official_year))
    return diff, (diff <= 2)


_AUTHOR_LIKE_TITLE = re.compile(r"^[^\W\d_][\w'’\-]*,\s*(?:[A-ZÀ-Ý]\.?\s*)+$")


def assess_title_quality(title: str) -> Optional[str]:
    """Retorna o motivo pelo qual o título extraído não é confiável, ou None se parecer um título.

    Um título mal separado (ex.: 'He, X' ou 'A.; SOUZA, M') produz buscas sem resultado e,
    sem este filtro, seria tomado como evidência de referência inexistente.
    """
    cleaned = (title or "").strip()
    if not cleaned:
        return "título não extraído"
    if ";" in cleaned or re.match(r"^[A-ZÀ-Ý]\.(?:\s|;|,|$)", cleaned):
        return "o título extraído contém parte da lista de autores"
    if _AUTHOR_LIKE_TITLE.match(cleaned):
        return "o título extraído tem formato de nome de autor"
    if not re.search(r"[^\W\d_]{3,}", cleaned):
        return "o título extraído não contém palavras"
    return None


def assess_authors_quality(authors: List[str]) -> Optional[str]:
    """Retorna o motivo pelo qual a lista de autores extraída não é confiável, ou None."""
    for author in authors:
        letters = re.sub(r"[^\w]|\d|_", "", author)
        if normalize_text(author) in ET_AL_TOKENS or "et al" in normalize_text(author):
            continue
        if len(letters) < 2:
            return f"autor extraído incompleto ('{author}')"
        if author.count(",") >= 3 or re.search(r"\s&\s|\band\b", author) or re.search(r"\d", author):
            return f"vários autores extraídos como um só ('{author[:60]}')"
    return None


def evaluate_scope_exception_rn05(ref: ParsedReference) -> Tuple[bool, Optional[str]]:
    """Verifica se a referência se enquadra nas Exceções de Escopo da RN05:
    Normas técnicas (ISO, ABNT, NBR, IEEE), legislação, páginas web (@misc / URLs),
    relatórios técnicos, monografias/teses locais ou livros sem DOI.
    """
    combined = f"{ref.titulo} {ref.veiculo or ''} {ref.texto_original}".upper()

    # 1. Normas técnicas (ABNT, NBR, ISO, IEEE Std, RFC, W3C)
    if ref.tipo_inferido == ReferenceType.STANDARD or any(
        kw in combined
        for kw in [
            "ABNT",
            "NBR ",
            "ISO ",
            "ISO/",
            "IEC ",
            "IEEE STD",
            "NORMA TÉCNICA",
            "ASSOCIAÇÃO BRASILEIRA DE NORMAS TÉCNICAS",
        ]
    ):
        return True, "Norma técnica (ISO/ABNT/NBR/IEEE) — RN05"

    # 2. Legislação / Documentos governamentais
    if ref.tipo_inferido == ReferenceType.LEGISLATION or any(
        kw in combined
        for kw in [
            "LEI Nº",
            "LEI N.",
            "DECRETO Nº",
            "PORTARIA Nº",
            "RESOLUÇÃO Nº",
            "DIÁRIO OFICIAL",
            "CONSTITUIÇÃO FEDERAL",
        ]
    ):
        return True, "Legislação ou documento normativo oficial — RN05"

    # 3. Páginas web / @misc com URL e sem DOI de periódico
    if ref.tipo_inferido == ReferenceType.WEBPAGE or (
        not ref.doi
        and (
            "@MISC" in combined
            or "@ONLINE" in combined
            or "DISPONÍVEL EM:" in combined
            or "AVAILABLE AT:" in combined
            or "ACESSO EM:" in combined
            or "ACCESSED:" in combined
            or (ref.url and not ref.veiculo)
        )
    ):
        return True, "Página web / recurso online (@misc / URL) — RN05"

    # 4. Monografias, dissertações, teses ou relatórios técnicos locais sem DOI
    if not ref.doi and (
        ref.tipo_inferido in {ReferenceType.THESIS, ReferenceType.TECHREPORT}
        or any(
            kw in combined
            for kw in [
                "TRABALHO DE CONCLUSÃO DE CURSO",
                "MONOGRAFIA",
                "DISSERTAÇÃO (MESTRADO)",
                "TESE (DOUTORADO)",
                "RELATÓRIO TÉCNICO",
                "TECHNICAL REPORT",
            ]
        )
    ):
        return True, "Monografia, tese ou relatório técnico local — RN05"

    # 5. Livros sem DOI
    if not ref.doi and (
        ref.tipo_inferido == ReferenceType.BOOK
        or any(kw in combined for kw in ["@BOOK{", "EDITORA ", "ISBN "])
    ):
        return True, "Livro ou capítulo sem indexação DOI — RN05"

    return False, None


def publication_conflict(ref: ParsedReference, work: OfficialWorkMetadata) -> bool:
    # ISBN-10 e ISBN-13 podem designar a mesma edição.
    def edition_key(value: str) -> str:
        digits = re.sub(r"[\s-]", "", value).upper()
        if len(digits) == 10:
            return "978" + digits[:9]
        return digits[:12]

    cited_isbns = re.findall(
        r"(?i)\bISBN(?:-1[03])?[\s:={\"-]*((?:\d[\s-]*){12}\d|(?:\d[\s-]*){9}[\dX])\b",
        ref.texto_original,
    )
    comparable_isbns = bool(cited_isbns and work.isbns)
    if comparable_isbns and {edition_key(i) for i in cited_isbns}.isdisjoint(edition_key(i) for i in work.isbns):
        return True
    kind = (work.tipo_oficial or "").lower()
    if kind in {"preprint", "posted-content"} and ref.tipo_inferido != ReferenceType.PREPRINT:
        if re.search(r"(?i)\b(journal|transactions|revista|proceedings|anais)\b", ref.veiculo or ""):
            return True
    book = ref.tipo_inferido == ReferenceType.BOOK or re.search(
        r"(?i)\b(?:editora|isbn)\b", ref.veiculo or ""
    )
    return bool(book and (kind in {
        "journal-article", "article", "review", "book-review", "peer-review"
    } or (not comparable_isbns and ref.ano and work.ano_oficial and abs(ref.ano - work.ano_oficial) > 2)))


def compute_comparison_metrics(
    ref: ParsedReference,
    official: Optional[OfficialWorkMetadata],
    doi_resolution_status: str = "NAO_INFORMADO",
) -> ComparisonMetrics:
    """Consolida todas as métricas das regras RN01 a RN05 entre a referência citada e um candidato oficial."""
    is_rn05, reason_rn05 = evaluate_scope_exception_rn05(ref)
    title_issue = assess_title_quality(ref.titulo)
    authors_issue = assess_authors_quality(ref.autores)
    extraction = {
        "titulo_confiavel": title_issue is None,
        "autores_confiaveis": authors_issue is None,
        "motivo_extracao": "; ".join(i for i in (title_issue, authors_issue) if i) or None,
    }

    if official is None:
        return ComparisonMetrics(
            doi_informado=ref.doi,
            doi_resolvido=False,
            doi_status=doi_resolution_status,
            similaridade_titulo_pct=0.0,
            faixa_similaridade_titulo="NAO_ENCONTRADO",
            correspondencia_autoria="NAO_AVALIADO",
            primeiro_autor_coincide=False,
            intersecao_demais_autores_pct=0.0,
            sobrenomes_citados=extract_surnames_list(ref.autores)[0],
            sobrenomes_oficiais=[],
            sobrenomes_em_comum=[],
            diferenca_ano=None,
            ano_aceitavel=None,
            excecao_escopo_rn05=is_rn05,
            motivo_rn05=reason_rn05,
            **extraction,
        )

    sim_pct = calculate_title_similarity(ref.titulo, official.titulo_oficial)
    # Só recombina campos quando a combinação inteira coincide fortemente com o título.
    if ref.veiculo and sim_pct < 85:
        combined = calculate_title_similarity(f"{ref.titulo} {ref.veiculo}", official.titulo_oficial)
        venue_words = normalize_text(ref.veiculo)
        if (combined >= 90 and len(venue_words.split()) >= 2
                and normalize_text(official.titulo_oficial).endswith(" " + venue_words)):
            sim_pct = combined
    sim_tier = classify_title_similarity(sim_pct)
    author_eval = evaluate_author_intersection(ref.autores, official.autores_oficiais)
    year_diff, year_ok = evaluate_year_tolerance(ref.ano, official.ano_oficial)

    # Atualiza status do DOI se foi resolvido
    doi_status = doi_resolution_status
    if ref.doi and doi_status == "RESOLVIDO":
        if official.doi_oficial and ref.doi.casefold() != official.doi_oficial.casefold():
            doi_status = "CANDIDATO_OUTRO_DOI"
        elif (sim_pct < 60 and normalize_text(ref.titulo) and normalize_text(official.titulo_oficial)
                and len(normalize_text(ref.titulo)) >= 4
                and any(len(name) > 1 for name in author_eval["sobrenomes_citados"])
                and any(len(name) > 1 for name in author_eval["sobrenomes_oficiais"])
                and author_eval["correspondencia_autoria"] == "SEM_INTERSECAO"
                and year_ok is False):
            doi_status = "CRUZADO_HIJACKED"
        else:
            doi_status = "VALIDO_CORRESPONDENTE" if sim_pct >= 85 else "RESOLVIDO_DIVERGENTE"

    return ComparisonMetrics(
        doi_informado=ref.doi,
        doi_resolvido=(doi_status in {"VALIDO_CORRESPONDENTE", "CRUZADO_HIJACKED"}),
        doi_status=doi_status,
        similaridade_titulo_pct=sim_pct,
        faixa_similaridade_titulo=sim_tier,
        correspondencia_autoria=author_eval["correspondencia_autoria"],
        primeiro_autor_coincide=author_eval["primeiro_autor_coincide"],
        intersecao_demais_autores_pct=author_eval["intersecao_demais_autores_pct"],
        sobrenomes_citados=author_eval["sobrenomes_citados"],
        sobrenomes_oficiais=author_eval["sobrenomes_oficiais"],
        sobrenomes_em_comum=author_eval["sobrenomes_em_comum"],
        diferenca_ano=year_diff,
        ano_aceitavel=year_ok,
        excecao_escopo_rn05=is_rn05,
        motivo_rn05=reason_rn05,
        **extraction,
    )


def evaluate_decision_matrix(
    metrics: ComparisonMetrics,
) -> Tuple[VerdictStatus, HallucinationCategory, str]:
    """Aplica a Matriz de Decisão (Seção 4 do DRS) sobre as métricas consolidadas.

    Retorna (status_final, categoria_taxonomia, acao_recomendada).

    Um veredito que depende de um campo mal extraído é rebaixado para revisão manual
    (Extração inconclusiva): a falha da extração não é evidência de que a referência foi fabricada.
    """
    verdict, category, action = _apply_decision_rules(metrics)
    # Vereditos que dependem do título ou dos autores extraídos (DOI cruzado, falsa autoria,
    # título sem correspondência) não se sustentam quando a extração desses campos falhou.
    depends_on_extraction = (
        verdict in {VerdictStatus.ALUCINADA, VerdictStatus.INCONCLUSIVA}
        or category == HallucinationCategory.FALSE_AUTHORSHIP
    ) and category != HallucinationCategory.UNVERIFIABLE_GREY_LITERATURE
    if depends_on_extraction and not (metrics.titulo_confiavel and metrics.autores_confiaveis):
        return (
            VerdictStatus.INCONCLUSIVA,
            HallucinationCategory.EXTRACAO_INCONCLUSIVA,
            "Conferir a referência no documento: título ou autores não foram separados com segurança.",
        )
    return verdict, category, action


def _apply_decision_rules(
    metrics: ComparisonMetrics,
) -> Tuple[VerdictStatus, HallucinationCategory, str]:
    review = "Confira o trecho original e o registro bibliográfico antes de alterar a referência."
    inconclusive = (VerdictStatus.INCONCLUSIVA, HallucinationCategory.CONSULTA_INCONCLUSIVA, review)
    strong = metrics.faixa_similaridade_titulo == "FORTE"
    authors = metrics.correspondencia_autoria
    if metrics.excecao_escopo_rn05 and not (
        strong and authors == "ALTA" and metrics.ano_aceitavel is True
        and (not metrics.doi_informado or metrics.doi_status == "VALIDO_CORRESPONDENTE")
    ):
        return VerdictStatus.INCONCLUSIVA, HallucinationCategory.UNVERIFIABLE_GREY_LITERATURE, review
    if metrics.doi_status == "CRUZADO_HIJACKED":
        return (VerdictStatus.ALUCINADA, HallucinationCategory.DOI_HIJACKING,
                "Confira o DOI citado e substitua o identificador se a divergência for confirmada.")
    if metrics.doi_status == "INEXISTENTE_404":
        return VerdictStatus.SUSPEITA, HallucinationCategory.DOI_NAO_LOCALIZADO, "Confira a transcrição do DOI."
    if authors == "NAO_AVALIADO" or metrics.faixa_similaridade_titulo in {"NAO_ENCONTRADO", "BAIXA"}:
        return inconclusive
    if authors == "SEM_INTERSECAO":
        if strong and metrics.doi_status == "VALIDO_CORRESPONDENTE":
            return VerdictStatus.SUSPEITA, HallucinationCategory.FALSE_AUTHORSHIP, review
        return inconclusive
    if not strong or authors == "PARCIAL":
        return VerdictStatus.SUSPEITA, HallucinationCategory.PARTIAL_TITLE_OR_METADATA, review
    if metrics.ano_aceitavel is False:
        return VerdictStatus.SUSPEITA, HallucinationCategory.VENUE_OR_YEAR_DISTORTION, review
    if metrics.ano_aceitavel is None or (metrics.doi_informado and not metrics.doi_resolvido):
        return inconclusive
    return VerdictStatus.VALIDA, HallucinationCategory.NONE, "Nenhuma ação necessária."
