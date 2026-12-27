"""Le parole di Sovos: il codice di ogni passo della rete, e la risposta che lo racconta.

I codici sono quelli delle guide sotto
https://docs.sovos.com/en/e-invoicing/compliance-network-implementation-guide/, lette il 2026-12-26:
``germany/send-invoices``, ``france/france-application-response-and-status-codes`` e, per l'Italia,
``send-invoices`` e ``lifecycles-and-use-cases``. La forma della risposta è quella degli esempi di
``belgium/inbound-notifications-for-belgium`` e ``italy/italy-specific-codes``.

Un passo senza codice non produce una notifica: in Germania è così per tutto ciò che fa chi compra. La
risposta (``AP``, ``IP``…) che accompagna i codici francesi è nostra, salvo dove l'esempio la mostra (102 e
i rifiuti).
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from ..._xml import serialize
from ...mock.model import MockEvent

__all__ = ["PASSED_ON", "READY", "Step", "answered", "step_of"]

_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_PREFIXES = {"ar": f"{_UBL}ApplicationResponse-2", "cac": f"{_UBL}CommonAggregateComponents-2",
             "cbc": f"{_UBL}CommonBasicComponents-2", "ext": f"{_UBL}CommonExtensionComponents-2",
             "ad": "http://www.sovos.com/namespaces/additionalData"}
_GOVERNMENT, _CHECKS = "SCIGovtStatusCode", "SCIInternalValidationStatusCode"
_FINDING = re.compile(r"\[([\w-]+)\] ([^\[]+)")


@dataclass(frozen=True)
class Step:
    """Una notifica: il codice di Sovos, quello della risposta, e i motivi."""

    code: str
    response: str
    reason: str
    #: Elenco, codice e spiegazione degli altri blocchi.
    told: tuple[tuple[str, str, str], ...] = ()

    @property
    def action(self) -> tuple[str, str]:
        return ("NIN", "New invoice needed") if self.response == "RE" else ("NOA", "No action required")

    @property
    def authority(self) -> tuple[str, str] | None:
        """Il codice e il messaggio dell'autorità, per i metadati."""
        return next(((code, why) for listed, code, why in self.told if listed == _GOVERNMENT), None)


#: La fattura arrivata, pronta da scaricare.
READY = {"DE": Step("215", "AP", "Made available"),
         "FR": Step("215", "AP", "Mise à disposition", ((_GOVERNMENT, "203", "Mise à disposition"),)),
         "IT": Step("209", "AP", "Workflow completed")}

#: Francia: i passi dello stato che un'azienda dà a una fattura (``france/lifecycles/submit-lifecycle-statuses``).
PASSED_ON = (Step("102", "AB", "Sovos validation passed"), Step("104", "IP", "Document sent to the Tax Authority"))

#: Germania: la consegna passa da Peppol, e finisce all'access point di chi compra.
_GERMAN = {"C2": Step("102", "AB", "Validated by Sender Platform"), "AS4": Step("204", "IP", "Distributed")}
#: Non è arrivata a nessuno.
_FAILURES = frozenset({"MLR-RE", "SMP", "FAIL", "ERR"})
#: Francia: il passo della riforma → il codice di Sovos.
_FRENCH = {"200": ("102", "AB"), "201": ("204", "AB"), "202": ("214", "AB"), "203": ("215", "AP"), "204": ("216", "AB"),
           "205": ("203", "AP"), "206": ("217", "CA"), "207": ("218", "IP"), "208": ("219", "IP"), "209": ("206", "AB"),
           "210": ("405", "RE"), "211": ("213", "AP"), "212": ("220", "AP"), "213": ("401", "RE")}
#: Italia: la sigla della notifica di SdI → codice, risposta e nome della notifica.
_ITALIAN_ONES = {"T0": Step("105", "IP", "Tax authority is processing the document"),
                 "ERR": Step("503", "RE", "System or network errors")}
_ITALIAN = {"RC": ("209", "AP", "RicevutaConsegna"), "RC2": ("209", "AP", "RicevutaConsegna"),
            "NS": ("400", "RE", "NotificaScarto"), "MC": ("200", "AP", "NotificaMancataConsegna"),
            "AT": ("209", "AP", "AttestazioneTrasmissioneFattura"), "NE+": ("209", "AP", "NotificaEsito"),
            "NE-": ("405", "RE", "NotificaEsito"), "DT": ("203", "AP", "NotificaDecorrenzaTermini")}


def step_of(country: str, event: MockEvent) -> Step | None:
    """La notifica di un passo, o ``None`` se per quel passo Sovos non ne ha una."""
    if country == "IT":
        return _italian(event)
    if event.key in _FAILURES:
        return Step("401", "RE", "Rejected", _findings(_CHECKS, event.message))
    if country == "DE":
        return _GERMAN.get(event.key)
    code = _FRENCH.get(event.key)
    if code is None:
        return None
    checks = _findings(_CHECKS, event.message) if code[0] == "401" else ()
    return Step(*code, event.native_status, ((_GOVERNMENT, event.key, event.native_status), *checks))


def _italian(event: MockEvent) -> Step | None:
    notice = _ITALIAN.get(event.key)
    if notice is None:
        return _ITALIAN_ONES.get(event.key)
    code, response, name = notice
    errors = _findings(_GOVERNMENT, event.message) if event.key == "NS" else ()
    return Step(code, response, event.native_status, ((_GOVERNMENT, name, event.native_status), *errors))


def _findings(listed: str, message: str) -> tuple[tuple[str, str, str], ...]:
    """I motivi scritti in un messaggio, uno per codice: «[00200] File non conforme al formato»."""
    found = tuple((listed, code, why.strip()) for code, why in _FINDING.findall(message))
    return found or ((listed, "DocumentDataInvalid", message),)


def answered(step: Step, key: str, at: datetime, *, sdi_id: str = "",
             attachments: Iterable[tuple[str, str, str]] = ()) -> bytes:
    """La ``ApplicationResponse`` di una notifica.

    :param sdi_id: l'identificativo di SdI, che sta fra le estensioni.
    :param attachments: di ogni file il tipo, il nome e l'indirizzo.
    """
    root = ET.Element("ar:ApplicationResponse")
    if sdi_id:
        fields = _nested(root, "ext:UBLExtensions", "ext:UBLExtension", "ext:ExtensionContent", "ad:AdditionalData",
                         "ad:HeaderFields")
        _add(fields, "ad:Field", sdi_id, {"name": "SdiId"})
    _add(root, "cbc:ID", key)
    _add(root, "cbc:IssueDate", f"{at:%Y-%m-%d}")
    about = ET.SubElement(root, "cac:DocumentResponse")
    response = ET.SubElement(about, "cac:Response")
    _add(response, "cbc:ResponseCode", step.response, {"listID": "SCIResponseCode"})
    for listed, code, why in (("SCICloudStatusCode", step.code, step.reason), *step.told,
                              ("SCIStatusAction", *step.action)):
        status = ET.SubElement(response, "cac:Status")
        _add(status, "cbc:StatusReasonCode", code, {"listID": listed})
        _add(status, "cbc:StatusReason", why)
    for kind, name, link in attachments:
        reference = ET.SubElement(about, "cac:DocumentReference")
        _add(reference, "cbc:DocumentTypeCode", kind, {"name": name})
        _add(_nested(reference, "cac:Attachment", "cac:ExternalReference"), "cbc:URI", link, {"schemeID": kind})
    return serialize(root, _PREFIXES)


def _nested(parent: ET.Element, *names: str) -> ET.Element:
    for name in names:
        parent = ET.SubElement(parent, name)
    return parent


def _add(parent: ET.Element, name: str, value: str, attributes: Mapping[str, str] | None = None) -> None:
    ET.SubElement(parent, name, dict(attributes or {})).text = value
