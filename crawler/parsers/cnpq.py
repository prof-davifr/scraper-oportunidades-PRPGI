import asyncio
import logging
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from crawler.http_utils import fetch_text, make_client
from crawler.pdf_utils import pdf_download_candidates, pdf_text

# O site às vezes deixa espaços dentro da data ("21 /12/2026")
_DATE = r"(\d{2}\s*/\s*\d{2}\s*/\s*\d{4})"
_UNTIL = r"\s*(?:a|à|até|-|–)\s*"
_PERIOD_RE = re.compile(rf"inscri[çc][õo]es?\s*:?\s*{_DATE}{_UNTIL}{_DATE}", re.I)
# Data única: não vale quando é o início de um período que não deu para ler
_SINGLE_RE = re.compile(rf"inscri[çc][õo]es?\s*:?\s*{_DATE}(?!{_UNTIL}\d)", re.I)
_PDF_DEADLINE_RE = re.compile(rf"limite para submiss[ãa]o das propostas\.?\s*{_DATE}", re.I)


def _to_date(text: str) -> date | None:
    """DD/MM/AAAA (com ou sem espaços) em date, ou None se a data não existe."""
    day, month, year = (int(p) for p in text.split("/"))
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _parse_period(text: str) -> tuple[date | None, date | None, bool]:
    """(início, prazo, válido) das inscrições.

    `válido` é False quando a página traz um período impossível, com data
    inexistente ou prazo anterior ao início (erro de digitação do portal).
    """
    m = _PERIOD_RE.search(text)
    if m:
        start, end = _to_date(m.group(1)), _to_date(m.group(2))
        if start and end and end >= start:
            return start, end, True
        return start, None, False
    m = _SINGLE_RE.search(text)
    if m:
        end = _to_date(m.group(1))
        return None, end, end is not None
    return None, None, True


async def _deadline_from_pdf(client, item, start: date | None) -> date | None:
    """Prazo no cronograma do PDF da chamada, ou None.

    Com retificação publicada, o PDF original pode trazer o prazo antigo: não é usado.
    """
    anchors = [(a.get_text(" ", strip=True), str(a["href"])) for a in item.select("a[href]")]
    if any("retifica" in f"{text} {href}".lower() for text, href in anchors):
        return None
    link = next((h for t, h in anchors if t.lower().startswith("chamada") and h.lower().endswith(".pdf")), "")
    for url in pdf_download_candidates(link):
        try:
            r = await client.get(url)
        except Exception as e:
            logger.debug("CNPq PDF %s falhou: %s", url, e)
            continue
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            continue
        m = _PDF_DEADLINE_RE.search(re.sub(r"\s+", " ", pdf_text(r.content)))
        found = _to_date(m.group(1)) if m else None
        return found if found and (start is None or found >= start) else None
    return None


class CnpqParser:
    def __init__(self, max_items: int | None = 50):
        # O CNPq migrou do Liferay (memoria2.cnpq.br) para o portal gov.br.
        self.url = "https://www.gov.br/cnpq/pt-br/chamadas/abertas-para-submissao"
        self.institution = "CNPq"
        self.max_items = max_items

    async def parse(self, db, max_items: int | None = None) -> dict[str, Any]:
        item_limit = self.max_items if max_items is None else max_items

        inserted_count = 0
        duplicate_count = 0
        error_count = 0
        processed = 0

        async with make_client() as client:
            try:
                html = await fetch_text(client, self.url)
            except Exception as e:
                logger.exception("CNPq page fetch failed: %s", e)
                return {
                    "institution": self.institution,
                    "processed": 0,
                    "new": 0,
                    "duplicates": 0,
                    "errors": 1,
                }

            soup = BeautifulSoup(html, "html.parser")
            items = soup.select("#content div.item")

            iterable = items if item_limit is None else items[:item_limit]
            for item in iterable:
                try:
                    title_el = item.select_one("h2.headline a")
                    if not title_el:
                        continue
                    title = title_el.get_text(strip=True)
                    link = title_el.get("href", "")
                    if not title or not link:
                        continue

                    text_content = item.get_text(" ", strip=True)

                    # Data de publicação: "Publicado em DD/MM/AAAA HHhMM"
                    pub_date = ""
                    pub_el = item.select_one(".documentPublished .value")
                    if pub_el:
                        m = re.search(r"(\d{2}/\d{2}/\d{4})", pub_el.get_text(strip=True))
                        if m:
                            d = m.group(1)
                            pub_date = f"{d[6:]}-{d[3:5]}-{d[:2]}"

                    # Prazo: "Inscrições: DD/MM/AAAA a DD/MM/AAAA" (ou INSCRIÇÕES:)
                    start, end, valid = _parse_period(text_content)
                    if not valid:
                        end = await _deadline_from_pdf(client, item, start)
                        logger.warning(
                            "CNPq: período impossível em %s; prazo pelo PDF: %s", link, end or "não encontrado"
                        )
                    deadline = end.strftime("%d/%m/%Y") if end else ""

                    processed += 1
                    result = db.add_opportunity_with_result(
                        institution=self.institution,
                        title=title,
                        link=link,
                        description=text_content[:200].strip().replace("\n", " ") + "...",
                        pub_date=pub_date,
                        deadline=deadline,
                    )
                    if result == "inserted":
                        inserted_count += 1
                    else:
                        duplicate_count += 1
                except Exception as e:
                    error_count += 1
                    logger.exception("Error parsing CNPq item: %s", e)

        return {
            "institution": self.institution,
            "processed": processed,
            "new": inserted_count,
            "duplicates": duplicate_count,
            "errors": error_count,
        }


if __name__ == "__main__":
    from crawler.database import OpportunityDatabase

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )

    db = OpportunityDatabase(str(PROJECT_ROOT / "oportunidades.db"))
    parser = CnpqParser()
    result = asyncio.run(parser.parse(db))
    db.export_to_spreadsheet(str(PROJECT_ROOT / "editais.csv"), str(PROJECT_ROOT / "editais.xlsx"))
    logger.info("Done: %s", result)
