from datetime import date

import pytest

from crawler.deadlines import current_deadline, find_deadlines, merge_deadlines, parse_deadlines


# Trechos de editais reais da CAPES, da SETEC e da FAPESB
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Início das inscrições. A partir de 11 de maio de 2026. Data limite para submissão das propostas. "
            "Até 02 de outubro de 2026. Resultado Preliminar. A partir de 16 de outubro de 2026.",
            [date(2026, 10, 2)],
        ),
        (
            "Prazo para envio de dúvidas. Até 21 de maio de 2026. Inscrição das propostas, incluindo preenchimento do "
            "formulário e envio da documentação obrigatória (https://inscricao.capes.gov.br/). Até às 17h do dia "
            "28 de maio de 2026 (horário de Brasília).",
            [date(2026, 5, 28)],
        ),
        (
            "A submissão deverá ser feita no período de 24 de agosto de 2026 até as 18h do dia 18 de dezembro de 2026.",
            [date(2026, 12, 18)],
        ),
        (
            "Período de submissão das propostas De 24 de agosto de 2026 até as 18h de 18 de dezembro de 2026",
            [date(2026, 12, 18)],
        ),
        (
            "Período de submissão via formulário 3/7/2026 9/8/2026 Pedido de esclarecimentos 3/7/2026",
            [date(2026, 8, 9)],
        ),
        ("envio da documentação obrigatória. De 1 de outubro a 3 de novembro de 2026 até às 17h", [date(2026, 11, 3)]),
        ("Período de inscrição 23/12/2026 a 11/01/2027, até às 17h Etapa I: 12/01/2027", [date(2027, 1, 11)]),
        ("Inscrições De 28/09/2026 até às 23:59 do dia 04/10/2026", [date(2026, 10, 4)]),
        ("c) Data limite para envio de proposta 13/04/2027 d) Divulgação (a confirmar)", [date(2027, 4, 13)]),
        ("Até às 17h do dia 14de julho de 2027", []),
        ("Inscrição das propostas. Até às 17h do dia 14de julho de 2027", [date(2027, 7, 14)]),
    ],
)
def test_find_deadlines_real_texts(text, expected):
    assert find_deadlines(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Lei nº 8.405, de 9 de janeiro de 1992. Assinado em 04/08/2026.",
        "Data limite para submissão das propostas: a definir. Resultado final em 10/10/2026.",
        "Até 5 dias úteis após o encerramento das inscrições. Até o dia 12 de junho de 2026.",
        "Data de início para submissão das propostas 10/09/2026",
        "Data limite para envio de proposta 31/02/2027",
        "Inscrição das propostas até 10/10/2022",
    ],
)
def test_find_deadlines_ignores_other_dates(text):
    assert find_deadlines(text) == []


def test_find_deadlines_replaced_text_and_extension():
    text = (
        "Onde se lê: Data limite para submissão das propostas 20/10/2026 "
        "Leia-se: Data limite para submissão das propostas 10/10/2026"
    )
    assert find_deadlines(text) == [date(2026, 10, 10)]
    # tabela antiga e nova sem "leia-se"
    text = "Submissão de propostas 13/10/2026 a 30/10/2026 Submissão de propostas 13/10/2026 a 04/11/2026"
    assert find_deadlines(text) == [date(2026, 11, 4)]


def test_find_deadlines_keeps_each_call():
    text = "Inscrição das propostas até 24/02/2027 Resultado 1/5/2027 Inscrição das propostas até 23/02/2028"
    assert find_deadlines(text) == [date(2027, 2, 24), date(2028, 2, 23)]


def test_merge_deadlines():
    a, b = date(2026, 7, 2), date(2027, 7, 1)
    # a prorrogação troca só a chamada mais próxima
    assert merge_deadlines([[a, b], [date(2026, 7, 13)]]) == [date(2026, 7, 13), b]
    # duas chamadas próximas do mesmo documento continuam separadas
    c, d = date(2027, 2, 12), date(2027, 7, 14)
    assert merge_deadlines([[c, d], [c, d]]) == [c, d]
    # prazo anterior ao vigente não vale
    assert merge_deadlines([[a], [date(2026, 6, 20)]]) == [a]
    assert merge_deadlines([[], []]) == []


def test_current_deadline_is_the_next_one():
    calls = parse_deadlines("2027-02-24,2028-02-23")
    assert current_deadline(calls, date(2027, 2, 24)) == date(2027, 2, 24)
    assert current_deadline(calls, date(2027, 2, 25)) == date(2028, 2, 23)
    assert current_deadline(calls, date(2029, 1, 1)) == date(2028, 2, 23)
    assert current_deadline([]) is None
    assert parse_deadlines(None) == []


def test_form_deadline_wins_over_documents():
    text = (
        "Término do prazo para preenchimento/conclusão da proposta no formulário** Até 17h do dia 04/09/2026 "
        "Término do prazo para encaminhamento da proposta e documentos digitalizados 11/09/2026 até 23h59"
    )
    assert find_deadlines(text) == [date(2026, 9, 4)]
