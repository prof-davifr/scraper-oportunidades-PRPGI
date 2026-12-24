# AGENTS.md

## Project

Web scraper for Brazilian research funding opportunities ("editais"). Collects from CAPES, CNPq, FINEP, FAPESB, SETEC — stores in SQLite, exports to CSV/Excel/HTML, and can be built as a Windows executable (GUI).

## Quick start

```bash
pip install -r requirements.txt
python crawler/main.py
```

No lockfile exists; dependencies are tracked in `requirements.txt`.

## How to run

- **Full crawl** (all sources): `python crawler/main.py`
- **Single parser**: `python crawler/parsers/capes.py` (or `cnpq.py`, `finep.py`, `fapesb.py`, `setec.py`)
- **Optional filters**: `python crawler/main.py --parser capes|cnpq|finep|fapesb|setec|all --max-items N`
- **Output dir**: `python crawler/main.py --output-dir ~/editais` (db/csv/xlsx/html nesse diretório)
- **GUI (executável)**: `python crawler/gui.py` (tkinter)

## Key details

- **DB**: SQLite at `oportunidades.db` (root). Deduplicates via SHA256 hash of title+link. `add_opportunity_with_result` preenche data de publicação e `page_url` vazias de registros duplicados; o prazo informado pela fonte **substitui** o salvo em todos os registros da instituição com o mesmo link (prorrogações, título alterado). Coleta sem prazo não apaga o salvo.
- **`page_url`**: página do edital quando `link` é o PDF (CAPES: página do programa; SETEC: página do ano). Vazio quando o `link` já é a página (CNPq, FINEP, FAPESB). No HTML, o título abre o `link` e um ícone ao lado abre o `page_url`; o HTML não tem coluna de descrição, e a coluna "Documentos" mostra só o número de documentos relacionados.
- **Output**: `editais.csv`, `editais.xlsx`, and `editais.html` written to project root (or `--output-dir`). CSV uses `utf-8-sig` (BOM). **Exportação consolida** documentos do mesmo edital em uma linha (colunas `Documentos`/`Documentos Relacionados`); `--no-consolidate` para lista crua. Coluna `Situação` (Aberta/Encerrada/Sem prazo) calculada pelo prazo na exportação (`deadline_status`); no HTML os encerrados, e os sem prazo lançados há mais de 365 dias (`is_stale`), ficam escondidos por padrão.
- **Parser mechanics — TODOS via httpx + BeautifulSoup, SEM navegador/Playwright**:
  - CAPES: program pages + direct PDF links (extracts date from SEI filename `DDMMYYYY_...`; records still without date get the PDF creation date via `crawler/pdf_utils.backfill_pdf_dates`, up to 120 per run — gov.br serves the PDF only at `<link>/@@download/file`).
  - CNPq: gov.br chamadas abertas (`#content div.item`) — title, "Publicado em" (date), "Inscrições" (deadline). Impossible period (end before start): deadline from the call PDF, or none when the call has a retificação.
  - FINEP: REST API `/o/c/chamadapublicas`, filters `situacao.key == "aberta"`; `dataDePublicacao` → date. Calls published before 2025 (`MIN_PUBLICATION_YEAR`) are skipped and purged from the DB each run.
  - FAPESB: open-calls table at `ba.gov.br/fapesb/editais/all/Abertos` (Drupal; the old WordPress site and its REST API went away around 01/12/2026). "Publicado" on the detail page → date; deadlines best-effort from page prose/PDF cronograma (pypdf). Records from the old site keep their title and link: `_find_known` matches them by the last URL segment, so a call is not stored twice. REDA staff selections are skipped.
  - SETEC: gov.br/MEC editais pages by year, from 2025 on (`MIN_PUBLICATION_YEAR`); extracts edital blocks (`<p>` title + `<ul>` annexes), one record per edital with real title; `_clean_title` removes nav/anexo noise. CAPTCHA retry via `crawler/http_utils.py`. No date on the page: PDF creation date via `backfill_pdf_dates` (same as CAPES).
- **HTTP**: `crawler/http_utils.py` — `fetch_text` with retry/backoff and CAPTCHA detection ("human visitor", "Acesso Temporariamente Interrompido"). Use it in new parsers.
- **Consolidation**: `crawler/consolidate.py` groups documents of the same edital (number/type/year) in exports.
- **Standalone parser execution**: Parser `__main__` blocks resolve project root robustly and write outputs to root-level files.
- **GUI**: `crawler/gui.py` — tkinter window ("Gerar Editais"), writes outputs next to the executable (PyInstaller frozen) or cwd.

## GitHub Actions / deploy

- **`crawl.yml`** — roda diariamente (cron `0 11 * * *` = 08:00 BRT), a cada push na `main` e manualmente (`workflow_dispatch`): executa `python crawler/main.py --force-export`, **comita banco + exports de volta** (persistência do `oportunidades.db`) e publica no **GitHub Pages** (`prof-davifr.github.io/scraper-oportunidades-PRPGI`). O `--force-export` é obrigatório: com banco persistido, rodadas sem registros novos teriam `new=0` e o export seria pulado.
- **`ci.yml`** — lint (ruff — tem falhas pré-existentes), testes (`pytest`) e build do exe Windows (PyInstaller) a cada push/PR.
- **Fonte parada**: cada fonte que entrega registros grava a data em `source_health` (no `oportunidades.db`). O job `fontes` do `crawl.yml` roda `crawler/check_sources.py` depois da coleta e falha se alguma fonte passa de 3 dias sem registros. A página é publicada mesmo assim.
- Push do `github-actions[bot]` **não re-dispara** workflows (comportamento padrão do `GITHUB_TOKEN`) — sem loop.
- O site Pages monta `_site/` com `editais.html → index.html` + `editais.csv/xlsx`.

## Windows executable (distribution)

- Build via PyInstaller: `pyinstaller scraper_exe.spec --noconfirm` → `dist/GeradorEditais(.exe)`
- GitHub Actions job `build-windows` builds and uploads the exe as artifact on every push to `main`.
- The GUI targets users with zero technical skills (double-click → planilha gerada).
- No Playwright/browser needed → small exe (~30 MB) and no `playwright install` step.

## Gotchas

- **Government sites are unreliable / CAPTCHA intermitente**: `gov.br` and `finep.gov.br` are slow, may return 5xx, and occasionally serve a CAPTCHA page ("human visitor"). `fetch_text` retries; parsers return 0 results gracefully when all attempts are blocked.
- **SETEC (`gov.br/mec`)**: after several accesses it may block for minutes — rerun later.
- **MCTI (removido)**: a página de editais passou a exigir login gov.br (302 → `require_login`) e o link de referência virou 404 — parser removido do sistema em 04/08/2026. Reavaliar se o MCTI voltar a publicar listagem pública.
- **Tests/lint**: pytest (99 tests) and CI (lint+test+build-windows); `ruff check .` and `ruff format --check .` are clean. CI also runs weekly (cron) and by `workflow_dispatch`, because the bot's push does not trigger workflows.
- **Deploy automático**: o `crawl.yml` roda em IP de datacenter (Azure) — `gov.br` pode bloquear; o job aceita resultado parcial e o site mantém a última versão boa. Rodada manual via `workflow_dispatch`.
- **Dependency manifest**: runtime deps in `requirements.txt` (httpx, beautifulsoup4, pandas, openpyxl, pypdf) and `pyproject.toml`.

## Adding a new parser

1. Create `crawler/parsers/<name>.py` with a class that has `institution` (str) and `parse(db)` (async, returns new count or structured stats) attributes.
2. Add it to the `SOURCES` list in `crawler/config.py` (not `main.py` — config auto-registers sources).
3. Use `db.add_opportunity_with_result(institution, title, link, description, pub_date, deadline)` to insert records.
4. Fetch pages with `crawler/http_utils.fetch_text` (retry + CAPTCHA detection).
