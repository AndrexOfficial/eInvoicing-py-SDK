"""OData v2, per quanto serve a parlare con Exact Online: filtri, elenchi, date, errori.

Fonti, lette il 2026-12-26: https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx?name=SalesInvoiceSalesInvoices
per la forma di un filtro e di un valore, e https://www.odata.org/documentation/odata-version-2-0/json-format/ per
quella delle risposte. Il testo di un errore sta in ``error.message.value``.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from ...errors import ProviderError
from ...money import D

__all__ = ["amount_of", "any_of", "day_of", "entity_in", "entries_in", "guid_of", "known_id", "literal", "one_guid",
           "path_in", "refused", "said"]

_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_DATE = re.compile(r"/Date\((-?\d{1,15})(?:[+-]\d+)?\)/")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d{1,2})?")
_DAY_MS = 86_400_000


# ── ciò che si chiede ──────────────────────────────────────────────────────


def guid_of(value: Any) -> str | None:
    """``value``, se è l'identificativo di una voce."""
    text = str(value or "").strip()
    return text.lower() if _GUID.fullmatch(text) else None


def known_id(value: str) -> str:
    """``value`` da mettere in una domanda, dove i segni di un altro testo la cambierebbero. Quelli del simulatore non
    sono GUID.

    :raises ProviderError: non può essere un identificativo.
    """
    if not re.fullmatch(r"[0-9A-Za-z.:~-]{1,120}", value, re.ASCII):
        raise ProviderError("exact: l'identificativo di una fattura è un GUID, e questo è un altro testo.")
    return value


def literal(text: str) -> str:
    """Un testo dentro un filtro. Un apice si scrive due volte."""
    return "'" + text.replace("'", "''") + "'"


def one_guid(field: str, value: str) -> str:
    """Il filtro delle voci con quell'identificativo."""
    return f"{field} eq guid'{value}'"


def any_of(field: str, texts: Iterable[str]) -> str:
    """Il filtro delle voci il cui ``field`` è uno di ``texts``."""
    return " or ".join(f"{field} eq {literal(text)}" for text in texts)


def path_in(link: str, root: str) -> str:
    """Da ``root`` in poi, il percorso e i parametri di un indirizzo dato da Exact; vuoto se ``root`` non c'è.

    L'host non si guarda: si chiede sempre al proprio, e il token non va altrove."""
    try:
        parts = urlsplit(link)
    except ValueError:  # un host scritto male
        return ""
    _, found, rest = parts.path.partition(root)
    return f"{root}{rest}" + (f"?{parts.query}" if parts.query else "") if found else ""


# ── ciò che risponde ───────────────────────────────────────────────────────


def entries_in(name: str, answer: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Le voci di un elenco, e l'indirizzo della pagina seguente: vuoto se è l'ultima.

    :raises ProviderError: la risposta non porta un elenco. Presa per «non c'è niente» farebbe creare una seconda
        fattura, o un secondo cliente.
    """
    inside = answer.get("d")
    listed = inside.get("results") if isinstance(inside, dict) else inside
    if not isinstance(listed, list):
        raise ProviderError(f"{name}: la risposta di Exact non porta l'elenco chiesto.", raw=dict(answer))
    following = inside.get("__next") if isinstance(inside, dict) else None
    return [one for one in listed if isinstance(one, dict)], str(following or "")


def entity_in(answer: Mapping[str, Any]) -> dict[str, Any]:
    """La voce appena creata; vuota se la risposta non la porta."""
    inside = answer.get("d")
    return inside if isinstance(inside, dict) else {}


def amount_of(value: Any) -> Decimal | None:
    """Un ``Double``, numero o testo; ``None`` se non lo è."""
    written = str(value if value is not None else "").strip()
    return D(written) if _NUMBER.fullmatch(written) else None


def day_of(value: Any) -> date | None:
    """Il giorno di ``/Date(1785369600000)/``: millisecondi dal 1970, portati alla mezzanotte più vicina."""
    found = _DATE.fullmatch(str(value or "").strip())
    if found is None:
        return None
    try:
        return date(1970, 1, 1) + timedelta(days=(int(found[1]) + _DAY_MS // 2) // _DAY_MS)
    except OverflowError:
        return None


def _text_in(answer: Any) -> str:
    error = answer.get("error") if isinstance(answer, Mapping) else None
    message = error.get("message") if isinstance(error, Mapping) else None
    text = message.get("value") if isinstance(message, Mapping) else message
    return text.strip() if isinstance(text, str) else ""


def said(answer: Any) -> str:
    """Il testo di un errore di Exact, da una risposta o dal suo corpo già letto; vuoto se è un'altra cosa."""
    if isinstance(answer, Mapping):
        return _text_in(answer)
    try:
        return _text_in(answer.json())
    except (ValueError, RecursionError):
        return ""


def refused(response: Any) -> bool:
    """Un 500 col motivo: la richiesta è stata letta e non eseguita."""
    return response.status_code == 500 and bool(said(response))
