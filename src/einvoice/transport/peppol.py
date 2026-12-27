"""PEPPOL Access Point transport (scaffold).

For EU B2G / cross-border you send the UBL (EN 16931) document through a
**certified PEPPOL Access Point**. Operating an AP yourself requires
certification; the common path is a provider that exposes a REST gateway. This
adapter encodes that gateway shape: POST the UBL with the participant
identifiers, then poll the message status.

Config: ``base_url`` (AP gateway) + ``api_key``. Sender and receiver are the
participants written in the document (:meth:`~einvoice.models.Party.peppol_endpoint`);
``extra`` may override them with ``sender_id`` (``0211:IT…``) and
``receiver_scheme`` (the scheme alone, before the SdI code or the VAT number).

Pair it with the ``ubl`` renderer (NOT FatturaPA — PEPPOL carries UBL/CII).
"""
from __future__ import annotations

import base64
from urllib.parse import quote

from ..enums import NotificationType
from ..errors import ProviderConfigError, ValidationError
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice, Party
from ._http import request_json, require_receipt
from ._legacy import vocabulary
from .base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)

_STATUS_MAP = {"sent": STATUS_PENDING, "delivered": STATUS_DELIVERED,
               "acknowledged": STATUS_ACCEPTED, "failed": STATUS_REJECTED, "rejected": STATUS_REJECTED}
#: Nella 0.12 un documento consegnato era la fine della storia.
_STATUS_BEFORE = {"delivered": STATUS_ACCEPTED}
#: Lo schema della partita IVA italiana, che la 0.12 metteva a chi non ne aveva uno.
_USUAL_SCHEME = "9906"

_UBL = "urn:oasis:names:specification:ubl:schema:xsd"


def _document_type(content: bytes) -> str:
    """Il tipo del documento UBL che viaggia: una nota di credito è un altro
    documento, e chi riceve può accettare solo uno dei due."""
    root = "CreditNote" if b":CreditNote-2" in content[:2000] else "Invoice"
    return f"{_UBL}:{root}-2::{root}"


def _participant(party: Party) -> str | None:
    """``schema:identificativo``, come lo scrive il documento UBL."""
    scheme, identifier = party.peppol_endpoint()
    return f"{scheme}:{identifier}" if scheme and identifier else None


class PeppolTransport(Transport):
    name = "peppol"
    preset_transports = ("peppol",)

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config, preset = self.config, self.preset
        base = self.route(config.base_url, live=preset.base_url if preset else None,
                          test=preset.sandbox_url if preset else None)
        if not base:
            raise ProviderConfigError("PEPPOL: 'base_url' dell'Access Point richiesto")
        if not config.api_key:
            raise ProviderConfigError("PEPPOL: 'api_key' richiesto")
        self.base = base.rstrip("/")
        self._words = vocabulary(self._gate.legacy, _STATUS_MAP, _STATUS_BEFORE)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": "application/json", "Accept": "application/json"}

    def _receiver(self, buyer: Party) -> str:
        scheme = self.config.extra.get("receiver_scheme")
        identifier = buyer.endpoint_id or buyer.sdi_code or buyer.vat_number
        found = f"{scheme}:{identifier}" if scheme and identifier else _participant(buyer)
        if not found and self._gate.legacy and (buyer.sdi_code or buyer.vat_number):
            found = f"{_USUAL_SCHEME}:{buyer.sdi_code or buyer.vat_number}"
        if not found:
            raise ValidationError("PEPPOL: manca il recapito Peppol del cliente. Compilare endpoint_id ed "
                                  "endpoint_scheme, o la sua partita IVA.")
        return found

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Consegna il documento all'access point.

        :raises ValidationError: il cliente non ha un recapito Peppol, scritto
            o ricavabile dalla partita IVA.
        """
        invoice.validate()
        body = {
            "documentTypeId": _document_type(rendered.content),
            "processId": "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0",
            "sender": self.config.extra.get("sender_id") or _participant(invoice.seller),
            "receiver": self._receiver(invoice.buyer),
            "payload": base64.b64encode(rendered.content).decode("ascii"),
        }
        resp = await request_json("POST", f"{self.base}/messages/outbound",
                                  headers=self._headers(), json=body,
                                  timeout=self.config.timeout, wire=self.wire)
        msg_id = require_receipt("PEPPOL", resp, resp.get("messageId") or resp.get("id"))
        return SubmissionResult(transport=self.name, status=STATUS_SUBMITTED, provider_id=msg_id,
                                filename=rendered.filename, message="UBL inviato via PEPPOL Access Point",
                                raw=resp)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        resp = await request_json("GET", f"{self.base}/messages/outbound/{quote(str(provider_id), safe='')}",
                                  headers=self._headers(), timeout=self.config.timeout,
                                  wire=self.wire)
        code = (resp.get("status") or "").lower()
        return TransportStatus(transport=self.name, provider_id=provider_id,
                               status=self._words.get(code, STATUS_UNKNOWN), sdi_status=code or None, raw=resp)

    def parse_notification(self, payload: dict) -> Notification | None:
        code = (payload.get("status") or payload.get("type") or "").lower()
        sent = str(payload.get("messageId") or payload.get("id") or "") or None
        if code in ("delivered", "acknowledged"):
            return Notification(type=NotificationType.DELIVERED, raw=payload, provider_id=sent)
        if code in ("failed", "rejected"):
            return Notification(type=NotificationType.REJECTED, positive=False, raw=payload, provider_id=sent)
        return None
