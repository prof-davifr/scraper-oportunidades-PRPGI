"""Utilitários de PDF: extração de metadados (data de criação) e de texto."""

import asyncio
import logging
import re
from datetime import date, timedelta

from crawler.deadlines import find_deadlines

logger = logging.getLogger(__name__)


def pdf_creation_date(data: bytes) -> str:
    """Data de criação do PDF (ISO YYYY-MM-DD) via metadados.

    Usada como aproximação da data de publicação do edital quando o portal
    não expõe a data (gov.br/SETEC, FAPESB). pypdf primeiro; fallback por
    regex nos bytes brutos do /CreationDate.
    """
    try:
        from io import BytesIO

        from pypdf import PdfReader

        reader = PdfReader(BytesIO(data))
        cd = getattr(reader.metadata, "creation_date", None)
        if cd:
            m = re.match(r"(\d{4}-\d{2}-\d{2})", str(cd))
            if m:
                return m.group(1)
    except Exception:  # noqa: S110 — metadados ausentes/corrompidos; cai no fallback regex abaixo
        pass
    m = re.search(rb"/CreationDate\s*\(D:(\d{4})(\d{2})(\d{2})", data)
    if m:
        return f"{m.group(1).decode()}-{m.group(2).decode()}-{m.group(3).decode()}"
    return ""


def pdf_text(data: bytes, max_pages: int = 15) -> str:
    """Texto das primeiras páginas do PDF, ou vazio quando não dá para ler."""
    try:
        from io import BytesIO

        from pypdf import PdfReader

        reader = PdfReader(BytesIO(data))
        return "\n".join((pg.extract_text() or "") for pg in reader.pages[:max_pages])
    except Exception:
        return ""


# gov.br (Plone) responde com a página HTML de visualização quando se pede o
# endereço "cru" do PDF; o arquivo em si sai pelo sufixo /@@download/file.
_PLONE_DOWNLOAD_SUFFIX = "/@@download/file"
# Teto de downloads de PDF por fonte em cada rodada, para o crawl diário não
# crescer sem limite enquanto houver registros sem data.
MAX_PDF_LOOKUPS = 120
_PDF_CONCURRENCY = 5


def pdf_download_candidates(link: str) -> list[str]:
    """Endereços a tentar para baixar o PDF de um link (no gov.br, /@@download/file primeiro)."""
    link = (link or "").strip()
    if not link:
        return []
    if "gov.br/" in link and "@@" not in link and re.search(r"\.pdf/?$", link, re.IGNORECASE):
        return [link.rstrip("/") + _PLONE_DOWNLOAD_SUFFIX, link]
    return [link]


def _plausible(iso: str, today: date | None = None) -> bool:
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return False
    return date(2000, 1, 1) <= d <= (today or date.today())


async def fetch_pdf_creation_date(client, link: str) -> str:
    """Baixa o PDF do link e devolve a data de criação (ISO), ou "" quando não dá."""
    for url in pdf_download_candidates(link):
        try:
            r = await client.get(url)
        except Exception as exc:
            logger.debug("PDF %s falhou: %s", url[:80], exc)
            continue
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            continue
        iso = pdf_creation_date(r.content)
        if iso and _plausible(iso):
            return iso
    return ""


async def backfill_pdf_dates(client, db, institution: str, limit: int = MAX_PDF_LOOKUPS) -> int:
    """Preenche a data de publicação dos registros sem data com a data de criação do PDF.

    Aproximação: o portal não expõe a data, mas o PDF gerado pelo SEI traz a
    data de criação nos metadados. Devolve quantos registros ganharam data.
    """
    rows = list(db.get_undated(institution, limit))
    if not rows:
        return 0
    sem = asyncio.Semaphore(_PDF_CONCURRENCY)

    async def one(row_id: int, link: str) -> int:
        async with sem:
            iso = await fetch_pdf_creation_date(client, link)
        if iso and db.set_publication_date_if_empty(row_id, iso):
            return 1
        return 0

    filled = sum(await asyncio.gather(*(one(row_id, link) for row_id, link in rows)))
    logger.info("%s: %s/%s registros sem data receberam a data do PDF", institution, filled, len(rows))
    return filled


# Só interessam os editais que ainda podem estar abertos
_DEADLINE_LOOKBACK = timedelta(days=730)
# O cronograma costuma ficar no fim do edital
_DEADLINE_MAX_PAGES = 40
_DEADLINE_ATTEMPTS = 3
# Documentos que não trazem o prazo de inscrição
_NO_DEADLINE_DOC_RE = re.compile(r"^\s*(?:lista|rela[çc][ãa]o)\b|lista de inscri|resultado", re.I)


async def _download_pdf(client, link: str) -> bytes | None:
    """Conteúdo do PDF; b"" se ele não existe mais; None se a rede falhou ou veio um bloqueio."""
    gone = False
    for url in pdf_download_candidates(link):
        for attempt in range(_DEADLINE_ATTEMPTS):
            try:
                r = await client.get(url)
            except Exception as exc:
                logger.debug("PDF %s falhou: %s", url[:80], exc)
                await asyncio.sleep(attempt)
                continue
            if r.status_code == 200 and r.content.startswith(b"%PDF"):
                return r.content
            gone = gone or r.status_code in (404, 410)
            break
    return b"" if gone else None


async def backfill_pdf_deadlines(client, db, institution: str, limit: int = MAX_PDF_LOOKUPS) -> int:
    """Lê nos PDFs recentes o prazo de inscrição, que o portal não informa.

    Cada documento é lido uma vez: uma alteração do edital chega como outro PDF.
    Devolve em quantos documentos havia prazo.
    """
    since = (date.today() - _DEADLINE_LOOKBACK).isoformat()
    pending = db.get_deadline_unread(institution, since, limit, lambda title: not _NO_DEADLINE_DOC_RE.search(title))
    sem = asyncio.Semaphore(_PDF_CONCURRENCY)

    async def one(link: str) -> int:
        async with sem:
            data = await _download_pdf(client, link)
            if data is None:
                return 0  # tenta de novo na próxima coleta
            # em outra thread, para a leitura não segurar os downloads
            text = await asyncio.to_thread(pdf_text, data, _DEADLINE_MAX_PAGES) if data else ""
        deadlines = find_deadlines(text)
        db.set_pdf_deadlines(institution, link, deadlines)
        return int(bool(deadlines))

    found = sum(await asyncio.gather(*(one(link) for link in pending)))
    db.refresh_pdf_deadlines(institution)
    if pending:
        logger.info("%s: prazo encontrado em %s de %s PDFs lidos", institution, found, len(pending))
    return found
