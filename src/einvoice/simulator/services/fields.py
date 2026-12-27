"""I nomi scritti nei preset: campi annidati e percorsi coi segnaposto.

Un preset scrive ``attachment.attachment`` per un campo dentro un altro e
``/companies/{company_id}/invoices/{id}`` per un percorso. L'adattatore li legge
a modo suo; qui si leggono di nuovo, apposta senza usare il suo codice: un
errore nel leggerli deve farsi vedere, e con le stesse funzioni da tutte e due
le parti non si vedrebbe.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, unquote

from ..model import SimRequest

__all__ = ["extract", "put", "take", "Route"]

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def put(data: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """Scrive ``value`` in ``data`` sotto un percorso di nomi col punto.

    Un numero è il posto in un elenco (``items.0.status``). Se lungo la strada
    c'è già un valore, vince l'ultimo scritto.
    """
    _within(data, path, value)
    return data


def _within(scope: Any, path: str, value: Any) -> Any:
    if not path:
        return value
    name, _, rest = path.partition(".")
    if name.isdigit():
        place, items = int(name), scope if isinstance(scope, list) else []
        items += [{} for _missing in range(place + 1 - len(items))]
        items[place] = _within(items[place], rest, value)
        return items
    fields = scope if isinstance(scope, dict) else {}
    fields[name] = _within(fields.get(name), rest, value)
    return fields


def take(data: Any, path: str) -> Any:
    """Il valore sotto un percorso di nomi col punto, o ``None``."""
    for name in path.split("."):
        if isinstance(data, list) and name.isdigit():
            data = data[int(name)] if int(name) < len(data) else None
        elif isinstance(data, dict):
            data = data.get(name)
        else:
            return None
    return data


def extract(template: Any, sent: Any) -> dict[str, str] | None:
    """I valori dei segnaposto di ``template`` in un corpo; ``None`` se il resto non è
    uguale. Un campo fatto di segnaposto può mancare: chi non ha niente da scriverci non
    lo manda."""
    if isinstance(template, dict | list | tuple):
        inside = template.items() if isinstance(template, dict) else enumerate(template)
        values: dict[str, str] = {}
        for name, inner in inside:
            found = extract(inner, take(sent, str(name)))
            if found is None:
                return None
            values |= found
        return values
    if not (isinstance(template, str) and _PLACEHOLDER.search(template)):
        return {} if sent == template else None
    if sent is None:
        return {}
    read = re.fullmatch(_pattern(template, ".*"), str(sent), re.DOTALL)
    return None if read is None else read.groupdict()


def _pattern(template: str, value: str) -> str:
    """Un'espressione regolare che riconosce ``template``; ogni segnaposto è
    ``value``, e lo stesso segnaposto ha lo stesso valore dappertutto."""
    out, seen = [], set()
    for index, piece in enumerate(_PLACEHOLDER.split(template)):
        if index % 2 == 0:
            out.append(re.escape(piece))
            continue
        out.append(f"(?P={piece})" if piece in seen else f"(?P<{piece}>{value})")
        seen.add(piece)
    return "".join(out)


class Route:
    """Un percorso di un preset.

    Si confronta la fine dell'indirizzo: ciò che viene prima è la base
    dell'account, che ognuno ha la sua.
    """

    def __init__(self, template: str) -> None:
        path, _, query = template.partition("?")
        self._path = re.compile(_pattern(path.rstrip("/"), r"[^/?]+") + "/?$")
        self._fixed = len(_PLACEHOLDER.sub("", path))
        parameters = parse_qsl(query, keep_blank_values=True)
        self._query = [(name, re.compile(_pattern(text, r".*"))) for name, text in parameters]
        self._constant = [name for name, text in parameters if not _PLACEHOLDER.search(text)]

    def precision(self, request: SimRequest) -> tuple[int, int, int]:
        """Quanto questo percorso descrive la richiesta. Fra due che corrispondono è suo il
        più preciso: più testo fisso, più parametri dal valore fisso, più parametri che
        conosce."""
        return self._fixed, len(self._constant), sum(name in request.query for name, _pattern in self._query)

    def base(self, request: SimRequest) -> str:
        """Ciò che nell'indirizzo precede questo percorso."""
        found = self._path.search(request.path)
        return request.path[:found.start()] if found else ""

    def match(self, request: SimRequest) -> dict[str, str] | None:
        """I valori dei segnaposto, o ``None`` se la richiesta va altrove."""
        found = self._path.search(request.path)
        if found is None:
            return None
        values = {name: unquote(text) for name, text in found.groupdict().items()}
        for name, pattern in self._query:
            given = pattern.fullmatch(request.query.get(name, ""))
            if given is None:
                return None
            values.update(given.groupdict())
        return values
