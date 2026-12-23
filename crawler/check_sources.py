"""Acusa a fonte que parou de entregar editais.

Uma fonte que falha não derruba a coleta: as outras seguem e a página sai com os
dados antigos dela. Sem este aviso, a execução fica verde e ninguém percebe. Foi
o que houve com a FAPESB (site trocado, zero registros desde 02/12/2026) e com as
três fontes do gov.br (bloqueadas de 21/11 a 30/11/2026).

Uso:
    python crawler/check_sources.py [--db oportunidades.db] [--max-dias 3]

Sai com código 1 se alguma fonte está há mais de `--max-dias` dias sem registros.
"""

import argparse
import sqlite3
import sys
from datetime import date


def stale_sources(db_path: str, max_days: int, today: date | None = None) -> list[tuple[str, str, int]]:
    """(fonte, último dia com registros, dias parada) de cada fonte atrasada."""
    today = today or date.today()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        # A fonte sem anotação usa a última captura: é o caso de uma fonte que
        # já estava parada quando a tabela passou a existir.
        rows = conn.execute(
            """
            SELECT o.institution, COALESCE(h.last_ok, substr(MAX(o.captured_at), 1, 10))
            FROM opportunities o LEFT JOIN source_health h ON h.institution = o.institution
            GROUP BY o.institution ORDER BY o.institution
            """
        ).fetchall()
    finally:
        conn.close()
    stale = []
    for institution, last_ok in rows:
        days = (today - date.fromisoformat(last_ok)).days
        if days > max_days:
            stale.append((institution, last_ok, days))
    return stale


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Acusa a fonte que parou de entregar editais.")
    parser.add_argument("--db", default="oportunidades.db")
    parser.add_argument("--max-dias", type=int, default=3)
    args = parser.parse_args(argv)

    stale = stale_sources(args.db, args.max_dias)
    for institution, last_ok, days in stale:
        print(f"::error::{institution} sem registros há {days} dias (última coleta boa: {last_ok})")
    if not stale:
        print("Todas as fontes entregaram registros nos últimos dias.")
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
