"""La busta di Sovos dalla parte di chi la riceve: si apre e si controlla.

Le regole sono quelle delle pagine ``create-a-document`` di Germania, Francia (anche
``lifecycle-status-body``) e Italia, sotto
https://docs.sovos.com/en/e-invoicing/compliance-network-implementation-guide/, lette il 2026-12-26. Si
rileggono apposta senza il codice che scrive la busta: un suo errore deve farsi vedere.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime

from ..._xml import parse_untrusted
from ..model import decode_base64
from ..network import standard_of
from ._french_lifecycle import Answer, answer_in, is_lifecycle

__all__ = ["Opened", "carries_answer", "opened"]

_SBD = "{http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader}"
_SVS = "{http://www.sovos.com/namespaces/sovosDocument}"
_ENC = "{http://www.sovos.com/namespaces/base64Document}"
_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_INVOICE, _CREDIT_NOTE = (f"{_UBL}Invoice-2", "2.1", "Invoice"), (f"{_UBL}CreditNote-2", "2.1", "CreditNote")
_FATTURAPA = ("https://www.fatturapa.gov.it/it/norme-e-regole/documentazione-fattura-elettronica/formato-fatturapa/",
              "1.2.3", "FatturaPA")

#: ``Standard``, ``TypeVersion`` e ``Type`` che ogni paese ammette.
_IDENTIFIED = {"DE": (_INVOICE, _CREDIT_NOTE), "FR": (_INVOICE,), "IT": (_FATTURAPA,)}
#: Gli ambiti col valore già scritto nella pagina di quel paese.
_USUAL = {"ProcessType": ("Outbound",), "BusinessProcess": ("Default",)}
_FIXED: dict[str, dict[str, tuple[str, ...]]] = {
    "DE": {**_USUAL, "BusinessCategory": ("B2B",)},
    "FR": {**_USUAL, "BusinessCategory": ("B2B",)},
    "IT": {**_USUAL, "BusinessCategory": ("B2B", "B2G"), "Mapping.OutputSchema": ("FatturaPA",), "Version": ("1.2.3",),
           "MetaSchema": ("",), "SubSchema": ("",), "Mapping.TransformDocument": ("LEGAL-TO-SCI_INVOICE",)},
}
_SCHEMA = "Mapping.InputSchema"
#: Il suo valore → il formato del file.
_SCHEMAS = {
    "DE": {"ALL-PEPPOLBISUBL-3.0-INVOICE-1.0": "ubl", "DE-CIUS-UBL-INVOICE-1.0": "ubl",
           "DE-CIUS-CII-INVOICE-1.0": "cii"},
    "FR": {"FR-CIUSUBL-1.0-INVOICE-1.0": "ubl", "FR-CIUSUBLEXTENDED-1.0-INVOICE-1.0": "ubl",
           "FR-CIUSCII-1.0-INVOICE-1.0": "cii", "FR-CIUSCIIEXTENDED-1.0-INVOICE-1.0": "cii"},
}
#: Il numero dell'azienda in ``Sender`` e in ``CompanyCode``, e quello di chi compra.
_COMPANY = {"DE": r"\S+", "FR": r"\d{9}", "IT": r"\d{11}"}
_BUYER = {"DE": r"\S*", "FR": r"\d{9}(_\S+)?", "IT": r"\S+"}


@dataclass(frozen=True)
class Opened:
    """Ciò che dice una busta, e il documento che c'era dentro."""

    country: str
    company: str
    #: Come il gestionale chiama il documento, e come si chiama lui.
    reference: str
    system: str
    document: bytes
    #: Per una pubblica amministrazione (Italia).
    public: bool = False
    #: Lo stato di una fattura, se la busta porta quello (Francia).
    answer: Answer | None = None


def opened(content: bytes) -> Opened:
    """La busta letta e controllata.

    :raises ValueError: manca qualcosa, o c'è un valore che la pagina del paese non ammette.
    """
    try:
        root = parse_untrusted(content)
    except (ET.ParseError, ValueError) as exc:
        raise ValueError("data: non è XML") from exc
    header = root.find(f"{_SBD}StandardBusinessDocumentHeader")
    if root.tag != f"{_SBD}StandardBusinessDocument" or header is None:
        raise ValueError("data: non è uno StandardBusinessDocument con la sua intestazione")
    if _text(header.find(f"{_SBD}HeaderVersion")) != "1.0":
        raise ValueError("HeaderVersion: serve 1.0")
    scopes = _scopes(header)
    country = scopes.get("Country", "")
    if country not in _IDENTIFIED:
        raise ValueError("Scope Country: il simulatore conosce DE, FR e IT")
    _parties(header, country, scopes)
    _identification(header, country)
    for name, admitted in _FIXED[country].items():
        if scopes.get(name) not in admitted:
            raise ValueError(f"Scope {name}: manca, o non è fra i valori ammessi per {country}")
    for name in ("SenderDocumentId", "SenderSystemId"):
        if not scopes.get(name):
            raise ValueError(f"Scope {name}: manca")
    content, answer = _embedded(root), None
    if country == "FR" and is_lifecycle(content):
        if _SCHEMA in scopes:
            raise ValueError(f"Scope {_SCHEMA}: lo stato di una fattura non lo porta")
        answer = answer_in(content)
    else:
        _check_format(content, country, scopes)
    return Opened(country, scopes["CompanyCode"], scopes["SenderDocumentId"], scopes["SenderSystemId"], content,
                  scopes["BusinessCategory"] == "B2G", answer)


def carries_answer(content: bytes) -> bool:
    """La busta porta lo stato di una fattura, giusto o sbagliato che sia."""
    try:
        return is_lifecycle(_embedded(parse_untrusted(content)))
    except (ET.ParseError, ValueError):
        return False


def _text(element: ET.Element | None) -> str:
    return (element.text or "").strip() if element is not None else ""


def _scopes(header: ET.Element) -> dict[str, str]:
    """Il valore di ogni ambito: sta in ``Identifier``, e per la Francia in ``InstanceIdentifier``. Il processo è
    il nome di un servizio."""
    scopes = {_text(one.find(f"{_SBD}Type")): one for one in header.iterfind(f"{_SBD}BusinessScope/{_SBD}Scope")}
    country = scopes.get("Country")
    french = country is not None and _text(country.find(f"{_SBD}InstanceIdentifier")) == "FR"
    usual = f"{_SBD}InstanceIdentifier" if french else f"{_SBD}Identifier"
    process = f"{_SBD}BusinessService/{_SBD}BusinessServiceName"
    return {name: _text(one.find(process if name == "BusinessProcess" else usual)) for name, one in scopes.items()}


def _parties(header: ET.Element, country: str, scopes: dict[str, str]) -> None:
    """:raises ValueError: chi manda non è l'azienda, o un numero non ha la forma del paese."""
    numbers = {}
    for side, shape in (("Sender", _COMPANY[country]), ("Receiver", _BUYER[country])):
        found = header.find(f"{_SBD}{side}/{_SBD}Identifier")
        if found is None or found.get("Authority") != country:
            raise ValueError(f"{side}/Identifier: manca, o Authority non è {country}")
        numbers[side] = _text(found)
        if re.fullmatch(shape, numbers[side]) is None:
            raise ValueError(f"{side}/Identifier: non ha la forma di un numero per {country}")
    if scopes.get("CompanyCode") != numbers["Sender"]:
        raise ValueError("Scope CompanyCode: non è il numero di Sender")


def _identification(header: ET.Element, country: str) -> None:
    """:raises ValueError: il tipo di documento non è fra quelli del paese, o la data non si legge."""
    about = header.find(f"{_SBD}DocumentIdentification")
    read = {name: _text(about.find(f"{_SBD}{name}")) if about is not None else "" for name in (
        "Standard", "TypeVersion", "Type", "InstanceIdentifier", "CreationDateAndTime")}
    if (read["Standard"], read["TypeVersion"], read["Type"]) not in _IDENTIFIED[country]:
        raise ValueError(f"DocumentIdentification: Standard, TypeVersion e Type non sono quelli per {country}")
    if country == "FR" and not read["InstanceIdentifier"]:
        raise ValueError("DocumentIdentification/InstanceIdentifier: manca")
    try:
        zoned = datetime.fromisoformat(read["CreationDateAndTime"]).tzinfo is not None
    except ValueError:
        zoned = False
    if not zoned:
        raise ValueError("DocumentIdentification/CreationDateAndTime: serve un istante col fuso")


def _embedded(root: ET.Element) -> bytes:
    """:raises ValueError: il documento non c'è."""
    embedded = root.find(f"{_SVS}SovosDocument/{_SVS}SovosLegalDocument/{_ENC}Base64Document/{_ENC}EmbeddedDocument")
    content = decode_base64(_text(embedded))
    if embedded is None or not content or embedded.get("mimeCode") != "application/xml":
        raise ValueError("EmbeddedDocument: manca, o non è un XML in Base64")
    return content


def _check_format(content: bytes, country: str, scopes: dict[str, str]) -> None:
    """:raises ValueError: il documento non è del formato che la busta dichiara."""
    wanted = "fatturapa" if country == "IT" else _SCHEMAS[country].get(scopes.get(_SCHEMA, ""))
    if wanted is None:
        raise ValueError(f"Scope {_SCHEMA}: manca, o non è un formato per {country}")
    if standard_of(content) != wanted:
        raise ValueError("EmbeddedDocument: il documento non è del formato dichiarato")
