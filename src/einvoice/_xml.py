"""XML that comes from outside, read with the standard library and no DTD tricks.

Every file this package reads may have been written by someone else: an invoice
received from a supplier, an SdI receipt that arrived in a mailbox, a SOAP call
on an endpoint, the answer of a tax authority. ``xml.etree`` does not fetch
external entities, and the expat it runs on stops the classic «billion laughs»;
what expat still allows is an **internal entity repeated within its
amplification factor of 100**: a 3 MB file with one entity of 3 MB written a
hundred times became 300 MB of text in memory before the reader saw the root
element. That is enough to stop a backend that reads the invoices of its
customers.

No e-invoicing format uses entities: FatturaPA, UBL, CII, Facturae, FA(3), the
SdI receipts and the AEAT answers are defined by XSD only. So the rule here is
the one ``defusedxml`` applies by default, plus external DTDs: a document that
**declares an entity** or **points to an external DTD** is refused before it is
expanded. A bare ``<!DOCTYPE …>`` with nothing in it is harmless and still read.

The refusal is an :class:`xml.etree.ElementTree.ParseError` (a
:class:`ForbiddenXml`), so every caller that already turned a malformed file
into its own error — a ``ValidationError``, an SdI code 00200, a SOAP Fault —
does the same for this one without knowing about it.
"""
from __future__ import annotations

import functools
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import ParamSpec, TypeVar
from xml.parsers import expat

from .errors import ValidationError

__all__ = ["ForbiddenXml", "check_untrusted", "parse_untrusted", "reader"]

_P = ParamSpec("_P")
_R = TypeVar("_R")


class ForbiddenXml(ET.ParseError):
    """The document declares entities or an external DTD."""


def _refuse(what: str):
    def handler(*_args: object) -> None:
        raise ForbiddenXml(f"{what} non ammessa in un documento ricevuto (nessun formato "
                           "di fatturazione elettronica la usa)")
    return handler


def check_untrusted(data: bytes | str) -> None:
    """Raise :class:`ForbiddenXml` if ``data`` declares an entity or an external
    DTD. Malformed XML is left to the real parser, which says where."""
    scanner = expat.ParserCreate()
    scanner.EntityDeclHandler = _refuse("dichiarazione di entità")
    scanner.UnparsedEntityDeclHandler = _refuse("dichiarazione di entità")
    scanner.ExternalEntityRefHandler = _refuse("entità esterna")

    def doctype(_name: str, system_id: str | None, public_id: str | None,
                _internal: int) -> None:
        if system_id or public_id:
            raise ForbiddenXml("DTD esterna non ammessa in un documento ricevuto")

    scanner.StartDoctypeDeclHandler = doctype
    try:
        scanner.Parse(data, True)
    except expat.ExpatError:
        return


def parse_untrusted(data: bytes | str) -> ET.Element:
    """:func:`xml.etree.ElementTree.fromstring` for a document from outside.

    :raises xml.etree.ElementTree.ParseError: malformed XML, or a document
        with entity declarations or an external DTD (:class:`ForbiddenXml`).
    """
    check_untrusted(data)
    return ET.fromstring(data)


def reader(function: Callable[_P, _R]) -> Callable[_P, _R]:
    """A public reader of documents from outside: whatever is wrong with the
    file comes out as :class:`~einvoice.errors.ValidationError`.

    The readers promise that error, and the products catch it to answer «file
    non valido». A ``TipoDocumento`` the enum does not know, a date that is not
    a date, an amount of forty digits that no quantisation can hold, an
    attachment whose base64 is broken: each escaped as ``ValueError`` or
    ``decimal.InvalidOperation`` instead, which a web handler turns into a 500
    on the upload of a supplier's invoice.
    """
    @functools.wraps(function)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return function(*args, **kwargs)
        except (ValueError, ArithmeticError) as exc:
            raise ValidationError(f"Documento non leggibile: {exc}") from exc
    return wrapper

