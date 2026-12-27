"""Le parole di Sage nel simulatore, e i controlli su ciò che arriva.

Le tabelle sono riscritte dalle guide sotto https://developer.sage.com/e-invoicing/docs/v1.15.0/, lette il
2026-12-26, senza passare dall'adattatore: ``send-an-e-invoice`` e ``upload-attachments`` per la creazione,
``references/electronic-addresses`` per gli indirizzi, ``invoice-statuses`` per gli stati,
``send-a-status-update`` per le risposte, ``lifecycle-reason-codes`` per i motivi, ``query-e-invoices`` per
il filtro.
"""
from __future__ import annotations

import calendar
import re
import uuid as _uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from ...mock.model import MockEvent
from ...models import Invoice, Party
from ..network import SimulatedDocument, is_customer_refusal
from .fields import take

__all__ = ["ALL", "FILE", "JSON_API", "ONE", "STEPS", "WORDS", "facts", "fits", "instant", "quoted", "reasons",
           "resource", "stamp", "step", "structured", "summary", "terms", "uuid", "wrong_invoice", "wrong_status"]

JSON_API = "application/vnd.api+json"
ALL = re.compile(r"/datasets/[^/]+/e-invoices/?$")
ONE = re.compile(r"/datasets/[^/]+/e-invoices/(?P<id>[^/]+)(?P<status>/status)?/?$")
FILE = re.compile(r"/e-invoicing/documents/\d+$")

_CODE = "00000000-0000-0000-0000-"
#: Il codice di uno stato → la sua parola.
WORDS = {_CODE + code: word for code, word in {
    "170000000000": "New", "180000000000": "File Uploaded", "100000000000": "Submitted",
    "150000000000": "Issued by platform", "160000000000": "Received by platform", "300000000000": "Made Available",
    "400000000000": "In Hand", "500000000000": "Approved", "600000000000": "Partially Approved",
    "700000000000": "Disputed", "800000000000": "Suspended", "140000000000": "Completed", "120000000000": "Refused",
    "900000000000": "Payment Sent", "110000000000": "Payment Received", "130000000000": "Rejected"}.items()}
_CODES = {word: code for code, word in WORDS.items()}
#: Il passo della rete francese → lo stato di Sage («Status List»).
STEPS = {"200": "Submitted", "PEND": "Submitted", "201": "Issued by platform", "202": "Received by platform",
         "203": "Made Available", "204": "In Hand", "205": "Approved", "210": "Refused", "211": "Payment Sent",
         "212": "Payment Received", "213": "Rejected"}
#: Ciò che accompagna ogni stato che si può mandare: il campo di ``statusAttributes``, se è un elenco, e i
#: nomi che non possono mancare.
_SENT: dict[str, tuple[str, bool, tuple[str, ...]]] = {
    "In Hand": ("", False, ()), "Approved": ("", False, ()),
    "Partially Approved": ("partiallyApprovedData", True, ("motifCode",)),
    "Disputed": ("disputeData", True, ("reasonCode",)), "Suspended": ("suspendedData", False, ()),
    "Completed": ("completedData", True, ("fieldId", "fieldValue")),
    "Refused": ("rejectionData", True, ("reasonCode", "notes")),
    "Payment Sent": ("paymentData", True, ("netAmount", "vatRate", "currencyCode")),
    "Payment Received": ("paymentData", True, ("netAmount", "vatRate", "currencyCode"))}

_XML, _PDF = ("ubl-2.1/xml", "application/xml", "text/xml"), "application/pdf"
_KINDS = {"UBL": _XML, "Human_Readable": (_PDF,), "Original_Document": (_PDF,), "FacturX": (_PDF,)}
_TYPES = ("AP_Invoice", "AR_Invoice", "AP_CreditNote", "AR_CreditNote")
#: La forma legale di un indirizzo, e quella interna che prendono ancora.
_ADDRESSES = {
    "fr.siren": r"\d{9}", "fr.sirensiret": r"(\d{9})_\1\d{5}|\d{14}", "fr.siren_suffix": r"\d{9}_?.+",
    "fr.sirensiret_routing": r"(\d{9})_\1\d{5}_.+|\d{14}.+"}

_TYPE_CODE = re.compile(rb"<(?:\w+:)?(?:InvoiceTypeCode|CreditNoteTypeCode)[^>]*>\s*(\d+)")
_TERM = re.compile(r"(?P<field>[\w./]+) (?P<sign>eq|ge|le) (?:'(?P<text>[^']*)'|(?P<at>\d{4}-\d\d-\d\dT[\d:.]+Z))")
_CREATED = ("createdAt", "currentStatus/createdAt")
_FIELDS = frozenset({
    *_CREATED, "erpInvoiceId", "accessPointId", "eInvoiceTypeCode", "sender.accessPointAddress",
    "sender.accessPointAddressType", "recipient.accessPointAddress", "recipient.accessPointAddressType",
    "currentStatus/statusCode"})
_MONTHS = 3


# ── scrivere ───────────────────────────────────────────────────────────


def instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "0Z"


def uuid(text: str) -> str:
    """Un identificativo che resta lo stesso per lo stesso testo."""
    return str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"einvoice-simulator:{text}"))


def stamp(at: datetime) -> dict[str, str]:
    return {"createdAt": instant(at), "createdSource": "einvoice-simulator"}


def step(key: str, word: str, at: datetime, given: dict[str, Any] | None = None,
         error: str | None = None) -> dict[str, Any]:
    """Un passo della cronologia."""
    return {"statusId": uuid(f"{key}:{word}:{at.isoformat()}"), "statusCode": _CODES[word], "status": word,
            "operationStatus": "ERROR" if error else "COMPLETED", "errorCode": error,
            "statusAttributes": given or {}, "meta": stamp(at)}


def reasons(document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
    """Il motivo di un rifiuto: del destinatario, o della piattaforma."""
    if STEPS[event.key] not in ("Refused", "Rejected"):
        return {}
    code = "NON_CONFORME" if is_customer_refusal(event) else {
        "duplicate": "DOUBLON", "unknown_recipient": "DEST_INC"}.get(document.plan.outcome, "REJ_SEMAN")
    return {"rejectionData": [{"reasonCode": code, "notes": event.message}]}


def resource(key: str, at: datetime, attributes: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Una fattura aperta. Un passo non riuscito sta nella cronologia, e lo stato resta quello di prima."""
    done = [one for one in steps if one["operationStatus"] == "COMPLETED"][-1]
    current = {name: done[name] for name in ("statusId", "statusCode", "status", "statusAttributes")}
    return {"type": "e-Invoice", "id": key, "attributes": {
        **attributes, "currentStatus": current, "history": steps[::-1]}, "meta": stamp(at)}


def summary(opened: dict[str, Any]) -> dict[str, Any]:
    """La stessa fattura in un elenco: senza la cronologia e senza gli indirizzi dei file."""
    kept = {name: value for name, value in opened["attributes"].items() if name not in ("attachments", "history")}
    return {**opened, "attributes": kept}


def facts(invoice: Invoice | None, content: bytes) -> dict[str, Any]:
    """Ciò che Sage legge da una fattura arrivata."""
    if invoice is None:
        return {"eInvoiceTypeCode": "AP_Invoice"}
    credit, told = invoice.document_type.is_credit_note, _TYPE_CODE.search(content)
    code = told[1].decode() if told else "381" if credit else "380"
    by_buyer = code in ("389", "261")
    seller, buyer = _end(invoice.seller), _end(invoice.buyer)
    return {
        "eInvoiceTypeCode": f"{'AR' if by_buyer else 'AP'}_{'CreditNote' if credit else 'Invoice'}",
        "sender": buyer if by_buyer else seller, "recipient": seller if by_buyer else buyer,
        "issuedDate": invoice.date.isoformat(), "documentType": "CreditNote" if credit else "Invoice",
        "documentTypeCode": code, "currencyCode": invoice.currency, "legalMonetaryTotal": {
            "netAmount": float(invoice.taxable_total()), "totalAmount": float(invoice.total_document())}}


def _end(party: Party) -> dict[str, str]:
    digits = re.sub(r"\D", "", party.endpoint_id or party.registration_number or party.vat_number or "")
    siren = digits[:9] if party.endpoint_id or party.registration_number else digits[-9:]
    return {"accessPointAddressType": "fr.siren", "accessPointAddress": siren,
            "accessPointAddressName": party.display_name()}


# ── leggere una creazione ──────────────────────────────────────────────


def structured(files: list[Any]) -> int:
    """Il posto della fattura fra i file dichiarati; -1 se non c'è, o se ce n'è più d'una."""
    places = [place for place, one in enumerate(files) if _kind(one) in ("UBL", "FacturX")]
    return places[0] if len(places) == 1 else -1


def _kind(one: dict[str, Any]) -> str:
    kind = one.get("filetype") or "Undefined"
    return str(kind if kind != "Undefined" else "Original_Document" if one.get("mimetype") == _PDF else "UBL")


def _is_file(one: Any) -> bool:
    return (isinstance(one, dict) and 1 <= len(str(one.get("filename") or "")) <= 128
            and one.get("mimetype") in _KINDS.get(_kind(one), ()))


def _is_address(value: Any) -> bool:
    shape = _ADDRESSES.get(str(take(value, "accessPointAddressType")))
    address = str(take(value, "accessPointAddress") or "")
    return shape is not None and re.fullmatch(shape, address) is not None


def wrong_invoice(sent: Any, point: str) -> str:
    """Perché una creazione non si prende; vuoto se va bene."""
    attributes = take(sent, "attributes")
    if not isinstance(attributes, dict) or sent.get("type") != "e-Invoice":
        return "data: servono type «e-Invoice» e attributes"
    files = attributes.get("attachments")
    if not isinstance(files, list) or not files or not all(map(_is_file, files)):
        return "attachments: servono filename (1-128 caratteri) e un mimetype che va col suo filetype"
    if structured(files) < 0:
        return "attachments: serve una fattura strutturata, una sola: UBL o FacturX"
    wrong = next((role for role in ("sender", "recipient") if not _is_address(attributes.get(role))), "")
    if wrong:
        return f"{wrong}: accessPointAddress non ha la forma del suo accessPointAddressType"
    if attributes.get("accessPointId") != point:
        return "accessPointId: questo dataset non è collegato a quel punto di accesso"
    return "" if attributes.get("eInvoiceTypeCode") in _TYPES else f"eInvoiceTypeCode: uno fra {', '.join(_TYPES)}"


# ── leggere una risposta ───────────────────────────────────────────────


def wrong_status(sent: Any) -> str:
    """Perché un cambio di stato non si prende; vuoto se va bene."""
    attributes = take(sent, "attributes")
    if not isinstance(attributes, dict) or sent.get("type") != "e-InvoiceStatus":
        return "data: servono type «e-InvoiceStatus» e attributes"
    if set(attributes) - {"statusCode", "statusAttributes"}:
        return "attributes: i dati di uno stato vanno in statusAttributes"
    word = WORDS.get(str(attributes.get("statusCode")), "")
    if word not in _SENT:
        return "statusCode: non è uno stato che si manda"
    name, listed, needed = _SENT[word]
    given = attributes.get("statusAttributes") or {}
    if set(given) - {name}:
        return f"statusAttributes: con «{word}» va solo {name or 'niente'}"
    told = given.get(name)
    if not name or (told is None and word == "Completed"):
        return ""
    entries = told if listed and isinstance(told, list) else [told] if isinstance(told, dict) and not listed else []
    good = bool(entries) and all(isinstance(one, dict) and all(one.get(field) not in (None, "") for field in needed)
                                 for one in entries)
    return "" if good else f"statusAttributes.{name}: con «{word}» serve, con {', '.join(needed) or 'i suoi campi'}"


# ── leggere un filtro ──────────────────────────────────────────────────


def quoted(asked: str) -> str:
    return quote(asked, safe="")


def terms(asked: str) -> list[re.Match[str]] | str:
    """Le condizioni di un filtro, o perché non si legge."""
    found = [_TERM.fullmatch(part.strip()) for part in asked.split(" and ")] if asked else []
    read = [term for term in found if term is not None]
    if len(read) < len(found) or any(term["field"] not in _FIELDS for term in read):
        return "filter: una condizione non si legge"
    dated = {name: {term["sign"]: term["at"] for term in read if term["field"] == name} for name in _CREATED}
    if all(dated.values()):
        return "filter: createdAt o currentStatus/createdAt, non tutti e due"
    for bounds in filter(None, dated.values()):
        if set(bounds) != {"ge", "le"} or None in bounds.values():
            return "filter: di un periodo servono i due estremi, ge e le"
        start, end = datetime.fromisoformat(bounds["ge"]), datetime.fromisoformat(bounds["le"])
        if not start <= end <= _later(start):
            return f"filter: un periodo va avanti, e per {_MONTHS} mesi al massimo"
    return read


def _later(at: datetime) -> datetime:
    """Tre mesi dopo, sul calendario."""
    months = at.month - 1 + _MONTHS
    year, month = at.year + months // 12, months % 12 + 1
    return at.replace(year=year, month=month, day=min(at.day, calendar.monthrange(year, month)[1]))


def fits(term: re.Match[str], one: dict[str, Any]) -> bool:
    """Una fattura risponde a una condizione. Gli estremi di un periodo sono compresi."""
    if term["field"] in _CREATED:
        told = one["meta"] if term["field"] == "createdAt" else one["attributes"]["history"][0]["meta"]
        at, bound = datetime.fromisoformat(told["createdAt"]), datetime.fromisoformat(term["at"])
        return at >= bound if term["sign"] == "ge" else at <= bound
    return term["sign"] == "eq" and take(one["attributes"], term["field"].replace("/", ".")) == term["text"]
