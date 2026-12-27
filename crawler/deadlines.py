"""Prazo de inscrição no texto corrido de um edital (PDF ou página).

Os editais da CAPES, da SETEC e da FAPESB só trazem o prazo no texto, quase
sempre no cronograma. O prazo é a data que vem logo depois de uma expressão
conhecida ("data limite para submissão das propostas", "encerramento das
inscrições" etc.). Sem expressão conhecida não há prazo: é melhor mostrar "sem
prazo" do que uma data de outra etapa.
"""

import re
from collections.abc import Iterable
from datetime import date, timedelta

_MONTHS = {
    "janeiro": 1,
    "fevereiro": 2,
    "março": 3,
    "marco": 3,
    "abril": 4,
    "maio": 5,
    "junho": 6,
    "julho": 7,
    "agosto": 8,
    "setembro": 9,
    "outubro": 10,
    "novembro": 11,
    "dezembro": 12,
}
_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*(?:/\s*(\d{1,2})\s*/\s*|\s*[º°o]?\s*de\s+(" + "|".join(_MONTHS) + r")\s+de\s+)(\d{4})(?!\d)",
    re.I,
)
# O que pode separar o início e o fim de um período: "a", "até as 18h do dia",
# "até às 23:59 do dia", ou nada (colunas "Início" e "Fim" de uma tabela).
_RANGE_GAP_RE = re.compile(
    r"(?:\s|[-–]|\b(?:até|às|as|à|a|o|de|do|dia|horas?|\d{1,2}(?::\d{2}|h\d{0,2}|\s*horas))\b)*", re.I
)

_PROPOSAL = r"(?:submiss|envio|preenchimento|inscri|apresenta|encaminhamento|conclus|recebimento)"
# (expressão, distância máxima até a data), da mais segura para a menos segura
_ANCHORS = [
    # Na FAPESB, o formulário fecha dias antes do envio dos documentos: vale o formulário
    (
        re.compile(
            r"t[ée]rmino\s+do\s+prazo\s+para\s+(?:o\s+)?preenchimento|conclus[ãa]o\s+do\s+formul|"
            r"data[\s-]*limite\s+(?:para\s+o|do)\s+preenchimento",
            re.I,
        ),
        120,
    ),
    (
        re.compile(
            rf"(?:data|prazo)[\s-]*(?:limite|final)\s+(?:para|de|do|da)\s+(?:o\s+|a\s+|as\s+)?{_PROPOSAL}", re.I
        ),
        220,
    ),
    (
        re.compile(
            r"(?<!após o )(?<!após a )(?:encerramento|t[ée]rmino|conclus[ãa]o)\s+(?:do|da|das)\s+"
            r"(?:prazo|per[íi]odo|inscri|submiss|formul)",
            re.I,
        ),
        260,
    ),
    (re.compile(r"inscri[çc][ãa]o\s+das\s+propostas", re.I), 420),
    (re.compile(r"envio\s+da\s+documenta[çc][ãa]o\s+obrigat[óo]ria", re.I), 120),
    (
        re.compile(
            r"(?:submiss[ãa]o|envio)\s+(?:de|das|dos)\s+(?:propostas|projetos)|per[íi]odo\s+de\s+(?:submiss|inscri[çc])[ãa]o",
            re.I,
        ),
        90,
    ),
    (re.compile(r"inscri[çc][ãa]o\s+dos(?:\(as\))?\s+candidatos(?:\(as\))?", re.I), 40),
    (
        re.compile(
            r"(?:propostas?|submiss[ãa]o|inscri[çc][õo]es|inscri[çc][ãa]o)\s+(?:dever[áãa]o?|dever[ãa]o|podem|poder[ãa]o)\s"
            r"[^.;]{0,200}?(?:até|per[íi]odo)",
            re.I,
        ),
        130,
    ),
    (re.compile(r"\binscri[çc][õo]es\s*:?\s*(?=(?:de|até)?\s*(?:o dia\s*)?\d)", re.I), 12),
]
# Entre a expressão e a data, estas palavras indicam que a data é de outra etapa
_OTHER_STEP_RE = re.compile(
    r"resultado|d[úu]vida|esclareciment|recurso|impugna|contrata|homologa|an[áa]lise|divulga|publica[çc]|"
    r"in[íi]cio|abertura|manifesta[çc]",
    re.I,
)
_START_BEFORE_RE = re.compile(r"(?:in[íi]cio|abertura|disponibiliza\w+)[^.;\d]{0,40}$", re.I)
# Em alterações, o texto entre "Onde se lê" e "Leia-se" é o que deixou de valer
_REPLACED_RE = re.compile(r"onde\s+se\s+l[êe].*?leia\s*-?\s*se", re.I)

_URL_RE = re.compile(r"https?://\S+", re.I)

# Datas do mesmo documento mais próximas que isto são o prazo antigo e o novo;
# mais distantes, são chamadas diferentes do mesmo edital.
_SAME_CALL = timedelta(days=60)
# Distância máxima entre o prazo do edital e o de uma alteração que o prorroga
_MAX_EXTENSION = timedelta(days=200)


def _to_date(m: re.Match) -> date | None:
    month = int(m.group(2)) if m.group(2) else _MONTHS[m.group(3).lower()]
    try:
        return date(int(m.group(4)), month, int(m.group(1)))
    except ValueError:
        return None


def _date_after(text: str, pos: int, max_gap: int) -> date | None:
    """Data (ou fim do período) que vem depois de `pos`, se for da mesma etapa."""
    first = _DATE_RE.search(text, pos, pos + max_gap + 30)
    if not first or _OTHER_STEP_RE.search(text, pos, first.start()):
        return None
    start = _to_date(first)
    gap = _RANGE_GAP_RE.match(text, first.end())
    second = _DATE_RE.match(text, gap.end()) if gap else None
    end = _to_date(second) if second else None
    return end if start and end and end >= start else start


def find_deadlines(text: str, min_year: int = 2025) -> list[date]:
    """Prazos de inscrição no texto, um por chamada, em ordem. Vazio se não houver.

    Vale a expressão mais segura que tiver data. Alguns editais da CAPES trazem
    várias chamadas, uma por ano, cada uma com o seu prazo.
    """
    text = re.sub(r"\s+", " ", _URL_RE.sub(" ", text or ""))
    text = _REPLACED_RE.sub(" ", text)
    max_year = date.today().year + 3
    for anchor, max_gap in _ANCHORS:
        found = []
        for m in anchor.finditer(text):
            if _START_BEFORE_RE.search(text[max(0, m.start() - 60) : m.start()]):
                continue
            d = _date_after(text, m.end(), max_gap)
            if d and min_year <= d.year <= max_year:
                found.append(d)
        if found:
            calls: list[date] = []
            for d in sorted(set(found)):
                if calls and d - calls[-1] <= _SAME_CALL:
                    calls[-1] = d
                else:
                    calls.append(d)
            return calls
    return []


def merge_deadlines(documents: Iterable[Iterable[date]]) -> list[date]:
    """Prazos de um edital a partir dos prazos dos seus documentos.

    O edital vem primeiro; as alterações, depois. O prazo mais tardio de uma
    alteração substitui o da chamada mais próxima; longe de todas, é outra chamada.
    """
    calls: list[date] = []
    for dates in documents:
        before = list(calls)
        for d in dates:
            near = [c for c in before if abs(c - d) <= _MAX_EXTENSION]
            if not near:
                if d not in calls:
                    calls.append(d)
                continue
            closest = min(near, key=lambda c: abs(c - d))
            if d > closest and closest in calls:
                calls[calls.index(closest)] = d
    return sorted(set(calls))


def current_deadline(calls: Iterable[date], today: date | None = None) -> date | None:
    """O próximo prazo que ainda não passou ou, sem ele, o último."""
    calls = sorted(calls)
    today = today or date.today()
    return next((d for d in calls if d >= today), calls[-1] if calls else None)


def parse_deadlines(saved: str | None) -> list[date]:
    """Prazos gravados no banco como datas ISO separadas por vírgula."""
    return [date.fromisoformat(d) for d in (saved or "").split(",") if d]
