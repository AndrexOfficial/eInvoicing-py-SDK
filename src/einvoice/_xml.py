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

Two more limits, on what a size limit on the upload does not see. A file of
9 MB made of ``<a b=""/>`` takes 400 MB once it is a tree, and one of elements
nested a hundred thousand deep makes every search inside it quadratic: a
document with more than :data:`MAX_TAGS` tags, or deeper than :data:`MAX_DEPTH`,
is refused. The size of the file stays the caller's to limit, because an
attachment may be as large as they accept.

The refusal is an :class:`xml.etree.ElementTree.ParseError` (a
:class:`ForbiddenXml`), so every caller that already turned a malformed file
into its own error — a ``ValidationError``, an SdI code 00200, a SOAP Fault —
does the same for this one without knowing about it.
"""
from __future__ import annotations

import functools
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from typing import ParamSpec, TypeVar
from xml.parsers import expat

from .errors import ValidationError

__all__ = ["MAX_DEPTH", "MAX_TAGS", "ForbiddenXml", "check_untrusted", "parse_untrusted",
           "read_root", "reader", "serialize"]

_P = ParamSpec("_P")
_R = TypeVar("_R")

#: Tags (opening and closing) of the largest document read: some 80,000 lines of
#: FatturaPA. The schema numbers the lines of an invoice up to 9999.
MAX_TAGS = 2_000_000

#: How deep the elements may nest. The formats stay under 20, signature included.
MAX_DEPTH = 100

#: The most a message repeats of what the file says: enough to find the spot,
#: not enough to copy a document into a log.
_ECHO = 200


class ForbiddenXml(ET.ParseError):
    """The document declares entities or an external DTD, or passes a limit."""


def _refuse(what: str):
    def handler(*_args: object) -> None:
        raise ForbiddenXml(f"{what} non ammessa in un documento ricevuto (nessun formato "
                           "di fatturazione elettronica la usa)")
    return handler


def check_untrusted(data: bytes | str) -> None:
    """Raise :class:`ForbiddenXml` if ``data`` declares an entity or an external
    DTD. Malformed XML is left to the real parser, which says where."""
    if _surely_without_doctype(data):
        return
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
    except (expat.ExpatError, LookupError, ValueError):
        return


def _surely_without_doctype(data: bytes | str) -> bool:
    """Whether the scan for entities can be skipped: they need a ``<!DOCTYPE``,
    and in the encodings expat reads a byte at a time those are its bytes. Not
    in UTF-16, which always has a zero byte."""
    if isinstance(data, str):
        return "<!DOCTYPE" not in data
    return b"<!DOCTYPE" not in data and b"\0" not in data


def _too_deep(root: ET.Element) -> bool:
    level = [root]
    for _ in range(MAX_DEPTH):
        level = [child for el in level for child in el]
        if not level:
            return False
    return True


def parse_untrusted(data: bytes | str) -> ET.Element:
    """:func:`xml.etree.ElementTree.fromstring` for a document from outside.

    Text (``str``) is read as it is, whatever encoding its declaration names:
    it has already been decoded. Encoding it to UTF-8 first, as the readers did
    up to 0.12.1, turned the «à» of a file declared ISO-8859-1 into «Ã ».

    :raises xml.etree.ElementTree.ParseError: malformed XML, an encoding nobody
        knows, or a document this package refuses (:class:`ForbiddenXml`).
    """
    if data.count("<" if isinstance(data, str) else b"<") > MAX_TAGS:  # type: ignore[arg-type]
        raise ForbiddenXml(f"documento con più di {MAX_TAGS} marcatori")
    check_untrusted(data)
    try:
        root = ET.fromstring(data)
    except (LookupError, ValueError) as exc:
        raise ET.ParseError(f"codifica non leggibile: {exc}") from exc
    if _too_deep(root):
        raise ForbiddenXml(f"elementi annidati oltre {MAX_DEPTH} livelli")
    return root


def _not_xml(data: bytes | str) -> str | None:
    """What was passed in place of an XML file, when it can be told."""
    if isinstance(data, str):
        return None
    if data.startswith(b"PK\x03\x04"):
        return "è un archivio ZIP: estrarre i file e leggerli uno alla volta"
    if data.startswith(b"%PDF"):
        return "è un PDF: serve il file XML della fattura"
    from .signer import is_p7m

    if is_p7m(data):
        return "è un file firmato (.p7m): estrarre prima il contenuto con extract_p7m"
    return None


def read_root(data: bytes | str) -> ET.Element:
    """:func:`parse_untrusted` for a public reader.

    :raises ValidationError: whatever is wrong with the file.
    """
    try:
        return parse_untrusted(data)
    except ET.ParseError as exc:
        raise ValidationError(f"XML non valido: {_not_xml(data) or exc}") from exc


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
            raise ValidationError(f"Documento non leggibile: {str(exc)[:_ECHO]}") from exc
    return wrapper


def serialize(root: ET.Element, prefixes: Mapping[str, str], *, indent: bool = True) -> bytes:
    """The file of a document whose names already carry their prefix (``cbc:ID``).

    ``prefixes`` says the namespace of each one, ``""`` being the default; those
    in use are declared on ``root``. None goes through
    ``ElementTree.register_namespace``, whose map belongs to the whole process:
    the UBL writer swapped ``""`` there between Invoice and CreditNote, and two
    threads doing it together wrote ``ns0:Invoice`` or stopped on a
    ``KeyError``. It also changed the files other libraries were writing.
    """
    used = {name.partition(":")[0] if ":" in name else "" for name in {el.tag for el in root.iter()}}
    declared = {f"xmlns:{prefix}" if prefix else "xmlns": prefixes[prefix]
                for prefix in sorted(used & prefixes.keys())}
    root.attrib = {**declared, **root.attrib}
    if indent:
        ET.indent(root)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)
