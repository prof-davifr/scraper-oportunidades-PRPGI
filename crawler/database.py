import base64
import hashlib
import logging
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Literal

import pandas as pd

from crawler.consolidate import OPEN_ONLY_SOURCES, consolidate_editais
from crawler.deadlines import current_deadline, parse_deadlines

logger = logging.getLogger(__name__)

AddResult = Literal["inserted", "duplicate"]

STATUS_OPEN = "Aberta"
STATUS_CLOSED = "Encerrada"
STATUS_NO_DEADLINE = "Sem prazo"

# Sem prazo informado, o edital sai da vista padrão depois deste tempo
STALE_DAYS = 365

# Dias fora da lista, contados até a última coleta boa da fonte, para o edital
# sem prazo sair da vista padrão (tolera uma coleta parcial)
DELISTED_DAYS = 7

# Ícone "abrir página" (seta para fora de uma caixa), herda a cor do link
PAGE_ICON_SVG = (
    '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>'
    '<path d="M15 3h6v6"/><path d="M10 14 21 3"/></svg>'
)


def deadline_status(deadline, today: date | None = None) -> str:
    """Situação do edital pelo prazo: "Aberta", "Encerrada" (prazo antes de hoje) ou "Sem prazo".

    Calculada na exportação, para que um edital saia da lista no dia seguinte
    ao fim do prazo sem depender de nova coleta. Aceita DD/MM/YYYY e ISO.
    """
    s = str(deadline or "").strip()
    m = re.match(r"^(\d{2})/(\d{2})/(\d{4})", s)
    try:
        if m:
            d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        else:
            m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
            if not m:
                return STATUS_NO_DEADLINE
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return STATUS_NO_DEADLINE
    return STATUS_CLOSED if d < (today or date.today()) else STATUS_OPEN


def is_stale(publication_date, deadline, today: date | None = None) -> bool:
    """Edital sem prazo lançado há mais de um ano: sem prazo ele nunca encerraria."""
    if deadline_status(deadline, today) != STATUS_NO_DEADLINE:
        return False
    try:
        published = date.fromisoformat(str(publication_date or "")[:10])
    except ValueError:
        return False
    return ((today or date.today()) - published).days > STALE_DAYS


def is_delisted(institution: str, last_seen, source_last_ok) -> bool:
    """A fonte lista só editais abertos e deixou de listar este há mais de uma semana.

    A conta vai até a última coleta boa: uma fonte fora do ar não esconde nada.
    """
    if institution not in OPEN_ONLY_SOURCES:
        return False
    try:
        seen = date.fromisoformat(str(last_seen or "")[:10])
        last_ok = date.fromisoformat(str(source_last_ok or "")[:10])
    except ValueError:
        return False
    return (last_ok - seen).days > DELISTED_DAYS


class OpportunityDatabase:
    """Persistence layer for scraped funding opportunities."""

    def __init__(self, db_path: str = "oportunidades.db") -> None:
        """Initialize database connection target and schema.

        Args:
            db_path: Path to the SQLite database file.
        """
        self.db_path = str(Path(db_path))
        self._init_db()

    def _init_db(self) -> None:
        """Create required tables if they do not exist."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS opportunities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid TEXT UNIQUE,
                    institution TEXT,
                    title TEXT,
                    description TEXT,
                    link TEXT,
                    publication_date TEXT,
                    deadline TEXT,
                    status TEXT,
                    captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    page_url TEXT,
                    last_seen TEXT,
                    pdf_deadlines TEXT
                )
                """
            )
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS source_health (institution TEXT PRIMARY KEY, last_ok TEXT NOT NULL)"
            )
            # Bancos anteriores a cada coluna: page_url (página onde o documento
            # aparece), last_seen (último dia em que a fonte listou o edital) e
            # pdf_deadlines (prazos lidos no PDF; NULL = PDF ainda não lido)
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(opportunities)")}
            for col in ("page_url", "last_seen", "pdf_deadlines"):
                if col not in cols:
                    cursor.execute(f"ALTER TABLE opportunities ADD COLUMN {col} TEXT")
            conn.commit()

    def _generate_uid(self, title: str, link: str) -> str:
        """Generate deterministic unique key from title+link."""
        return hashlib.sha256(f"{title}{link}".encode()).hexdigest()

    def add_opportunity_with_result(
        self,
        institution: str,
        title: str,
        link: str,
        description: str = "",
        pub_date: str = "",
        deadline: str = "",
        status: str = "Aberta",
        page_url: str = "",
    ) -> AddResult:
        """Insert an opportunity and return insertion status.

        `page_url` é a página do edital quando `link` aponta para o documento
        (PDF); fica vazio quando o próprio `link` já é a página.

        Um `deadline` informado substitui o prazo salvo em todos os registros
        da instituição com o mesmo link, para acompanhar prorrogações mesmo
        quando a fonte também muda o título.

        Returns:
            "inserted" when a new record is added.
            "duplicate" when a record with same uid already exists.
        """
        uid = self._generate_uid(title, link)
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO opportunities (uid, institution, title, link, description, publication_date, deadline, status, page_url, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uid,
                        institution,
                        title,
                        link,
                        description,
                        pub_date,
                        deadline,
                        status,
                        page_url,
                        date.today().isoformat(),
                    ),
                )
                self._update_deadline(cursor, institution, link, deadline)
                conn.commit()
            return "inserted"
        except sqlite3.IntegrityError:
            # Registro já existe (dedup por uid): preenche data de publicação e
            # página vazias e atualiza o prazo, que a fonte pode prorrogar.
            try:
                with sqlite3.connect(self.db_path) as conn:
                    cur = conn.cursor()
                    cur.execute(
                        """
                        UPDATE opportunities
                        SET publication_date = COALESCE(NULLIF(publication_date, ''), ?),
                            page_url = COALESCE(NULLIF(page_url, ''), NULLIF(?, '')),
                            last_seen = ?
                        WHERE uid = ?
                        """,
                        (pub_date, page_url, date.today().isoformat(), uid),
                    )
                    self._update_deadline(cur, institution, link, deadline)
                    conn.commit()
            except sqlite3.Error as e:
                logger.warning("%s: falha ao atualizar o registro %s: %s", institution, link, e)
            return "duplicate"

    @staticmethod
    def _update_deadline(cur: sqlite3.Cursor, institution: str, link: str, deadline: str) -> None:
        """Leva o prazo atual da fonte aos registros da instituição com o mesmo link."""
        if not deadline or not link:
            return
        cur.execute(
            """
            UPDATE opportunities SET deadline = ?
            WHERE institution = ? AND link = ? AND COALESCE(deadline, '') <> ?
            """,
            (deadline, institution, link, deadline),
        )
        if cur.rowcount > 0:
            logger.info("%s: prazo atualizado para %s em %s", institution, deadline, link)

    def add_opportunity(
        self,
        institution: str,
        title: str,
        link: str,
        description: str = "",
        pub_date: str = "",
        deadline: str = "",
        status: str = "Aberta",
    ) -> bool:
        """Backward-compatible insert API.

        Returns:
            True when inserted, False when duplicate.
        """
        result = self.add_opportunity_with_result(
            institution=institution,
            title=title,
            link=link,
            description=description,
            pub_date=pub_date,
            deadline=deadline,
            status=status,
        )
        return result == "inserted"

    def delete_published_before(self, institution: str, iso_date: str) -> int:
        """Apaga registros da instituição publicados antes de `iso_date` (YYYY-MM-DD).

        Registros sem data de publicação não são tocados. Retorna quantos saíram.
        """
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                """
                DELETE FROM opportunities
                WHERE institution = ?
                  AND publication_date IS NOT NULL AND publication_date <> ''
                  AND substr(publication_date, 1, 10) < ?
                """,
                (institution, iso_date),
            )
            conn.commit()
            return cur.rowcount

    def delete_matching(self, institution: str, predicate) -> int:
        """Apaga registros da instituição para os quais `predicate(title, link)` é verdadeiro.

        Retorna quantos saíram.
        """
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, title, link FROM opportunities WHERE institution = ?",
                (institution,),
            )
            ids = [(i,) for i, title, link in cur.fetchall() if predicate(title or "", link or "")]
            if ids:
                cur.executemany("DELETE FROM opportunities WHERE id = ?", ids)
                conn.commit()
            return len(ids)

    def get_titles_and_links(self, institution: str) -> list[tuple[str, str]]:
        """(título, link) de todos os registros da instituição."""
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute("SELECT title, link FROM opportunities WHERE institution = ? ORDER BY id", (institution,))
            return [(str(title), str(link)) for title, link in cur.fetchall()]

    def record_source_ok(self, institution: str, day: date | None = None) -> None:
        """Anota o último dia em que a fonte entregou registros (ver check_sources.py)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO source_health (institution, last_ok) VALUES (?, ?) "
                "ON CONFLICT(institution) DO UPDATE SET last_ok = excluded.last_ok",
                (institution, (day or date.today()).isoformat()),
            )
            conn.commit()

    def get_undated(self, institution: str, limit: int) -> list[tuple[int, str]]:
        """Até `limit` registros (id, link) da instituição sem data de publicação.

        A ordem é aleatória para que links mortos não ocupem sempre a cota da rodada.
        """
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, link FROM opportunities
                WHERE institution = ?
                  AND (publication_date IS NULL OR publication_date = '')
                  AND link IS NOT NULL AND link <> ''
                ORDER BY RANDOM()
                LIMIT ?
                """,
                (institution, limit),
            )
            return [(int(i), str(link)) for i, link in cur.fetchall()]

    def set_publication_date_if_empty(self, row_id: int, iso_date: str) -> bool:
        """Grava a data de publicação só se o registro ainda não tiver uma."""
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE opportunities SET publication_date = ?
                WHERE id = ? AND (publication_date IS NULL OR publication_date = '')
                """,
                (iso_date, row_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def get_deadline_unread(self, institution: str, since: str, limit: int, wanted) -> list[str]:
        """Até `limit` links cujo PDF ainda não foi lido à procura do prazo.

        Só os publicados desde `since` (ISO) ou sem data, com `wanted(title)`
        verdadeiro. Os mais novos primeiro.
        """
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT title, link FROM opportunities
                WHERE institution = ? AND pdf_deadlines IS NULL AND COALESCE(link, '') <> ''
                  AND (COALESCE(publication_date, '') = '' OR publication_date >= ?)
                ORDER BY publication_date DESC, id DESC
                """,
                (institution, since),
            ).fetchall()
        return list(dict.fromkeys(str(link) for title, link in rows if wanted(str(title or ""))))[:limit]

    def set_pdf_deadlines(self, institution: str, link: str, deadlines: list[date]) -> None:
        """Grava os prazos lidos no PDF (lista vazia = lido, sem prazo)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE opportunities SET pdf_deadlines = ? WHERE institution = ? AND link = ?",
                (",".join(d.isoformat() for d in deadlines), institution, link),
            )
            conn.commit()

    def refresh_pdf_deadlines(self, institution: str, today: date | None = None) -> None:
        """Leva ao campo `deadline` o prazo da vez entre os lidos no PDF.

        Um edital com várias chamadas passa para o prazo seguinte quando um vence.
        """
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, pdf_deadlines FROM opportunities WHERE institution = ? AND COALESCE(pdf_deadlines, '') <> ''",
                (institution,),
            ).fetchall()
            for row_id, saved in rows:
                current = current_deadline(parse_deadlines(saved), today)
                if current:
                    conn.execute(
                        "UPDATE opportunities SET deadline = ? WHERE id = ?", (current.strftime("%d/%m/%Y"), row_id)
                    )
            conn.commit()

    def _format_date(self, value) -> str:
        """Converte data ISO (YYYY-MM-DD) para DD/MM/YYYY para exibição.
        Aceita também timestamps ISO completos (YYYY-MM-DDTHH:MM:SS...)."""
        if not value:
            return ""
        s = str(value).strip()
        if not s:
            return ""
        # Já está em DD/MM/YYYY
        if re.match(r"^\d{2}/\d{2}/\d{4}$", s):
            return s
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
        if m:
            return f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
        return s

    def _fetch_all_rows(self) -> list[dict]:
        """Todos os registros como lista de dicts (para consolidação)."""
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT o.id, o.institution, o.title, o.description, o.link,
                       o.publication_date, o.deadline, o.page_url, o.pdf_deadlines,
                       COALESCE(o.last_seen, substr(o.captured_at, 1, 10)) AS last_seen, h.last_ok
                FROM opportunities o LEFT JOIN source_health h ON h.institution = o.institution
                """
            )
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]
        for row in rows:
            row["delisted"] = is_delisted(row["institution"], row["last_seen"], row.pop("last_ok"))
        return rows

    def export_to_spreadsheet(
        self,
        csv_path: str = "editais.csv",
        xlsx_path: str = "editais.xlsx",
        consolidate: bool = True,
        today: date | None = None,
    ) -> tuple[str, str]:
        """Export all opportunities to CSV and Excel.

        Args:
            consolidate: quando True, agrupa documentos do mesmo edital
                (atualizações, resultados, duplicatas) em uma única linha,
                com a lista de documentos relacionados.
            today: data de referência da coluna "Situação" (padrão: hoje).

        CSV is written as UTF-8 with BOM for Excel compatibility.
        Export ordering is deterministic (institution/title/link/id).
        """
        if consolidate:
            groups = consolidate_editais(self._fetch_all_rows(), today)
            data = []
            for g in groups:
                related_text = " ; ".join(f"{r['title']} | {r['link']}" for r in g["related"])
                data.append(
                    {
                        "Instituição": g["institution"],
                        "Título": g["title"],
                        "Data de Lançamento": self._format_date(g["publication_date"]),
                        "Prazo": self._format_date(g["deadline"]),
                        "Situação": deadline_status(g["deadline"], today),
                        "Link": g["link"],
                        "Documentos": g["docs_count"],
                        "Documentos Relacionados": related_text,
                    }
                )
            df = pd.DataFrame(data)
        else:
            with sqlite3.connect(self.db_path) as conn:
                df = pd.read_sql_query(
                    """
                    SELECT
                        institution as Instituição,
                        title as Título,
                        publication_date as "Data de Lançamento",
                        deadline as Prazo,
                        link as Link,
                        description as Descrição
                    FROM opportunities
                    ORDER BY
                        CASE WHEN publication_date IS NULL OR publication_date = '' THEN 1 ELSE 0 END,
                        publication_date DESC,
                        institution ASC, title ASC, link ASC, id ASC
                    """,
                    conn,
                )
                # Data de lançamento em ISO (YYYY-MM-DD) -> DD/MM/YYYY para exibição
                if "Data de Lançamento" in df.columns:
                    df["Data de Lançamento"] = df["Data de Lançamento"].apply(lambda v: self._format_date(v))
                df.insert(df.columns.get_loc("Prazo") + 1, "Situação", df["Prazo"].apply(deadline_status, today=today))

        df.to_csv(csv_path, index=False, encoding="utf-8-sig")
        df.to_excel(xlsx_path, index=False)
        return csv_path, xlsx_path

    @staticmethod
    def _row_attrs(recent: str, pub_date, deadline, today: date | None, delisted: bool = False) -> tuple[str, int]:
        """Atributos do <tr>: classes (recent/expired) e data-status; e 1 se sai da vista padrão."""
        closed = deadline_status(deadline, today) == STATUS_CLOSED
        classes = [c for c in ("recent" if recent else "", "expired" if closed else "") if c]
        cls = f' class="{" ".join(classes)}"' if classes else ""
        if closed:
            status = "encerrado"
        elif is_stale(pub_date, deadline, today):
            status = "antigo"
        elif delisted and deadline_status(deadline, today) == STATUS_NO_DEADLINE:
            status = "fora-da-fonte"
        else:
            status = "aberto"
        return f'{cls} data-status="{status}"', int(status != "aberto")

    @staticmethod
    def _title_cell(safe_title: str, link: str, page_url) -> str:
        """Título com link para o documento e, quando o documento não é a própria
        página, um ícone com link para a página do edital."""
        cell = f'<a href="{link}" target="_blank" rel="noopener">{safe_title}</a>'
        if page_url and page_url != link:
            cell += (
                f' <a class="page-link" href="{page_url}" target="_blank" rel="noopener"'
                ' title="Página do edital" aria-label="Página do edital">'
                f"{PAGE_ICON_SVG}</a>"
            )
        return cell

    def export_to_html(
        self, html_path: str = "editais.html", consolidate: bool = True, today: date | None = None
    ) -> str:
        """Export all opportunities to a standalone HTML page.

        Args:
            consolidate: quando True, agrupa documentos do mesmo edital em uma
                única linha, com os documentos relacionados em um seletor
                expansível (coluna "Documentos").
            today: data de referência para marcar prazos encerrados (padrão: hoje).

        Editais com prazo encerrado, e os sem prazo lançados há mais de um ano ou
        que saíram da lista da fonte, continuam no HTML, escondidos por padrão; o
        seletor "Situação" os mostra.
        """
        closed_count = 0
        # Símbolo IFBA embutido como data URI (mantém o HTML standalone)
        logo_svg = Path(__file__).resolve().parent / "assets" / "ifba-logo-branco.svg"
        logo_b64 = base64.b64encode(logo_svg.read_bytes()).decode("ascii")

        if consolidate:
            groups = consolidate_editais(self._fetch_all_rows(), today)
            totals: dict[str, int] = {}
            for g in groups:
                totals[g["institution"]] = totals.get(g["institution"], 0) + 1
            total_count = sum(totals.values())

            rows_html = ""
            for g in groups:
                inst = g["institution"]
                title = g["title"]
                link = g["link"]
                pub_date = g["latest_date"] or g["publication_date"]
                deadline = g["deadline"]
                safe_title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                safe_deadline = self._format_date(deadline) or "—"
                safe_pub = self._format_date(pub_date) or "—"
                recent = ""
                if pub_date:
                    try:
                        import datetime as _dt

                        pub_dt = _dt.date.fromisoformat(str(pub_date)[:10])
                        if (_dt.date.today() - pub_dt).days <= 60:
                            recent = ' class="recent"'
                    except ValueError:
                        pass
                if g["related"]:
                    docs_items = "".join(
                        f"""<li><a href="{r["link"]}" target="_blank" rel="noopener">{r["title"].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")}</a> <span class="docdate">({self._format_date(r["publication_date"]) or "—"})</span></li>"""
                        for r in g["related"]
                    )
                    docs_cell = (
                        f'<details class="docs"><summary title="Documentos relacionados">{len(g["related"])}</summary>'
                        f"<ul>{docs_items}</ul></details>"
                    )
                else:
                    docs_cell = "—"
                row_attrs, closed = self._row_attrs(recent, pub_date, deadline, today, g["delisted"])
                closed_count += closed
                rows_html += f"""<tr{row_attrs}>
                <td class="inst">{inst}</td>
                <td class="title">{self._title_cell(safe_title, link, g["page_url"])}</td>
                <td class="pub">{safe_pub}</td>
                <td class="deadline">{safe_deadline}</td>
                <td class="docs">{docs_cell}</td>
            </tr>
"""
        else:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT institution, title, publication_date, deadline, link, page_url
                    FROM opportunities
                    ORDER BY
                        CASE WHEN publication_date IS NULL OR publication_date = '' THEN 1 ELSE 0 END,
                        publication_date DESC,
                        institution ASC, title ASC, link ASC, id ASC
                """)
                rows = cursor.fetchall()

            totals = self.get_totals_by_institution()
            total_count = sum(totals.values())

            rows_html = ""
            for inst, title, pub_date, deadline, link, page_url in rows:
                safe_title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                safe_deadline = self._format_date(deadline) or "—"
                safe_pub = self._format_date(pub_date) or "—"
                # destaque para lançamentos recentes (últimos 60 dias)
                recent = ""
                if pub_date:
                    try:
                        import datetime as _dt

                        pub_dt = _dt.date.fromisoformat(str(pub_date)[:10])
                        if (_dt.date.today() - pub_dt).days <= 60:
                            recent = ' class="recent"'
                    except ValueError:
                        pass
                row_attrs, closed = self._row_attrs(recent, pub_date, deadline, today)
                closed_count += closed
                rows_html += f"""<tr{row_attrs}>
                <td class="inst">{inst}</td>
                <td class="title">{self._title_cell(safe_title, link, page_url)}</td>
                <td class="pub">{safe_pub}</td>
                <td class="deadline">{safe_deadline}</td>
                <td class="docs">—</td>
            </tr>
"""

        inst_badges = "".join(
            f'<button class="badge badge-{k.lower()}" data-inst="{k}" onclick="filterByInst(\'{k}\')">{k} ({v})</button>'
            for k, v in sorted(totals.items())
        )

        html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Editais — PRPGI</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  /* Base de 14px (em vez de 16px): os tamanhos e recuos em rem encolhem
     juntos, e a tabela cabe no iframe do portal sem vazar. */
  html {{ font-size: 14px; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    background: #f5f5f5; color: #222; line-height: 1.5;
  }}
  /* Mesma largura do dashboard da PRPGI (.tab-content), que também vai em
     iframe no portal: 1000px com o recuo dentro da caixa. */
  .container {{ max-width: 1000px; margin: 0 auto; padding: 1.5rem; }}
  @media (max-width: 766px) {{ .container {{ padding: 1rem; }} }}
  @media (max-width: 600px) {{ .container {{ padding: .75rem; }} }}
  header {{ background: linear-gradient(135deg, #165c33, #00853f); color: #fff; padding: 1.5rem 2rem; border-radius: 10px; margin-bottom: 1.5rem; display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; }}
  header h1 {{ font-size: 1.5rem; font-weight: 700; margin-bottom: .25rem; }}
  header p {{ opacity: .85; font-size: .9rem; }}
  header .logo {{ height: 72px; width: auto; flex-shrink: 0; filter: drop-shadow(0 2px 4px rgba(0,0,0,.25)); }}
  .stats {{ display: flex; flex-wrap: wrap; gap: .5rem; margin-bottom: 1.25rem; }}
  .badge {{ display: inline-block; padding: .35em .75em; border-radius: 20px; font-size: .8rem; font-weight: 600; background: #e0e0e0; color: #333; border: 2px solid transparent; cursor: pointer; }}
  .badge:hover {{ border-color: #165c33; }}
  .badge.active {{ background: #165c33; color: #fff; border-color: #165c33; }}
  .badge-total {{ background: #165c33; color: #fff; }}
  .badge-total.active {{ background: #0e3d21; }}
  .filter-bar {{ margin-bottom: 1rem; display: flex; gap: .5rem; flex-wrap: wrap; }}
  .filter-bar input, .filter-bar select {{
    padding: .5rem .75rem; border: 1px solid #ccc; border-radius: 6px; font-size: .9rem;
    background: #fff; flex: 1; min-width: 180px;
  }}
  .table-wrap {{ overflow-x: auto; background: #fff; border-radius: 10px; box-shadow: 0 1px 4px rgba(0,0,0,.08); }}
  table {{ width: 100%; border-collapse: collapse; font-size: .875rem; }}
  th {{ background: #f0f0f0; text-align: left; padding: .75rem .5rem; font-weight: 600; white-space: nowrap; cursor: pointer; user-select: none; position: relative; }}
  th:hover {{ background: #e4e4e4; }}
  th::after {{ content: " \\25B4\\25BE"; font-size: .6rem; opacity: .3; }}
  th.sort-asc::after {{ opacity: 1; content: " \\25B4"; }}
  th.sort-desc::after {{ opacity: 1; content: " \\25BE"; }}
  td {{ padding: .6rem .5rem; border-top: 1px solid #eee; vertical-align: top; }}
  tr:hover td {{ background: #fafafa; }}
  .inst {{ font-weight: 600; white-space: nowrap; color: #165c33; }}
  .title a {{ color: #1a73e8; text-decoration: none; }}
  .title a:hover {{ text-decoration: underline; }}
  .title a.page-link {{ display: inline-block; margin-left: .2rem; vertical-align: -2px; color: #165c33; opacity: .7; }}
  .title a.page-link:hover {{ opacity: 1; }}
  .pub {{ white-space: nowrap; color: #333; font-variant-numeric: tabular-nums; }}
  .deadline {{ white-space: nowrap; color: #666; }}
  .docs {{ white-space: nowrap; color: #666; }}
  .docs details {{ position: relative; }}
  .docs summary {{ cursor: pointer; color: #165c33; font-weight: 600; user-select: none; }}
  .docs details[open] summary {{ margin-bottom: .25rem; }}
  .docs ul {{ position: absolute; z-index: 5; right: 0; top: 100%; min-width: 420px; max-width: 640px;
             background: #fff; border: 1px solid #ddd; border-radius: 8px; box-shadow: 0 4px 14px rgba(0,0,0,.15);
             list-style: none; padding: .5rem .75rem; margin: 0; white-space: normal; font-size: .8rem; }}
  .docs li {{ margin: .3rem 0; }}
  .docs li a {{ color: #1a73e8; text-decoration: none; word-break: break-word; }}
  .docs li a:hover {{ text-decoration: underline; }}
  .docs .docdate {{ color: #888; font-size: .75rem; white-space: nowrap; }}
  tr.recent {{ background: #eef7ef; }}
  tr.recent td.pub::after {{ content: " • novo"; color: #00853f; font-weight: 600; font-size: .72rem; }}
  tr.expired {{ background: #f7f7f7; }}
  tr.expired td, tr.expired .title a {{ color: #8a8a8a; }}
  tr.expired td.deadline::after {{ content: " • encerrado"; color: #b3261e; font-weight: 600; font-size: .72rem; }}
  .empty {{ text-align: center; padding: 3rem 1rem; color: #888; }}
  .btn-sobre {{ background: #fff; color: #165c33; border: 2px solid #165c33; border-radius: 20px; padding: .35em .75em; font-size: .8rem; cursor: pointer; font-weight: 600; transition: background .15s; }}
  .btn-sobre:hover {{ background: #eef7ef; }}
  .sobre-panel {{ display: none; background: #fff; border: 1px solid #cfe3d3; border-left: 4px solid #165c33; border-radius: 8px; padding: 1rem 1.25rem; margin: .75rem 0; position: relative; }}
  .sobre-panel.open {{ display: block; }}
  .sobre-panel h2 {{ color: #165c33; margin-bottom: .5rem; font-size: 1.1rem; }}
  .sobre-panel h3 {{ color: #165c33; margin: .75rem 0 .25rem; font-size: .95rem; }}
  .sobre-panel p {{ margin: .4rem 0; font-size: .9rem; color: #444; line-height: 1.55; }}
  .sobre-panel ul {{ margin: .25rem 0 .25rem 1.25rem; font-size: .85rem; color: #444; line-height: 1.6; }}
  .sobre-panel li {{ overflow-wrap: anywhere; }}
  .sobre-panel a {{ color: #1a73e8; text-decoration: none; }}
  .sobre-panel a:hover {{ text-decoration: underline; }}
  .sobre-close {{ position: absolute; top: .5rem; right: .75rem; background: none; border: none; font-size: 1.1rem; cursor: pointer; color: #888; }}
  .sobre-close:hover {{ color: #165c33; }}
  .sobre-note {{ color: #8a6d3b; font-size: .8rem; }}
  @media (max-width: 640px) {{
    header {{ padding: 1rem; }}
    header .logo {{ height: 48px; }}
    td, th {{ padding: .4rem .3rem; font-size: .85rem; }}
  }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>Editais Externos de Pesquisa e Inovação</h1>
      <p>Assessoria de Ciência de Dados - NPP - PRPGI / IFBA</p>
    </div>
    <img class="logo" src="data:image/svg+xml;base64,{logo_b64}" alt="Instituto Federal da Bahia">
  </header>
  <div class="stats">
    <button class="btn-sobre" id="btnSobre" onclick="toggleSobre()" aria-expanded="false" aria-controls="sobrePanel">Sobre</button>
    <span class="badge badge-total" data-inst="" onclick="filterByInst('')">Total: {total_count}</span>
    {inst_badges}
  </div>
  <section class="sobre-panel" id="sobrePanel" aria-labelledby="sobreTitle">
    <button class="sobre-close" onclick="toggleSobre()" aria-label="Fechar">✕</button>
    <h2 id="sobreTitle">Sobre</h2>
    <p><strong>Versão beta — em testes.</strong> Esta página coleta automaticamente editais e chamadas de fomento à pesquisa das fontes oficiais e é atualizada diariamente.</p>
    <h3>Páginas monitoradas</h3>
    <ul>
      <li><strong>CAPES:</strong> <a href="https://www.gov.br/capes/pt-br/assuntos/editais-e-resultados-capes" target="_blank" rel="noopener">gov.br/capes — editais e resultados</a></li>
      <li><strong>CNPq:</strong> <a href="https://www.gov.br/cnpq/pt-br/chamadas/abertas-para-submissao" target="_blank" rel="noopener">gov.br/cnpq — chamadas abertas para submissão</a></li>
      <li><strong>FINEP:</strong> <a href="http://www.finep.gov.br/chamadas-publicas/chamadaspublicas?situacao=aberta" target="_blank" rel="noopener">finep.gov.br — chamadas públicas abertas</a></li>
      <li><strong>FAPESB:</strong> <a href="https://www.ba.gov.br/fapesb/editais" target="_blank" rel="noopener">ba.gov.br/fapesb — editais</a></li>
      <li><strong>SETEC (MEC):</strong> <a href="https://www.gov.br/mec/pt-br/acesso-a-informacao/institucional/estrutura-organizacional/orgaos-especificos-singulares/secretaria-de-educacao-profissional/editais" target="_blank" rel="noopener">gov.br/mec — editais da Secretaria de Educação Profissional</a></li>
    </ul>
    <p>Faz parte das ações do <strong>Núcleo de Prospecção de Projetos</strong> e da <strong>Assessoria de Ciência de Dados</strong> — PRPGI/IFBA.</p>
    <p>Responsável: <strong>Davi Franco Rêgo</strong>.</p>
    <p class="sobre-note">⚠️ Em caso de divergência ou dúvida, consulte sempre o edital original na fonte.</p>
  </section>
  <div class="filter-bar">
    <input type="text" id="filterTitle" placeholder="Buscar por título..." oninput="filterTable()">
    <select id="filterInst" onchange="filterTable()">
      <option value="">Todas as instituições</option>
      {"".join(f'<option value="{k}">{k}</option>' for k in sorted(totals))}
    </select>
    <select id="filterRecent" onchange="filterTable()">
      <option value="">Todas as datas</option>
      <option value="30">Últimos 30 dias</option>
      <option value="60">Últimos 60 dias</option>
      <option value="90">Últimos 90 dias</option>
    </select>
    <select id="filterStatus" onchange="filterTable()">
      <option value="abertos" selected>Esconder encerrados e inativos</option>
      <option value="">Incluir encerrados e inativos ({closed_count})</option>
      <option value="encerrados">Só encerrados e inativos ({closed_count})</option>
    </select>
  </div>
  <div class="table-wrap">
    <table id="oppTable">
      <thead>
        <tr>
          <th onclick="sortTable(0)">Instituição</th>
          <th onclick="sortTable(1)">Título</th>
          <th onclick="sortTable(2)">Lançamento</th>
          <th onclick="sortTable(3)">Prazo</th>
          <th>Documentos</th>
        </tr>
      </thead>
      <tbody>{rows_html}</tbody>
    </table>
  </div>
</div>
<script>
function filterByInst(inst) {{
  document.getElementById('filterInst').value = inst;
  document.querySelectorAll('.stats .badge').forEach(b => {{
    b.classList.toggle('active', (b.getAttribute('data-inst') || '') === inst);
  }});
  filterTable();
}}
function filterTable() {{
  const q = document.getElementById('filterTitle').value.toLowerCase();
  const inst = document.getElementById('filterInst').value;
  const days = parseInt(document.getElementById('filterRecent').value || '0', 10);
  const status = document.getElementById('filterStatus').value;
  const now = Date.now();
  const dayMs = 24*60*60*1000;
  document.querySelectorAll('#oppTable tbody tr').forEach(r => {{
    const title = r.children[1].textContent.toLowerCase();
    const rowInst = r.children[0].textContent;
    const pubRaw = r.children[2].textContent.trim();
    let pubMs = NaN;
    const m = pubRaw.match(/(\\d{{2}})\\/(\\d{{2}})\\/(\\d{{4}})/);
    if (m) pubMs = new Date(+m[3], +m[2]-1, +m[1]).getTime();
    const matchTitle = !q || title.includes(q);
    const matchInst = !inst || rowInst === inst;
    const matchRecent = !days || (pubMs && (now - pubMs) <= days*dayMs);
    const closed = r.dataset.status !== 'aberto';
    const matchStatus = !status || (status === 'encerrados' ? closed : !closed);
    r.style.display = matchTitle && matchInst && matchRecent && matchStatus ? '' : 'none';
  }});
}}
let sortDir = [1,1,1,1];
function sortTable(col) {{
  const tbody = document.querySelector('#oppTable tbody');
  const rows = Array.from(tbody.querySelectorAll('tr'));
  sortDir[col] *= -1;
  const dir = sortDir[col];
  rows.sort((a, b) => {{
    const va = a.children[col].textContent.trim().toLowerCase();
    const vb = b.children[col].textContent.trim().toLowerCase();
    // colunas de data: comparar por timestamp quando parseável
    const da = va.match(/(\\d{{2}})\\/(\\d{{2}})\\/(\\d{{4}})/);
    const db = vb.match(/(\\d{{2}})\\/(\\d{{2}})\\/(\\d{{4}})/);
    if (da && db) {{
      const ta = new Date(+da[3], +da[2]-1, +da[1]).getTime();
      const tb = new Date(+db[3], +db[2]-1, +db[1]).getTime();
      return (ta - tb) * dir;
    }}
    return va.localeCompare(vb, 'pt-BR') * dir;
  }});
  rows.forEach(r => tbody.appendChild(r));
  document.querySelectorAll('#oppTable th').forEach((th, i) => {{
    th.classList.remove('sort-asc', 'sort-desc');
    if (i === col) th.classList.add(dir > 0 ? 'sort-asc' : 'sort-desc');
  }});
}}
function toggleSobre() {{
  const p = document.getElementById('sobrePanel');
  const open = p.classList.toggle('open');
  document.getElementById('btnSobre').setAttribute('aria-expanded', open);
}}
document.addEventListener('keydown', e => {{
  if (e.key === 'Escape') document.getElementById('sobrePanel').classList.remove('open');
}});
filterTable();
</script>
</body>
</html>"""

        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)

        return html_path

    def get_latest_opportunities(self, limit: int = 10) -> list[tuple[str, str, str, str]]:
        """Return latest opportunities by capture time."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT title, institution, link, deadline
                FROM opportunities
                ORDER BY captured_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            )
            return cursor.fetchall()

    def get_total_count(self) -> int:
        """Return total number of records in database."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM opportunities")
            row = cursor.fetchone()
            return int(row[0]) if row else 0

    def get_count_by_institution(self, institution: str) -> int:
        """Return total number of records for a given institution."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM opportunities WHERE institution = ?",
                (institution,),
            )
            row = cursor.fetchone()
            return int(row[0]) if row else 0

    def get_totals_by_institution(self) -> dict[str, int]:
        """Return counts grouped by institution."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT institution, COUNT(*) FROM opportunities GROUP BY institution")
            rows = cursor.fetchall()
            return {str(institution): int(total) for institution, total in rows if institution}
