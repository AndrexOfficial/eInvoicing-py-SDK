"""Invoicetronic: le fatture ricevute, le aziende dell'account, i file delle notifiche di SdI.

Le forme sono quelle di https://invoicetronic.com/en/docs/ (polling, notifiche, webhooks,
pagination) e di https://github.com/invoicetronic/python-sdk/tree/main/docs, lette il 2026-12-26:
l'elenco nudo a pagine di 200 al massimo, il contenuto solo con ``include_payload=true``, che
segna la fattura come letta, l'XML com'è o in base64 secondo ``encoding``, la ricerca delle
aziende, gli aggiornamenti di un invio col file della notifica, il 404 con
``notification_not_available``, l'evento ``receive.add``.

Sono nostri, perché le pagine non li dicono: l'elenco dalla più vecchia, le aziende dell'account
(quelle a cui è arrivata una fattura), i numeri che hanno. Le operazioni non si contano.
"""
from __future__ import annotations

import re
import zlib
from datetime import UTC, datetime
from typing import Any

from ...mock.model import MockEvent
from ...signer import is_p7m
from ..arrivals import SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument
from ._intermediary import IntermediaryInbox, IntermediaryService, buyer_of, encoded, moment_in, seller_of, whole
from .base import Webhook
from .hub_inbox import _download, _Wrong

__all__ = ["InvoicetronicService"]

_PAGE_USUAL, _PAGE_MAX = 100, 200
_WRITTEN = "%Y-%m-%dT%H:%M:%SZ"
#: L'identificativo di un aggiornamento, col suo posto fra quelli dell'invio.
_UPDATE = re.compile(rf"{TEXT_MARK}U(\d+)-(.+)")
_DECLARED = re.compile(rb"""^[^>]*?encoding=["']([\w-]+)""")
_SENT, _UNKNOWN = "Inviato", "Not Found"


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime(_WRITTEN)


def _number(tax_id: str) -> int:
    """Il numero di un'azienda, sempre lo stesso."""
    return 100_000 + zlib.crc32(tax_id.encode()) % 900_000


def _written(content: bytes) -> tuple[str, str]:
    """``payload`` ed ``encoding``: testo se è un XML in UTF-8, i byte in base64 se no."""
    declared = _DECLARED.match(content[:200])
    if is_p7m(content) or (declared and declared[1].lower() != b"utf-8"):
        return encoded(content), "Base64"
    try:
        return content.decode("utf-8"), "Xml"
    except UnicodeDecodeError:
        return encoded(content), "Base64"


class _Inbox(IntermediaryInbox):
    """``/receive``, ``/company`` e ``/update``."""

    # ── le aziende ────────────────────────────────────────────────────
    def _companies(self) -> list[dict[str, Any]]:
        """Una fattura arriva a chi ha la partita IVA del cessionario, o il codice fiscale se la
        partita IVA non c'è: prima quindi si guardano le partite IVA."""
        named = {buyer_of(one): one.invoice.buyer.display_name() for one in self._arrived() if one.invoice}
        found: list[dict[str, Any]] = []
        for (vat, tax_code), name in sorted(named.items(), key=lambda one: not one[0][0]):
            if (vat or tax_code) and _owner(found, vat, tax_code) is None:
                found.append({"id": _number(vat or tax_code), "vat": f"IT{vat}" if vat else None,
                              "fiscal_code": tax_code or vat, "name": name})
        return found

    def _searched(self, request: SimRequest) -> SimResponse:
        """``GET /company``: ``q`` cerca nel nome, nella partita IVA e nel codice fiscale."""
        text = request.query.get("q", "").upper()
        size, page = self._asked(request)
        found = [company for company in self._companies()
                 if any(text in str(company[name] or "").upper() for name in ("name", "vat", "fiscal_code"))]
        return json_response(found[(page - 1) * size:page * size])

    @staticmethod
    def _asked(request: SimRequest) -> tuple[int, int]:
        return whole(request, "page_size", _PAGE_USUAL, most=_PAGE_MAX), whole(request, "page", 1)

    # ── le fatture ricevute ───────────────────────────────────────────
    def _listing(self, request: SimRequest) -> SimResponse:
        if request.segments[-1] == "company":
            return self._searched(request)
        size, page = self._asked(request)
        start = moment_in(request, "last_update_from", _WRITTEN)
        company = whole(request, "company_id", 0, least=0)
        unread, content = _yes(request, "unread"), _yes(request, "include_payload")
        found = [arrival for arrival in self._arrived()
                 if (start is None or arrival.at >= start.replace(tzinfo=UTC)) and not (unread and arrival.confirmed)
                 and (not company or self._company_id(arrival) == company)]
        shown = [self._told(arrival, content=content) for arrival in found[(page - 1) * size:page * size]]
        return json_response(shown).with_headers(**{"Invoicetronic-Total-Count": str(len(found))})

    def _company_id(self, arrival: SimulatedArrival) -> int | None:
        owner = _owner(self._companies(), *buyer_of(arrival))
        return owner["id"] if owner else None

    def _told(self, arrival: SimulatedArrival, *, content: bool) -> dict[str, Any]:
        """Una fattura (``Receive``). Col contenuto risulta letta, già in questa risposta."""
        arrival.confirmed = arrival.confirmed or content
        payload, encoding = _written(arrival.content)
        (seller, seller_code), facts = seller_of(arrival), arrival.facts()
        first = {"number": facts.get("number"), "date": facts.get("date")}
        return {
            "id": arrival.key, "created": _instant(arrival.at), "company_id": self._company_id(arrival),
            "committente": buyer_of(arrival)[0] or None, "prestatore": seller or seller_code or None,
            "identifier": arrival.sdi_id, "file_name": arrival.filename, "payload": payload if content else None,
            "last_update": _instant(arrival.at), "documents": [first], "encoding": encoding,
            "is_read": arrival.confirmed}

    def _file(self, request: SimRequest) -> SimResponse:
        """Una fattura, o il suo solo contenuto (``/payload``)."""
        alone = request.segments[-1] == "payload"
        arrival = self._arrival(request.segments[-2 if alone else -1])
        told = self._told(arrival, content=alone or _yes(request, "include_payload"))
        if not alone:
            return json_response(told)
        return SimResponse(200, {"Content-Type": "text/plain; charset=utf-8"}, told["payload"].encode())

    # ── gli aggiornamenti di una fattura inviata ──────────────────────
    def _proofs(self, request: SimRequest) -> SimResponse:
        if request.segments[-1] == "notification":
            return self._notification(request.segments[-2])
        document = self._service.find(request.query.get("send_id", ""))
        events = self._network.events(document) if document else []
        return json_response([self._update(document, place, event) for place, event in enumerate(events) if document])

    def _update(self, document: SimulatedDocument, place: int, event: MockEvent) -> dict[str, Any]:
        """Un aggiornamento (``Update``). Chi lo riceve lo ha letto."""
        state = self._service.dialect.word(document, event) if event.artifact else _SENT
        return {"id": f"{TEXT_MARK}U{place}-{document.key.removeprefix(TEXT_MARK)}", "send_id": document.key,
                "last_update": _instant(event.at), "state": state, "description": event.message, "errors": [],
                "is_read": True}

    def _notification(self, key: str) -> SimResponse:
        found = _UPDATE.fullmatch(key)
        document = self._service.find(TEXT_MARK + found[2]) if found else None
        events = self._network.events(document) if document else []
        if found is None or int(found[1]) >= len(events):
            raise _Wrong(404, _UNKNOWN)
        artifact = events[int(found[1])].artifact
        if artifact is None:
            return _problem(404, "The update has no notification file.", code="notification_not_available")
        return _download(artifact.content, artifact.name)

    # ── le notifiche ──────────────────────────────────────────────────
    def webhooks(self) -> list[Webhook]:
        """``receive.add``: dice quale fattura, e non che cosa c'è dentro."""
        told = []
        for place, arrival in enumerate(self._arrived(), 1):
            at = _instant(arrival.at)
            payload = {"UserId": 1, "ApiKeyId": 1, "CompanyId": self._company_id(arrival), "Method": "POST",
                       "Endpoint": "receive", "ApiVersion": 1, "StatusCode": 201, "DateTime": at, "Error": None,
                       "ResourceId": arrival.key, "UserAgent": None, "Success": True, "Id": place, "Created": at,
                       "Version": 1}
            told.append(self._service.hook(arrival.key, "IN", arrival.at, payload))
        return told


class InvoicetronicService(IntermediaryService):
    """Le fatture inviate, come ogni hub, e quelle ricevute."""

    inbox_class = _Inbox

    def route(self, request: SimRequest) -> str | None:
        parts = ("", "", *request.segments)
        if request.method == "GET" and isinstance(self.inbox, _Inbox):
            if parts[-1] == "company":
                return "inbox"
            if parts[-1] == "update":
                return "evidence"
            if parts[-2] == "receive" or (parts[-3], parts[-1]) == ("receive", "payload"):
                return "file"
        return super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if operation not in ("inbox", "file", "evidence"):
            return super().error(status, message, operation=operation)
        return _problem(status, message)


def _yes(request: SimRequest, name: str) -> bool:
    """:raises _Wrong: un sì o un no scritto in un altro modo."""
    written = request.query.get(name, "false").lower()
    if written not in ("true", "false"):
        raise _Wrong(400, f"{name}: true o false")
    return written == "true"


def _owner(companies: list[dict[str, Any]], vat: str, tax_code: str) -> dict[str, Any] | None:
    """L'azienda a cui arriva una fattura."""
    return next((one for one in companies
                 if (one["vat"] == f"IT{vat}" if vat else tax_code and one["fiscal_code"] == tax_code)), None)


def _problem(status: int, detail: str, **more: str) -> SimResponse:
    """``ProblemDetails`` (RFC 9457)."""
    return json_response({"status": status, "detail": detail, **more}, status).with_headers(
        **{"Content-Type": "application/problem+json"})
