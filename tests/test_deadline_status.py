import sqlite3
from datetime import date, timedelta

import pandas as pd
import pytest

from crawler.database import deadline_status, is_delisted, is_stale

TODAY = date(2026, 10, 18)


@pytest.mark.parametrize(
    ("deadline", "expected"),
    [
        ("17/10/2026", "Encerrada"),
        ("18/10/2026", "Aberta"),
        ("14/01/2027", "Aberta"),
        ("2026-04-09", "Encerrada"),
        ("2026-12-01T18:00:00Z", "Aberta"),
        ("", "Sem prazo"),
        (None, "Sem prazo"),
        ("a definir", "Sem prazo"),
        ("31/02/2026", "Sem prazo"),
    ],
)
def test_deadline_status(deadline, expected):
    assert deadline_status(deadline, TODAY) == expected


def _seed(db):
    db.add_opportunity_with_result("FINEP", "Chamada vencida", "https://example.com/a", deadline="09/04/2026")
    db.add_opportunity_with_result("FINEP", "Chamada aberta", "https://example.com/b", deadline="14/01/2027")
    db.add_opportunity_with_result("CAPES", "Edital sem prazo", "https://example.com/c")


@pytest.mark.parametrize("consolidate", [True, False])
def test_spreadsheet_has_status_column(tmp_db, tmp_path, consolidate):
    _seed(tmp_db)
    csv_out, _ = tmp_db.export_to_spreadsheet(
        str(tmp_path / "e.csv"), str(tmp_path / "e.xlsx"), consolidate=consolidate, today=TODAY
    )
    df = pd.read_csv(csv_out, encoding="utf-8-sig")
    cols = list(df.columns)
    assert cols.index("Situação") == cols.index("Prazo") + 1
    status = dict(zip(df["Título"], df["Situação"], strict=True))
    assert status == {
        "Chamada vencida": "Encerrada",
        "Chamada aberta": "Aberta",
        "Edital sem prazo": "Sem prazo",
    }


@pytest.mark.parametrize("consolidate", [True, False])
def test_html_marks_expired_rows(tmp_db, tmp_path, consolidate):
    _seed(tmp_db)
    html_path = tmp_db.export_to_html(str(tmp_path / "e.html"), consolidate=consolidate, today=TODAY)
    html = (tmp_path / "e.html").read_text(encoding="utf-8")
    assert html_path == str(tmp_path / "e.html")
    assert html.count('data-status="encerrado"') == 1
    assert html.count('data-status="aberto"') == 2
    assert 'class="expired" data-status="encerrado"' in html
    assert "Incluir encerrados e inativos (1)" in html
    assert '<option value="abertos" selected>' in html


@pytest.mark.parametrize(
    ("published", "deadline", "expected"),
    [
        ("2025-10-17", "", True),
        ("2025-10-18", "", False),
        ("2016-05-12", None, True),
        ("2016-05-12", "14/01/2027", False),
        ("2016-05-12", "09/04/2026", False),
        ("", "", False),
        (None, None, False),
    ],
)
def test_is_stale(published, deadline, expected):
    assert is_stale(published, deadline, TODAY) is expected


@pytest.mark.parametrize("consolidate", [True, False])
def test_html_hides_old_rows_without_deadline(tmp_db, tmp_path, consolidate):
    _seed(tmp_db)
    tmp_db.add_opportunity_with_result("SETEC", "Edital de 2021", "https://example.com/d", pub_date="2021-03-15")
    tmp_db.export_to_html(str(tmp_path / "e.html"), consolidate=consolidate, today=TODAY)
    html = (tmp_path / "e.html").read_text(encoding="utf-8")
    assert html.count('data-status="antigo"') == 1
    assert "Incluir encerrados e inativos (2)" in html


def test_is_delisted_counts_until_last_good_crawl():
    assert is_delisted("CNPq", "2026-12-01", "2026-12-09")
    assert not is_delisted("CNPq", "2026-12-01", "2026-12-08")
    # a CAPES e a SETEC não listam só os abertos
    assert not is_delisted("CAPES", "2020-01-01", "2026-12-09")
    # sem coleta boa anotada, nada some
    assert not is_delisted("CNPq", "2026-12-01", None)


def test_html_hides_rows_the_source_no_longer_lists(tmp_db, tmp_path):
    today = date.today()
    tmp_db.add_opportunity_with_result("CNPq", "Chamada nº 1/2026", "https://x/1", pub_date=today.isoformat())
    tmp_db.add_opportunity_with_result("CNPq", "Chamada nº 2/2026", "https://x/2", pub_date=today.isoformat())
    future = (today + timedelta(days=60)).strftime("%d/%m/%Y")
    tmp_db.add_opportunity_with_result("CNPq", "Chamada nº 3/2026", "https://x/3", deadline=future)
    with sqlite3.connect(tmp_db.db_path) as conn:
        # a 2 ainda não tem last_seen (banco antigo); a 3 tem prazo, e o prazo manda
        conn.execute("UPDATE opportunities SET last_seen = NULL, captured_at = '2026-01-01 10:00:00' WHERE id > 1")
    tmp_db.record_source_ok("CNPq")
    tmp_db.export_to_html(str(tmp_path / "e.html"))
    html = (tmp_path / "e.html").read_text(encoding="utf-8")
    assert html.count('data-status="fora-da-fonte"') == 1
    assert html.count('data-status="aberto"') == 2

    # voltou à lista
    tmp_db.add_opportunity_with_result("CNPq", "Chamada nº 2/2026", "https://x/2")
    tmp_db.export_to_html(str(tmp_path / "e.html"))
    assert "fora-da-fonte" not in (tmp_path / "e.html").read_text(encoding="utf-8")
