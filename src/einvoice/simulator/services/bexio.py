"""bexio, API v2 e v3: le voci dell'account, i contatti, la bozza, l'emissione, lo stato, il PDF.

Percorsi e risposte sono quelli di https://docs.bexio.com/, letta il 2026-12-26; che cosa ha l'account, e che cosa
una fattura rifiuta, sta in :mod:`._bexio_account`.

L'account consueto ha la numerazione automatica spenta, e accanto ai suoi numeri quelli che chi chiama ha scritto in
``extra`` (aliquote, unità, modalità di pagamento). ``extra={"simulated_account": {...}}`` lo cambia: ``settings`` e
``company`` prendono i campi da cambiare (``{"use_automatic_enumeration": True, "next_nr": 42}``,
``{"mwst_nr": "CHE-…"}``), gli elenchi si danno interi (``taxes``, ``units``, ``currencies``, ``accounts``,
``payment_types``, ``contacts``): così si provano i numeri del proprio account.

bexio non ha uno stato per «consegnata» né per «rifiutata». Qui, ed è scelta nostra, una fattura arrivata al
cliente è pagata (9), una che non arriva resta non pagata (31), e una che la rete scarta non ha uno stato.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from dataclasses import replace
from decimal import InvalidOperation
from typing import Any

from ...errors import EInvoiceError
from ...formats import get_renderer
from ...mock.token import MockToken, base36
from ...transport.base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_REJECTED,
)
from ..ids import pack_number, unpack_number
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Fault, Plan
from . import _bexio_account as account
from .base import Settings
from .hub import HubService

__all__ = ["BexioService"]

#: ``GET`` di un elenco: il percorso e la voce dell'account.
_LISTS = {
    "/3.0/currencies": "currencies", "/3.0/taxes": "taxes", "/2.0/unit": "units", "/3.0/banking/accounts": "accounts",
    "/2.0/payment_type": "payment_types", "/2.0/language": "languages", "/2.0/country": "countries",
    "/2.0/company_profile": "company", "/2.0/kb_item_setting": "settings"}
_CALLS = {
    **{("GET", path): name for path, name in _LISTS.items()}, ("GET", "/3.0/users/me"): "access",
    ("POST", "/2.0/contact/search"): "contacts", ("POST", "/2.0/contact"): "contact",
    ("POST", "/2.0/kb_invoice"): "send", ("POST", "/2.0/kb_invoice/search"): "lookup",
    ("GET", "/2.0/kb_invoice/{id}"): "status", ("GET", "/2.0/kb_invoice/{id}/pdf"): "pdf",
    ("POST", "/2.0/kb_invoice/{id}/issue"): "issue", ("POST", "/2.0/kb_invoice/{id}/send"): "email",
    ("POST", "/2.0/kb_invoice/{id}/mark_as_sent"): "mark", ("POST", "/2.0/kb_invoice/{id}/cancel"): "cancel"}
_PLACE = re.compile(r"/(?:2|3)\.0/[a-z_]+(?:/.*)?$")
_ONE = re.compile(r"(?<=/kb_invoice/)\d+")
#: I campi per cui si cerca, elencati nella pagina.
_CONTACT_FIELDS = {"id", "name_1", "name_2", "nr", "address", "mail", "mail_second", "postcode", "city", "country_id",
                   "contact_group_ids", "contact_type_id", "updated_at", "user_id", "phone_fixed", "phone_mobile",
                   "fax"}
_INVOICE_FIELDS = {"id", "kb_item_status_id", "document_nr", "title", "api_reference", "contact_id", "contact_sub_id",
                   "user_id", "currency_id", "total_gross", "total_net", "total", "is_valid_from", "is_valid_to",
                   "updated_at"}
#: ``kb_item_status_id``.
_DRAFT, _PENDING, _PAID, _CANCELED, _UNPAID = 7, 8, 9, 19, 31
_STATES = {STATUS_DELIVERED: _PAID, STATUS_ACCEPTED: _PAID, STATUS_REJECTED: None,
           STATUS_NOT_DELIVERED: _UNPAID, STATUS_ERROR: _UNPAID}
_LINK = "[Network Link]"
_PDF = b"%PDF-1.4\n%%EOF\n"
_NOT_FOUND = "Page not found"


class BexioService(HubService):
    """Le chiamate di bexio; l'accesso col token è quello di ogni hub."""

    operations = (  # type: ignore[assignment]
        *HubService.operations, *_LISTS.values(), "contacts", "contact", "issue", "email", "mark", "cancel", "pdf")

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._account = account.account_with(settings.extra.get("simulated_account") or {}, settings.extra)

    def route(self, request: SimRequest) -> str | None:
        found = _PLACE.search(request.path.rstrip("/"))
        return _CALLS.get((request.method, _ONE.sub("{id}", found[0]))) if found else None

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        super().error(status, message, operation=operation)  # ricorda che un accesso è stato rifiutato
        return json_response({"error_code": status, "message": message}, status)

    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        return _with_reset(super().refuse(fault, operation))

    def limited(self, wait: int, operation: str) -> SimResponse:
        return _with_reset(super().limited(wait, operation))

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        """«The following headers must be used for every request»: ``Accept`` e l'autorizzazione."""
        if self.authorized(request) and request.header("Accept").lower() != "application/json":
            return self.error(415, "The accept header is invalid")
        return super().respond(request, operation, plan)

    def account(self, request: SimRequest) -> SimResponse:
        return json_response(self._account["user"])

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in _LISTS.values():
            return self._list(request, operation)
        if operation == "contacts":
            return self._matching(request, self._account["contacts"], _CONTACT_FIELDS)
        if operation == "contact":
            return self._new_contact(request)
        if operation == "send":
            return self._create(request, plan)
        found = _ONE.search(request.path)
        document = self._find(found[0]) if found else None
        if document is None:
            return self.error(404, _NOT_FOUND)
        if operation == "status":
            return json_response({**self._fields(document), "kb_item_status_id": self._state(document, read=True)})
        if operation == "pdf":
            return json_response({"name": "document.pdf", "size": len(_PDF), "mime": "application/pdf",
                                  "content": base64.b64encode(_PDF).decode("ascii")})
        return self._act(request, operation, document)

    def _list(self, request: SimRequest, name: str) -> SimResponse:
        entries = self._account[name]
        if name == "settings":
            entries = [self._account["offers"], entries]
        if name == "taxes":
            # ``types`` e ``scope`` sono filtri: chi non li manda riceve anche le aliquote sull'acquisto e le vecchie.
            wanted = {"type": request.query.get("types"), "is_active": {"active": True, "inactive": False}.get(
                request.query.get("scope", ""))}
            entries = [one for one in entries if all(value is None or one.get(field, value) == value
                                                     for field, value in wanted.items())]
        return json_response([entries] if isinstance(entries, dict) else entries)

    def _matching(self, request: SimRequest, entries: list[dict[str, Any]], fields: set[str]) -> SimResponse:
        found = account.matching(entries, request.json(), fields)
        return self.error(422, found) if isinstance(found, str) else json_response(found)

    def search(self, request: SimRequest) -> SimResponse:
        """``POST /2.0/kb_invoice/search``: le fatture senza le righe."""
        entries = [{**self._fields(document), "kb_item_status_id": self._state(document, read=False)}
                   for document in self.network.documents.values()]
        return self._matching(request, [{name: value for name, value in entry.items() if name != "positions"}
                                        for entry in entries], _INVOICE_FIELDS)

    def _new_contact(self, request: SimRequest) -> SimResponse:
        body = request.json_object()
        why = account.why_no_contact(body)
        if why:
            return self.error(422, why)
        contacts: list[dict[str, Any]] = self._account["contacts"]
        contacts.append(account.contact_with(body, max([13, *(one["id"] for one in contacts)]) + 1))
        return json_response(contacts[-1], 201)

    # ── la fattura ────────────────────────────────────────────────────
    def _create(self, request: SimRequest, plan: Plan) -> SimResponse:
        """La bozza. Il numero automatico passa al successivo appena una bozza lo prende."""
        if not request.header("Content-Type").lower().startswith("application/json"):
            return self.error(415, "The data could not be processed")
        body, settings = request.json_object(), self._account["settings"]
        why = account.why_not(body, self._account)
        if why:
            return self.error(422, why)
        automatic = settings["use_automatic_enumeration"]
        try:
            draft = account.stored(body, self._account, account.next_number(settings) if automatic
                                   else str(body["document_nr"]))
            rendered = get_renderer("ubl").render(account.invoice_from(draft, self._account))
        except (EInvoiceError, InvalidOperation, ValueError, TypeError, KeyError) as exc:
            return self.error(422, f"Simulatore: {exc}")
        submission = self.network.submit(rendered.content, filename=rendered.filename, plan=plan, standard="ubl",
                                         country="CH")
        document = self.network.remember(self._number(MockToken.decode(submission.provider_id)), submission, plan,
                                         data=draft, issued=False)
        settings["next_nr"] = int(settings["next_nr"]) + automatic
        return json_response({**self._fields(document), "kb_item_status_id": _DRAFT}, 201)

    def _number(self, token: MockToken) -> str:
        """Un identificativo libero: lo stato in 15 cifre, o 10 cifre qualunque sul server locale."""
        seed = int(token.seed, 36)
        while True:
            key = self.network.ids.small_number() if self.settings.remembers else str(
                pack_number(replace(token, seed=base36(seed))))
            if key not in self.network.documents:
                return key
            seed += 1

    def _find(self, key: str) -> SimulatedDocument | None:
        return self.network.find(key, unpack_number(int(key), self.network.now()))

    @staticmethod
    def _fields(document: SimulatedDocument) -> dict[str, Any]:
        """I campi salvati. Di una fattura creata da un altro processo si sa solo il numero."""
        return {**document.notes.get("data", {}), "id": int(document.key)}

    def _state(self, document: SimulatedDocument, *, read: bool) -> int | None:
        if document.notes.get("cancelled"):
            return _CANCELED
        if not document.notes.get("issued", True):
            return _DRAFT
        events = self.network.read(document) if read else self.network.events(document)
        return _STATES.get(events[-1].status, _PENDING)

    def _act(self, request: SimRequest, operation: str, document: SimulatedDocument) -> SimResponse:
        """Emettere, annullare, mandare: ``{"success": true}``."""
        draft = self._state(document, read=False) == _DRAFT
        if operation == "issue" and not draft:
            return self.error(422, "The invoice must be in the draft status")
        if operation == "cancel" and draft:
            return self.error(422, "The invoice has not been issued")
        if operation == "email":
            why = _wrong_email(request.json_object())
            if why:
                return self.error(422, why)
            document.notes.setdefault("emails", []).append(request.json_object())
        document.notes.update({"issue": {"issued": True}, "cancel": {"cancelled": True}}.get(operation, {}))
        return json_response({"success": True})


def _wrong_email(body: Mapping[str, Any]) -> str:
    missing = [name for name in ("recipient_email", "subject", "message") if not body.get(name)]
    if missing:
        return f"{missing[0]}: required"
    return "" if _LINK in str(body["message"]) else f'message: the placeholder "{_LINK}" must be part of the text'


def _with_reset(response: SimResponse) -> SimResponse:
    """Il limite di bexio si legge in ``RateLimit-Reset``, e ``Retry-After`` non c'è."""
    if response.status != 429:
        return response
    headers = dict(response.headers)
    wait = headers.pop("Retry-After", "60")
    return SimResponse(429, {**headers, "RateLimit-Limit": "100", "RateLimit-Remaining": "0", "RateLimit-Reset": wait},
                       response.body)
