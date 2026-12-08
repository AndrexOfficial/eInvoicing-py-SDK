"""Aruba Fatturazione Elettronica transport — uploads the rendered XML (base64).

Flow: signin (username/password → token) → upload → status.

Checked against Aruba's published documentation on 08/12/2026
(https://fatturazioneelettronica.aruba.it/apidoc/docs.html, v1.21.0, changelog
to 1.25.0). What that reading changed, because the previous version did not
match it:

* **signin** is ``application/x-www-form-urlencoded`` with
  ``grant_type=password`` (it was sent as JSON). The token lasts 30 minutes;
  it is renewed with the refresh token (valid 60 minutes) or a new signin, and
  a ``401`` on a call triggers one renewal and one repeat — a ``401`` means the
  call was not processed, so repeating it cannot duplicate an upload.
* **upload** takes ``dataFile`` (+ ``credential`` / ``domain`` for Aruba's
  automatic signature); a file that is already signed (``.p7m`` or a signed
  XML) goes to ``/services/invoice/uploadSigned``. The answer carries
  ``errorCode`` (``"0000"`` or ``""`` on success) and ``uploadFileName``: Aruba
  names the file itself, and that name is the id to ask the status with.
* **status** is ``GET /services/invoice/out/getByFilename?filename=…`` and
  speaks words — «Presa in carico», «Inviata», «Scartata», «Non consegnata»,
  «Recapito impossibile», «Consegnata», «Accettata», «Rifiutata», «Decorrenza
  termini», «Errore elaborazione» — not the four-letter codes read before,
  under which half of them came back ``unknown``.
* **callbacks**: ``createNotification`` carries the SdI notification itself
  (``notifyXmlBase64``), read here with :func:`einvoice.notifications.parse_sdi_receipt`
  so a rejection arrives with its error codes; ``updateInvoiceStatus`` says
  «Inviata» or «Errore Elaborazione».
* **demo**: ``demows`` / ``demoauth`` hosts, and in Demo only an SdI simulator
  (:meth:`ArubaTransport.simulate_sdi_notification`).
"""
from __future__ import annotations

import base64
import time
from typing import Any
from urllib.parse import urlencode

from ..enums import NotificationType
from ..errors import ProviderConfigError, ProviderError, ValidationError
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice
from ._http import request_json
from .base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)

_PROD, _DEMO = "https://ws.fatturazioneelettronica.aruba.it", "https://demows.fatturazioneelettronica.aruba.it"
_AUTH_PROD, _AUTH_DEMO = "https://auth.fatturazioneelettronica.aruba.it", "https://demoauth.fatturazioneelettronica.aruba.it"

#: «Stati delle fatture» (§8.1 of the documentation), lowercased.
_STATUS_MAP = {
    "presa in carico": STATUS_PENDING,
    "errore elaborazione": STATUS_ERROR,
    "inviata": STATUS_PENDING,
    "scartata": STATUS_REJECTED,
    "non consegnata": STATUS_NOT_DELIVERED,
    "recapito impossibile": STATUS_NOT_DELIVERED,
    "consegnata": STATUS_DELIVERED,
    "accettata": STATUS_ACCEPTED,
    "rifiutata": STATUS_REJECTED,
    "decorrenza termini": STATUS_ACCEPTED,
}
#: The four-letter forms this module used to read (``CONS``…). Kept so a host
#: that stored them, or a payload that still carries them, keeps working.
_LEGACY_CODES = {"INVI": "inviata", "SCAR": "scartata", "CONS": "consegnata", "MANC": "non consegnata",
                 "ACCE": "accettata", "RIFI": "rifiutata"}

#: ``notifyType`` of the createNotification callback → normalized type. The
#: values are the «Tipo Notifica SDI» column of the status table.
_NOTIFY_TYPES = {
    "RC": (NotificationType.DELIVERED, True),
    "NS": (NotificationType.REJECTED, False),
    "MC": (NotificationType.NOT_DELIVERED, True),
    "AT": (NotificationType.NOT_DELIVERED, True),
    "DT": (NotificationType.DEADLINE_PASSED, True),
    "NE": (NotificationType.OUTCOME, True),
    "NE_EC01": (NotificationType.OUTCOME, True),
    "NE_EC02": (NotificationType.OUTCOME, False),
}
_LEGACY_NOTIFY = {"CONS": "RC", "SCAR": "NS", "MANC": "MC", "ACCE": "NE_EC01", "RIFI": "NE_EC02"}

#: Values accepted by the Demo SdI simulator (§14.2).
SIMULATOR_NOTIFICATIONS = ("NS", "MC", "AT", "RC", "NE_EC01", "NE_EC02", "DT")

#: Renew the token this many seconds before Aruba says it expires.
_TOKEN_MARGIN = 60


def _status_word(raw: str | None) -> str:
    """«Non  consegnata » → ``non consegnata``; a legacy ``CONS`` → ``consegnata``."""
    text = " ".join((raw or "").split()).lower()
    legacy = _LEGACY_CODES.get(text.upper()) if len(text) == 4 else None
    return legacy or text


class ArubaTransport(Transport):
    name = "aruba"

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        if not (config.username and config.password):
            raise ProviderConfigError("Aruba: 'username' e 'password' richiesti")
        self.base = (config.base_url or (_DEMO if config.sandbox else _PROD)).rstrip("/")
        self.auth_base = (config.extra.get("auth_url") or (_AUTH_DEMO if config.sandbox else _AUTH_PROD)).rstrip("/")
        self._token: str | None = None
        self._refresh: str | None = None
        self._expires_at = 0.0

    @property
    def environment(self) -> str:
        """``sandbox`` on Aruba's Demo hosts, ``production`` on the live ones."""
        if self.base == _DEMO:
            return "sandbox"
        if self.base == _PROD:
            return "production"
        return "unknown"

    # ── authentication ─────────────────────────────────────────────────
    async def _signin(self, *, force: bool = False) -> str:
        if self._token and not force and time.monotonic() < self._expires_at:
            return self._token
        url = f"{self.auth_base}/auth/signin"
        data: dict[str, Any] | None = None
        if self._refresh:
            try:
                data = await request_json("POST", url, data={
                    "grant_type": "refresh_token", "refresh_token": self._refresh,
                }, timeout=self.config.timeout)
            except ProviderError:
                data = None  # refresh expired or revoked: a full signin follows
        if not data or not data.get("access_token"):
            data = await request_json("POST", url, data={
                "grant_type": "password",
                "username": self.config.username,
                "password": self.config.password,
            }, timeout=self.config.timeout)
        token = data.get("access_token")
        if not token:
            raise ProviderError("Aruba: signin senza token",
                                raw={k: v for k, v in data.items() if "token" not in k.lower()})
        self._token = str(token)
        self._refresh = data.get("refresh_token") or None
        try:
            lifetime = float(data.get("expires_in") or 1800)
        except (TypeError, ValueError):
            lifetime = 1800.0
        self._expires_at = time.monotonic() + max(lifetime - _TOKEN_MARGIN, 0)
        return self._token

    def _auth(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    async def _authorized(self, method: str, url: str, *, json: Any = None) -> dict:
        """One call with the token, renewed once on a ``401``."""
        token = await self._signin()
        try:
            return await request_json(method, url, headers=self._auth(token), json=json,
                                      timeout=self.config.timeout)
        except ProviderError as exc:
            if exc.raw.get("status_code") != 401:
                raise
        token = await self._signin(force=True)
        return await request_json(method, url, headers=self._auth(token), json=json,
                                  timeout=self.config.timeout)

    # ── sending ────────────────────────────────────────────────────────
    @staticmethod
    def _is_signed(rendered: RenderedDocument) -> bool:
        if rendered.filename.lower().endswith(".p7m"):
            return True
        # A FatturaPA signed in XAdES carries an enveloped signature. The
        # namespace alone proves nothing (an unsigned file may declare it);
        # a SignatureValue only exists once something has been signed.
        return b"SignatureValue" in rendered.content

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        invoice.validate()
        extra = self.config.extra
        body: dict[str, Any] = {"dataFile": base64.b64encode(rendered.content).decode("ascii")}
        if extra.get("sender_piva"):
            body["senderPIVA"] = extra["sender_piva"]          # only for TD26, per Aruba
        if extra.get("skip_extra_schema") is not None:
            body["skipExtraSchema"] = bool(extra["skip_extra_schema"])
        if self._is_signed(rendered):
            path = "/services/invoice/uploadSigned"
        else:
            path = "/services/invoice/upload"
            # Aruba's automatic signature, when the account has it.
            if extra.get("sign_credential"):
                body["credential"] = extra["sign_credential"]
                body["domain"] = extra.get("sign_domain", "")
        resp = await self._authorized("POST", f"{self.base}{path}", json=body)
        code = str(resp.get("errorCode") or "")
        if code not in ("", "0000"):
            raise ProviderError(f"Aruba: upload rifiutato ({code}): {resp.get('errorDescription') or ''}",
                                raw=resp)
        upload_name = resp.get("uploadFileName")
        if not upload_name:
            raise ProviderError("Aruba: upload senza uploadFileName", raw=resp)
        return SubmissionResult(transport=self.name, status=STATUS_SUBMITTED,
                                provider_id=str(upload_name), filename=str(upload_name),
                                message="XML caricato su Aruba", raw=resp)

    # ── status ─────────────────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        query = urlencode({"filename": provider_id, "includeFile": "false", "includePdf": "false"})
        resp = await self._authorized("GET", f"{self.base}/services/invoice/out/getByFilename?{query}")
        invoices = resp.get("invoices") or []
        first = invoices[0] if invoices and isinstance(invoices[0], dict) else {}
        word = _status_word(first.get("status") or resp.get("status"))
        status = _STATUS_MAP.get(word, STATUS_UNKNOWN)
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=status,
            sdi_id=str(resp["idSdi"]) if resp.get("idSdi") not in (None, "") else None,
            sdi_status=first.get("status") or None,
            message=first.get("statusDescription") or None,
            raw=resp,
        )

    # ── callbacks ──────────────────────────────────────────────────────
    def parse_notification(self, payload: dict) -> Notification | None:
        """Aruba's callbacks (``createNotification``, ``updateInvoiceStatus``).

        With ``notifyXmlBase64`` the SdI file itself is read, so a rejection
        carries its codes and an outcome its EC01/EC02.
        """
        sdi_id = payload.get("sdiIdentification") or payload.get("identificativoSdi")
        encoded = payload.get("notifyXmlBase64")
        if encoded:
            from ..notifications import parse_sdi_receipt
            try:
                receipt = parse_sdi_receipt(base64.b64decode(encoded))
            except (ValidationError, ValueError):
                receipt = None
            if receipt is not None:
                notification = receipt.to_notification()
                notification.sdi_id = notification.sdi_id or sdi_id
                notification.raw = {**notification.raw, "aruba": {
                    k: v for k, v in payload.items() if k != "notifyXmlBase64"}}
                return notification

        if "invoiceFileName" in payload and "status" in payload and "notifyType" not in payload:
            # updateInvoiceStatus: only «Inviata» or «Errore Elaborazione».
            if _status_word(payload.get("status")) == "errore elaborazione":
                return Notification(type=NotificationType.REJECTED, positive=False, sdi_id=sdi_id,
                                    message=payload.get("errorDescription") or "Errore elaborazione",
                                    raw=payload)
            return None

        code = str(payload.get("notifyType") or payload.get("tipoNotifica") or payload.get("status") or "")
        code = code.strip().upper()
        code = _LEGACY_NOTIFY.get(code[:4], code) if code[:4] in _LEGACY_NOTIFY else code
        entry = _NOTIFY_TYPES.get(code)
        if entry is None:
            return None
        ntype, positive = entry
        return Notification(type=ntype, positive=positive, sdi_id=sdi_id,
                            message=payload.get("descrizione") or payload.get("errorDescription"),
                            raw=payload)

    # ── demo only ──────────────────────────────────────────────────────
    async def simulate_sdi_notification(self, upload_name: str, notification_type: str) -> dict:
        """Ask Aruba's Demo SdI simulator for a notification on an uploaded file.

        ``notification_type``: one of :data:`SIMULATOR_NOTIFICATIONS`. Exists
        only in Demo («Nel solo ambiente di Demo»): refused on any other host.
        """
        if self.base != _DEMO:
            raise ProviderConfigError("Aruba: il simulatore SdI esiste solo nell'ambiente Demo")
        kind = notification_type.upper()
        if kind not in SIMULATOR_NOTIFICATIONS:
            raise ValidationError(f"Aruba: notifica simulata {notification_type!r} non prevista: "
                                  f"{', '.join(SIMULATOR_NOTIFICATIONS)}")
        return await self._authorized(
            "POST", f"{self.base}/services/sdisimulator/notificationOut",
            json={"invoiceFileName": upload_name, "notificationType": kind})
