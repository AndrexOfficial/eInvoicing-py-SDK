"""Un documento di Banqup nel simulatore: che cosa deve portare, e com'è scritto in una risposta.

Riscritto dalle pagine sotto https://docs.btx.banqup.com/docs/, lette il 2026-12-26, senza passare
dall'adattatore: le operazioni di ``einvoicing/einvoicing_core`` e gli esempi delle ricette per le forme,
``api-guides/e-invoicing/document-validation`` per gli errori della convalida.
"""
from __future__ import annotations

import re
import uuid as _uuid
from collections.abc import Collection, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http import HTTPStatus
from typing import Any

from ...models import Invoice
from ..model import SimResponse, json_response
from .fields import take

__all__ = ["FILE", "PDF", "REASONS", "ROUTES", "UBL", "connection", "document", "fits", "instant", "invoice_of",
           "problem", "representation", "totals_and_fields", "uuid", "validation", "wrong_filter", "wrong_request"]

_SPACE, _ONE = r"/spaces/(?P<space>[^/]+)", r"/documents/(?P<id>[^/:]+)"
_DOCUMENTS = r"/documents/core"
#: Metodo e fine del percorso → a che cosa serve.
ROUTES = tuple((method, re.compile(path + "$"), use) for method, path, use in (
    ("POST", rf"/network/core/business/v4{_SPACE}/network/connections:getOrCreate", "customer"),
    ("POST", rf"{_DOCUMENTS}/transaction/v2{_SPACE}/documents", "create"),
    ("GET", rf"{_DOCUMENTS}/transaction/v2{_SPACE}/documents", "list"),
    ("GET", rf"{_DOCUMENTS}/transaction/v2{_SPACE}{_ONE}", "read"),
    ("DELETE", rf"{_DOCUMENTS}/transaction/v2{_SPACE}{_ONE}", "delete"),
    ("GET", rf"{_DOCUMENTS}/transaction/v1{_SPACE}{_ONE}/representations", "files"),
    ("POST", rf"{_DOCUMENTS}/transaction/v1{_SPACE}{_ONE}/representations", "representation"),
    ("POST", rf"{_DOCUMENTS}/v1{_SPACE}{_ONE}:validate", "validate"),
    ("POST", rf"{_DOCUMENTS}/v2{_SPACE}{_ONE}:send", "send"),
    ("POST", rf"{_DOCUMENTS}/v1{_SPACE}{_ONE}:(?P<word>approve|dispute|refuse)", "respond"),
))
#: Un file, presso il servizio che li tiene.
FILE = re.compile(r"/pending/(?P<id>[^/]+)/(?P<place>\d+)$")
UBL, PDF = "eu.peppol.bis3", "com.unifiedpost.btx.pdf"

_CATEGORIES = frozenset({
    "PURCHASE_ORDER", "ORDER_CONFIRMATION", "DELIVERY_NOTE", "GOODS_RECEIVED_NOTE", "PROFORMA_INVOICE", "INVOICE",
    "INVOICE_REMINDER", "CREDIT_NOTE", "RECEIPT", "STATEMENT", "FILE", "QUOTE", "CREDIT_CARD_STATEMENT",
    "THIRD_PARTY_STATEMENT", "SELF_BILLED_INVOICE", "SELF_BILLED_CREDIT_NOTE", "TEMPLATE", "OTHER"})
_FOLDERS = frozenset({"PURCHASES", "SALES", "DRAFTS", "INBOX", "STATEMENTS", "FILES"})
_RELATIONS = frozenset({"CUSTOMER", "SUPPLIER", "ACCOUNTANT", "PARTNER", "GROUP"})
#: Gli stati da cui un documento può nascere: gli altri li dà Banqup.
_BORN = frozenset({"DRAFT", "AWAITING_VALIDATION"})
_KEY_MAX = 255
#: I motivi ammessi, risposta per risposta.
REASONS = {
    "refuse": frozenset({
        "INCORRECT_VAT_RATE", "NON_COMPLIANT", "INCORRECT_RECIPIENT", "UNKNOWN_TRANSACTION", "UNKNOWN_ISSUER",
        "CONTRACT_TERMINATED", "DUPLICATE_INVOICE", "INVALID_ORDER_NUMBER", "MISSING_REFERENCE",
        "INCORRECT_TOTAL_AMOUNT", "CALCULATION_ERROR", "DUPLICATE_DOCUMENT", "INVALID_ROUTING_ADDRESS"}),
    "dispute": frozenset({
        "OTHER", "BANK_DETAILS_MISMATCH", "INCORRECT_VAT_RATE", "MISSING_CONTRACT_REFERENCE", "MISSING_LEGAL_NOTICES",
        "WRONG_LEGAL_ENTITY", "TRANSACTION_INCOMPLETE", "UNKNOWN_ISSUER", "CONTRACT_TERMINATED",
        "DUPLICATE_INVOICING", "PURCHASE_ORDER_ERROR", "RECIPIENT_ESTABLISHMENT_ERROR", "ROUTING_CODE_ERROR",
        "SPECIFIC_REFERENCE_ERROR", "UNIT_PRICE_MISMATCH", "INCORRECT_DISCOUNT", "QUANTITY_MISMATCH",
        "WRONG_ITEM_BILLED", "PAYMENT_TERMS_ERROR", "DEFECTIVE_ITEM", "INCOMPLETE_DELIVERY", "MISSING_ATTACHMENTS",
        "INCORRECT_TOTAL_AMOUNT", "CALCULATION_ERROR", "DUPLICATE_DOCUMENT", "INVALID_ROUTING_ADDRESS"}),
}

_SCHEMAS = "https://btx.unifiedpost.com/btx/datastore/document/"
_HEAD = f"{_SCHEMAS}document_metadata/v1/document-metadata-schema.json"
_LINE = f"{_SCHEMAS}document_line/v1/document-line-schema.json"
_NUMBER = re.compile(r"\d+(\.\d+)?")
_TOTALS = ("linesNetAmount", "netAmount", "vatAmount", "grossAmount", "payableAmount")
#: Quanto si conserva un documento, dove chi lo crea non lo dice.
_KEPT = timedelta(days=3650)
#: Il codice degli errori che vengono dalle regole di Peppol: li trova un altro controllo.
_RULES = "document.semanticError"


def uuid(text: str) -> str:
    """Un identificativo che resta lo stesso per lo stesso testo."""
    return str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"einvoice-simulator:{text}"))


def instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def problem(status: int, detail: str, at: datetime, code: str = "") -> SimResponse:
    """Un errore. Solo ``:send`` dice anche un codice."""
    about = HTTPStatus(status)
    told: dict[str, Any] = {
        "status": status, "error": about.name, "requestId": uuid(f"{status}:{detail}"), "timestamp": instant(at),
        "type": "about:blank", "title": about.phrase, "detail": detail}
    return json_response({**told, "properties": {"code": code}} if code else told, status)


# ── ciò che arriva ─────────────────────────────────────────────────────


def wrong_request(sent: Mapping[str, Any], customers: Collection[str]) -> str:
    """Perché un documento non si crea; vuoto se va bene. I dati della fattura li guarda la convalida."""
    if sent.get("category") not in _CATEGORIES:
        return "category: è una di quelle dell'elenco"
    if sent.get("folder") not in _FOLDERS:
        return "folder: è una di quelle dell'elenco"
    if take(sent, "status.document") not in _BORN:
        return f"status.document: un documento nasce {' o '.join(sorted(_BORN))}"
    for one in sent.get("connections") or []:
        if take(one, "id") not in customers or take(one, "relationType") not in _RELATIONS:
            return "connections: servono l'identificativo di un'azienda in anagrafica e relationType"
    key = sent.get("externalKey")
    if key is not None and not (isinstance(key, str) and 0 < len(key) <= _KEY_MAX):
        return f"externalKey: da 1 a {_KEY_MAX} caratteri"
    return ""


def _wanted(head: Any, lines: list[Any]) -> Iterator[tuple[str, Any, bool]]:
    """I dati che una fattura deve avere: dove stanno, che cosa c'è, se è un numero."""
    for path in ("documentNumber", "issueDate", "currencyCode", "supplier.legalName", "customer.legalName"):
        yield path, take(head, path), False
    for name in _TOTALS:
        yield f"documentTotals.{name}", take(head, f"documentTotals.{name}"), True
    for place, line in enumerate(lines):
        for path in ("quantity", "netAmount", "pricing.itemNetPrice"):
            yield f"lines.{place}.{path}", take(line, path), True
        yield f"lines.{place}.vatDetails.vatCategory", take(line, "vatDetails.vatCategory"), False


def totals_and_fields(sent: Mapping[str, Any]) -> dict[str, list[str]]:
    """Ciò che manca, o che non torna, nei dati di una fattura: codice d'errore → campi."""
    head, lines = sent.get("metadata") or {}, sent.get("lines") or []
    wanted = list(_wanted(head, lines))
    missing = [path for path, value, _number in wanted if value in (None, "")]
    missing += [] if head.get("$schema") == _HEAD else ["$schema"]
    missing += [f"lines.{place}.$schema" for place, line in enumerate(lines) if line.get("$schema") != _LINE]
    invalid = [path for path, value, number in wanted if path not in missing and not (
        isinstance(value, str) and (_NUMBER.fullmatch(value) if number else True))]
    if not missing and not invalid:
        invalid = _off(head, lines)
    return {code: fields for code, fields in (
        ("document.field.missing", missing), ("document.field.invalid", invalid)) if fields}


def _off(head: Mapping[str, Any], lines: list[Any]) -> list[str]:
    """I totali che non sono la somma di ciò che li compone."""
    told = {name: Decimal(value) for name, value in head["documentTotals"].items()}

    def total(*signed: str) -> Decimal:
        return sum((told.get(name.lstrip("-"), Decimal(0)) * (-1 if name.startswith("-") else 1) for name in signed),
                   Decimal(0))

    expected = {
        "linesNetAmount": sum((Decimal(line["netAmount"]) for line in lines), Decimal(0)),
        "netAmount": total("linesNetAmount", "-allowancesNetAmount", "chargesNetAmount"),
        "vatAmount": sum((Decimal(one["vatAmount"]) for one in head.get("vatDetails") or []), Decimal(0)),
        "grossAmount": total("netAmount", "vatAmount"),
        "payableAmount": total("grossAmount", "-prepaidAmount", "roundingAmount")}
    return [f"documentTotals.{name}" for name, value in expected.items() if value != told[name]]


# ── l'elenco ───────────────────────────────────────────────────────────

#: I parametri dell'elenco che il simulatore conosce.
_ASKED = frozenset({"folder", "category", "documentNumber[istart]", "issueDate[eq]", "createdAt[gte]", "include",
                    "sortBy", "page", "pageSize"})
_ORDER = frozenset({"createdAt", "createdAt.asc"})
_PAGE_MAX = 200


def wrong_filter(asked: Mapping[str, str]) -> str:
    """Perché un elenco non si può dare; vuoto se va bene."""
    unknown = sorted(set(asked) - _ASKED)
    if unknown:
        return f"il simulatore non conosce {', '.join(unknown)}"
    if asked.get("sortBy", "createdAt") not in _ORDER:
        return "sortBy: il simulatore ordina solo per createdAt"
    page, size = asked.get("page", "0"), asked.get("pageSize", "20")
    if not (page.isdigit() and size.isdigit() and 1 <= int(size) <= _PAGE_MAX):
        return f"page da 0 in su, pageSize da 1 a {_PAGE_MAX}"
    since = asked.get("createdAt[gte]")
    try:
        good = since is None or datetime.fromisoformat(since).tzinfo is not None
    except ValueError:
        good = False
    return "" if good else "createdAt[gte]: serve un istante col suo fuso"


def fits(one: Mapping[str, Any], at: datetime, asked: Mapping[str, str]) -> bool:
    """Un documento risponde a ciò che si cerca."""
    folders, categories = (asked[name].split(",") if asked.get(name) else [] for name in ("folder", "category"))
    number, day = asked.get("documentNumber[istart]", ""), asked.get("issueDate[eq]")
    since = asked.get("createdAt[gte]")
    return ((not folders or one["folder"] in folders) and (not categories or one["category"] in categories)
            and str(take(one, "metadata.documentNumber") or "").lower().startswith(number.lower())
            and (day is None or take(one, "metadata.issueDate") == day)
            and (since is None or at >= datetime.fromisoformat(since)))


# ── ciò che torna ──────────────────────────────────────────────────────


def connection(sent: Mapping[str, Any], key: str, at: datetime) -> dict[str, Any]:
    """Un'azienda dell'anagrafica."""
    name = sent.get("tradeName") or sent.get("legalName") or ""
    return {**sent, "id": key, "displayName": name, "assignedAccountId": "000001", "connectionStatus": "CREATED",
            "active": True, "connectors": [], "createdAt": instant(at)}


def document(told: Mapping[str, Any], *, key: str, space: str, at: datetime,
             status: Mapping[str, str]) -> dict[str, Any]:
    """Un documento, senza ciò che si chiede con ``include``."""
    return {"id": key, "spaceId": space, "folder": told["folder"], "status": dict(status),
            "category": told["category"], "metadata": told.get("metadata") or {}, "tags": [],
            "retentionTime": instant(at + _KEPT), "readOnly": False, "externalKey": told.get("externalKey")}


def representation(told: Mapping[str, Any], *, key: str, place: int, link: str, status: str,
                   at: datetime) -> dict[str, Any]:
    """Un file di un documento."""
    return {"id": uuid(f"{key}/{place}"), "documentId": key, "retentionTime": instant(at + _KEPT),
            "type": told["type"], "filename": told["filename"], "contentType": told["contentType"],
            "size": told.get("fileSize"), "metadata": {}, "status": status, "main": bool(told.get("main")),
            "uploadUrl": link, "createdAt": instant(at), "updatedAt": instant(at),
            "original": bool(told.get("original"))}


def validation(errors: Mapping[str, list[str]] | None, key: str) -> dict[str, Any]:
    """L'esito della convalida, sotto il nome di chi ha controllato; ``None`` se nessuno l'ha chiesta."""
    if errors is None:
        return {"validated": False, "spaceExtensions": {}}

    def checked(kind: str, codes: list[str]) -> dict[str, Any]:
        results = {code: {"level": "ERROR", "locations": [
            {"type": kind, "path": path, "parameters": {}} for path in errors[code]]} for code in codes}
        return {"status": "COMPLETED", "validationId": uuid(f"{key}:validation"),
                **({"results": results} if results else {})}

    return {"validated": not errors, "spaceExtensions": {
        "com.unifiedpost.btx.documents.validators": {
            "general": checked("field", [code for code in errors if code != _RULES])},
        "com.unifiedpost.btx.connectors.validators": {
            "peppol": checked("rule", [code for code in errors if code == _RULES])}}}


def invoice_of(invoice: Invoice | None) -> dict[str, Any]:
    """Una fattura ricevuta, coi nomi di Banqup."""
    if invoice is None:
        return {"category": "OTHER", "folder": "PURCHASES", "metadata": {"$schema": _HEAD}}
    seller, buyer = ({"legalName": party.name, "tradeName": party.name, "globalIdentifiers": {
        "global:participantId": ":".join(filter(None, party.peppol_endpoint()))}}
        for party in (invoice.seller, invoice.buyer))
    credit = invoice.document_type.is_credit_note
    return {"category": "CREDIT_NOTE" if credit else "INVOICE", "folder": "PURCHASES", "metadata": {
        "$schema": _HEAD, "documentNumber": invoice.number, "issueDate": invoice.date.isoformat(),
        "currencyCode": invoice.currency, "supplier": seller, "customer": buyer, "documentTotals": {
            "netAmount": f"{invoice.taxable_total():.2f}", "grossAmount": f"{invoice.total_document():.2f}"}}}
