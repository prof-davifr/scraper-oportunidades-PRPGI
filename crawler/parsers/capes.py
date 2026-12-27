import asyncio
import logging
import re
import sys
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from crawler.http_utils import make_client
from crawler.pdf_utils import backfill_pdf_dates, backfill_pdf_deadlines

_MAIN_URL = "https://www.gov.br/capes/pt-br/assuntos/editais-e-resultados-capes"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    )
}

# Palavras que indicam que o PDF NÃO é o edital em si (anexos, modelos,
# comunicados, resultados/homologações de seleção etc.).
_ANNEX_KEYWORDS = {
    "anexo",
    "termo",
    "declara",
    "modelo",
    "comunicado",
    "portaria",
    "resultado",
    "homologa",
}


def _is_main_edital(text: str) -> bool:
    low = text.lower()
    if "edital" not in low:
        return False
    for kw in _ANNEX_KEYWORDS:
        if kw in low:
            return False
    return True


def _extract_deadline(text: str) -> str:
    m = re.search(r"Prazo.*?(\d{2}/\d{2}/\d{4})", text)
    if m:
        return m.group(1)
    dates = re.findall(r"(\d{2}/\d{2}/\d{4})", text)
    if dates:
        return dates[-1]
    return ""


def _extract_pub_date(text: str) -> str:
    """Extrai a data de lançamento/publicação do edital (ISO YYYY-MM-DD)."""
    # Padrões explícitos: "Publicado em DD/MM/AAAA", "data de publicação: ..."
    m = re.search(
        r"(?:publicad[oa]|publica[çc][ãa]o|lançad[oa]|lançamento)[^0-9]{0,25}(\d{2}/\d{2}/\d{4})",
        text,
        re.IGNORECASE,
    )
    if m:
        d = m.group(1)
        return f"{d[6:]}-{d[3:5]}-{d[:2]}"
    # Fallback: primeira data do texto (geralmente a de publicação)
    dates = re.findall(r"(\d{2}/\d{2}/\d{4})", text)
    if dates:
        d = dates[0]
        return f"{d[6:]}-{d[3:5]}-{d[:2]}"
    return ""


def _extract_pub_date_from_filename(link: str) -> str:
    """Data de publicação embutida no nome do arquivo (padrão SEI/gov.br:
    DDMMYYYY_...). Aproximação usada quando a página não expõe a data."""
    fname = link.split("/")[-1]
    for m in re.finditer(r"(\d{8})", fname):
        s = m.group(1)
        d, mo, y = int(s[0:2]), int(s[2:4]), int(s[4:8])
        if 1 <= d <= 31 and 1 <= mo <= 12 and 1950 <= y <= 2035:
            return f"{y}-{mo:02d}-{d:02d}"
    return ""


def _sanitize_pdf_url(raw: str) -> str:
    if not raw.startswith("http"):
        raw = "https://www.gov.br" + raw
    return raw.split("/view")[0]


class CapesParser:
    def __init__(self, max_items: int | None = 100):
        self.institution = "CAPES"
        self.max_items = max_items

    async def parse(self, db, max_items: int | None = None) -> dict[str, Any]:
        item_limit = self.max_items if max_items is None else max_items

        inserted_count = 0
        duplicate_count = 0
        error_count = 0
        processed = 0

        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            try:
                main_r = await client.get(_MAIN_URL, headers=_HEADERS)
                main_r.raise_for_status()
                main_soup = BeautifulSoup(main_r.text, "html.parser")
                program_urls = self._get_program_urls(main_soup)
                direct_editais = self._get_direct_editais(main_soup)
            except Exception as e:
                logger.exception("Failed to fetch CAPES main page: %s", e)
                error_count += 1
                program_urls = []
                direct_editais = []

            logger.info(
                "Found %d CAPES program pages, %d direct editais",
                len(program_urls),
                len(direct_editais),
            )

            # Insere editais listados diretamente na página principal
            for title, link, desc_text in direct_editais:
                if item_limit is not None and inserted_count >= item_limit:
                    break
                processed += 1
                try:
                    deadline = _extract_deadline(desc_text)
                    pub_date = _extract_pub_date(desc_text) or _extract_pub_date_from_filename(link)
                    result = db.add_opportunity_with_result(
                        institution=self.institution,
                        title=title.strip(),
                        link=link,
                        description=desc_text[:500].strip(),
                        pub_date=pub_date,
                        deadline=deadline,
                        page_url=_MAIN_URL,
                    )
                    if result == "inserted":
                        inserted_count += 1
                    else:
                        duplicate_count += 1
                except Exception as e:
                    error_count += 1
                    logger.exception("Error inserting CAPES edital: %s", e)

            sem = asyncio.Semaphore(5)

            async def visit(prog_name: str, prog_url: str):
                nonlocal inserted_count, duplicate_count, error_count, processed
                async with sem:
                    try:
                        editais = await self._scrape_program_page(client, prog_url)
                    except Exception as e:
                        logger.exception("Error scraping %s: %s", prog_name, e)
                        error_count += 1
                        return

                    for title, link, desc_text in editais:
                        if item_limit is not None and inserted_count >= item_limit:
                            break
                        processed += 1
                        try:
                            deadline = _extract_deadline(desc_text)
                            pub_date = _extract_pub_date(desc_text) or _extract_pub_date_from_filename(link)
                            result = db.add_opportunity_with_result(
                                institution=self.institution,
                                title=title.strip(),
                                link=link,
                                description=desc_text[:500].strip(),
                                pub_date=pub_date,
                                deadline=deadline,
                                page_url=prog_url,
                            )
                            if result == "inserted":
                                inserted_count += 1
                            else:
                                duplicate_count += 1
                        except Exception as e:
                            error_count += 1
                            logger.exception("Error inserting CAPES edital: %s", e)

                    if item_limit is not None and inserted_count >= item_limit:
                        return

            tasks = [visit(name, url) for name, url in program_urls]
            await asyncio.gather(*tasks)

        # Sem DDMMYYYY no nome do arquivo, a data de criação do PDF serve de aproximação.
        # O prazo só existe no texto do PDF.
        try:
            async with make_client() as pdf_client:
                await backfill_pdf_dates(pdf_client, db, self.institution)
                await backfill_pdf_deadlines(pdf_client, db, self.institution)
        except Exception:
            logger.exception("CAPES: falha ao buscar datas e prazos nos PDFs")

        return {
            "institution": self.institution,
            "processed": processed,
            "new": inserted_count,
            "duplicates": duplicate_count,
            "errors": error_count,
        }

    def _get_program_urls(self, soup: BeautifulSoup):
        urls = []
        seen = set()
        # A página mudou: os links de programas não ficam mais em .tile-content;
        # agora são links diretos com "acoes-e-programas" no href.
        for a in soup.select('a[href*="acoes-e-programas"]'):
            # a CAPES às vezes publica o endereço de edição da página, que pede login (401)
            href = re.sub(r"/edit/?$", "", a.get("href", ""))
            text = a.get_text(strip=True)
            if not href or not text or href in seen:
                continue
            seen.add(href)
            full = href if href.startswith("http") else "https://www.gov.br" + href
            urls.append((text, full))
        return urls

    def _get_direct_editais(self, soup: BeautifulSoup):
        """Editais (PDFs) listados diretamente na página principal da CAPES."""
        results = []
        for a in soup.select('a[href*=".pdf"]'):
            href = a.get("href", "")
            text = a.get_text(strip=True)
            if not text or not _is_main_edital(text):
                continue
            link = _sanitize_pdf_url(href)
            parent_text = (a.parent.get_text(strip=True) if a.parent else "") or text
            results.append((text, link, parent_text))
        return results

    async def _scrape_program_page(self, client: httpx.AsyncClient, url: str):
        r = await client.get(url, headers=_HEADERS)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        results = []
        for a in soup.select('a[href*=".pdf"]'):
            href = a.get("href", "")
            text = a.get_text(strip=True)
            if not text or not _is_main_edital(text):
                continue
            link = _sanitize_pdf_url(href)
            parent_text = (a.parent.get_text(strip=True) if a.parent else "") or text
            results.append((text, link, parent_text))

        return results


if __name__ == "__main__":
    from crawler.database import OpportunityDatabase

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )

    db = OpportunityDatabase(str(PROJECT_ROOT / "oportunidades.db"))
    parser = CapesParser(max_items=200)
    result = asyncio.run(parser.parse(db))
    db.export_to_spreadsheet(str(PROJECT_ROOT / "editais.csv"), str(PROJECT_ROOT / "editais.xlsx"))
    logger.info("Done: %s", result)
