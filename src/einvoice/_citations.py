"""I documenti citati in una causale, anche con il numero scritto in un altro modo.

Un numero identico vince sempre. Poi si leggono le citazioni: la parola «fattura», o la
sigla del documento, seguita da un numero. Un abbinamento sbagliato manda i soldi alla
fattura sbagliata, quindi ciò che può voler dire altro resta senza risultato: un mese
(«canone 9/2026», «saldo fatture 9/2026»), una data, un intervallo, un numero senza l'anno
quando i documenti ce l'hanno, due documenti che si leggono uguali.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from itertools import takewhile
from typing import NamedTuple

#: Le sigle che vogliono dire solo «fattura»: FT-9/2026 e 9/2026 sono lo stesso numero.
_GENERIC = frozenset({"FT", "FAT", "FATT", "FATTURA", "INV", "INVOICE"})

#: Parole che davanti a un numero e a uno spazio non sono la sigla di un sezionale.
_SMALL_WORDS = frozenset(
    ["A", "AD", "AL", "DA", "DAL", "DEL", "DI", "E", "ED", "I", "IL", "IN", "LA", "LE", "LO", "N",
     "NO", "NR", "O", "OF", "PER", "SU", "TO"])

#: Quante sigle possono stare davanti al numero: «FT-PA-9/2026» ne ha due.
_LONGEST_PREFIX = 3

_LETTER = r"[^\W\d_]"
_GAP = r"[\s./_\-‐‑‒–—―−]"
_NUMBER_SIGN = rf"(?:n(?:umero|um|\.?ro|n|r|o)?(?!{_LETTER})[\W_º]{{0,6}})?"

_INVOICE_WORD = re.compile(
    r"(?<![^\W_])(?:(?P<many>fatture|fatt\.re|invoices|factures|facturas|rechnungen)"
    r"|fatt(?:ura|\.?ra)?|fat|f\.?t{1,2}a?|inv(?:oice)?|facture|factura|rechnung)"
    rf"(?!{_LETTER})[\W_º]{{0,6}}"
    rf"(?:(?:di\s{{1,3}})?(?:vendita|elettronica|differita|immediata|[nv]s)(?!{_LETTER})"
    rf"[\W_º]{{1,6}})?{_NUMBER_SIGN}", re.IGNORECASE)

#: Una sigla corta attaccata o vicina a un numero: «nc 9/2026», «FPR12/26».
_OWN_PREFIX = re.compile(rf"(?<![^\W_])[A-Za-z]{{1,4}}(?={_GAP}{{0,3}}[0-9])")

_TOKEN = re.compile(
    rf"(?P<gap>{_GAP}{{0,5}})(?:(?P<digits>[0-9]+)|(?P<code>[A-Za-z]{{1,4}})(?!{_LETTER}))")
_PART = re.compile(rf"[0-9]+|{_LETTER}+")

_JOINT = re.compile(
    rf"\s{{0,5}}(?:(?P<word>(?:e|ed|and|und|et|y)(?!{_LETTER}|[0-9])|[+&])|[,;])\s{{0,5}}"
    rf"{_NUMBER_SIGN}", re.IGNORECASE)

_DATED = re.compile(
    r"\s{0,3}(?:del|of|vom|du)\s{1,3}"
    rf"(?P<day>[0-9]{{1,2}}[\s./°º\-]{{1,3}}(?:[0-9]{{1,2}}|{_LETTER}{{3,10}})[\s./\-]{{1,3}})?"
    r"(?P<year>(?:19|20)[0-9]{2}|[0-9]{2})(?![0-9])", re.IGNORECASE)

_YEAR = re.compile(r"(?:19|20)[0-9]{2}")
_YEAR_FIRST = re.compile(r"((?:19|20)[0-9]{2})([0-9]{3,9})")


class _Token(NamedTuple):
    """Un gruppo di cifre o una sigla, con ciò che lo separa da prima."""

    gap: str
    text: str
    start: int
    end: int

    @property
    def is_number(self) -> bool:
        return self.text[0] in "0123456789"


class _Key(NamedTuple):
    """Un numero di documento senza la forma: sezionale, cifre senza zeri davanti, anno."""

    letters: tuple[str, ...]
    groups: tuple[str, ...]
    year: str | None


class _Cited(NamedTuple):
    key: _Key
    start: int
    end: int
    #: Come si lega a quello prima: ``"and"``, ``","``, ``" "``; vuoto per il primo.
    joint: str = ""
    #: L'anno viene dalla data («n. 9 del 10/03/2026»), non dal numero.
    dated: bool = False


def _may_be_a_date(groups: Sequence[str]) -> bool:
    if len(groups) != 3 or len(groups[1]) > 2 or any(len(g) not in (1, 2, 4) for g in groups):
        return False
    numbers = [int(group) for group in groups]
    return numbers[1] <= 12 and (numbers[0] <= 31 or numbers[2] <= 31)


def _key(tokens: Sequence[_Token]) -> _Key | None:
    """Come si legge un numero, oppure ``None`` se può essere una data o non ha cifre."""
    letters = tuple(word for token in tokens if not token.is_number
                    and (word := token.text.upper()) not in _GENERIC)
    numbers = [token for token in tokens if token.is_number]
    digits = [token.text for token in numbers]
    year = None
    if len(digits) == 1 and (joined := _YEAR_FIRST.fullmatch(digits[0])):
        year, digits = joined[1], [joined[2]]
    elif len(digits) == 2:
        years = [group for group in digits if _YEAR.fullmatch(group)]
        if len(years) == 1:
            year = years[0]
            digits.remove(year)
        elif not years and "/" in numbers[1].gap and len(digits[1]) == 2 and digits[1] > "12":
            year = f"20{digits.pop()}"
    if not digits or _may_be_a_date(digits):
        return None
    return _Key(letters, tuple(group.lstrip("0") or "0" for group in digits), year)


def _document_key(number: str) -> _Key | None:
    tokens: list[_Token] = []
    end = 0
    for part in _PART.finditer(number):
        tokens.append(_Token(number[end:part.start()], part[0], part.start(), part.end()))
        end = part.end()
    if any(char.isalnum() for token in tokens for char in token.gap):
        return None                                   # cifre di un altro alfabeto
    return _key(tokens)


def _read_number(text: str, at: int) -> tuple[list[_Token], int]:
    """Il numero che comincia in ``at``, per intero, e dove finisce."""
    tokens: list[_Token] = []
    has_digits = False
    while found := _TOKEN.match(text, at):
        code = found["code"]
        if code and has_digits and any(char.isspace() for char in found["gap"]):
            break
        if code and not has_digits and (
                len(tokens) == _LONGEST_PREFIX or (code.upper() in _SMALL_WORDS
                                                   and text[found.end():found.end() + 1].isspace())):
            return [], at
        has_digits = has_digits or not code
        tokens.append(_Token(found["gap"], code or found["digits"],
                             found.start() + len(found["gap"]), found.end()))
        at = found.end()
    return (tokens if has_digits else []), at


def _split(tokens: Sequence[_Token]) -> list[list[_Token]]:
    """«9/2026 10/2026» sono due numeri, «2026 0009» è uno."""
    pieces: list[list[_Token]] = [[]]
    for token in tokens:
        if token.is_number and token.gap.isspace() and any(t.is_number for t in pieces[-1][-3:]):
            pieces.append([])
        pieces[-1].append(token)
    if all(sum(t.is_number for t in piece) == 1 for piece in pieces):
        return [list(tokens)]
    return pieces


def _read_list(text: str, at: int) -> tuple[list[_Cited | None], int]:
    """I numeri elencati da ``at`` in poi; ``None`` per uno che non si legge."""
    out: list[_Cited | None] = []
    joint, end = "", at
    while True:
        tokens, stop = _read_number(text, at)
        if not tokens:
            return out, end
        for piece in _split(tokens):
            key = _key(piece)
            out.append(_Cited(key, piece[0].start, piece[-1].end, joint) if key else None)
            joint = " "
        end = stop
        if date := _DATED.match(text, end):
            last, year = out[-1], date["year"]
            if last and not last.key.year and (date["day"] or len(year) == 4):
                year = year if len(year) == 4 else f"20{year}"
                out[-1] = last._replace(key=last.key._replace(year=year), dated=True)
            end = date.end()
        following = _JOINT.match(text, end)
        if not following:
            return out, end
        joint, at = "and" if following["word"] else ",", following.end()


def _is_plain(cited: _Cited) -> bool:
    """Un numero e basta: né «1.220» né gli zeri di «150,00»."""
    return len(cited.key.groups) == 1 and cited.key.groups[0] != "0"


def _reliable(numbers: Sequence[_Cited | None], several: bool) -> list[_Cited]:
    """Che cosa tenere di un elenco. ``several``: il testo dice «fatture»."""
    # Dopo una data o un numero illeggibile non si sa più che cosa si elenca.
    readable = [cited for cited in takewhile(lambda cited: cited is not None, numbers) if cited]
    first = next((n for n, cited in enumerate(readable) if cited.key.year), None)
    if first is None:
        listed = readable and readable[-1].joint == "and" and all(map(_is_plain, readable))
        return readable if listed else readable[:1]
    if first:
        # «9, 10 e 11/2026»: l'anno in fondo vale per tutti. «9, 10/2026» può essere la
        # fattura 9 di ottobre.
        shared = several or readable[first].joint == "and" or first > 1
        if not shared or not all(map(_is_plain, readable[:first])):
            return []
        year = readable[first].key.year
        readable = [cited._replace(key=cited.key._replace(year=year)) if n < first else cited
                    for n, cited in enumerate(readable)]
    complete = [cited for cited in readable if cited.key.year]
    if several and len(complete) == 1 and not complete[0].dated:
        number = complete[0].key.groups[-1]
        if len(number) <= 2 and int(number) <= 12:    # le fatture di settembre
            return []
    return complete


def _citations(text: str) -> Iterator[_Cited]:
    at = 0
    while word := _INVOICE_WORD.search(text, at):
        numbers, end = _read_list(text, word.end())
        yield from _reliable(numbers, bool(word["many"]))
        at = max(end, word.end())
    at = 0
    while prefix := _OWN_PREFIX.search(text, at):
        tokens, end = _read_number(text, prefix.start())
        key = _key(piece) if tokens and (piece := _split(tokens)[0]) else None
        if key and key.year:
            yield _Cited(key, tokens[0].start, piece[-1].end)
        at = max(end, prefix.end())


def _exact(text: str, numbers: Iterable[str]) -> tuple[dict[str, int], bytearray]:
    """I numeri scritti identici, dove, e quali caratteri del testo occupano."""
    found: dict[str, int] = {}
    covered = bytearray(len(text))
    for number in numbers:
        # Prima la ricerca semplice: l'espressione regolare costa cento volte tanto.
        if number not in text:
            continue
        match = re.search(rf"(?<![0-9A-Za-z]){re.escape(number)}(?![0-9A-Za-z])", text)
        if match:
            found[number] = match.start()
            covered[match.start():match.end()] = b"\1" * len(match[0])
    return found, covered


def _by_key(numbers: Iterable[str], cited: Sequence[_Cited]) -> dict[_Key, list[str]]:
    """I candidati per come si leggono, saltando quelli che non hanno quelle cifre."""
    needles = {citation.key.groups[-1] for citation in cited}
    readings: dict[_Key, list[str]] = {}
    for number in numbers:
        if len(needles) > 8 or any(needle in number for needle in needles):
            key = _document_key(number)
            if key is not None:
                readings.setdefault(key, []).append(number)
    return readings


def cited_documents(text: str | None, candidates: Iterable[str]) -> tuple[str, ...]:
    """I ``candidates`` citati in ``text``, nell'ordine in cui compaiono.

    È :func:`einvoice.payments.declared_documents`, che ne dice le regole.
    """
    if not text:
        return ()
    numbers = {number for number in candidates if number}
    found, covered = _exact(text, numbers)
    cited = [c for c in _citations(text) if 1 not in covered[c.start:c.end]]
    readings = _by_key(numbers, cited) if cited else {}
    for citation in cited:
        matching = list(readings.get(citation.key, ()))
        if citation.dated:
            matching += readings.get(citation.key._replace(year=None), ())
        if len(matching) == 1:
            found[matching[0]] = min(found.get(matching[0], citation.start), citation.start)
    return tuple(number for _, number in sorted((at, number) for number, at in found.items()))
