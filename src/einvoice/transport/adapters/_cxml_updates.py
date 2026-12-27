"""I messaggi cXML di SAP che non sono una fattura: gli indirizzi, gli stati del cliente, la coda.

Fonte, letta il 2026-12-26:
https://help.sap.com/doc/225179e7ec894118bc1d97cc28b66d15/2608/en-US/cxmlSolutions.pdf (capitoli sul
``ProfileRequest``, sullo stato delle fatture e su «Get Pending/Data Download Transaction»).

* ``ProfileResponse`` dice dove si manda ogni tipo di messaggio, per ogni destinatario.
* ``StatusUpdateRequest`` è lo stato che il cliente dà a una fattura. La nomina col ``payloadID`` dell'invio, o
  con numero e data.
* Chi non riceve i messaggi a un suo indirizzo li prende dalla coda: SAP ne annuncia i numeri, e li cancella
  quando la richiesta seguente porta l'istante della risposta.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ._cxml_envelope import child, read_cxml, written

__all__ = ["PendingUpdates", "addresses_in", "announced_in", "data_request", "pending_request", "reply",
           "requested", "update_in"]

#: Il tipo dei messaggi che portano lo stato di una fattura.
_UPDATE = "StatusUpdateRequest"


@dataclass(frozen=True)
class PendingUpdates:
    """Ciò che la coda di SAP teneva."""

    #: Un messaggio per voce, com'è arrivato: si passa a ``parse_notification``.
    payloads: tuple[dict[str, Any], ...] = field(repr=False)
    #: Da passare in ``after`` alla lettura seguente, dopo aver salvato questi: SAP allora li cancella.
    mark: str = ""


def addresses_in(response: ET.Element) -> dict[str, str]:
    """Dove si manda ogni tipo di messaggio, da un ``ProfileResponse``."""
    return {str(transaction.get("requestName")): (transaction.findtext("URL") or "").strip()
            for transaction in response.iterfind("ProfileResponse/Transaction")}


# ── la coda ────────────────────────────────────────────────────────────


def pending_request(after: str, limit: int) -> ET.Element:
    """Che cosa c'è in coda. ``after`` fa cancellare ciò che era già stato annunciato."""
    request = ET.Element("GetPendingRequest", {"maxMessages": str(limit)})
    if after:
        request.set("lastReceivedTimestamp", after)
    child(request, "MessageType", _UPDATE)
    return request


def announced_in(response: ET.Element) -> list[ET.Element]:
    """I numeri dei messaggi in attesa."""
    return response.findall("GetPendingResponse/cXML/Message/DataAvailableMessage/InternalID")


def data_request(number: ET.Element) -> ET.Element:
    """La richiesta dei messaggi che stanno sotto un numero."""
    request = ET.Element("DataRequest")
    child(request, "InternalID", (number.text or "").strip(), domain=number.get("domain"))
    return request


# ── ciò che manda SAP ──────────────────────────────────────────────────


def update_in(content: bytes | str) -> dict[str, Any] | None:
    """Lo stato di una fattura, o ``None`` se il messaggio parla d'altro."""
    root = read_cxml(content.encode() if isinstance(content, str) else content)
    update = root.find(f"Request/{_UPDATE}") if root is not None else None
    state = update.find("InvoiceStatus") if update is not None else None
    if root is None or update is None or state is None:
        return None
    document, invoice = update.find("DocumentReference"), state.find("InvoiceIDInfo")
    status, paid = update.find("Status"), state.find("PartialAmount/Money")
    said = [" ".join("".join(comment.itertext()).split()) for comment in state.iterfind("Comments")]
    if status is not None:
        said.append(" ".join("".join(status.itertext()).split()))
    told = {
        "status": state.get("type"),
        "payload_id": document.get("payloadID") if document is not None else None,
        "invoice_id": invoice.get("invoiceID") if invoice is not None else None,
        "invoice_date": invoice.get("invoiceDate") if invoice is not None else None,
        "message": "; ".join(dict.fromkeys(filter(None, said))) or None,
        "amount": (paid.text or "").strip() if paid is not None else None,
        "currency": paid.get("currency") if paid is not None else None,
        "at": root.get("timestamp"),
    }
    return {name: value for name, value in told.items() if value}


def requested(root: ET.Element) -> str:
    """Che cosa chiede un messaggio: ``StatusUpdateRequest``, ``ProfileRequest``."""
    request = root.find("Request")
    return request[0].tag if request is not None and len(request) else ""


def reply(version: str, *, payload_id: str, now: datetime, profile_url: str = "") -> bytes:
    """Il «ricevuto» da dare a SAP. Con ``profile_url`` è la risposta a un ``ProfileRequest``: dice che gli stati
    si mandano lì."""
    stamp = now.isoformat(timespec="seconds")
    root = ET.Element("cXML", {"version": version, "payloadID": payload_id, "timestamp": stamp})
    response = child(root, "Response")
    child(response, "Status", code="200", text="OK")
    if profile_url:
        transaction = child(child(response, "ProfileResponse", effectiveDate=stamp), "Transaction", requestName=_UPDATE)
        child(transaction, "URL", profile_url)
    return written(root, version, "cXML")
