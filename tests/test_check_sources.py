import sqlite3
from datetime import date
from unittest.mock import patch

import pytest

from crawler.check_sources import main, stale_sources
from crawler.main import run_crawler


def _add(db, institution, captured_at):
    db.add_opportunity(institution, f"Edital {institution}", f"https://{institution}/")
    with sqlite3.connect(db.db_path) as conn:
        conn.execute("UPDATE opportunities SET captured_at = ? WHERE institution = ?", (captured_at, institution))


def test_stale_source_is_reported(tmp_db):
    _add(tmp_db, "FAPESB", "2026-11-17 17:26:41")
    _add(tmp_db, "SETEC", "2026-12-02 08:35:11")
    tmp_db.record_source_ok("SETEC", date(2026, 12, 21))

    # A SETEC não tem edital novo há semanas, mas respondeu ontem.
    assert stale_sources(tmp_db.db_path, 3, date(2026, 12, 22)) == [("FAPESB", "2026-11-17", 35)]


def test_exit_code(tmp_db, capsys):
    _add(tmp_db, "CNPq", "2020-01-01 00:00:00")
    assert main(["--db", tmp_db.db_path]) == 1
    assert "::error::CNPq" in capsys.readouterr().out
    tmp_db.record_source_ok("CNPq")
    assert main(["--db", tmp_db.db_path]) == 0


@pytest.mark.asyncio
async def test_crawler_records_only_sources_with_records(tmp_path):
    from crawler.config import Settings

    class Fake:
        def __init__(self, institution, processed):
            self.institution, self.processed = institution, processed

        async def parse(self, _db, max_items=None):
            return {"institution": self.institution, "processed": self.processed}

    names = ("db", "csv", "xlsx", "html")
    settings = Settings(**{f"{n}_path": str(tmp_path / f"saida.{n}") for n in names})
    with patch("crawler.main._build_parsers", return_value=[Fake("BOA", 3), Fake("VAZIA", 0)]):
        await run_crawler(settings=settings)

    with sqlite3.connect(settings.db_path) as conn:
        assert conn.execute("SELECT institution, last_ok FROM source_health").fetchall() == [
            ("BOA", date.today().isoformat())
        ]
