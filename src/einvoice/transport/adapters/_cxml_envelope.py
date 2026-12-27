"""La busta di un messaggio cXML, la risposta che arriva e i file che l'accompagnano.

Fonti, lette il 2026-12-26: https://xml.cxml.org/current/cXMLReferenceGuide.pdf (1.2.072) e le DTD
in https://xml.cxml.org/schemas/cXML/.

* ``From`` e ``To`` sono chi scrive e chi legge, ``Sender`` chi si autentica. Il segreto condiviso
  sta nel corpo (``SharedSecret``): nelle intestazioni HTTP non c'è una credenziale.
* ``payloadID`` e ``timestamp`` non cambiano quando si ripete lo stesso invio.
* L'esito è in ``Status``: il codice ha il significato degli stati HTTP, il contenuto dice il motivo.
"""
from __future__ import annotations

import base64
import hashlib
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from email import message_from_bytes, policy
from typing import Any

from ..._xml import parse_untrusted
from ...formats.base import xml_text

__all__ = ["Answer", "Envelope", "Identity", "Part", "answer_in", "child", "message_id", "packed", "parts_in",
           "read_cxml", "sent_secret", "without_secret", "written"]

_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
#: La dichiarazione che apre ogni messaggio. In quella di Coupa segue un punto e virgola.
_DOCTYPE = re.compile(rb"<!DOCTYPE\s+cXML\s+SYSTEM\s+(?:\"[^\"<>\[\]]*\"|'[^'<>\[\]]*')\s*>[ \t]*;?")
#: Quanto in là la si cerca: sta all'inizio.
_HEAD = 2000
_SECRET = re.compile(rb"<SharedSecret>[^<]*</SharedSecret>\s*")


def child(parent: ET.Element, name: str, text: object = None, /, *, lang: str = "",
          **attributes: object) -> ET.Element:
    """Un elemento in più sotto ``parent``. Un attributo vuoto non si scrive."""
    kept = {key: xml_text(value) for key, value in attributes.items() if value not in (None, "")}
    element = ET.SubElement(parent, name, kept)
    if lang:
        element.set(_LANG, lang)
    if text is not None:
        element.text = xml_text(text)
    return element


@dataclass(frozen=True)
class Identity:
    """Un nome su una rete: il dominio (``NetworkID``, ``DUNS``) e il valore."""

    domain: str
    value: str


@dataclass(frozen=True)
class Envelope:
    """Chi scrive, a chi e con quale segreto."""

    supplier: Identity
    customer: Identity
    secret: str = field(repr=False)
    #: La versione della DTD.
    version: str
    agent: str
    test: bool = False
    #: Il sistema del cliente, dove ne ha più d'uno (dominio ``SystemID``).
    system: str = ""

    def for_system(self, system: str) -> Envelope:
        """La stessa busta per uno dei sistemi del cliente. Vuoto vale per tutti."""
        return replace(self, system=system)

    def sealed(self, content: ET.Element, *, payload_id: str, timestamp: str, dtd: str = "InvoiceDetail") -> bytes:
        """Il messaggio pronto da mandare, con ``content`` dentro ``Request``."""
        root = ET.Element("cXML", {"version": self.version, "payloadID": payload_id, "timestamp": timestamp,
                                   _LANG: "en-US"})
        header = child(root, "Header")
        self._credential(child(header, "From"), self.supplier)
        receiver = child(header, "To")
        self._credential(receiver, self.customer)
        if self.system:
            self._credential(receiver, Identity("SystemID", self.system))
        sender = child(header, "Sender")
        child(self._credential(sender, self.supplier), "SharedSecret", self.secret)
        child(sender, "UserAgent", self.agent)
        child(root, "Request", deploymentMode="test" if self.test else "production").append(content)
        return written(root, self.version, dtd)

    @staticmethod
    def _credential(parent: ET.Element, identity: Identity) -> ET.Element:
        credential = child(parent, "Credential", domain=identity.domain)
        child(credential, "Identity", identity.value)
        return credential


def message_id(content: ET.Element, *scope: str) -> str:
    """Il ``payloadID`` di un messaggio. Dipende da ciò che porta: lo stesso documento ha lo stesso,
    uno corretto un altro."""
    whole = "\n".join((*scope, ET.tostring(content, encoding="unicode")))
    return f"{hashlib.sha256(whole.encode('utf-8')).hexdigest()[:32]}@einvoice"


def written(root: ET.Element, version: str, dtd: str) -> bytes:
    """Il file, con la dichiarazione della DTD."""
    ET.indent(root)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<!DOCTYPE cXML SYSTEM "http://xml.cXML.org/schemas/cXML/{version}/{dtd}.dtd">\n'
            f"{ET.tostring(root, encoding='unicode')}\n").encode()


def without_secret(content: bytes) -> bytes:
    """Il messaggio da mostrare o da conservare: resta valido, e il segreto non c'è."""
    return _SECRET.sub(b"", content)


# ── leggere ────────────────────────────────────────────────────────────


def read_cxml(content: bytes) -> ET.Element | None:
    """Il messaggio, o ``None`` se è altro. La DTD che dichiara non si scarica; un documento che ne porta
    una sua, o delle entità, non si legge."""
    head = _DOCTYPE.sub(b"", content[:_HEAD].lstrip(), count=1)
    try:
        root = parse_untrusted(head + content[_HEAD:])
    except ET.ParseError:
        return None
    return root if root.tag == "cXML" else None


@dataclass(frozen=True)
class Answer:
    """La risposta a un messaggio."""

    #: ``Status``: il codice, la parola che lo accompagna, ciò che c'è scritto dentro.
    code: str
    text: str
    said: str
    #: Quando è stata scritta. La coda di SAP la vuole nella richiesta seguente.
    timestamp: str
    response: ET.Element = field(repr=False)

    @property
    def message(self) -> str:
        return ": ".join(dict.fromkeys(filter(None, (self.text, self.said))))

    @property
    def facts(self) -> dict[str, Any]:
        """Ciò che resta nel risultato, in ``raw``."""
        return {"code": self.code, "text": self.text, "said": self.said, "timestamp": self.timestamp}


def answer_in(content: bytes) -> Answer | None:
    """La risposta, o ``None`` se non è un cXML con uno ``Status``."""
    root = read_cxml(content)
    response = root.find("Response") if root is not None else None
    status = response.find("Status") if response is not None else None
    if root is None or response is None or status is None or not status.get("code"):
        return None
    return Answer(str(status.get("code")).strip(), (status.get("text") or "").strip(),
                  " ".join("".join(status.itertext()).split()), root.get("timestamp") or "", response)


def sent_secret(root: ET.Element) -> str:
    """Il segreto con cui si presenta chi ha mandato un messaggio."""
    return next((element.text or "" for element in root.iterfind("Header/Sender/Credential/SharedSecret")), "")


# ── i file che accompagnano un messaggio ───────────────────────────────


@dataclass(frozen=True)
class Part:
    """Un file accanto al messaggio. Il messaggio lo cita per ``content_id`` (``cid:…``)."""

    content_id: str
    filename: str
    mime: str
    content: bytes = field(repr=False)


def packed(document: bytes, parts: Iterable[Part], *, disposition: str) -> tuple[bytes, str]:
    """Il messaggio e i suoi file in un corpo solo (``multipart/related``), col suo ``Content-Type``.

    Le righe finiscono con CRLF, come vuole MIME: con altre Coupa risponde 500.
    """
    boundary = f"cxml-{hashlib.sha256(document).hexdigest()[:32]}"
    pieces = [(["Content-Type: text/xml; charset=UTF-8", "Content-ID: <payload.xml>"], document)]
    for part in parts:
        encoded = base64.encodebytes(part.content).replace(b"\n", b"\r\n")
        pieces.append(([f"Content-Type: {part.mime}",
                        f'Content-Disposition: {disposition}; filename="{part.filename}"',
                        "Content-Transfer-Encoding: base64", f"Content-ID: <{part.content_id}>"], encoded))
    body = b"".join(b"--" + boundary.encode() + b"\r\n" + "\r\n".join(headers).encode() + b"\r\n\r\n" + content
                    + b"\r\n" for headers, content in pieces)
    return (body + b"--" + boundary.encode() + b"--\r\n",
            f'multipart/related; boundary="{boundary}"; type="text/xml"; start="<payload.xml>"')


def parts_in(content: bytes, content_type: str) -> list[bytes]:
    """I pezzi di una risposta a più parti, o il corpo intero se è una sola."""
    if not content_type.strip().lower().startswith("multipart/"):
        return [content]
    whole = message_from_bytes(b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + content,
                               policy=policy.compat32)
    found = (part.get_payload(decode=True) for part in whole.walk() if not part.is_multipart())
    return [piece for piece in found if isinstance(piece, bytes)]
