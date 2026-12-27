"""Le buste SOAP 1.1 dalla parte di chi le riceve, con gli allegati MTOM.

Scritto senza usare le funzioni dell'adattatore: una busta sbagliata si vede
solo se chi la legge non fa lo stesso errore di chi l'ha scritta.
"""
from __future__ import annotations

import base64
import email
import email.policy
from collections.abc import Mapping
from urllib.parse import unquote
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from ..._xml import parse_untrusted
from ..model import SimResponse, xml_response

__all__ = ["read_payload", "envelope", "answer", "fault", "with_attachment", "soap_action"]

_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_XOP = "http://www.w3.org/2004/08/xop/include"


def soap_action(headers: Mapping[str, str]) -> str:
    """L'ultimo pezzo di ``SOAPAction``: il nome dell'operazione."""
    return headers.get("soapaction", "").strip().strip('"').rpartition("/")[2]


def _parts(body: bytes, content_type: str) -> tuple[bytes, dict[str, bytes]]:
    """La busta e gli allegati di un messaggio MTOM, per ``Content-ID``."""
    message = email.message_from_bytes(
        b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body,
        policy=email.policy.HTTP)
    start = str(message.get_param("start") or "").strip("<>")
    root, found = b"", {}
    for index, part in enumerate(message.iter_parts() if message.is_multipart() else ()):
        content = part.get_payload(decode=True)
        data = content if isinstance(content, bytes) else b""
        name = str(part.get("Content-ID") or "").strip().strip("<>")
        if name == start or (not start and index == 0):
            root = data
        else:
            found[name] = data
    return root, found


def read_payload(body: bytes, content_type: str) -> ElementTree.Element | None:
    """L'elemento dentro ``soap:Body``, con gli allegati rimessi al loro posto in
    base64; ``None`` se non è una busta che si legge."""
    attachments: dict[str, bytes] = {}
    if "multipart/related" in content_type.lower():
        body, attachments = _parts(body, content_type)
    try:
        root = parse_untrusted(body)
    except ElementTree.ParseError:
        return None
    found = root.find(f"{{{_SOAP}}}Body")
    if root.tag != f"{{{_SOAP}}}Envelope" or found is None or len(found) == 0:
        return None
    for holder in list(found.iter()):
        include = holder.find(f"{{{_XOP}}}Include")
        if include is None:
            continue
        data = attachments.get(unquote(include.get("href", "").removeprefix("cid:")))
        if data is None:
            return None
        holder.remove(include)
        holder.text = base64.b64encode(data).decode("ascii")
    return found[0]


def envelope(content: str) -> bytes:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<env:Envelope xmlns:env="{_SOAP}"><env:Header/><env:Body>{content}</env:Body>'
            "</env:Envelope>").encode()


def answer(content: str) -> SimResponse:
    return xml_response(envelope(content))


def fault(code: str, text: str) -> SimResponse:
    """Un ``Fault`` SOAP 1.1, che viaggia con HTTP 500. ``code``: ``Client`` o ``Server``."""
    return xml_response(envelope(
        f"<env:Fault><faultcode>env:{code}</faultcode><faultstring>{escape(text)}</faultstring>"
        "</env:Fault>"), 500)


def with_attachment(content: str, attachment: bytes, *, action: str,
                    seed: str) -> tuple[bytes, dict[str, str]]:
    """Una chiamata MTOM: ``content`` contiene ``{file}`` dove va l'allegato.

    ``seed`` rende ripetibili i nomi delle parti.
    """
    boundary, root, name = f"MIMEBoundary_{seed}", f"root.{seed}@simulator", f"file.{seed}@simulator"
    include = f'<xop:Include xmlns:xop="{_XOP}" href="cid:{name}"/>'
    head = (f"--{boundary}\r\nContent-Type: application/xop+xml; charset=UTF-8; type=\"text/xml\"\r\n"
            f"Content-Transfer-Encoding: 8bit\r\nContent-ID: <{root}>\r\n\r\n").encode()
    middle = (f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n"
              f"Content-Transfer-Encoding: binary\r\nContent-ID: <{name}>\r\n\r\n").encode()
    body = (head + envelope(content.replace("{file}", include)) + middle + attachment
            + f"\r\n--{boundary}--\r\n".encode())
    return body, {
        "Content-Type": f'multipart/related; type="application/xop+xml"; start="<{root}>"; '
                        f'start-info="text/xml"; boundary="{boundary}"',
        "SOAPAction": f'"{action}"', "MIME-Version": "1.0"}
