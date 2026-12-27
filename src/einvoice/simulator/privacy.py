"""Cosa non deve restare scritto: le credenziali e i dati delle persone.

Due regole diverse, perché servono a due momenti diversi:

* :func:`clean_headers` e :func:`clean_body` tolgono i **segreti** prima che uno
  scambio entri nel registro, anche solo in memoria;
* :class:`Anonymizer` toglie i **dati personali** quando il registro si salva.
  Non cerca i nomi dei campi pericolosi, che ogni fornitore chiama a modo suo:
  tiene ciò che riconosce come termine tecnico e sostituisce tutto il resto.
"""
from __future__ import annotations

import email
import email.policy
import json
import re
from collections.abc import Collection, Mapping
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode
from xml.etree import ElementTree as ET

from .._xml import parse_untrusted
from .ids import is_simulated_id, token_expiry, without_names
from .model import decode_base64

__all__ = ["MASK", "is_secret", "clean_headers", "clean_body", "Anonymizer"]

MASK = "***"

_SECRET_NAME = re.compile(
    r"pass(?:word|wd)?$|secret|token|api[_-]?key|credential|authorization|^auth$|x-auth|cookie"
    r"|signature|encryptedsymmetrickey|initializationvector|[_-]key$|^key$", re.IGNORECASE)
#: Nomi che contengono «token» e non portano un segreto.
_NOT_SECRET = frozenset({"token_type", "tokentype"})

#: Un campo di un modulo ``multipart`` e il suo valore; un elemento XML con un testo.
_FORM_FIELD = re.compile(rb'(\bname="([^"]*)"(?!; filename)[^\r\n]*(?:\r\n[^\r\n]+)*\r\n\r\n)(.*?)(?=\r\n--)',
                         re.DOTALL)
_XML_TEXT = re.compile(rb"(<(?:[\w.\-]+:)?([\w.\-]+)(?:\s[^<>]*)?>)([^<]+)(?=</)")
_XML_SECRET = re.compile(r"pass(?:word|wd)?$|secret|token|api[_-]?key", re.IGNORECASE)

#: Campi il cui testo è un termine del protocollo.
_TECHNICAL = frozenset({
    "accept", "codigoerrorregistro", "content-type", "criteria", "descripcionerrorregistro",
    "doctype", "documenttype", "documenttypeid", "ei_status",
    "errore", "error", "error_description", "errorcode", "errordescription", "esito",
    "estadoenvio", "estadoregistro", "estadoregistroduplicado", "event", "exceptioncode",
    "exceptiondescription", "faultcode", "faultstring", "grant_type", "kind", "marking", "message",
    "messaggio", "mime-version", "notificationtype", "notifytype", "processid", "retry-after",
    "schemaversion", "sdistatus", "soapaction", "stato", "status", "statusdescription",
    "systemcode", "tiempoesperaenvio", "tipo", "tipooperacion", "token_type", "type", "usage",
    "x-ricevuta", "x-tiporicevuta", "x-trasporto"})
#: L'impronta e la firma di un messaggio firmato: cambiano con ogni identificativo che coprono.
_SIGNED = frozenset({"digestvalue", "signaturevalue"})
#: Campi che parlano dell'errore solo dentro un errore o uno stato: altrove la
#: descrizione è quella di una riga, o il nome del cliente.
_IN_AN_ERROR = frozenset({"code", "codice", "description", "descrizione", "suggerimento"})
_ERROR = re.compile(r"err|fault|exception|status", re.IGNORECASE)
#: Testi che non dicono niente di nessuno: numeri corti, date, sigle.
_SAFE_TEXT = re.compile(
    r"^(?:\d{1,4}|\d{4}-\d{2}-\d{2}(?:T[\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)?|\d{2}-\d{2}-\d{4}"
    r"|[A-Z]{1,3}|[A-Z]{2}\d{2}|true|false)$")
#: Dentro un messaggio: ciò che è citato e ciò che sembra una partita IVA.
_QUOTED = re.compile(r"«[^»]*»")
_LONG_CODE = re.compile(r"\b(?=[A-Za-z]*\d)[A-Za-z0-9]{8,}\b")
_KSEF_NUMBER = re.compile(r"^\d{10}(?=-\d{8}-)")
_MESSAGE_ID = re.compile(r"<[^<>\s@]+@[^<>\s@]+>")
#: Una domanda o un percorso di OData su un identificativo: ``InvoiceID eq guid'…'``, ``SalesInvoices(guid'…')``.
_ODATA_KEY = re.compile(r"(\w+(?: eq |\()guid')([^']+)('\)?)")
#: Un numero JSON da otto cifre in su può essere un codice fiscale o un telefono.
_LONG_NUMBER = 10 ** 7
#: I pezzi di un percorso che sono parole dell'API.
_PATH_WORD = re.compile(r"[A-Za-z_\-]*|v?\d{1,2}(?:\.\d)?|rev\d")


def is_secret(name: str) -> bool:
    """Se un campo o un'intestazione con questo nome porta un segreto."""
    return name.lower() not in _NOT_SECRET and _SECRET_NAME.search(name) is not None


def _masked(value: Any, name: str = "") -> Any:
    """``value`` senza segreti. Un token del simulatore si copre anche dove il
    nome del campo non lo dice: c'è chi lo mette in ``Data``."""
    if isinstance(value, dict):
        return {key: _masked(inner, str(key)) for key, inner in value.items()}
    if isinstance(value, list):
        return [_masked(inner, name) for inner in value]
    secret = is_secret(name) or (isinstance(value, str) and token_expiry(value) is not None)
    return MASK if value and secret else value


def clean_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {name.lower(): MASK if is_secret(name) else value for name, value in headers.items()}


def clean_body(body: bytes, content_type: str) -> bytes:
    """Il corpo senza i valori dei campi segreti."""
    kind = content_type.lower()
    if "json" in kind:
        try:
            return json.dumps(_masked(json.loads(body)), ensure_ascii=False).encode("utf-8")
        except ValueError:
            return body
    if "x-www-form-urlencoded" in kind:
        pairs = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
        return urlencode([(k, MASK if v and is_secret(k) else v) for k, v in pairs],
                         safe="*").encode("ascii")
    if "multipart/form-data" in kind:
        return _FORM_FIELD.sub(lambda m: _hidden(m, _SECRET_NAME), body)
    # In un ``multipart/related`` il messaggio è un XML coi suoi allegati accanto: cXML ci tiene lo SharedSecret.
    if "xml" in kind and ("multipart" not in kind or "multipart/related" in kind):
        return _XML_TEXT.sub(lambda m: _hidden(m, _XML_SECRET), body)
    return body


def _hidden(found: re.Match[bytes], secret: re.Pattern[str]) -> bytes:
    """Un campo col valore coperto, se il suo nome è quello di un segreto."""
    if secret.search(found[2].decode("utf-8", "replace")) is None:
        return found[0]
    return found[1] + MASK.encode("ascii")


class Anonymizer:
    """Sostituisce i testi personali con un numero.

    Lo stesso testo riceve sempre lo stesso numero: si vede ancora che il nome
    mandato è quello restituito, senza vedere il nome.
    """

    def __init__(self, seen: dict[str, int] | None = None) -> None:
        self._seen: dict[str, int] = {} if seen is None else seen

    def text(self, value: str, name: str = "", holder: str = "") -> str:
        """``value`` senza dati personali. ``name`` è il campo che lo porta, ``holder``
        quello che contiene il campo."""
        if not value or value == MASK or _SAFE_TEXT.match(value):
            return value
        if is_simulated_id(value):
            return _KSEF_NUMBER.sub("«NIP»", without_names(value))
        keyed = _ODATA_KEY.fullmatch(value)
        if keyed is not None and is_simulated_id(keyed[2]):
            return f"{keyed[1]}{without_names(keyed[2])}{keyed[3]}"
        if value.startswith("cid:"):  # il nome di una parte, scelto a caso ogni volta
            return "cid:…"
        if name.lower() in _SIGNED:
            return "«firma»"
        if name.lower() in _TECHNICAL or (name.lower() in _IN_AN_ERROR and _ERROR.search(holder)):
            return _LONG_CODE.sub(
                lambda m: m[0] if is_simulated_id(m[0]) else "…", _QUOTED.sub("«…»", value))
        content = decode_base64(value) if len(value) > 200 else None
        if content is not None:
            return f"«file: {len(content)} byte»"
        number = self._seen.setdefault(value, len(self._seen) + 1)
        if _MESSAGE_ID.fullmatch(value):  # la lunghezza cambia a ogni invio
            return f"«messaggio {number}»"
        return f"«testo {number}, {len(value)} caratteri»"

    def tree(self, value: Any, name: str = "", holder: str = "") -> Any:
        """Dati JSON: le chiavi, i numeri e i vero/falso restano."""
        if isinstance(value, dict):
            return {k: self.tree(v, str(k), name) for k, v in value.items()}
        if isinstance(value, list):
            return [self.tree(v, name, holder) for v in value]
        if isinstance(value, int) and abs(value) >= _LONG_NUMBER:
            told = self.text(str(value), name, holder)
            return value if told == str(value) else told
        return self.text(value, name, holder) if isinstance(value, str) else value

    def path(self, path: str, private: Collection[str] = ()) -> str:
        """Le parole dell'API restano; ``private`` sono i pezzi che non lo sono,
        anche se lo sembrano (il nome dell'azienda di chi chiama)."""
        parts = []
        for part in path.split("/"):
            plain = unquote(part)
            known = plain not in private and _PATH_WORD.fullmatch(plain)
            parts.append(part if known else self.text(plain))
        return "/".join(parts)

    def body(self, body: bytes, content_type: str) -> Any:
        """Un corpo qualunque, nella forma più leggibile che resta anonima."""
        kind = content_type.lower()
        if not body:
            return None
        if "json" in kind:
            try:
                return self.tree(json.loads(body))
            except ValueError:
                return f"«file: {len(body)} byte»"
        if "x-www-form-urlencoded" in kind:
            return self.tree(dict(parse_qsl(body.decode("utf-8", "replace"))))
        if kind.startswith("multipart/"):
            return self._parts(body, content_type)
        if kind.startswith("message/"):
            return self._mail(body)
        if "xml" in kind or "html" in kind:
            return self._markup(body)
        return f"«file: {len(body)} byte»"

    def _markup(self, body: bytes) -> str:
        """XML: gli elementi restano, testi e attributi seguono le regole di sempre."""
        try:
            root = parse_untrusted(body)
        except (ET.ParseError, ValueError):
            return f"«file: {len(body)} byte»"
        self._element(root, "")
        for holder in root.iter():
            for element in holder:
                self._element(element, holder.tag.rsplit("}", 1)[-1])
        return ET.tostring(root, encoding="unicode")

    def _element(self, element: ET.Element, holder: str) -> None:
        text = (element.text or "").strip()
        element.text = self.text(text, element.tag.rsplit("}", 1)[-1], holder) or None
        element.tail = None
        for key, value in element.attrib.items():
            element.set(key, self.text(value, key.rsplit("}", 1)[-1]))

    def _mail(self, body: bytes) -> dict[str, Any]:
        """Un messaggio di posta: le intestazioni, poi gli allegati uno per uno."""
        message = email.message_from_bytes(body, policy=email.policy.default)
        parts = []
        for part in message.walk():
            content = part.get_payload(decode=True)
            if isinstance(content, bytes):
                name = part.get_filename()
                parts.append({"type": part.get_content_type(), "name": self.text(name or ""),
                              "content": self.body(content, part.get_content_type())})
        return {"headers": {name.lower(): self.text(str(value), name)
                            for name, value in message.items()}, "parts": parts}

    def _parts(self, body: bytes, content_type: str) -> list[Any]:
        """Un messaggio MTOM: la busta si legge, gli allegati si pesano. Un modulo: un
        campo dopo l'altro."""
        message = email.message_from_bytes(
            b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body,
            policy=email.policy.HTTP)
        parts: list[Any] = []
        for part in message.walk():
            content = part.get_payload(decode=True)
            if not isinstance(content, bytes):
                continue
            field, kind = part.get_param("name", header="content-disposition"), part.get_content_type()
            if field is not None:
                parts.append(self._field(str(field), part.get_filename(), kind, content))
            else:
                parts.append(self._markup(content) if kind == "application/xop+xml"
                             else f"«file: {len(content)} byte»")
        return parts

    def _field(self, name: str, filename: str | None, kind: str, content: bytes) -> dict[str, Any]:
        if filename is not None:
            return {"name": name, "filename": self.text(filename), "type": kind,
                    "content": f"«file: {len(content)} byte»"}
        value = self.body(content, kind) if "json" in kind else self.text(
            content.decode("utf-8", "replace"), name)
        return {"name": name, "content": value}
