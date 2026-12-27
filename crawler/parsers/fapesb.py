import asyncio
import logging
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from crawler.deadlines import current_deadline, find_deadlines, merge_deadlines
from crawler.pdf_utils import pdf_text

_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"

# Lista dos editais abertos. A FAPESB trocou o WordPress pelo portal do Governo
# da Bahia (Drupal) por volta de 01/12/2026, e a API REST antiga responde 404
# desde então. A listagem é uma tabela: título com link, descrição, situação e
# data. Os endereços antigos continuam a redirecionar para os novos.
_LIST_URL = "https://www.ba.gov.br/fapesb/editais/all/Abertos"

# O banco guarda só editais de 2025 em diante (o mesmo corte da FINEP).
MIN_PUBLICATION_YEAR = 2025

# Prazo real de inscrição, no corpo da página ou no texto do PDF do edital.
# Padrões reais vistos:
#   "encerra-se em DD/MM/AAAA", "Após as 17h do dia DD/MM/AAAA",
#   "Prazo de submissão ... DD/MM/AAAA", "Inscrições até DD/MM/AAAA".
# Há páginas com datas velhas no corpo (2022/2024) — filtro de ano >= 2025.
_DEADLINE_PATTERNS = (
    re.compile(r"encerra[-\s]?se\s+em\s+(\d{2}/\d{2}/\d{4})", re.I),
    re.compile(
        r"ap[óo]s as [\d:.h]+[^0-9]{0,25}?do dia (\d{2}/\d{2}/\d{4})",
        re.I,
    ),
    re.compile(r"prazo de submiss[ãa]o[^0-9]{0,90}?(\d{2}/\d{2}/\d{4})", re.I),
    re.compile(r"encerramento do prazo.{0,250}?(\d{2}/\d{2}/\d{4})", re.I),
    re.compile(
        r"(?:inscri[çc][õo]es|prazo)[^0-9]{0,90}?"
        r"(?:at[ée]|termina|encerra)[^0-9]{0,50}?(\d{2}/\d{2}/\d{4})",
        re.I,
    ),
)
_MIN_DEADLINE_YEAR = 2025

# Seleção de pessoal em regime REDA não é edital de fomento.
_NOT_EDITAL_TITLE = re.compile(r"\bREDA\b")

# PDFs que NÃO são o edital em si (erratas, retificações, resultados, anexos)
_PDF_SKIP = re.compile(r"errata|retific|resultad|anexo", re.I)
# Uma errata ou retificação pode trazer o prazo prorrogado
_PDF_ERRATA = re.compile(r"errata|retific", re.I)
_MAX_ERRATAS = 4

_LIST_ATTEMPTS = 3
_LIST_DELAY = 5.0


def _extract_deadline(text: str) -> str:
    """Procura a data-limite real no texto (HTML ou PDF), ou vazio."""
    if not text:
        return ""
    # normaliza quebras de linha (texto de PDF) para os padrões funcionarem
    text = re.sub(r"\s+", " ", text)
    for pat in _DEADLINE_PATTERNS:
        m = pat.search(text)
        if m and int(m.group(1)[-4:]) >= _MIN_DEADLINE_YEAR:
            return m.group(1)
    return ""


def _deadlines(text: str) -> list[date]:
    """Prazos do texto: pelas expressões comuns aos editais ou pelas próprias da FAPESB."""
    found = find_deadlines(text, _MIN_DEADLINE_YEAR)
    if found:
        return found
    own = _extract_deadline(text)
    try:
        return [datetime.strptime(own, "%d/%m/%Y").date()] if own else []
    except ValueError:
        return []


def _iso(text: str) -> str:
    """Primeira data DD/MM/AAAA do texto em ISO, ou vazio."""
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", text or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else ""


def _slug(link: str) -> str:
    return link.rstrip("/").rsplit("/", 1)[-1]


def _find_known(link: str, known: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    """(título, link) do registro que já guarda este edital, ou None.

    O registro antigo tem o endereço do WordPress e às vezes o título com outra
    caixa. O portal manteve o último trecho do endereço, então é ele que casa os
    dois. Nos endereços `/editais/<id>/<trecho>` o portal corta o trecho, e aí
    vale o começo.
    """
    slug = _slug(link)
    if slug in known:
        return known[slug]
    if re.search(r"/editais/\d+/", link) and len(slug) >= 60:
        for other, record in known.items():
            if other.startswith(slug):
                return record
    return None


def _parse_list(page: str) -> list[dict[str, str]]:
    """Linhas da tabela de editais: título, link, descrição, situação e data."""
    soup = BeautifulSoup(page, "html.parser")
    items = []
    for row in soup.select("table tbody tr"):
        anchor = row.select_one("td.views-field-title a[href]")
        if not anchor:
            continue

        def cell(name: str, row=row) -> str:
            td = row.select_one(f"td.views-field-{name}")
            return " ".join(td.get_text(" ").split()) if td else ""

        items.append(
            {
                "title": " ".join(anchor.get_text(" ").split()).rstrip(" -–—"),
                "link": urljoin(_LIST_URL, anchor["href"]),
                "description": cell("body"),
                "status": cell("field-situacao"),
                "date": _iso(cell("nothing")),
            }
        )
    return items


class FapesbParser:
    def __init__(self, max_items: int | None = 50):
        self.list_url = _LIST_URL
        self.institution = "FAPESB"
        self.max_items = max_items

    async def _fetch_list(self, client) -> list[dict[str, str]]:
        """Editais da listagem. O portal às vezes responde sem a tabela: tenta de novo."""
        for attempt in range(_LIST_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_LIST_DELAY * attempt)
            r = await client.get(self.list_url, headers={"User-Agent": _UA})
            r.raise_for_status()
            items = _parse_list(r.text)
            if items:
                return items
        raise RuntimeError("a página de editais não tem a tabela esperada (layout novo?)")

    async def _fetch_details(self, client, link: str) -> tuple[str, str]:
        """(data de publicação ISO, prazo de inscrição) da página do edital.

        Best-effort: o prazo sai do corpo da página, do PDF do edital e das
        erratas que prorrogam o cronograma."""
        published = ""
        try:
            r = await client.get(link, headers={"User-Agent": _UA})
            if r.status_code != 200:
                return "", ""
            soup = BeautifulSoup(r.text, "html.parser")
            main = soup.find("main") or soup
            text = " ".join(main.get_text(" ").split())

            m = re.search(r"Publicado:\s*(\d{2}/\d{2}/\d{4})", text)
            published = _iso(m.group(1)) if m else ""

            # Os prazos da página, do PDF do edital (o primeiro) e das erratas,
            # que o prorrogam. As erratas vêm em ordem: bastam as últimas.
            documents = [_deadlines(text)]
            hrefs = dict.fromkeys(urljoin(link, a["href"]) for a in main.select("a[href]"))
            pdfs = [h for h in hrefs if re.search(r"\.pdf(\?|$)", h, re.I)]
            edital = [h for h in pdfs if not _PDF_SKIP.search(h)][:1]
            erratas = [h for h in pdfs if _PDF_ERRATA.search(h)][-_MAX_ERRATAS:]
            for href in edital + erratas:
                try:
                    pr = await client.get(href, headers={"User-Agent": _UA}, timeout=60)
                except Exception as e:
                    logger.debug("FAPESB PDF %s falhou: %s", href, e)
                    continue
                if pr.status_code == 200 and pr.content[:5] == b"%PDF-":
                    documents.append(_deadlines(pdf_text(pr.content, max_pages=40)))
            current = current_deadline(merge_deadlines(documents))
            return published, current.strftime("%d/%m/%Y") if current else ""
        except Exception:
            logger.debug("Falha ao obter detalhes FAPESB: %s", link)
        return published, ""

    async def parse(self, db, max_items: int | None = None) -> dict[str, Any]:
        import httpx

        item_limit = self.max_items if max_items is None else max_items
        processed = inserted_count = duplicate_count = error_count = 0

        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                items = await self._fetch_list(client)

                known = {_slug(lk): (t, lk) for t, lk in db.get_titles_and_links(self.institution)}

                for item in items if item_limit is None else items[:item_limit]:
                    try:
                        if not item["title"] or not item["status"].lower().startswith("abert"):
                            continue
                        if _NOT_EDITAL_TITLE.search(item["title"]):
                            continue

                        published, deadline = await self._fetch_details(client, item["link"])
                        pub_date = published or item["date"]
                        if pub_date and int(pub_date[:4]) < MIN_PUBLICATION_YEAR:
                            continue

                        title, link = _find_known(item["link"], known) or (item["title"], item["link"])
                        result = db.add_opportunity_with_result(
                            institution=self.institution,
                            title=title,
                            link=link,
                            description=item["description"][:200] or title,
                            pub_date=pub_date,
                            deadline=deadline,
                        )
                        processed += 1
                        if result == "inserted":
                            inserted_count += 1
                        else:
                            duplicate_count += 1
                    except Exception as e:
                        error_count += 1
                        logger.exception("Error parsing FAPESB item: %s", e)
        except Exception as e:
            logger.exception("FAPESB request failed: %s", e)
            error_count += 1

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
    parser = FapesbParser()
    result = asyncio.run(parser.parse(db))
    db.export_to_spreadsheet(str(PROJECT_ROOT / "editais.csv"), str(PROJECT_ROOT / "editais.xlsx"))
    logger.info("Done: %s", result)
