"""Aruba Fatturazione Elettronica transport — uploads the rendered XML (base64).

Flow: signin (username/password → token) → upload → status.

Checked against Aruba's published documentation
(https://fatturazioneelettronica.aruba.it/apidoc/docs.html, v1.25.0, read on
26/12/2026). What the readings changed, because the previous version did not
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
* **trasmittente** (§7.1): il file deve indicare Aruba PEC S.p.A. come
  ``IdTrasmittente``, altrimenti la risposta è l'errore 0094. Chi renderizza
  passa ``transmitter=transport.transmitter``;
* **limiti** (§3, §7.3): un accesso al minuto per indirizzo IP, 30 invii e 12
  ricerche al minuto, e una quota oraria. Superata quella, ogni nuovo tentativo
  fa ripartire l'ora: un 429 non si ripete mai da qui;
* **ricezione**, ricevute di SdI ed esito committente: :mod:`._aruba_inbox`.
"""
from __future__ import annotations

import base64
import re
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode

from .._notice import notice
from ..enums import NotificationType
from ..errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice
from ._aruba_inbox import ArubaInbox, receiver_fields
from ._document import document_in
from ._fields import identifier
from ._http import request_json, require_api, require_list
from ._sdi import receipt_notification
from ._tokens import AccessToken, TokenShelf
from .base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    TransportConfig,
    TransportStatus,
)
from .base import Transport as Transport
from .environment import Environment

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
#: The refresh token lasts 60 minutes (§5.2).
_REFRESH_SECONDS = 3600 - _TOKEN_MARGIN

#: Attesa consigliata su un 429, che Aruba manda senza ``Retry-After``: un
#: accesso al minuto (§3); per il resto un'ora senza chiamate azzera la quota
#: (§7.3.3).
_SIGNIN_WAIT, _QUOTA_WAIT = 60.0, 3600.0
#: Quella di una ricerca: 12 al minuto (§3). La quota oraria conta solo gli invii (§7.3.4).
_SEARCH_WAIT = 60.0

#: Codici dei controlli sincroni (§7.6.1) che non parlano del documento.
_ERROR_CLASSES: dict[str, type[ProviderError]] = {
    "0001": ProviderError,          # errore imprevisto generico
    "0012": CredentialsRejected,    # autenticazione fallita
    "0013": ProviderError,          # errore di salvataggio
    "0093": CredentialsRejected,    # deleghe non valide
    "0095": ProviderUnreachable,    # servizio momentaneamente non disponibile
    "0097": ProviderError,          # spazio esaurito
}
#: «File già inviato di recente»: Aruba lo ha già preso in carico.
_ALREADY_SENT = "0034"

#: Quante pagine si scorrono cercando un documento (12 ricerche al minuto).
_SEARCH_PAGES, _PAGE_SIZE = 10, 100

_TRANSMITTER = re.compile(
    rb"<IdTrasmittente>\s*<IdPaese>\s*(\w+)\s*</IdPaese>\s*<IdCodice>\s*(\w+)\s*</IdCodice>")


def _near(stamp: object, day: date) -> bool:
    """``stamp`` è quel giorno. Aruba scrive un istante: la mezzanotte italiana
    in UTC è il giorno prima."""
    try:
        found = date.fromisoformat(str(stamp)[:10])
    except ValueError:
        return False
    return abs((found - day).days) <= 1


def _status_word(raw: str | None) -> str:
    """«Non  consegnata » → ``non consegnata``; a legacy ``CONS`` → ``consegnata``."""
    text = " ".join((raw or "").split()).lower()
    legacy = _LEGACY_CODES.get(text.upper()) if len(text) == 4 else None
    return legacy or text


class ArubaTransport(ArubaInbox):
    name = "aruba"
    preset_transports = ("aruba",)
    default_preset = "aruba"
    production_urls = (_PROD, _AUTH_PROD)
    sandbox_urls = (_DEMO, _AUTH_DEMO)
    transmitter = ("IT", "01879020517")

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config = self.config
        if not (config.username and config.password):
            raise ProviderConfigError("Aruba: 'username' e 'password' richiesti")
        base = self.route(config.base_url, live=_PROD, test=_DEMO)
        # L'accesso è un secondo host: un login di produzione dietro una prova
        # sarebbe un uso vero dell'account.
        auth = self.route(config.extra.get("auth_url"), live=_AUTH_PROD, test=_AUTH_DEMO,
                          field="auth_url")
        self.base, self.auth_base = str(base).rstrip("/"), str(auth).rstrip("/")
        self._shelf = TokenShelf(self._gate.inner, self.auth_base, config.username, config.password)

    # ── authentication ─────────────────────────────────────────────────
    async def _signin(self, *, rejected: str | None = None) -> str:
        """The access token, shared by the transports of this process.

        ``rejected`` is a token Aruba has just refused: it is renewed, unless
        another call already did.
        """
        async with self._shelf.lock():
            token = self._shelf.token
            if token and token.usable and token.value != rejected:
                return token.value
            data = await self._refreshed(token) if token and token.refreshable else None
            if not data or not data.get("access_token"):
                data = await self._access({"grant_type": "password", "username": self.config.username,
                                           "password": self.config.password})
            self._shelf.token = self._token_in(data)
            return self._shelf.token.value

    async def _refreshed(self, token: AccessToken) -> dict | None:
        try:
            return await self._access({"grant_type": "refresh_token", "refresh_token": token.refresh})
        except CredentialsRejected:
            return None  # refresh expired or revoked: a full signin follows

    async def _access(self, form: dict[str, Any]) -> dict:
        try:
            return await request_json("POST", f"{self.auth_base}/auth/signin", data=form,
                                      timeout=self.config.timeout, wire=self.wire, access=True)
        except RateLimited as exc:
            raise self._with_wait(exc, _SIGNIN_WAIT, "un accesso al minuto per indirizzo IP") from None

    @staticmethod
    def _with_wait(exc: RateLimited, seconds: float, rule: str) -> RateLimited:
        """``exc`` con l'attesa che Aruba documenta e la risposta non dice."""
        if exc.retry_after is not None:
            return exc
        return RateLimited(f"{exc} Aruba ammette {rule}: riprovare fra {seconds:.0f} s.",
                           raw={**exc.raw, "retry_after": seconds}, retry_after=seconds)

    @staticmethod
    def _token_in(data: dict) -> AccessToken:
        value = data.get("access_token")
        if not value:
            raise ProviderError("Aruba: signin senza token",
                                raw={k: v for k, v in data.items() if "token" not in k.lower()})
        try:
            lifetime = float(data.get("expires_in") or 1800)
        except (TypeError, ValueError):
            lifetime = 1800.0
        now = time.monotonic()
        return AccessToken(str(value), now + max(lifetime - _TOKEN_MARGIN, 0),
                           refresh=data.get("refresh_token") or None,
                           refresh_until=now + _REFRESH_SECONDS)

    def _auth(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    async def _authorized(self, method: str, url: str, *, json: Any = None, document: bool = True,
                          searching: bool = False) -> dict:
        """One call with the token, renewed once on a ``401``. ``document=False`` è una
        scrittura che non porta una fattura, ``searching`` una ricerca col suo limite."""
        token = await self._signin()
        try:
            return await self._call(method, url, token, json, document=document, searching=searching)
        except CredentialsRejected as exc:
            if exc.raw.get("status_code") != 401:
                raise
        return await self._call(method, url, await self._signin(rejected=token), json, document=document,
                                searching=searching)

    async def _call(self, method: str, url: str, token: str, json: Any, *, document: bool = True,
                    searching: bool = False) -> dict:
        # I parametri vanno a parte: un errore mostra l'indirizzo, e fra loro ci sono nomi di
        # file e partite IVA.
        address, _, query = url.partition("?")
        try:
            return await request_json(method, address, headers=self._auth(token), json=json, insist=False,
                                      params=dict(parse_qsl(query, keep_blank_values=True)) or None,
                                      timeout=self.config.timeout, wire=self.wire, document=document)
        except RateLimited as exc:
            if searching:
                raise self._with_wait(exc, _SEARCH_WAIT, "12 ricerche al minuto per indirizzo IP") from None
            raise self._with_wait(exc, _QUOTA_WAIT, "una quota oraria, che riparte a ogni tentativo"
                                  ) from None

    # ── sending ────────────────────────────────────────────────────────
    @staticmethod
    def _is_signed(rendered: RenderedDocument) -> bool:
        if rendered.filename.lower().endswith(".p7m"):
            return True
        # A FatturaPA signed in XAdES carries an enveloped signature. The
        # namespace alone proves nothing (an unsigned file may declare it);
        # a SignatureValue only exists once something has been signed.
        return b"SignatureValue" in rendered.content

    def _check_transmitter(self, rendered: RenderedDocument) -> None:
        """Il trasmittente del file è Aruba: altrimenti risponde 0094 e l'invio
        è sprecato."""
        content = rendered.content
        if rendered.filename.lower().endswith(".p7m"):
            from ..signer import extract_p7m
            try:
                content = extract_p7m(content)
            except ValueError:
                return  # non si legge da qui: lo dirà Aruba
        found = _TRANSMITTER.search(content)
        if found is None:
            return
        country, code = (part.decode("ascii", "replace").upper() for part in found.groups())
        if (country, code) == self.transmitter:
            return
        wrong = (f"Aruba: nel file il trasmittente (1.1.1 IdTrasmittente) è {country}{code}, e Aruba "
                 f"accetta solo {''.join(self.transmitter)}, Aruba PEC S.p.A. (errore 0094)")
        advice = "renderizzare con FatturaPARenderer(transmitter=transport.transmitter)."
        if self._gate.legacy:  # nella 0.12 rispondeva Aruba
            notice(f"{wrong}. Il file parte lo stesso; per non farlo rifiutare, {advice}")
            return
        raise ValidationError(f"{wrong}. Il file non è partito: {advice}")

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Upload the file.

        :raises DocumentRejected: a synchronous check of Aruba refused it.
        :raises OutcomeUnknown: the answer was lost (see :meth:`recover`).
        """
        invoice.validate()
        self._check_transmitter(rendered)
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
        if code == _ALREADY_SENT:
            return await self._already_sent(rendered, invoice, resp)
        if code not in ("", "0000"):
            kind = _ERROR_CLASSES.get(code, DocumentRejected)
            raise kind(f"Aruba: upload rifiutato ({code}): {resp.get('errorDescription') or ''}", raw=resp,
                       code=code)
        upload_name = identifier(resp.get("uploadFileName"))
        if upload_name is None:
            raise OutcomeUnknown("Aruba: la risposta all'upload non porta uploadFileName. Il file "
                                 "potrebbe essere stato preso: verificare prima di ritrasmettere.", raw=resp)
        return self._uploaded(upload_name, "XML caricato su Aruba", resp)

    def _uploaded(self, name: str | None, message: str, raw: dict, sdi_id: str | None = None) -> SubmissionResult:
        return SubmissionResult(transport=self.name, status=STATUS_SUBMITTED, provider_id=name,
                                sdi_id=sdi_id, filename=name, message=message, raw=raw)

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def _already_sent(self, rendered: RenderedDocument, invoice: Invoice, resp: dict) -> SubmissionResult:
        """0034: Aruba ha già questo file. Conta quello, col suo nome."""
        found = await self.recover(rendered, invoice)
        if found.result is not None:
            return found.result
        raise DocumentRejected(
            f"Aruba: file già inviato di recente e preso in carico ({_ALREADY_SENT}), ma non si trova "
            "fra quelli inviati con questo utente: cercarlo nel pannello.", raw=resp, code=_ALREADY_SENT)

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura fra quelle inviate (``findByUsername``), per numero
        e data. Se non c'è si può rimandare: un file già preso è rifiutato con
        0034, e in quel caso :meth:`transmit` restituisce quello di prima."""
        invoice = document_in(rendered, invoice)
        for page in range(1, _SEARCH_PAGES + 1):
            answer = await self._sent(invoice, page)
            for item in require_list("Aruba", answer, "content", "invoices"):
                if any(str(sent.get("number")) == str(invoice.number)
                       and _near(sent.get("invoiceDate"), invoice.date) for sent in item.get("invoices") or []):
                    return Recovery.received(self._uploaded(
                        identifier(item.get("filename")), "Trovata fra le fatture inviate su Aruba", item,
                        identifier(item.get("idSdi"))))
            if answer.get("last", True):
                return Recovery.not_received(
                    f"Aruba: la fattura {invoice.number} non è fra quelle inviate. Si può ritrasmettere.")
        return Recovery.unknown(
            f"Aruba: la fattura {invoice.number} non è fra le prime {_SEARCH_PAGES * _PAGE_SIZE} inviate da quel "
            "giorno, e le altre non sono state guardate. Si può ritrasmettere lo stesso file: se era arrivato "
            "Aruba lo rifiuta (0034).", safe_to_resend=True)

    async def _sent(self, invoice: Invoice, page: int) -> dict:
        """Una pagina delle fatture inviate dal giorno del documento in poi (§8.2)."""
        start = datetime.combine(invoice.date, datetime.min.time(), UTC) - timedelta(days=1)
        query = {"username": self.config.username, "size": _PAGE_SIZE, "page": page,
                 "startDate": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                 # Richiesti a un'utenza Premium, che invia per più cedenti.
                 "countrySender": invoice.seller.country_code, "vatcodeSender": invoice.seller.normalized_vat()}
        return await self._authorized("GET", f"{self.base}/services/invoice/out/findByUsername?"
                                             f"{urlencode(query)}")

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

    async def check_access(self) -> bool:
        """Chi è l'utente (``GET /auth/userInfo``, §5.3): sola lettura."""
        user = require_api("Aruba", await self._authorized("GET", f"{self.auth_base}/auth/userInfo"))
        account = user.get("accountStatus")
        if isinstance(account, dict) and account.get("expired") is True:
            # L'accesso riesce anche così: gli invii no.
            raise CredentialsRejected(
                f"Aruba: l'utenza è scaduta o sospesa (scadenza {account.get('expirationDate') or 'non indicata'})",
                raw={"accountStatus": account})
        return True

    # ── callbacks ──────────────────────────────────────────────────────
    def parse_notification(self, payload: dict) -> Notification | None:
        """Aruba's callbacks (``createNotification``, ``updateInvoiceStatus``).

        With ``notifyXmlBase64`` the SdI file itself is read, so a rejection
        carries its codes and an outcome its EC01/EC02.
        """
        sdi_id = payload.get("sdiIdentification") or payload.get("identificativoSdi")
        # Chi riceve fatture ha anche le notifiche di quelle arrivate a lui.
        ours = str(payload.get("inOut") or "OUT").upper() != "IN"
        sent = payload.get("invoiceFileName") or None if ours else None
        encoded = payload.get("notifyXmlBase64")
        if encoded:
            from ..notifications import parse_sdi_receipt
            try:
                receipt = parse_sdi_receipt(base64.b64decode(encoded))
            except (ValidationError, ValueError):
                receipt = None
            if receipt is not None:
                notification = receipt_notification(receipt) if ours else receipt.to_notification()
                notification.sdi_id = notification.sdi_id or sdi_id
                notification.raw = {**notification.raw, "aruba": {
                    k: v for k, v in payload.items() if k != "notifyXmlBase64"}}
                return notification

        if "invoiceFileName" in payload and "status" in payload and "notifyType" not in payload:
            # updateInvoiceStatus: only «Inviata» or «Errore Elaborazione».
            if _status_word(payload.get("status")) == "errore elaborazione":
                return Notification(type=NotificationType.REJECTED, positive=False, sdi_id=sdi_id,
                                    message=payload.get("errorDescription") or "Errore elaborazione",
                                    raw=payload, provider_id=sent)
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
                            raw=payload, provider_id=sent)

    # ── demo only ──────────────────────────────────────────────────────
    async def simulate_sdi_notification(self, upload_name: str, notification_type: str) -> dict:
        """Ask Aruba's Demo SdI simulator for a notification on an uploaded file.

        ``notification_type``: one of :data:`SIMULATOR_NOTIFICATIONS`. Exists
        only in Demo («Nel solo ambiente di Demo»): refused on any other host.
        """
        self._require_demo()
        kind = notification_type.upper()
        if kind not in SIMULATOR_NOTIFICATIONS:
            raise ValidationError(f"Aruba: notifica simulata {notification_type!r} non prevista: "
                                  f"{', '.join(SIMULATOR_NOTIFICATIONS)}")
        return await self._authorized(
            "POST", f"{self.base}/services/sdisimulator/notificationOut",
            json={"invoiceFileName": upload_name, "notificationType": kind})

    async def simulate_received_invoice(self, company_id: str = "") -> str:
        """Fa arrivare una fattura d'esempio (§14.1) e ne restituisce il nome, da passare a
        :meth:`fetch_received`. ``company_id`` è chi la riceve; se manca, quello della
        configurazione. Come sopra, solo in Demo."""
        self._require_demo()
        receiver = receiver_fields(company_id or self.config.company_id)
        if "vatcodeReceiver" not in receiver:
            raise ProviderConfigError("Aruba: per simulare una fattura ricevuta serve company_id, la partita IVA di "
                                      "chi la riceve")
        answer = await self._authorized("POST", f"{self.base}/services/sdisimulator/invoiceIn", document=False,
                                        json={**receiver, "fiscalcodeReceiver": None})
        return identifier(answer.get("invoiceFileName")) or ""

    def _require_demo(self) -> None:
        if self._gate.named not in (Environment.SANDBOX, Environment.SIMULATOR):
            raise ProviderConfigError("Aruba: il simulatore SdI esiste solo nell'ambiente Demo")
