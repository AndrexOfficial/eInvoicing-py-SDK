"""La busta di Peppol attorno a un documento UBL: lo Standard Business Document Header.

Un access point che riceve il documento già indirizzato lo vuole in una busta: chi lo manda,
a chi, di che tipo è, con quale processo. La rete lo instrada da lì, senza aprirlo. Tutto si
legge nel documento, perché la busta deve dire le stesse cose::

    from ._sbdh import enveloped

    content = enveloped(rendered.content, instance_id=self._idempotency_key(rendered), at=self._now())

Chi vuole gli stessi dati altrove (i parametri di una richiesta, i campi di un JSON) li
prende da :func:`envelope_of`, che non scrive niente::

    envelope = envelope_of(rendered.content)
    envelope.receiver, envelope.document_type, envelope.process

Le regole vengono da «Peppol Business Message Envelope (SBDH)» 2.0.2 e dalla «Policy for use
of Identifiers» 4.4.0 (https://docs.peppol.eu/edelivery/), e da quelle che confrontano la
busta col documento, BR-SBDH-1…4
(https://docs.peppol.eu/poacc/billing/3.0/rules/sbdh-peppol/). Lette il 2026-12-26.

Per ciò che arriva non serve niente: :func:`einvoice.transport.inbound.invoices_in` apre già
questa busta. Dove l'elenco di un fornitore porta tutto ciò che passa dalla rete, anche ordini
e conferme, :func:`is_invoice_type` dice dal tipo di documento quali sono fatture.
"""
from __future__ import annotations

import codecs
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from xml.parsers import expat

from ..._xml import read_root, serialize
from ...errors import ValidationError

__all__ = ["NAMESPACE", "PARTICIPANT_SCHEME", "PROCESS_SCHEME", "Envelope", "envelope_of", "enveloped",
           "is_invoice_type"]

NAMESPACE = "http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader"
#: POLICY 5 e 24: i soli schemi per i partecipanti e per i processi.
PARTICIPANT_SCHEME = "iso6523-actorid-upis"
PROCESS_SCHEME = "cenbii-procid-ubl"

_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_CBC = f"{{{_UBL}CommonBasicComponents-2}}"
_CAC = f"{{{_UBL}CommonAggregateComponents-2}}"
_DOCUMENTS = {f"{{{_UBL}{kind}-2}}{kind}": kind for kind in ("Invoice", "CreditNote")}
#: La versione di UBL nei tipi di fattura dell'elenco di Peppol (Document types 9.8).
_UBL_VERSION = "2.1"
#: POLICY 1 e 6: quattro cifre, poi l'identificativo.
_PARTICIPANT = re.compile(r"\d{4}:[A-Za-z0-9._~-]{1,130}")
_COUNTRY = re.compile(r"[A-Z0-9]{2}")
_DECLARED = re.compile(rb"\s*<\?xml[^>]*?\sencoding\s*=\s*[\"']([A-Za-z0-9._-]+)")
#: Le fatture dell'elenco «Document types» 9.8, anche quelle che il pacchetto non sa leggere:
#: UBL e CII, i PDF ibridi, EDIFACT, X12 e i formati concordati fra le parti.
_INVOICES = re.compile(r"::(?:Invoice|CreditNote|SelfBilledCreditNote|CrossIndustryInvoice)##"
                       r"|:pdf\+xml##.*factur-x|:edifact:INVOIC#|:x12:810#|:bilateral##eb2b:invoice:", re.IGNORECASE)
_SELLER, _BUYER = "AccountingSupplierParty", "AccountingCustomerParty"
_WHOSE = {_SELLER: "del venditore", _BUYER: "del cliente"}
_END = b"</StandardBusinessDocument>"


@dataclass(frozen=True)
class Envelope:
    """Ciò che la rete sa di un documento senza aprirlo."""

    #: I due partecipanti, ``schema:identificativo`` (``0211:IT01234567897``).
    sender: str
    receiver: str
    #: Il paese di chi manda (ISO 3166-1, due caratteri).
    country: str
    #: ``Invoice`` o ``CreditNote``.
    kind: str
    #: Le regole che il documento segue (``cbc:CustomizationID``).
    customization: str
    #: Il processo (``cbc:ProfileID``).
    process: str

    @property
    def standard(self) -> str:
        """Lo spazio dei nomi della radice."""
        return f"{_UBL}{self.kind}-2"

    @property
    def document_type(self) -> str:
        """L'identificativo del tipo di documento (POLICY 20)."""
        return f"{self.standard}::{self.kind}##{self.customization}::{_UBL_VERSION}"

    @property
    def document_scheme(self) -> str:
        """Lo schema di :attr:`document_type`. Nell'elenco di Peppol i documenti PINT ne hanno
        uno loro."""
        return "peppol-doctype-wildcard" if self.customization.startswith("urn:peppol:pint:") else "busdox-docid-qns"


def envelope_of(content: bytes) -> Envelope:
    """I dati della busta di un documento UBL.

    :raises ValidationError: non è una fattura UBL, o gli manca ciò che serve a consegnarla.
    """
    root = read_root(content)
    kind = _DOCUMENTS.get(root.tag)
    if kind is None:
        raise ValidationError("Peppol: la busta va attorno a una fattura o a una nota di credito UBL, e questo "
                              "file è altro. Scriverlo col renderer «ubl».")
    customization = _told(root, "CustomizationID", "le regole seguite")
    # BR-SBDH-3 e 4: un'autofattura la manda il cliente al venditore.
    sender, receiver = (_BUYER, _SELLER) if ":selfbilling" in customization else (_SELLER, _BUYER)
    return Envelope(
        sender=_participant(root, sender), receiver=_participant(root, receiver), country=_country(root, sender),
        kind=kind, customization=customization, process=_told(root, "ProfileID", "il processo"))


def enveloped(content: bytes, *, instance_id: str, at: datetime, mls_type: str = "") -> bytes:
    """Il documento nella sua busta, in UTF-8. Del documento non cambia un carattere. Uno che la
    busta l'ha già resta com'è: l'ha scritta chi chiama.

    :param instance_id: l'identificativo della busta, unico al mondo: un UUID. Lo stesso
        documento mandato di nuovo porta lo stesso.
    :param at: quando la busta è scritta.
    :param mls_type: quali conferme si chiedono a chi riceve (Message Level Status):
        ``ALWAYS_SEND`` o ``FAILURE_ONLY``. Vuoto, vale la regola della rete.
    :raises ValidationError: come :func:`envelope_of`.
    """
    if read_root(content).tag == f"{{{NAMESPACE}}}StandardBusinessDocument":
        return content
    header = serialize(_header(envelope_of(content), instance_id, at, mls_type), {"": NAMESPACE})
    before, _, after = header.rpartition(_END)
    return before + _body(content).rstrip() + b"\n" + _END + after


def is_invoice_type(document_type: str) -> bool:
    """Un tipo di documento di Peppol è quello di una fattura o di una nota di credito."""
    return _INVOICES.search(document_type) is not None


# ── leggere il documento ───────────────────────────────────────────────


def _told(root: ET.Element, name: str, what: str) -> str:
    value = (root.findtext(f"{_CBC}{name}") or "").strip()
    if not value or any(character.isspace() for character in value):
        raise ValidationError(f"Peppol: nel documento manca {what} (cbc:{name}).")
    return value


def _participant(root: ET.Element, role: str) -> str:
    """Il recapito di una parte, come lo scrive il documento (BR-SBDH-1 e 2)."""
    endpoint = root.find(f"{_CAC}{role}/{_CAC}Party/{_CBC}EndpointID")
    if endpoint is None or not (endpoint.text or "").strip():
        raise ValidationError(f"Peppol: manca il recapito elettronico {_WHOSE[role]}. Compilare endpoint_id ed "
                              "endpoint_scheme, o la sua partita IVA.")
    found = f"{endpoint.get('schemeID') or ''}:{(endpoint.text or '').strip()}"
    if _PARTICIPANT.fullmatch(found) is None:
        raise ValidationError(f"Peppol: il recapito elettronico {_WHOSE[role]} non è un partecipante della rete. "
                              "Servono uno schema di quattro cifre e un identificativo di lettere, cifre, punti, "
                              "trattini, «_» e «~».")
    return found


def _country(root: ET.Element, role: str) -> str:
    code = (root.findtext(f"{_CAC}{role}/{_CAC}Party/{_CAC}PostalAddress/{_CAC}Country/{_CBC}IdentificationCode")
            or "").strip()
    if _COUNTRY.fullmatch(code) is None:
        raise ValidationError(f"Peppol: manca il paese {_WHOSE[role]}, che la busta deve dire.")
    return code


def _body(content: bytes) -> bytes:
    """Il documento senza la sua dichiarazione XML, nella codifica della busta."""
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        written = content.decode("utf-16")
    else:
        plain = content.removeprefix(codecs.BOM_UTF8)
        declared = _DECLARED.match(plain)
        written = plain.decode(declared[1].decode("ascii") if declared else "utf-8")
    starts: list[int] = []
    scanner = expat.ParserCreate()

    def first(*_: object) -> None:
        starts.append(scanner.CurrentByteIndex)
        scanner.StartElementHandler = None

    scanner.StartElementHandler = first
    scanner.Parse(written, True)
    return written.encode("utf-8")[starts[0]:]


# ── scrivere la busta ──────────────────────────────────────────────────


def _header(envelope: Envelope, instance_id: str, at: datetime, mls_type: str) -> ET.Element:
    root = ET.Element("StandardBusinessDocument")
    header = ET.SubElement(root, "StandardBusinessDocumentHeader")
    _add(header, "HeaderVersion", "1.0")
    for side, participant in (("Sender", envelope.sender), ("Receiver", envelope.receiver)):
        _add(ET.SubElement(header, side), "Identifier", participant).set("Authority", PARTICIPANT_SCHEME)
    identification = ET.SubElement(header, "DocumentIdentification")
    for name, value in (("Standard", envelope.standard), ("TypeVersion", _UBL_VERSION),
                        ("InstanceIdentifier", instance_id), ("Type", envelope.kind),
                        ("CreationDateAndTime", at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))):
        _add(identification, name, value)
    scopes = [("DOCUMENTID", envelope.document_type, envelope.document_scheme),
              ("PROCESSID", envelope.process, PROCESS_SCHEME),
              ("COUNTRY_C1", envelope.country, "")]
    if mls_type:
        scopes.append(("MLS_TYPE", mls_type, ""))
    business = ET.SubElement(header, "BusinessScope")
    for kind, value, scheme in scopes:
        scope = ET.SubElement(business, "Scope")
        _add(scope, "Type", kind)
        _add(scope, "InstanceIdentifier", value)
        if scheme:
            _add(scope, "Identifier", scheme)
    return root


def _add(parent: ET.Element, name: str, value: str) -> ET.Element:
    child = ET.SubElement(parent, name)
    child.text = value
    return child
