"""Extração bibliográfica local com estruturação opcional via Gemini Flash-Lite."""

from __future__ import annotations

import json
import re
from typing import Callable, Any, Dict, List, Optional
from google import genai

from aluc.config import AlucConfig
from aluc.ingestion.bib_extractor import parse_bibtex_entries_deterministic
from aluc.rules.metrics import assess_authors_quality, assess_title_quality
from aluc.schemas import ParsedReference, ReferenceType

PARSER_SYSTEM_INSTRUCTION = """Você é um Parser Bibliográfico Acadêmico de alta precisão (RF03).
Sua única tarefa é transformar um bloco bruto de referências bibliográficas (extraído de PDF, LaTeX ou BibTeX)
em uma lista JSON estruturada.

Regras estritas:
1. Extraia CADA referência individualmente sem omitir nenhuma e sem inventar dados que não estejam no trecho original.
2. Para cada referência, preencha:
   - `texto_original`: o trecho literal exato da referência.
   - `titulo`: apenas o título da obra (sem nomes de autores, sem ano e sem nome da revista/conferência).
   - `autores`: lista de strings, um autor por item (ex: ["Vaswani, Ashish", "Shazeer, Noam"]).
   - `ano`: ano de publicação como inteiro de 4 dígitos (ex: 2017) ou null se ausente.
   - `veiculo`: nome do periódico, conferência, editora ou instituição, ou null.
   - `doi`: apenas o código DOI no padrão "10.xxxx/yyyy" (sem prefixo https://doi.org/), ou null se ausente.
   - `url`: URL completa caso citada na referência, ou null.
   - `tipo_inferido`: classifique entre "article", "conference", "preprint", "book", "thesis", "standard" (normas ABNT/ISO/IEEE), "legislation" (leis/decretos), "webpage" (sites/@misc) ou "techreport".
"""

PARSED_REFERENCES_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "referencias": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "texto_original": {"type": "string"},
                    "titulo": {"type": "string"},
                    "autores": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "ano": {"type": ["integer", "null"]},
                    "veiculo": {"type": ["string", "null"]},
                    "doi": {"type": ["string", "null"]},
                    "url": {"type": ["string", "null"]},
                    "tipo_inferido": {
                        "type": "string",
                        "enum": [t.value for t in ReferenceType],
                    },
                },
                "required": [
                    "texto_original",
                    "titulo",
                    "autores",
                    "ano",
                    "veiculo",
                    "doi",
                    "url",
                    "tipo_inferido",
                ],
            },
        }
    },
    "required": ["referencias"],
}


_UPPER = "A-ZÀ-ÖØ-Ý"
_INITIAL_BEFORE = re.compile(rf"(?:^|[\s.,;(\-])[{_UPPER}]$")
_NAME_AFTER = re.compile(
    rf"[{_UPPER}][\w'’\-]+(?:\s+[{_UPPER}][\w'’\-]+)?(?=\s*[,.;:]|\s+(?:and|e|&)\s|\s+et\s+al\b|\s*$)"
)
_AUTHOR_SEPARATOR = re.compile(
    r";"
    r"|\s+(?:and|e|&)\s+"
    r"|,\s*(?:and|&)\s+"
    r"|(?<=\.),\s*(?=[^\W\d_])"                      # 'LeCun, Y., Bengio, Y.'
    rf"|,\s+(?=(?:[{_UPPER}]\.\s*)+[{_UPPER}][a-zà-ÿ])"  # 'Y. LeCun, Y. Bengio'
    r"|,\s+(?=[A-Z][a-z]+\s+[A-Z])"                   # 'Kaiming He, Xiangyu Zhang'
)


def _split_reference_segments(text: str) -> List[str]:
    """Divide a referência em segmentos por ponto final, sem quebrar nas iniciais dos nomes.

    Um ponto após uma inicial ('J.') só separa segmentos quando o que vem depois não é outra
    inicial, um conector ('and', 'e', '&') ou um sobrenome seguido de vírgula/ponto. Assim:
    'SILVA, J. A.; SOUZA, M. B. Título...' (ABNT), 'K. He, ... and J. Sun. Título...' (IEEE)
    e 'He K, ..., Sun J. Título...' (Vancouver) separam autores e título corretamente.
    """
    segments: List[str] = []
    start = 0
    for match in re.finditer(r"\.\s+", text):
        if _INITIAL_BEFORE.search(text[:match.start()]):
            after = text[match.end():]
            if (
                re.match(rf"[{_UPPER}]\.", after)
                or re.match(r"(?:and|e)\s|&|[a-zà-ÿ]", after)
                or _NAME_AFTER.match(after)
            ):
                continue
        segments.append(text[start:match.start()].strip())
        start = match.end()
    segments.append(text[start:].strip())
    return [segment for segment in segments if segment]


def _heuristic_parse_plain_references(raw_block: str) -> List[ParsedReference]:
    """Parser heurístico local de contingência (para LaTeX \\bibitem ou linhas numeradas de PDF)
    utilizado caso o arquivo seja processado sem chave de API ou como pré-segmentador.
    """
    if not raw_block or not raw_block.strip():
        return []

    # Caso seja BibTeX (@article, @book, @misc...)
    if re.search(r"(?m)^\s*@[a-zA-Z]+\s*\{", raw_block):
        bib_parsed = parse_bibtex_entries_deterministic(raw_block)
        if bib_parsed:
            return bib_parsed

    # Caso contenha \bibitem (LaTeX)
    if "\\bibitem" in raw_block:
        parts = re.split(r"(?=\\bibitem(?:\[[^\]]*\])?\{[^}]+\})", raw_block)
        entries = [
            p.strip()
            for p in parts
            if p.strip() and "\\bibitem" in p
        ]
    else:
        # Divide por numeração [1], 1., ou parágrafos duplos
        bracketed = r"(?m)(?=^[ \t]*\[\d+\])"
        marker = bracketed if len(re.findall(bracketed, raw_block)) >= 2 else r"(?m)(?=^\s*(?:\[\d+\]|\d+\.\s+))"
        numbered = re.split(marker, raw_block.strip())
        if len([x for x in numbered if x.strip()]) > 1:
            entries = [x.strip() for x in numbered if x.strip()]
        else:
            entries = [
                p.strip()
                for p in re.split(r"\n\s*\n", raw_block.strip())
                if len(p.strip()) > 20
            ]

    results: List[ParsedReference] = []
    for entry in entries:
        clean_entry = re.sub(r"\\bibitem(?:\[[^\]]*\])?\{[^}]+\}", "", entry)
        clean_entry = re.sub(r"\\end\{thebibliography\}", "", clean_entry)
        clean_entry = re.sub(r"\\[a-zA-Z]+\{([^}]*)\}", r"\1", clean_entry)
        clean_entry = re.sub(r"(?<=\w)-[ \t]*\r?\n[ \t]*(?=[a-zà-öø-ÿ])", "", clean_entry)
        clean_entry = re.sub(r"(10\.\d{4,9}/)[ \t]*\r?\n[ \t]*(?=[\w])", r"\1", clean_entry)
        clean_entry = re.sub(r"\s+", " ", clean_entry).strip()
        if not clean_entry:
            continue

        doi_match = re.search(r"(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", clean_entry)
        doi = doi_match.group(1).rstrip(".") if doi_match else None

        url_match = re.search(r"(https?://[^\s,;\)]+)", clean_entry)
        url = url_match.group(1).rstrip(".") if url_match else None

        year_match = re.search(r"\b(1[89]\d{2}|20\d{2})\b", clean_entry)
        year = int(year_match.group(1)) if year_match else None

        # Em referências ACM, o ano separa o título de uma lista que pode conter iniciais.
        # O OCR por vezes lê o ponto antes ou depois do ano como hífen.
        unnumbered = re.sub(r"^\[\d+\]\s*|^\d+\.\s*", "", clean_entry)
        author_year = re.search(
            r"[.\-–—]\s+((?:18|19|20)\d{2})[a-z]?\s*[.\-–—]\s+(?=\S)",
            unnumbered,
        )
        quoted_title = re.search(r'["“``]([^"”\'\']{10,})["”\'\']', unnumbered)
        if author_year and int(author_year[1]) == year and (
            not quoted_title or quoted_title.start() >= author_year.end()
        ):
            before_title = unnumbered[:author_year.start()]
            tail = unnumbered[author_year.end():]
            title, _, after_title = tail.partition(". ")
            if title.startswith(('"', '“')) and title.endswith(('"', '”')):
                title = title[1:-1]
            year = int(author_year[1])
        elif quoted_title:
            title = quoted_title.group(1).strip().rstrip(".,")
            before_title = unnumbered[: quoted_title.start()].strip()
            after_title = unnumbered[quoted_title.end() :].strip()
        else:
            # Divide por pontos: [0] = autores (ou autores + ano), [1] = título, [2] = veículo
            segments = _split_reference_segments(unnumbered)
            if len(segments) >= 2:
                # Preserva iniciais antes do sobrenome e em nomes invertidos.
                author_end = 0
                while author_end + 2 < len(segments):
                    current = segments[author_end]
                    following = segments[author_end + 1]
                    if re.search(r"(?:^|\s)[^\W\d_]{1}$", current) and (
                        len(current) == 1 and author_end == 0
                        or re.fullmatch(r"[^\W\d_]", following)
                        or ("," not in segments[0] and len(following.split()) == 1)
                    ):
                        author_end += 1
                    else:
                        break
                segments = [". ".join(segments[:author_end + 1]), *segments[author_end + 1:]]
                before_title = segments[0]
                # Se o segundo segmento for apenas o ano (ex: "(2020)"), o título está no terceiro
                if re.fullmatch(r"\(?\d{4}[a-z]?\)?", segments[1]) and len(segments) >= 3:
                    title = segments[2]
                    after_title = ". ".join(segments[3:])
                else:
                    title = segments[1]
                    after_title = ". ".join(segments[2:])
            else:
                before_title = ""
                title = clean_entry
                after_title = ""

        # Uma palavra entre aspas também pode iniciar um título mais longo.
        if (quoted_title and title == quoted_title.group(1)
                and re.match(r"(?i)^(with|in|as|and|for|on|em|como|para)\b", after_title)):
            continuation, _, after_title = after_title.partition(". ")
            title += " " + continuation

        # Separadores de publicação degradados pelo OCR. Exigir indício de veículo.
        boundary = re.search(
            r"(?i)(?:[-–—]\s+|(?<=[?!])\s+)(?=(?:in\s+proceedings\b|"
            r"(?:[^.!?]{0,80}\b(?:journal|revista|transactions|proceedings)\b|"
            r"[^.!?]{1,100}\s\d+(?:,\s*\d+)?\s*\((?:\d{1,2}\s+\w+\s+)?(?:19|20)\d{2}\))))", title
        )
        if boundary:
            after_title = title[boundary.end():] + ". " + after_title
            title = title[:boundary.start()]

        # Limpa prefixo numérico e ano do bloco de autores
        before_title = re.sub(r"^\[\d+\]\s*|^\d+\.\s*", "", before_title)
        before_title = re.sub(r"\(\s*\d{4}[a-z]?\s*\)\.?", "", before_title)
        before_title = re.sub(r"(?:\s|[-–—])+(?:18|19|20)\d{2}[a-z]?$", "", before_title.strip().rstrip(".,:"))
        before_title = before_title.strip().rstrip(".,:-–—")
        before_title = re.sub(r",\s*and(?=[A-ZÀ-ÖØ-Þ])", ", and ", before_title)
        author_splitter = _AUTHOR_SEPARATOR
        if author_year and len(before_title.split(",", 1)[0].split()) >= 2:
            # 'Nome Sobrenome, Nome Sobrenome, and Nome Sobrenome (2020)': cada vírgula separa autores
            author_splitter = re.compile(r";|,\s*(?:and\s+)?|\s+and\s+|\s+e\s+")
        authors = [
            a.strip().strip(",&").strip()
            for a in author_splitter.split(before_title)
            if a.strip(" ,&") and not re.fullmatch(r"\d{4}", a.strip())
        ]

        venue = after_title.split(".")[0].strip() if after_title else None

        results.append(
            ParsedReference(
                texto_original=entry.strip(),
                titulo=title.strip().rstrip("."),
                autores=authors,
                ano=year,
                veiculo=venue,
                doi=doi,
                url=url,
                tipo_inferido=ReferenceType.ARTICLE,
            )
        )

    return results


def expected_numbered_references(block: str) -> int | None:
    """Usa a sequência de marcadores para detectar quebras na extração do PDF."""
    markers = [int(number) for number in re.findall(r"(?m)^\s*\[(\d{1,4})\]", block)]
    if len(markers) >= 2 and markers[0] == 1 and markers == sorted(set(markers)):
        return markers[-1]
    return None


def _grounded_extraction(parsed: List[ParsedReference], block: str) -> bool:
    """Confere o conteúdo dos campos e a cobertura do bloco na ordem original."""
    def compact(text: str) -> str:
        return " ".join(text.split())

    def words(text: str) -> list[str]:
        return re.findall(r"[^\W_]+", text.casefold())

    source = compact(block)
    cursor = 0
    for ref in parsed:
        excerpt = compact(ref.texto_original)
        start = source.find(excerpt, cursor)
        if not excerpt or start < 0 or source[cursor:start].strip():
            return False
        cursor = start + len(excerpt)
        source_doi = re.search(r"(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", excerpt)
        if source_doi and (ref.doi or "").casefold() != source_doi[1].rstrip(".").casefold():
            return False
        corpus = " " + " ".join(words(excerpt)) + " "
        for field in (ref.titulo, *ref.autores, ref.veiculo, str(ref.ano) if ref.ano else None):
            if field and " " + " ".join(words(field)) + " " not in corpus:
                return False
        if any(value and value.casefold() not in excerpt.casefold() for value in (ref.doi, ref.url)):
            return False
        # Um marcador interno pode indicar que duas referências foram combinadas.
        if re.search(r"\s\[\d+\]\s+", excerpt):
            return False
    return bool(parsed) and not source[cursor:].strip()


class SemanticReferenceParser:
    """Agente de estruturação semântica (RF03) via Interactions API."""

    def __init__(self, config: Optional[AlucConfig] = None) -> None:
        self.config = config or AlucConfig.from_env()
        self.client: Optional[genai.Client] = None
        if self.config.gemini_api_key:
            self.client = genai.Client(
                api_key=self.config.gemini_api_key,
                http_options=genai.types.HttpOptions(
                    timeout=30000,
                    retry_options=genai.types.HttpRetryOptions(attempts=1),
                ),
            )

    def parse_references(
        self,
        raw_references_block: str,
        source_format: str = "PDF",
        before_gemini: Callable[[str], None] = lambda _: None,
        notify: Callable[[str], None] = lambda _: None,
    ) -> List[ParsedReference]:
        """Estrutura o bloco bruto de referências em uma lista de objetos ParsedReference (RF03)."""
        if not raw_references_block or not raw_references_block.strip():
            return []

        if source_format.upper() == "BIB":
            return parse_bibtex_entries_deterministic(raw_references_block)

        local = _heuristic_parse_plain_references(raw_references_block)
        expected = expected_numbered_references(raw_references_block) if source_format.upper() == "PDF" else None
        def fields_look_complete(ref: ParsedReference) -> bool:
            return bool(
                len(ref.titulo.strip()) > 2 and ref.autores
                and not re.search(r"(?i)\bdoi\s*:|10\.\d{4,9}/|\b\d+\s*\((?:19|20)\d{2}\)", ref.titulo)
                and not (len(ref.titulo.split()) <= 2 and len((ref.veiculo or "").split()) >= 6)
                and not re.search(r"(?i)^(?:doi\s*:|https?://)", ref.veiculo or "")
                and not assess_title_quality(ref.titulo)
                and not assess_authors_quality(ref.autores)
            )

        uncertain = [i for i, ref in enumerate(local) if not fields_look_complete(ref)]
        segmented = len(local) > 1 and (expected is None or len(local) == expected)
        if not self.client or (local and not uncertain and (expected is None or len(local) == expected)):
            return local

        block = ("\n".join(local[i].texto_original for i in uncertain)
                 if segmented else raw_references_block)
        before_gemini("Aguardando Gemini para estruturar a bibliografia…")
        try:
            prompt = (
                f"Formato de origem: {source_format}\n\n"
                "Extraia todas as referências bibliográficas do bloco abaixo para o formato JSON padronizado:\n\n"
                f"```\n{block}\n```"
            )
            interaction = self.client.interactions.create(
                automatic_continuation=False,
                store=False,
                model=self.config.gemini_parser_model,
                system_instruction=PARSER_SYSTEM_INSTRUCTION,
                input=prompt,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": PARSED_REFERENCES_JSON_SCHEMA,
                },
                generation_config={"thinking_level": self.config.thinking_level},
            )
            output_text = interaction.output_text or ""
            data = json.loads(output_text)
            refs_raw = data.get("referencias") or []
            parsed = [ParsedReference.model_validate(item) for item in refs_raw]
            if segmented:
                if len(parsed) == len(uncertain):
                    accepted = 0
                    for index, revised in zip(uncertain, parsed):
                        original = local[index]
                        if (revised.titulo.strip() and (revised.autores or not original.autores)
                                and _grounded_extraction([revised], original.texto_original)):
                            local[index] = revised
                            accepted += 1
                    if accepted == len(uncertain):
                        return local
            elif (all(ref.titulo.strip() for ref in parsed) and len(parsed) >= len(local)
                  and (expected is None or len(parsed) == expected)
                  and _grounded_extraction(parsed, raw_references_block)):
                return parsed
        except Exception:
            pass

        notify("Extração assistida indisponível ou incompleta. Usando os resultados locais.")
        return local
