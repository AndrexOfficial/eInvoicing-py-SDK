"""Quale aliquota dell'account va su ogni riga: a Fatture in Cloud l'IVA si manda per ``id``.

Di una stessa natura l'account può averne più d'una, e il riferimento normativo che finisce nella
FatturaPA è quello dell'aliquota scelta. Si sceglie quella che dice la stessa cosa della riga; se non
è una sola, si chiede.

Chi programma la può indicare: ``extra={"vat_ids": {"22": 0, "N4": 1234}}`` nella configurazione del
trasporto vale per tutte le righe con quell'aliquota o quella natura. Gli ``id`` sono in
``GET /c/{company_id}/info/vat_types``, e fra parentesi nell'errore di :func:`pick_vat_type`.

Fonti, lette il 2026-12-27: ``models/schemas/VatType.yaml`` in
https://github.com/fattureincloud/openapi-fattureincloud, e per le aliquote che l'azienda aggiunge
https://help-center.fattureincloud.it/help/articolo/383-aggiungi-modifica-elimina-aliquota-iva-personalizzata.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from decimal import InvalidOperation
from typing import Any

from ..errors import ProviderConfigError
from ..models import LineItem
from ..money import D

__all__ = ["id_for", "pick_rounding_type", "pick_vat_type", "rate_text", "vat_ids", "vat_key"]

_Entry = Mapping[str, Any]
#: Dove un'aliquota di Fatture in Cloud porta il suo riferimento normativo.
_TEXTS = ("description", "notes", "ei_description")
_WORD = re.compile(r"\d+|[^\W\d_]+")
#: Le lettere di una sigla stanno insieme («D.P.R.», «D. Lgs.»), e «n.» non ne fa parte.
_INITIAL = re.compile(r"\b([^\W\d_])\.(?=[^\W\d_n]\.)|\b(d)\.\s?(?=lgs\b)")
_YEAR = re.compile(r"(?:19|20)(\d\d)")
#: Lo stesso riferimento scritto per esteso: per averne due uguali l'assistenza consiglia di usare
#: «articolo» al posto di «art.».
_SHORT = {"articolo": "art", "articoli": "artt", "comma": "c", "commi": "c", "co": "c", "numero": "n", "nr": "n",
          "lettera": "lett", "legge": "l"}
#: Parole che legano e non citano: «ex art. 29 D.Lgs. 10/2026» e «art. 29 del D.Lgs. 10/2026».
_LINKS = frozenset(("ex", "del", "della", "dell", "di"))
#: Dopo un atto il «n.» è facoltativo: «L. n. 190/2014» e «L. 190/2014».
_ACTS = frozenset(("l", "dpr", "dl", "dlgs", "dm"))
#: Un altro articolo, o un altro numero: «art. 7» non è «art. 7-ter».
_ORDINALS = frozenset(("bis", "ter", "quater", "quinquies", "sexies", "septies", "octies", "novies", "decies"))


def rate_text(value: Any) -> str:
    """``22``, ``22.0`` e ``Decimal("22.00")`` sono la stessa aliquota."""
    return format(D(value).normalize() + 0, "f")


def vat_key(line: LineItem) -> str:
    """L'aliquota di una riga: ``"22"``, o la natura (``"N2.2"``) quando è zero."""
    return line.nature.value if line.nature is not None else rate_text(line.vat_rate)


def _reference_key(line: LineItem) -> str | None:
    """La natura col riferimento normativo della riga: ``"N4 esente art 10 n 20"``."""
    if line.nature is None or not line.exemption_reason:
        return None
    return " ".join((line.nature.value, *_words(line.exemption_reason)))


def id_for(line: LineItem, ids: Mapping[str, int]) -> int:
    """L'``id`` da mandare per la riga, fra quelli di :func:`vat_ids`."""
    named = _reference_key(line)
    return ids[named] if named is not None and named in ids else ids[vat_key(line)]


def vat_ids(lines: Iterable[LineItem], given: Mapping[str, int], entries: Sequence[_Entry],
            day: date | None = None) -> dict[str, int]:
    """L'``id`` di ogni aliquota usata: per aliquota o natura, e per riferimento normativo.

    ``given`` sono quelli indicati da chi programma, e valgono senza guardare altro. Una riga il cui
    riferimento non è di nessuna aliquota prende quella già scelta per la stessa natura.

    :raises ProviderConfigError: come :func:`pick_vat_type`.
    """
    chosen = dict(given)
    for line in lines:
        key, named = vat_key(line), _reference_key(line)
        if key in given or (named or key) in chosen:
            continue
        try:
            found = pick_vat_type(line, entries, day)
        except ProviderConfigError:
            if key not in chosen:
                raise
            continue
        chosen.setdefault(key, found)
        if named is not None:
            chosen[named] = found
    return chosen


def pick_vat_type(line: LineItem, entries: Iterable[_Entry], day: date | None = None) -> int:
    """L'``id`` dell'aliquota da usare, fra quelle dell'account.

    Senza un riferimento sulla riga vale quello consueto della natura, alla data ``day``.

    :raises ProviderConfigError: non c'è, o ce n'è più d'una con la stessa natura e la riga non dice
        quale: il riferimento normativo lo scrive l'aliquota scelta, e non si tira a indovinare. Si
        risolve con ``extra["vat_ids"]``, o scrivendo il riferimento sulla riga
        (:attr:`~einvoice.models.LineItem.exemption_reason`).
    """
    found = _usable(line, entries)
    if line.nature is None:
        # Di una stessa aliquota ce ne possono essere più d'una: quella senza
        # descrizione è l'ordinaria.
        found.sort(key=lambda e: (bool(e.get("description")), int(e["id"])))
        found = found[:1]
    elif len(found) > 1:
        found = _by_reference(line, found, day)
    if len(found) == 1:
        return int(found[0]["id"])
    raise ProviderConfigError(_ask(line, found))


def pick_rounding_type(line: LineItem, entries: Sequence[_Entry], day: date | None = None) -> int:
    """L'``id`` per l'arrotondamento del documento. Un centesimo non ha un riferimento normativo da scegliere: fra
    più aliquote con la sua natura va bene la prima dell'account.

    :raises ProviderConfigError: non ce n'è nessuna.
    """
    try:
        return pick_vat_type(line, entries, day)
    except ProviderConfigError:
        found = [int(e["id"]) for e in _usable(line, entries)]
        if not found:
            raise
        return min(found)


def _usable(line: LineItem, entries: Iterable[_Entry]) -> list[_Entry]:
    """Le aliquote attive dell'account con l'IVA della riga."""
    key = vat_key(line)
    return [e for e in entries if e.get("id") is not None and not e.get("is_disabled")
            and e.get("e_invoice") is not False and _key_of_type(e) == key]


def _key_of_type(entry: _Entry) -> str | None:
    """La stessa chiave per un'aliquota di Fatture in Cloud. ``ei_type`` è la
    natura, scritta senza la «N»."""
    try:
        rate = rate_text(entry.get("value") or 0)
    except (InvalidOperation, TypeError, ValueError):
        return None
    nature = str(entry.get("ei_type") or "").strip().upper().removeprefix("N")
    return f"N{nature}" if rate == "0" and nature not in ("", "0") else rate


def _by_reference(line: LineItem, found: list[_Entry], day: date | None) -> list[_Entry]:
    """Quelle col riferimento normativo della riga; tutte, se nessuna lo porta."""
    if line.exemption_reason:
        return _saying(line.exemption_reason, found) or found
    assert line.nature is not None
    usual = line.nature.exemption_reason_on(day) if day else line.nature.default_exemption_reason
    for text in dict.fromkeys((usual, line.nature.default_exemption_reason)):
        same = _saying(text, found)
        if len(same) == 1:
            return same
    return found


def _saying(reason: str, found: list[_Entry]) -> list[_Entry]:
    """Le aliquote che portano ``reason``: scritto uguale, con le stesse parole, in parte, o con lo stesso
    articolo di legge."""
    tests: tuple[Callable[[str, str], bool], ...] = (_same_text, _same_words, _same_part, _same_article)
    for test in tests:
        same = [e for e in found if any(test(reason, str(e.get(name) or "")) for name in _TEXTS)]
        if same:
            return same
    return []


def _same_text(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def _words(text: str) -> tuple[str, ...]:
    """Le parole, senza maiuscole né punteggiatura: «Art.10, n. 18» e «art. 10 n.18» sono uguali, e così «D.P.R.
    633/1972» e «DPR 633/72»."""
    found: list[str] = []
    for each in _WORD.findall(_INITIAL.sub(r"\1\2", text.casefold())):
        word = _SHORT.get(each, each)
        if word not in _LINKS and not (word == "n" and found and found[-1] in _ACTS):
            found.append(_YEAR.sub(r"\1", word) if len(word) == 4 else word)
    return tuple(found)


def _same_words(a: str, b: str) -> bool:
    return bool(_words(a)) and _words(a) == _words(b)


def _same_part(a: str, b: str) -> bool:
    """Un testo è dentro l'altro e cita una norma: «Esente art. 10 n. 18» e «Esente art. 10 n. 18 DPR
    633/72». Senza una cifra non cita niente: «Esente» sta in tutte."""
    short, long = sorted((_words(a), _words(b)), key=len)
    return any(_cites(short, long[start:]) for start in range(len(long) - len(short) + 1))


def _same_article(a: str, b: str) -> bool:
    """Lo stesso articolo, qualunque cosa ci sia scritta prima: «Escluso Art.15» ed «Esclusa ex art. 15 DPR
    633/72»."""
    cited = [words[words.index("art"):] if "art" in words else () for words in (_words(a), _words(b))]
    short, long = sorted(cited, key=len)
    return _cites(short, long)


def _cites(short: tuple[str, ...], long: tuple[str, ...]) -> bool:
    """Se ``long`` comincia con la norma ``short``, e non ne cita un'altra."""
    end = len(short)
    return any(word.isdigit() for word in short) and long[:end] == short and not _ORDINALS & {*long[end:end + 1]}


def _ask(line: LineItem, found: list[_Entry]) -> str:
    """Che cosa manca, per chi tiene l'account."""
    key = vat_key(line)
    if not found:
        which = f"con la natura {key}" if line.nature is not None else f"al {key.replace('.', ',')}%"
        return (f"Su Fatture in Cloud non c'è nessuna aliquota IVA {which} da usare: va aggiunta nelle impostazioni "
                "dell'account, alla voce Aliquote IVA.")
    listed = "; ".join(f"{e.get('description') or e.get('ei_description') or 'senza descrizione'} (id {e['id']})"
                       for e in found[:10])
    return (f"Su Fatture in Cloud ci sono {len(found)} aliquote IVA con la natura {key}: {listed}. Per scegliere, la "
            "riga della fattura deve riportare lo stesso riferimento normativo di una di queste. Chi gestisce il "
            f"programma può anche indicarne una per tutte le righe {key}.")
