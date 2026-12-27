"""Leggere un XML per nomi, senza badare al namespace, e scrivere dei campi in XML."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from xml.etree import ElementTree

from ..model import SimResponse, xml_response

__all__ = ["local_name", "child", "text", "children", "fields_document"]

#: Nostro: una risposta simulata si riconosce anche dal namespace.
_NAMESPACE = "urn:einvoice:simulator"


def local_name(element: ElementTree.Element) -> str:
    return element.tag.rpartition("}")[2]


def child(element: ElementTree.Element | None, *names: str) -> ElementTree.Element | None:
    """Il discendente lungo un percorso di nomi, o ``None``."""
    for name in names:
        if element is None:
            return None
        element = next((found for found in element if local_name(found) == name), None)
    return element


def text(element: ElementTree.Element | None, *names: str) -> str:
    """Il testo lungo un percorso di nomi; vuoto se non c'è."""
    found = child(element, *names)
    return (found.text or "").strip() if found is not None else ""


def children(element: ElementTree.Element) -> dict[str, str]:
    """Nome → testo dei figli diretti."""
    return {local_name(found): (found.text or "").strip() for found in element}


def _filled(element: ElementTree.Element, fields: Mapping[str, Any]) -> ElementTree.Element:
    """Un valore semplice diventa un attributo; un oggetto, o ogni voce di un elenco, un figlio."""
    for name, value in fields.items():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, Mapping):
                _filled(ElementTree.SubElement(element, f"{{{_NAMESPACE}}}{name}"), item)
            elif item is not None:
                element.set(name, str(item))
    return element


def fields_document(fields: Mapping[str, Any], status: int = 200) -> SimResponse:
    """Una risposta coi campi negli attributi, come la scrive chi non parla JSON."""
    root = _filled(ElementTree.Element(f"{{{_NAMESPACE}}}answer"), fields)
    return xml_response(ElementTree.tostring(root, encoding="utf-8", xml_declaration=True,
                                             default_namespace=None), status, "application/xml")
