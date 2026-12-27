"""La busta di Peppol dalla parte di chi la riceve: si apre, si controlla, si scrive.

Le regole sono quelle di «Peppol Business Message Envelope (SBDH)» 2.0.2 e di BR-SBDH-1…4
(https://docs.peppol.eu/edelivery/ e
https://docs.peppol.eu/poacc/billing/3.0/rules/sbdh-peppol/, lette il 2026-12-26). Qui si
rileggono apposta senza il codice che scrive la busta: un suo errore deve farsi vedere.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from xml.sax.saxutils import escape

from ..._xml import parse_untrusted

__all__ = ["Opened", "described", "opened", "wrapped"]

_NS = "http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader"
_SH, _UBL = f"{{{_NS}}}", "urn:oasis:names:specification:ubl:schema:xsd:"
_CBC, _CAC = f"{{{_UBL}CommonBasicComponents-2}}", f"{{{_UBL}CommonAggregateComponents-2}}"
_ACTORS = "iso6523-actorid-upis"
_SCHEMES = {"DOCUMENTID": ("busdox-docid-qns", "peppol-doctype-wildcard"), "PROCESSID": ("cenbii-procid-ubl",)}
_CONFIRMATIONS = ("ALWAYS_SEND", "FAILURE_ONLY")
_PAYLOAD = re.compile(rb"</(?:[\w.-]+:)?StandardBusinessDocumentHeader\s*>(.*)"
                      rb"</(?:[\w.-]+:)?StandardBusinessDocument\s*>\s*$", re.DOTALL)
_DECLARATION = re.compile(rb"^(?:\xef\xbb\xbf)?\s*<\?xml[^>]*\?>\s*")


@dataclass(frozen=True)
class Opened:
    """Ciò che dice una busta, e il documento che c'era dentro."""

    #: ``schema:identificativo``.
    sender: str
    receiver: str
    document_type: str
    process: str
    #: L'identificativo della busta.
    instance_id: str = ""
    #: Quali conferme chiede chi manda.
    mls_type: str = ""
    document: bytes = b""
    #: Il paese di chi manda.
    country: str = ""


def described(document: bytes) -> Opened:
    """Mittente, destinatario, tipo e processo, come li dice un documento UBL.

    :raises ValueError: non è una fattura UBL.
    """
    root = parse_untrusted(document)
    namespace, _, kind = root.tag[1:].partition("}")
    if namespace not in (f"{_UBL}Invoice-2", f"{_UBL}CreditNote-2"):
        raise ValueError(f"il documento è «{kind or root.tag}», non una fattura UBL")
    rules = root.findtext(f"{_CBC}CustomizationID", "").strip()
    parties = [root.find(f"{_CAC}{role}/{_CAC}Party") for role in (
        "AccountingSupplierParty", "AccountingCustomerParty")]
    if ":selfbilling" in rules:  # BR-SBDH-3 e 4: la manda il cliente
        parties.reverse()
    country = parties[0].findtext(f"{_CAC}PostalAddress/{_CAC}Country/{_CBC}IdentificationCode", "") if (
        parties[0] is not None) else ""
    return Opened(_endpoint(parties[0]), _endpoint(parties[1]), f"{namespace}::{kind}##{rules}::2.1",
                  root.findtext(f"{_CBC}ProfileID", "").strip(), document=document, country=country.strip())


def _endpoint(party: ET.Element | None) -> str:
    found = party.find(f"{_CBC}EndpointID") if party is not None else None
    return "" if found is None else f"{found.get('schemeID', '')}:{(found.text or '').strip()}"


def opened(content: bytes) -> Opened:
    """La busta letta e confrontata col documento che porta.

    :raises ValueError: non è una busta, le manca qualcosa, o non dice ciò che dice il documento.
    """
    try:
        root = parse_untrusted(content)
    except ET.ParseError as exc:
        raise ValueError(f"il corpo non è XML: {exc}") from exc
    if root.tag != f"{_SH}StandardBusinessDocument":
        raise ValueError(f"serve uno StandardBusinessDocument, non «{root.tag.rpartition('}')[2]}»")
    header, inside = root.find(f"{_SH}StandardBusinessDocumentHeader"), _PAYLOAD.search(content)
    if header is None or inside is None or len(root) != 2:
        raise ValueError("la busta porta un'intestazione e un documento, e basta")
    if header.findtext(f"{_SH}HeaderVersion") != "1.0":
        raise ValueError("HeaderVersion deve essere 1.0")
    document = described(inside[1].strip())
    scopes = _scopes(header)
    said = Opened(_actor(header, "Sender"), _actor(header, "Receiver"), scopes["DOCUMENTID"], scopes["PROCESSID"],
                  _identified(header, document.document_type), scopes.get("MLS_TYPE", ""), document.document,
                  scopes["COUNTRY_C1"])
    for name in ("sender", "receiver", "document_type", "process"):
        if getattr(said, name) != getattr(document, name):
            raise ValueError(f"{name}: la busta non dice ciò che dice il documento")
    return said


def _actor(header: ET.Element, side: str) -> str:
    found = header.findall(f"{_SH}{side}/{_SH}Identifier")
    if len(found) != 1 or found[0].get("Authority") != _ACTORS or not re.fullmatch(
            r"\d{4}:\S+", found[0].text or ""):
        raise ValueError(f"{side}: serve un identificativo di {_ACTORS}")
    return found[0].text or ""


def _identified(header: ET.Element, document_type: str) -> str:
    """L'identificativo della busta, dopo aver guardato che cosa dice del documento."""
    told = {name: header.findtext(f"{_SH}DocumentIdentification/{_SH}{name}", "") for name in (
        "Standard", "TypeVersion", "InstanceIdentifier", "Type", "CreationDateAndTime")}
    standard, _, rest = document_type.partition("::")
    expected = {"Standard": standard, "TypeVersion": "2.1", "Type": rest.partition("##")[0]}
    wrong = [name for name, value in expected.items() if told[name] != value]
    if wrong or not told["InstanceIdentifier"]:
        raise ValueError(f"DocumentIdentification: {', '.join(wrong) or 'InstanceIdentifier'} manca o è un altro")
    if datetime.fromisoformat(told["CreationDateAndTime"]).tzinfo is None:
        raise ValueError("CreationDateAndTime vuole il fuso")
    return told["InstanceIdentifier"]


def _scopes(header: ET.Element) -> dict[str, str]:
    found = {}
    for scope in header.findall(f"{_SH}BusinessScope/{_SH}Scope"):
        kind, value = scope.findtext(f"{_SH}Type", ""), scope.findtext(f"{_SH}InstanceIdentifier", "")
        if kind in _SCHEMES and scope.findtext(f"{_SH}Identifier") not in _SCHEMES[kind]:
            raise ValueError(f"{kind}: serve Identifier {' o '.join(_SCHEMES[kind])}")
        found[kind] = value
    missing = [kind for kind in ("DOCUMENTID", "PROCESSID", "COUNTRY_C1") if not found.get(kind)]
    if missing:
        raise ValueError(f"BusinessScope: manca {', '.join(missing)}")
    if not re.fullmatch(r"[A-Z0-9]{2}", found["COUNTRY_C1"]):
        raise ValueError("COUNTRY_C1: servono due caratteri")
    if found.get("MLS_TYPE", _CONFIRMATIONS[0]) not in _CONFIRMATIONS:
        raise ValueError(f"MLS_TYPE: {' o '.join(_CONFIRMATIONS)}")
    return found


def wrapped(document: bytes, *, instance_id: str, at: datetime) -> bytes:
    """Un documento arrivato dalla rete, nella sua busta. Uno che non è UBL resta com'è."""
    try:
        told = described(document)
    except (ET.ParseError, ValueError):
        return document
    standard, _, rest = told.document_type.partition("::")
    values = (told.sender, told.receiver, standard, instance_id, rest.partition("##")[0],
              at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), told.document_type, told.process, told.country)
    return _ENVELOPE.format(*map(escape, values)).encode("utf-8").replace(
        b"<!-- document -->", _DECLARATION.sub(b"", document).strip())


_ENVELOPE = f"""<?xml version="1.0" encoding="UTF-8"?>
<sh:StandardBusinessDocument xmlns:sh="{_NS}">
  <sh:StandardBusinessDocumentHeader>
    <sh:HeaderVersion>1.0</sh:HeaderVersion>
    <sh:Sender><sh:Identifier Authority="{_ACTORS}">{{}}</sh:Identifier></sh:Sender>
    <sh:Receiver><sh:Identifier Authority="{_ACTORS}">{{}}</sh:Identifier></sh:Receiver>
    <sh:DocumentIdentification>
      <sh:Standard>{{}}</sh:Standard>
      <sh:TypeVersion>2.1</sh:TypeVersion>
      <sh:InstanceIdentifier>{{}}</sh:InstanceIdentifier>
      <sh:Type>{{}}</sh:Type>
      <sh:CreationDateAndTime>{{}}</sh:CreationDateAndTime>
    </sh:DocumentIdentification>
    <sh:BusinessScope>
      <sh:Scope>
        <sh:Type>DOCUMENTID</sh:Type>
        <sh:InstanceIdentifier>{{}}</sh:InstanceIdentifier>
        <sh:Identifier>busdox-docid-qns</sh:Identifier>
      </sh:Scope>
      <sh:Scope>
        <sh:Type>PROCESSID</sh:Type>
        <sh:InstanceIdentifier>{{}}</sh:InstanceIdentifier>
        <sh:Identifier>cenbii-procid-ubl</sh:Identifier>
      </sh:Scope>
      <sh:Scope><sh:Type>COUNTRY_C1</sh:Type><sh:InstanceIdentifier>{{}}</sh:InstanceIdentifier></sh:Scope>
    </sh:BusinessScope>
  </sh:StandardBusinessDocumentHeader>
  <!-- document -->
</sh:StandardBusinessDocument>
"""
