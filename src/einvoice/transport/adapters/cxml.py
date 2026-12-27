"""SAP Business Network (Ariba) e Coupa: la fattura in cXML, con una POST.

La fattura la scrivono ``_cxml_document`` e ``_cxml_networks``, la busta ``_cxml_envelope``; gli altri messaggi
di SAP stanno in ``_cxml_updates``. Qui ci sono le chiamate. Fonti, lette il 2026-12-26:
https://xml.cxml.org/current/cXMLReferenceGuide.pdf,
https://help.sap.com/doc/225179e7ec894118bc1d97cc28b66d15/2608/en-US/cxmlSolutions.pdf e
https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/supplier-integration-resources/cxml-examples/invoice-cxml-transmission-error-codes.

* Chi scrive si presenta dentro il messaggio: ``company_id`` è la sua identità, ``api_key`` il segreto
  condiviso. Il segreto non resta in ``transmitted`` né negli errori.
* ``extra["customer_id"]`` è l'identità del cliente: un testo, o un dizionario dalla partita IVA di ogni cliente
  alla sua identità. I domini sono ``extra["supplier_domain"]`` ed ``extra["customer_domain"]``.
* ``transmitted`` è il cXML partito, senza il segreto e senza gli allegati: il file della fattura non viaggia.
* L'esito è nello ``Status`` della risposta, che Coupa ripete nello stato HTTP. Una risposta che non è cXML non
  dice se il documento è arrivato.
* Le altre opzioni di ``extra`` sono in :class:`~._cxml_rows.InvoiceOptions`.
"""
from __future__ import annotations

import hmac
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4
from xml.sax.saxutils import escape

from ...enums import NotificationType
from ...errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
    WebhookRejected,
)
from ...formats.base import RenderedDocument
from ...lifecycle import Notification
from ...models import Invoice
from .._address import SIMULATOR_DOMAIN
from .._document import document_in
from .._http import RETRYABLE_STATUS, redact, request_json, require_tls
from .._hub_inbound import moment
from ..base import Recovery, SubmissionResult, TransportConfig
from ..environment import Environment
from ..generic_hub import GenericHubTransport
from ._cxml_document import InvoiceWriter
from ._cxml_envelope import (
    Answer,
    Envelope,
    Identity,
    answer_in,
    message_id,
    packed,
    parts_in,
    read_cxml,
    sent_secret,
    without_secret,
)
from ._cxml_networks import CoupaWriter, SapWriter
from ._cxml_rows import InvoiceOptions
from ._cxml_updates import (
    PendingUpdates,
    addresses_in,
    announced_in,
    data_request,
    pending_request,
    reply,
    requested,
    update_in,
)

if TYPE_CHECKING:
    from ..presets.model import ProviderPreset

__all__ = ["CoupaTransport", "PendingUpdates", "SapBusinessNetworkTransport"]

_XML = "text/xml; charset=UTF-8"
#: Gli stati HTTP con cui una rete rifiuta un messaggio, anche senza scrivere un cXML.
_REFUSALS = frozenset({400, 406, 409, 412, 417, 450})
#: ``Status`` di un intermediario che non ha consegnato, o fermo per poco: niente è stato preso.
_NOT_TAKEN = ("550", "551", "560")
#: Il contratto con cui il simulatore prova una fattura che non ne cita uno.
_SIMULATED_CONTRACT = "SIMULATOR-CONTRACT"
#: La rete di SAP, che è anche un destinatario.
_NETWORK = Identity("NetworkID", "AN01000000001")
#: «Cache these URLs for up to 24 hours».
_PROFILE_LASTS = timedelta(hours=24)
_ANID = re.compile(r"AN[0-9]+(-T)?", re.IGNORECASE)
_INVOICE_ID = re.compile(r"invoice id:\s*([\w-]+)", re.IGNORECASE)
#: ``InvoiceStatus/@type``: ciò che il cliente fa della fattura.
_STATES = {"processing": (NotificationType.DELIVERED, True), "reconciled": (NotificationType.OUTCOME, True),
           "paying": (NotificationType.OUTCOME, True), "paid": (NotificationType.OUTCOME, True),
           "rejected": (NotificationType.OUTCOME, False), "canceled": (NotificationType.OUTCOME, False)}


class CxmlTransport(GenericHubTransport):
    """Ciò che le due reti fanno nello stesso modo."""

    #: Chi scrive la fattura per questa rete.
    writer: type[InvoiceWriter] = InvoiceWriter
    #: Il dominio delle identità, quando non è detto.
    usual_domain = "NetworkID"
    send_path = ""
    #: La forma in cui si chiede la risposta, e ``Content-Disposition`` di un allegato.
    accepts, disposition = "text/xml", "attachment"

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        """Nel simulatore hanno valori di comodo anche le identità e il contratto."""
        return {**super().simulator_credentials(config, preset), "company_id": "SIMULATOR-SUPPLIER",
                "customer_id": "SIMULATOR-CUSTOMER", "contract": _SIMULATED_CONTRACT}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        self.options = InvoiceOptions()
        #: L'istante del primo invio di ogni messaggio: un tentativo ripetuto porta lo stesso.
        self._stamps: dict[str, str] = {}
        self._customers: dict[str, str] = {}
        with self._late:
            for given, what in ((self.config.api_key, "'api_key', il segreto condiviso (SharedSecret)"),
                                (self.config.company_id, "'company_id', l'identità del fornitore sulla rete")):
                if not given:
                    raise ProviderConfigError(f"{self.name}: serve {what}")
            customers = self.config.extra.get("customer_id") or ""
            self._customers = ({_bare(key): str(value) for key, value in customers.items()}
                               if isinstance(customers, Mapping) else {"": str(customers)})
            self.options = InvoiceOptions.read(self.config.extra, self.name)

    # ── la busta ───────────────────────────────────────────────────────
    def _customer(self, invoice: Invoice) -> Identity:
        """L'identità del cliente di questa fattura."""
        buyer = invoice.buyer
        keys = ("", *map(_bare, (buyer.tax_company_id(), buyer.normalized_vat(), buyer.normalized_tax_code())))
        found = next((self._customers[key] for key in keys if self._customers.get(key)), "")
        if not found:
            raise ValidationError(f"{self.name}: in extra['customer_id'] manca l'identità di questo cliente sulla "
                                  "rete. È un testo se il cliente è uno solo, o un dizionario dalla partita IVA di "
                                  "ogni cliente alla sua identità.")
        return Identity(str(self.config.extra.get("customer_domain") or self.usual_domain), found)

    def _envelope(self, customer: Identity) -> Envelope:
        from ... import __version__

        domain = str(self.config.extra.get("supplier_domain") or self.usual_domain)
        return Envelope(Identity(domain, str(self.config.company_id)), customer, str(self.config.api_key),
                        self.writer.version, f"einvoice/{__version__}", test=self._testing())

    def _testing(self) -> bool:
        """``deploymentMode`` è quello di prova."""
        return False

    def _moment(self) -> str:
        return self._now().isoformat(timespec="seconds")

    # ── l'invio ────────────────────────────────────────────────────────
    def preview(self, rendered: RenderedDocument, invoice: Invoice) -> bytes:
        """Il cXML che partirebbe, senza il segreto. Non apre connessioni.

        :raises ValidationError: ciò che manca alla fattura, o che cXML non sa dire.
        """
        self._late.tell()
        return without_secret(self._sealed(rendered, invoice)[0])

    def _sealed(self, rendered: RenderedDocument,
                invoice: Invoice) -> tuple[bytes, InvoiceWriter, Identity, dict[str, str]]:
        """Il messaggio, chi l'ha scritto, per chi è, e ciò che serve a ripeterlo uguale."""
        invoice = document_in(rendered, invoice)
        invoice.validate()
        customer, writer = self._customer(invoice), self.writer(invoice, self.options)
        content = writer.request()
        # Dipende da ciò che il messaggio porta: una fattura corretta dopo uno scarto ne ha un altro.
        payload_id = message_id(content, self.name, str(self.config.company_id), customer.value)
        stamp = self._stamps.setdefault(payload_id, self._moment())
        document = self._envelope(customer).sealed(content, payload_id=payload_id, timestamp=stamp)
        return document, writer, customer, {"payload_id": payload_id, "timestamp": stamp}

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Scrive la fattura in cXML e la manda.

        :raises ValidationError: ciò che manca, e ciò che cXML non sa dire. Niente è partito.
        :raises DocumentRejected: la rete l'ha respinta, col motivo.
        """
        self._late.tell()
        document, writer, customer, key = self._sealed(rendered, invoice)
        where = await self._address(customer)
        body, kind = packed(document, writer.files, disposition=self.disposition) if writer.files else (document, _XML)
        try:
            answer, _ = await self._post(where, body, kind, document=True)
        except OutcomeUnknown as exc:
            exc.raw.update(key)
            raise
        said = f"Fattura presa in carico da {self.name}" + (f": {answer.message}" if answer.message else "")
        if any(group.contract and group.contract.doc_id == _SIMULATED_CONTRACT for group in writer.placed.groups):
            said += (". Il contratto è di comodo: fuori dal simulatore la fattura cita l'ordine o il contratto del "
                     "cliente")
        result = self._submitted(rendered, self._receipt(answer, key["payload_id"]), {**answer.facts, **key}, said)
        result.transmitted = without_secret(document)
        return result

    async def _address(self, customer: Identity) -> str:
        """Dove si manda la fattura di questo cliente."""
        return "" if self.base.lower().endswith(self.send_path) else self.send_path

    def _receipt(self, answer: Answer, payload_id: str) -> str | None:
        """L'identificativo della fattura presso la rete."""
        return payload_id

    # ── le chiamate ────────────────────────────────────────────────────
    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        """Senza le intestazioni dell'accesso, che porterebbero il segreto. ``path`` può essere un indirizzo
        intero, già ammesso."""
        url, marked = self._gate.marked(path if "://" in path else f"{self.base}{path}", sent)
        require_tls(url)
        return await request_json(method, url, timeout=self.config.timeout, wire=self.wire, **marked)

    async def _post(self, where: str, body: bytes, kind: str, *, document: bool) -> tuple[Answer, list[bytes]]:
        """Un messaggio, la risposta e i documenti che la seguono.

        :raises ProviderError: lo ``Status`` dice di no, o la risposta non è un cXML.
        """
        try:
            told = await self._call("POST", where, content=body, document=document, keep=_speaks, read=_read,
                                    headers={"Content-Type": kind, "Accept": self.accepts})
            if "answer" not in told:
                error = OutcomeUnknown if document else ProviderError
                raise error(f"{self.name}: la risposta non è un cXML." + (
                    " La fattura potrebbe essere arrivata: verificare prima di ritrasmettere." if document
                    else " Controllare l'indirizzo."), raw={"body": str(told.get("_raw_text") or "")[:1000]})
            self._settle(told["answer"], document)
        except ProviderError as exc:
            # Il segreto è nel corpo della richiesta: una risposta che la ripete non deve mostrarlo.
            secrets = [str(self.config.api_key), escape(str(self.config.api_key))]
            exc.args = tuple(redact(str(part), secrets) for part in exc.args)
            exc.raw = {name: redact(value, secrets) if isinstance(value, str) else value
                       for name, value in exc.raw.items()}
            raise
        return told["answer"], told["parts"]

    def _settle(self, answer: Answer, document: bool) -> None:
        """Il codice di ``Status`` ha il significato degli stati HTTP."""
        code = answer.code
        if code.startswith("2"):
            return
        kind, doubt = ProviderError, ""
        if code in ("401", "403"):
            kind = CredentialsRejected
        elif code in _NOT_TAKEN:
            kind = ProviderUnreachable
        elif code.startswith("4") and code != "402":
            kind = DocumentRejected if document else ProviderError
        elif not code.startswith("4") and document:
            kind, doubt = OutcomeUnknown, " La fattura potrebbe essere arrivata: verificare prima di ritrasmettere."
        raise kind(f"{self.name}: {answer.message or 'richiesta respinta'} (Status {code}).{doubt}",
                   raw=answer.facts, code=code)


class SapBusinessNetworkTransport(CxmlTransport):
    """SAP Business Network (Ariba).

    Dopo la risposta SAP applica le regole del cliente: chi non le passa riceve un'email, e nessun messaggio.
    Gli stati che il cliente dà alla fattura arrivano a un indirizzo di chi integra (:meth:`answer_to`,
    :meth:`parse_notification`) o si prendono dalla coda (:meth:`pending_updates`).
    """

    writer = SapWriter
    send_path = "/service/transaction/cxml.asp"

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        #: Destinatario → quando SAP ha detto gli indirizzi, e quali.
        self._profiles: dict[str, tuple[datetime, dict[str, str]]] = {}
        with self._late:
            for identity in (self.config.company_id, *self._customers.values()):
                self._require_kind(str(identity))

    def _require_kind(self, identity: str) -> None:
        """Un conto di prova ha un ANID che finisce per «-T»: l'indirizzo è lo stesso della produzione."""
        found, environment = _ANID.fullmatch(identity), self._gate.environment
        if found is None or self._gate.legacy or environment is Environment.SIMULATOR:
            return
        if bool(found[1]) is (environment is Environment.PRODUCTION):
            raise ProviderConfigError(
                f"{self.name}: l'ANID di un conto di prova finisce per «-T», quello di un conto vero no. "
                f"In {environment.value!r} 'company_id' ed extra['customer_id'] vanno scritti di conseguenza.")

    def _testing(self) -> bool:
        return (str(self.config.company_id).upper().endswith("-T")
                or self._gate.environment is Environment.SIMULATOR)

    def _envelope(self, customer: Identity) -> Envelope:
        """``extra["customer_system"]`` è il sistema del cliente, dove ne ha più d'uno."""
        envelope = super()._envelope(customer)
        system = str(self.config.extra.get("customer_system") or "")
        return envelope if customer == _NETWORK else envelope.for_system(system)

    # ── gli indirizzi ──────────────────────────────────────────────────
    async def _ask(self, content: ET.Element, receiver: Identity, where: str) -> tuple[Answer, list[bytes]]:
        """Un messaggio che non porta una fattura."""
        document = self._envelope(receiver).sealed(content, payload_id=f"{uuid4().hex}@einvoice",
                                                   timestamp=self._moment(), dtd="cXML")
        return await self._post(where, document, _XML, document=False)

    async def _where(self, request: str, receiver: Identity) -> str:
        """L'indirizzo che SAP dà per un tipo di messaggio a un destinatario. Vale 24 ore."""
        known = self._profiles.get(receiver.value)
        if known is None or self._now() - known[0] >= _PROFILE_LASTS:
            usual = await super()._address(receiver)
            answer, _ = await self._ask(ET.Element("ProfileRequest"), receiver, usual)
            known = self._profiles[receiver.value] = (self._now(), addresses_in(answer.response))
        found = known[1].get(request)
        if not found:
            raise ProviderError(f"{self.name}: SAP non dà un indirizzo per {request} a questo destinatario. Va "
                                "controllato che la relazione sulla rete sia attiva. Nessun documento è partito.")
        return self._checked(found)

    def _checked(self, url: str) -> str:
        """L'indirizzo riceverà il segreto: dev'essere della stessa rete di quello configurato."""
        ours, given = urlsplit(self.base), urlsplit(url)
        network = ".".join((ours.hostname or "").removesuffix(f".{SIMULATOR_DOMAIN}").split(".")[-2:])
        host = (given.hostname or "").removesuffix(f".{SIMULATOR_DOMAIN}")
        if given.scheme != ours.scheme or not f".{host}".endswith(f".{network}"):
            raise ProviderError(f"{self.name}: la risposta di SAP porta a un indirizzo che non è della sua rete. "
                                "Nessun documento è partito.")
        return str(self.route(url, field="ProfileResponse"))

    async def _address(self, customer: Identity) -> str:
        return await self._where("InvoiceDetailRequest", customer)

    async def check_access(self) -> bool:
        """Gli indirizzi della rete: si leggono solo con l'identità e il segreto giusti."""
        self._late.tell()
        self._profiles.pop(_NETWORK.value, None)
        await self._ask(ET.Element("ProfileRequest"), _NETWORK, await super()._address(_NETWORK))
        return True

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Lo stesso messaggio si può ripetere: SAP non genera una seconda fattura da un ``payloadID`` già visto."""
        if raw and raw.get("payload_id") and raw.get("timestamp"):
            self._stamps[str(raw["payload_id"])] = str(raw["timestamp"])
        return Recovery.unknown(
            f"{self.name}: rimandare la stessa fattura non ne crea una seconda, perché porta lo stesso payloadID. "
            "SAP non lo dice nella risposta: l'esito si vede nel conto.", safe_to_resend=True)

    # ── gli stati del cliente ──────────────────────────────────────────
    async def pending_updates(self, *, after: str = "", limit: int = 20) -> PendingUpdates:
        """Gli stati in coda, per chi nel conto ha scelto di venirli a prendere.

        ``after`` è il ``mark`` della lettura precedente: con quello SAP cancella i messaggi già dati, quindi si
        passa dopo averli salvati. Si ripete finché ``payloads`` è vuoto, almeno una volta l'ora.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit va da 1 a 100")
        self._late.tell()
        answer, _ = await self._ask(pending_request(after, limit), _NETWORK,
                                    await self._where("GetPendingRequest", _NETWORK))
        numbers, payloads = announced_in(answer.response), []
        for number in numbers:
            _, parts = await self._ask(data_request(number), _NETWORK, await self._where("DataRequest", _NETWORK))
            payloads += [{"body": part, "content_type": _XML} for part in parts if read_cxml(part) is not None]
        return PendingUpdates(tuple(payloads), answer.timestamp if numbers else after)

    def parse_notification(self, payload: dict) -> Notification | None:
        """Lo stato che il cliente ha dato a una fattura, dal messaggio com'è arrivato: ``{"body": …}``.

        ``raw`` porta anche numero e data: un cliente può non ripetere il ``payloadID``, e allora
        ``provider_id`` manca.
        """
        told = update_in(payload.get("body") or b"")
        kind = _STATES.get(str(told.get("status"))) if told else None
        if told is None or kind is None:
            return None
        return Notification(type=kind[0], positive=kind[1], message=told.get("message"), at=moment(told.get("at")),
                            raw=told, provider_id=told.get("payload_id"))

    def answer_to(self, payload: Mapping[str, Any], *, url: str) -> bytes:
        """La risposta da dare a un messaggio di SAP, dopo aver controllato chi lo manda.

        ``url`` è l'indirizzo pubblico che li riceve. SAP lo chiede con un ``ProfileRequest`` e manda gli stati lì;
        agli altri messaggi si risponde «ricevuto».

        :raises WebhookRejected: il messaggio non porta il segreto di questo conto. Si risponde 401.
        """
        self._late.tell()
        if urlsplit(url).scheme != "https":
            raise ValueError("url: SAP manda gli stati solo a un indirizzo https")
        body = payload.get("body") or b""
        root = read_cxml(body.encode() if isinstance(body, str) else bytes(body))
        given = sent_secret(root) if root is not None else ""
        if root is None or not hmac.compare_digest(given.encode(), str(self.config.api_key).encode()):
            raise WebhookRejected(f"{self.name}: il messaggio non porta il segreto condiviso di questo conto")
        asks = requested(root) == "ProfileRequest"
        return reply(self.writer.version, payload_id=f"{uuid4().hex}@einvoice", now=self._now(),
                     profile_url=url if asks else "")


class CoupaTransport(CxmlTransport):
    """Coupa: ``base_url`` è l'istanza del cliente, che dà anche il segreto.

    Una lettura dello stato non è pubblicata per i fornitori. Un numero di fattura già usato è respinto con 417,
    lo stesso codice di un ordine sbagliato.
    """

    writer = CoupaWriter
    usual_domain = "DUNS"
    send_path = "/cxml/invoices"
    accepts, disposition = "application/xml", "inline"

    def _receipt(self, answer: Answer, payload_id: str) -> str | None:
        """Il numero che Coupa dà alla fattura: «Successful - invoice id: 9532»."""
        found = _INVOICE_ID.search(answer.said)
        return found[1] if found else None


# ── leggere una risposta ───────────────────────────────────────────────


def _bare(value: str | None) -> str:
    return "".join(ch for ch in (value or "").upper() if ch.isalnum())


def _pieces(resp: Any) -> list[bytes]:
    return parts_in(resp.content, str(resp.headers.get("Content-Type") or "")) or [b""]


def _speaks(resp: Any) -> bool:
    """Un rifiuto scritto dalla rete, e non da ciò che le sta davanti."""
    return resp.status_code in _REFUSALS or (
        resp.status_code not in RETRYABLE_STATUS and answer_in(_pieces(resp)[0]) is not None)


def _read(resp: Any) -> dict[str, Any] | None:
    """La risposta e i documenti che la seguono. Un rifiuto senza cXML si legge dallo stato HTTP."""
    first, *rest = _pieces(resp)
    answer = answer_in(first)
    if resp.status_code < 300:
        return {"answer": answer, "parts": rest} if answer is not None else None
    if answer is None or answer.code.startswith("2"):
        said = " ".join(re.sub(r"<[^>]*>", " ", resp.text[:2000]).split())[:300]
        answer = Answer(str(resp.status_code), "", said, "", ET.Element("Response"))
    return {"answer": answer, "parts": rest}
