import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _make_page_locator(items: list) -> MagicMock:
    loc = MagicMock()
    loc.all = AsyncMock(return_value=items)
    return loc


def _make_item_locator(**kwargs) -> MagicMock:
    loc = MagicMock()
    for attr, value in kwargs.items():
        setattr(loc, attr, AsyncMock(return_value=value))
    return loc


# ---- FinepParser tests ----
class TestFinepParser:
    @pytest.mark.asyncio
    async def test_parse_returns_expected_keys(self):
        from crawler.parsers.finep import FinepParser

        parser = FinepParser(max_items=5)
        mock_db = MagicMock()
        mock_db.add_opportunity_with_result.return_value = "inserted"

        fake_response = {
            "items": [
                {
                    "titulo": "Chamada Teste 1",
                    "situacao": {"key": "aberta"},
                    "id": 123,
                    "descricaoRawText": "Descricao da chamada",
                    "prazoProposto": "2026-12-31T18:00:00Z",
                },
                {
                    "titulo": "Chamada Teste 2",
                    "situacao": {"key": "aberta"},
                    "id": 456,
                    "descricaoRawText": "Outra descricao",
                    "prazoProposto": "2026-11-30T18:00:00Z",
                },
                {
                    "titulo": "Chamada Fechada",
                    "situacao": {"key": "fechada"},
                    "id": 789,
                    "descricaoRawText": "Nao deve aparecer",
                },
            ]
        }

        mock_response = MagicMock()
        mock_response.json = MagicMock(return_value=fake_response)
        mock_response.raise_for_status = MagicMock()

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.__aenter__.return_value = mock_client
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client_cls.return_value = mock_client

            result = await parser.parse(mock_db)

        assert result["institution"] == "FINEP"
        assert result["new"] == 2
        assert result["processed"] == 2
        assert result["errors"] == 0
        # links no formato atual: /e/chamada-publica/{siteId}/{id}
        calls = [c for c in mock_db.add_opportunity_with_result.call_args_list]
        links = [c.kwargs["link"] for c in calls]
        assert links == [
            "https://www.finep.gov.br/e/chamada-publica/222684/123",
            "https://www.finep.gov.br/e/chamada-publica/222684/456",
        ]
        assert "institution" in result
        assert "processed" in result
        assert "new" in result
        assert "duplicates" in result
        assert "errors" in result

    @pytest.mark.asyncio
    async def test_parse_skips_calls_published_before_2025(self):
        from crawler.parsers.finep import FinepParser

        parser = FinepParser(max_items=None)
        mock_db = MagicMock()
        mock_db.add_opportunity_with_result.return_value = "inserted"
        mock_db.delete_published_before.return_value = 0

        fake_response = {
            "items": [
                {
                    "titulo": "Chamada Pública Bilateral Finep-CDTI",
                    "situacao": {"key": "aberta"},
                    "id": 1,
                    "dataDePublicacao": "2015-10-13T00:00:00Z",
                },
                {
                    "titulo": "Chamada de 2024",
                    "situacao": {"key": "aberta"},
                    "id": 2,
                    "dataDePublicacao": "2024-12-31",
                },
                {
                    "titulo": "Chamada de 2025",
                    "situacao": {"key": "aberta"},
                    "id": 3,
                    "dataDePublicacao": "2025-01-02T10:00:00Z",
                },
                {
                    "titulo": "Chamada sem data",
                    "situacao": {"key": "aberta"},
                    "id": 4,
                },
            ]
        }

        mock_response = MagicMock()
        mock_response.json = MagicMock(return_value=fake_response)
        mock_response.raise_for_status = MagicMock()

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.__aenter__.return_value = mock_client
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client_cls.return_value = mock_client

            result = await parser.parse(mock_db)

        titles = [c.kwargs["title"] for c in mock_db.add_opportunity_with_result.call_args_list]
        assert titles == ["Chamada de 2025", "Chamada sem data"]
        assert result["processed"] == 2
        assert result["errors"] == 0
        mock_db.delete_published_before.assert_called_once_with("FINEP", "2025-01-01")


# ---- CnpqParser tests ----
class TestCnpqParser:
    @pytest.mark.asyncio
    async def test_parse_returns_expected_keys(self):
        from crawler.parsers.cnpq import CnpqParser

        parser = CnpqParser(max_items=5)
        mock_db = MagicMock()
        mock_db.add_opportunity_with_result.return_value = "inserted"

        html = """<div id="content">
          <div class="item">
            <h2 class="headline"><a href="https://www.gov.br/cnpq/pt-br/chamadas/todas-as-chamadas/chamada-no-24-2026/chamada-publica-cnpq-N-24-2026">Chamada CNPq nº 24/2026 - Teste</a></h2>
            <div class="documentByLine"><span class="documentPublished"><span>Publicado em</span><span class="value">03/08/2026 10h55</span></span></div>
            <p>Inscrições: 03/08/2026 a 18/09/2026</p>
          </div>
          <div class="item">
            <h2 class="headline"><a href="https://www.gov.br/cnpq/pt-br/chamadas/todas-as-chamadas/chamada-no-25-2026/chamada-publica-cnpq-N-25-2026">Chamada CNPq/MCTI nº 25/2026 - Endometriose</a></h2>
            <div class="documentByLine"><span class="documentPublished"><span>Publicado em</span><span class="value">10/07/2026 14h37</span></span></div>
            <p>INSCRIÇÕES: 10/07/2026 a 15/09/2026</p>
          </div>
        </div>"""

        with patch("crawler.parsers.cnpq.make_client") as mock_make:
            mock_make.return_value.__aenter__ = AsyncMock()
            mock_make.return_value.__exit__ = AsyncMock(return_value=False)
            with patch(
                "crawler.parsers.cnpq.fetch_text",
                new=AsyncMock(return_value=html),
            ):
                result = await parser.parse(mock_db)

        assert result["institution"] == "CNPq"
        assert result["processed"] == 2
        assert result["new"] == 2
        assert result["duplicates"] == 0
        assert result["errors"] == 0


# ---- CapesParser tests ----
def _cnpq_item(period, links=""):
    return f"""<div id="content"><div class="item">
      <h2 class="headline"><a href="https://www.gov.br/cnpq/chamada-35">Chamada CNPq nº 35/2026 - Teste</a></h2>
      <span class="documentPublished"><span class="value">15/12/2026 10h25</span></span>
      <ul><li><a href="https://www.gov.br/cnpq/Chamada_35.pdf">Chamada</a></li>{links}</ul>
      <p>{period}</p></div></div>"""


async def _cnpq_deadline(db, html, pdf_text=""):
    """Prazo gravado depois de uma coleta da página `html`."""
    from crawler.parsers.cnpq import CnpqParser

    client = MagicMock()
    client.get = AsyncMock(return_value=MagicMock(status_code=200, content=b"%PDF-1.7"))
    with (
        patch("crawler.parsers.cnpq.make_client") as make,
        patch("crawler.parsers.cnpq.fetch_text", new=AsyncMock(return_value=html)),
        patch("crawler.parsers.cnpq.pdf_text", return_value=pdf_text),
    ):
        make.return_value.__aenter__ = AsyncMock(return_value=client)
        make.return_value.__aexit__ = AsyncMock(return_value=False)
        result = await CnpqParser().parse(db)
    assert (result["processed"], result["errors"]) == (1, 0)
    return db._fetch_all_rows()[0]["deadline"]


class TestCnpqDeadline:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("period", "expected"),
        [
            ("Inscrições: 21 /12/2026 a 15/02/2027", "15/02/2027"),
            ("INSCRIÇÕES: 21/12/2026 até 15/ 02/2027", "15/02/2027"),
            ("Inscrições: 15/02/2027", "15/02/2027"),
            ("Inscrições: 21/12/2026 a 15/02/27", ""),
            ("Sem período", ""),
        ],
    )
    async def test_period_formats(self, tmp_db, period, expected):
        assert await _cnpq_deadline(tmp_db, _cnpq_item(period)) == expected

    @pytest.mark.asyncio
    async def test_impossible_period_uses_the_pdf(self, tmp_db):
        html = _cnpq_item("Inscrições: 15/12/2026 a 31/03/2026")
        pdf = "Data limite para submissão\ndas propostas 31/03/2027"
        assert await _cnpq_deadline(tmp_db, html, pdf) == "31/03/2027"

    @pytest.mark.asyncio
    async def test_impossible_period_without_pdf_date_has_no_deadline(self, tmp_db):
        html = _cnpq_item("Inscrições: 15/12/2026 a 31/03/2026")
        assert await _cnpq_deadline(tmp_db, html, "sem cronograma") == ""

    @pytest.mark.asyncio
    async def test_pdf_is_ignored_when_the_call_was_rectified(self, tmp_db):
        links = '<li><a href="https://www.gov.br/cnpq/r1.pdf">Retificação 01</a></li>'
        html = _cnpq_item("Inscrições: 15/12/2026 a 31/03/2026", links)
        assert await _cnpq_deadline(tmp_db, html, "limite para submissão das propostas 31/01/2027") == ""

    @pytest.mark.asyncio
    async def test_extension_replaces_the_saved_deadline(self, tmp_db):
        await _cnpq_deadline(tmp_db, _cnpq_item("Inscrições: 26/10/2026 a 08/12/2026"))
        html = _cnpq_item("Inscrições: 26/10/2026 a 15/01/2027")
        assert await _cnpq_deadline(tmp_db, html) == "15/01/2027"


class TestCapesParser:
    @pytest.mark.asyncio
    async def test_parse_returns_expected_keys(self):
        from crawler.parsers.capes import CapesParser

        parser = CapesParser(max_items=5)
        mock_db = MagicMock()
        mock_db.add_opportunity_with_result.return_value = "inserted"

        main_html = """
        <div class="tile-content">
            <a href="https://www.gov.br/capes/pt-br/acoes-e-programas/programa-teste">Programa Teste</a>
        </div>
        <div class="tile-content">
            <a href="https://www.gov.br/capes/pt-br/assuntos/resultados-2026">Resultados 2026</a>
        </div>
        """
        prog_html = """
        <div id="content-core">
            <a href="https://www.gov.br/capes/pt-br/centrais-de-conteudo/editais/Edital_123_EDITAL_1_2026.pdf">
                Edital nº 01/2026 - Programa Teste, formato, pdf, 200kb
            </a>
            <a href="https://www.gov.br/capes/pt-br/centrais-de-conteudo/editais/Edital_456_Anexo_I.pdf">
                Anexo I - não deve aparecer
            </a>
            <a href="https://www.gov.br/capes/pt-br/centrais-de-conteudo/editais/Edital_789_EDITAL_2_2026.pdf">
                Edital nº 02/2026 - Outro Programa, formato, pdf, 150kb
            </a>
        </div>
        """

        def mock_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if "acoes-e-programas" in url:
                resp.text = prog_html
            else:
                resp.text = main_html
            return resp

        with patch("crawler.parsers.capes.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.__aenter__.return_value = mock_client
            mock_client.get = AsyncMock(side_effect=mock_get)
            mock_client_cls.return_value = mock_client

            result = await parser.parse(mock_db)

        assert result["institution"] == "CAPES"
        assert result["processed"] == 2
        assert result["new"] == 2
        assert "institution" in result
        assert "processed" in result
        assert "new" in result
        assert "duplicates" in result
        assert "errors" in result

    @pytest.mark.asyncio
    async def test_parse_handles_main_page_error(self):
        from crawler.parsers.capes import CapesParser

        parser = CapesParser()
        mock_db = MagicMock()

        with patch("crawler.parsers.capes.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.__aenter__.return_value = mock_client
            mock_client.get = AsyncMock(
                side_effect=httpx.HTTPStatusError("404", request=MagicMock(), response=MagicMock(status_code=404))
            )
            mock_client_cls.return_value = mock_client

            result = await parser.parse(mock_db)

        assert result["institution"] == "CAPES"
        assert result["new"] == 0


def test_capes_program_link_does_not_point_to_the_edit_page():
    from bs4 import BeautifulSoup

    from crawler.parsers.capes import CapesParser

    page = '<a href="https://www.gov.br/capes/acoes-e-programas/cern/edit">CERN</a>'
    urls = CapesParser()._get_program_urls(BeautifulSoup(page, "html.parser"))
    assert urls == [("CERN", "https://www.gov.br/capes/acoes-e-programas/cern")]


# ---- FapesbParser tests ----
def _fapesb_row(title, href, status="Abertos", when="15/12/2026"):
    return f"""<tr>
      <td class="views-field views-field-title"><a href="{href}">{title}</a></td>
      <td class="views-field views-field-body">Objetivo: apoiar projetos</td>
      <td class="views-field views-field-field-situacao">{status}</td>
      <td class="views-field views-field-nothing">{when}</td></tr>"""


async def _run_fapesb(db, rows, detail="<main>Publicado: 16/12/2026 Texto</main>"):
    from crawler.parsers.fapesb import FapesbParser

    parser = FapesbParser()
    pages = {parser.list_url: f"<main><table><tbody>{''.join(rows)}</tbody></table></main>"}

    async def get(url, **_kwargs):
        request = httpx.Request("GET", url)
        if url.endswith(".pdf"):
            return httpx.Response(200, content=b"%PDF-" + url.rsplit("/", 1)[-1].encode(), request=request)
        return httpx.Response(200, text=pages.get(url, detail), request=request)

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.get = AsyncMock(side_effect=get)
        mock_client_cls.return_value = mock_client
        return await parser.parse(db)


class TestFapesbParser:
    @pytest.mark.asyncio
    async def test_parse_open_calls_from_the_table(self, tmp_db):
        detail = "<main>Publicado: 16/12/2026 As inscrições vão até 15/03/2027.</main>"
        rows = [
            _fapesb_row("DIRETRIZ  TESTE 2027 - ", "/fapesb/editais/1/diretriz-teste-2027"),
            _fapesb_row("EDITAL FECHADO", "/fapesb/edital-fechado", status="Fechados"),
            _fapesb_row("6ª Convocação – REDA 2026", "/fapesb/reda-2026"),
        ]
        result = await _run_fapesb(tmp_db, rows, detail)

        assert result == {"institution": "FAPESB", "processed": 1, "new": 1, "duplicates": 0, "errors": 0}
        row = tmp_db._fetch_all_rows()[0]
        assert row["title"] == "DIRETRIZ TESTE 2027"
        assert row["link"] == "https://www.ba.gov.br/fapesb/editais/1/diretriz-teste-2027"
        assert row["publication_date"] == "2026-12-16"
        assert row["deadline"] == "15/03/2027"

    @pytest.mark.asyncio
    async def test_record_from_the_old_site_is_not_repeated(self, tmp_db):
        """O portal novo mudou o endereço e a caixa do título; o edital é o mesmo."""
        old = "https://www.fapesb.ba.gov.br/edital-0092026-apoio-a-organizacao-de-eventos/"
        tmp_db.add_opportunity("FAPESB", "Edital 009/2026 – Apoio a Organização de Eventos", old)

        result = await _run_fapesb(
            tmp_db,
            [_fapesb_row("EDITAL 009/2026 - APOIO", "/fapesb/edital-0092026-apoio-a-organizacao-de-eventos")],
        )

        assert (result["new"], result["duplicates"]) == (0, 1)
        assert tmp_db.get_total_count() == 1

    def test_truncated_slug_matches_the_old_record(self):
        from crawler.parsers.fapesb import _find_known

        slug = "diretrizes-especificas-da-fapesb-4o-chamada-transnacional-conjunta-parceria-para"
        known = {f"{slug}-economia-azul": ("Título", "https://antigo/")}
        assert _find_known(f"https://www.ba.gov.br/fapesb/editais/23597/{slug}", known) == ("Título", "https://antigo/")
        assert _find_known(f"https://www.ba.gov.br/fapesb/{slug}", known) is None

    @pytest.mark.asyncio
    async def test_extended_deadline_comes_from_the_errata(self, tmp_db, monkeypatch):
        detail = """<main>Publicado: 03/07/2026
            <a href="/files/Edital.pdf">Edital</a> <a href="/files/Edital.pdf">Baixar</a>
            <a href="/files/Errata_1.pdf">Errata 1</a>
            <a href="/files/Resultado.pdf">Resultado</a></main>"""
        texts = {
            "Edital.pdf": "Término do prazo para envio da proposta Até 17h do dia 01/03/2027",
            "Errata_1.pdf": "Término do prazo para envio da proposta Até 17h do dia 20/03/2027",
        }
        read = []

        def fake_text(data, max_pages):
            read.append(data.decode()[5:])
            return texts[read[-1]]

        monkeypatch.setattr("crawler.parsers.fapesb.pdf_text", fake_text)
        rows = [_fapesb_row("EDITAL 1/2026", "/fapesb/edital-1")]
        await _run_fapesb(tmp_db, rows, detail)
        assert tmp_db._fetch_all_rows()[0]["deadline"] == "20/03/2027"
        assert read == ["Edital.pdf", "Errata_1.pdf"]

    @pytest.mark.asyncio
    async def test_page_without_table_is_an_error(self, tmp_db, monkeypatch):
        monkeypatch.setattr("crawler.parsers.fapesb._LIST_DELAY", 0)
        result = await _run_fapesb(tmp_db, [])
        assert (result["processed"], result["errors"]) == (0, 1)

    @pytest.mark.asyncio
    async def test_parse_handles_api_error(self):
        from crawler.parsers.fapesb import FapesbParser

        parser = FapesbParser()
        mock_db = MagicMock()

        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock(side_effect=RuntimeError("boom"))

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.__aenter__.return_value = mock_client
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client_cls.return_value = mock_client

            result = await parser.parse(mock_db)

        assert result["institution"] == "FAPESB"
        assert result["errors"] == 1
        assert result["processed"] == 0


# ---- SetecParser tests ----
class TestSetecParser:
    @pytest.mark.asyncio
    async def test_parse_returns_expected_keys(self):
        from crawler.parsers.setec import SetecParser

        parser = SetecParser(max_items=5)
        mock_db = MagicMock()
        mock_db.add_opportunity_with_result.return_value = "inserted"

        html = """<html><body><div id="content">
          <a href="https://www.gov.br/mec/pt-br/acesso-a-informacao/institucional/estrutura-organizacional/orgaos-especificos-singulares/secretaria-de-educacao-profissional/editais/2026">2026</a>
          <a href="https://www.gov.br/mec/pt-br/acesso-a-informacao/institucional/estrutura-organizacional/orgaos-especificos-singulares/secretaria-de-educacao-profissional/editais/2025">2025</a>
        </div></body></html>"""
        year_html = """<html><body><div id="content"><div id="parent-fieldname-text">
          <p><a href="https://www.gov.br/mec/pt-br/.../editais/2026/sei_7012727_edital_5.pdf">Edital nº 5 /2026</a> - Seleção de propostas de projetos de extensão</p>
          <ul>
            <li>Anexo I - <a href="https://www.gov.br/mec/pt-br/.../sei_7012732_documento.pdf">Termo de autorização</a></li>
            <li><a href="https://www.gov.br/mec/pt-br/.../SEI_7062666_Retificacao_.pdf">Retificação de edital</a></li>
          </ul>
          <p><a href="https://www.gov.br/mec/pt-br/.../editais/2026/SEI_6991254_chamada.pdf">Chamada (documento Nº 6991254)</a> para seleção de unidades da Rede Federal</p>
        </div></div></body></html>"""

        with patch("crawler.parsers.setec.make_client") as mock_make:
            mock_make.return_value.__aenter__ = AsyncMock()
            mock_make.return_value.__exit__ = AsyncMock(return_value=False)
            with patch(
                "crawler.parsers.setec.fetch_text",
                new=AsyncMock(side_effect=[html, year_html]),
            ):
                result = await parser.parse(mock_db)

        assert result["institution"] == "SETEC"
        assert result["processed"] == 2
        assert result["new"] == 2

    def test_year_links_start_in_2025(self):
        from bs4 import BeautifulSoup

        from crawler.parsers.setec import SetecParser

        base = "https://www.gov.br/mec/editais/"
        html = "".join(f'<a href="{base}{p}">{p}</a>' for p in ("2026", "2025", "2024", "2021", "anterior-a-2021"))
        links = SetecParser()._get_year_links(BeautifulSoup(html, "html.parser"))
        assert links == [f"{base}2026", f"{base}2025"]


# ---- Config / Settings tests ----
class TestConfig:
    def test_settings_defaults(self):
        from crawler.config import Settings

        s = Settings()
        assert "finep" in s.source_names()
        assert "cnpq" in s.source_names()
        assert "capes" in s.source_names()
        assert "fapesb" in s.source_names()
        assert "setec" in s.source_names()
        assert len(s.source_names()) == 5

    def test_get_source_find(self):
        from crawler.config import Settings

        s = Settings()
        src = s.get_source("finep")
        assert src.name == "finep"
        assert src.module == "crawler.parsers.finep"
        assert src.class_name == "FinepParser"

    def test_get_source_missing_raises(self):
        from crawler.config import Settings

        s = Settings()
        with pytest.raises(KeyError, match="Unknown source"):
            s.get_source("nonexistent")

    def test_build_parser_creates_instance(self):
        from crawler.config import Settings

        s = Settings()
        parser = s.build_parser("finep", max_items=10)
        assert parser.institution == "FINEP"
        assert parser.max_items == 10

    def test_load_parser_class_returns_correct_class(self):
        from crawler.config import Settings

        s = Settings()
        source = s.get_source("cnpq")
        cls = s.load_parser_class(source)
        assert cls.__name__ == "CnpqParser"
