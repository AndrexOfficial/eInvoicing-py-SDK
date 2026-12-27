"""Leggere e scrivere un campo annidato per nome: ``datiProcesso.stato``."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterator, Mapping
from typing import Any

from .._xml import parse_untrusted

__all__ = ["identifier", "read_path", "write_path", "merged", "strings_at", "strings_in", "xml_fields"]


def identifier(value: Any) -> str | None:
    """``value`` come testo, se può essere un identificativo: un testo non vuoto
    o un numero. Un oggetto o un «sì» al suo posto non lo sono."""
    if isinstance(value, bool) or not isinstance(value, str | int) or value == "":
        return None
    return str(value)


def read_path(payload: Any, path: str) -> Any:
    """Il valore a ``path``, o ``None``. Un numero sceglie l'elemento di una
    lista (``invoices.0.status``); un campo che si chiama col punto dentro vale
    prima del percorso."""
    if isinstance(payload, dict) and path in payload:
        return payload[path]
    for part in path.split("."):
        if isinstance(payload, dict):
            payload = payload.get(part)
        elif isinstance(payload, list) and part.isdigit() and int(part) < len(payload):
            payload = payload[int(part)]
        else:
            return None
    return payload


def write_path(body: dict[str, Any], path: str, value: Any) -> None:
    """Scrive ``value`` a ``path``, creando i livelli che mancano."""
    *parents, last = path.split(".")
    for part in parents:
        child = body.get(part)
        if not isinstance(child, dict):
            child = body[part] = {}
        body = child
    body[last] = value


def merged(base: Mapping[str, Any], more: Mapping[str, Any]) -> dict[str, Any]:
    """``more`` sopra ``base``, livello per livello, senza toccare i due."""
    out = dict(base)
    for key, value in more.items():
        old = out.get(key)
        out[key] = merged(old, value) if isinstance(old, Mapping) and isinstance(value, Mapping) else value
    return out


def xml_fields(content: bytes) -> dict[str, Any] | None:
    """Un XML letto come campi, coi nomi senza spazio dei nomi: gli attributi e
    i figli della radice al primo livello. ``None`` se non è XML, o se è una
    pagina HTML: quella di manutenzione può essere XML ben formato."""
    try:
        root = parse_untrusted(content)
    except ET.ParseError:
        return None
    if _local(root.tag).lower() == "html":
        return None
    found = _element_fields(root)
    return found if isinstance(found, dict) else {_local(root.tag): found}


def _local(name: str) -> str:
    return name.rpartition("}")[2]


def _element_fields(element: ET.Element) -> Any:
    fields: dict[str, Any] = {_local(name): value for name, value in element.attrib.items()}
    for child in element:
        name, value = _local(child.tag), _element_fields(child)
        if name not in fields:
            fields[name] = value
        elif isinstance(fields[name], list):
            fields[name].append(value)
        else:
            fields[name] = [fields[name], value]
    text = (element.text or "").strip()
    if not fields:
        return text
    return {**fields, "_text": text} if text else fields


def strings_at(payload: Any, path: str) -> Iterator[str]:
    """Ogni stringa a ``path``. Una lista lungo il percorso si attraversa:
    ``events.message`` sono i messaggi di tutti gli eventi."""
    if isinstance(payload, dict) and path in payload:
        yield from strings_in(payload[path])
        return
    part, _, rest = path.partition(".")
    if isinstance(payload, list) and not part.isdigit():
        for item in payload:
            yield from strings_at(item, path)
        return
    child = read_path(payload, part)
    yield from strings_at(child, rest) if rest else strings_in(child)


def strings_in(value: Any, depth: int = 6) -> Iterator[str]:
    """Ogni stringa dentro ``value``, fino a ``depth`` livelli."""
    if isinstance(value, str):
        yield value
    elif depth and isinstance(value, dict | list):
        for child in value.values() if isinstance(value, dict) else value:
            yield from strings_in(child, depth - 1)
