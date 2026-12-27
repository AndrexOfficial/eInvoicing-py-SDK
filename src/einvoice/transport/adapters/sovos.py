"""Sovos, «Indirect Tax API»: una fattura già scritta nella busta di Sovos, per Germania, Francia e
Italia.

Il contratto sta sotto https://docs.sovos.com/en/e-invoicing/, letto il 2026-12-26: le chiamate in
``indirect-tax-api/e-invoicing/`` (``documents-endpoints`` e ``notifications-endpoints``), la chiave di
idempotenza in ``indirect-tax-api/how-indirect-tax-api-works/idempotent-requests``, il resto nelle guide
``germany``, ``france`` e ``italy`` di ``compliance-network-implementation-guide/``.

* Lo stato non ha una chiamata sua: si legge fra le notifiche del documento. Sovos le tiene sette giorni,
  o un giorno da quando qualcuno le segna come lette.
* Una fattura ricevuta è una notifica anche lei, e il suo identificativo è quello.
* La risposta a un invio con una chiave resta per un giorno, errori compresi: chi ripete la rilegge.
* In Francia si risponde a una fattura mandando un altro documento (:mod:`._sovos_answers`).
"""
from __future__ import annotations

import base64
import hashlib
import re
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from ..._clock import start_of
from ...errors import OutcomeUnknown, ProviderError, ValidationError
from ...formats.base import InvoiceRenderer, RenderedDocument, get_renderer
from ...lifecycle import Notification
from ...models import Invoice
from ...naming import safe_filename
from .._document import document_in
from .._fields import identifier, read_path
from .._http import json_answer, require_api, require_list, require_receipt
from .._hub_inbound import _suffix, document_bytes, moment
from ..base import STATUS_UNKNOWN, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import ResponseShape
from ._french_invoice import french_invoice_in, specimen_renderer
from ._lifecycle import justified
from ._links import linked_file
from ._sovos_answers import COLLECTED, EXPLAINED, sealed_answer
from ._sovos_envelope import Company, company_of, enveloped
from ._sovos_status import Notice, deciding, kind_of, notice_of, read_response, without_content

if TYPE_CHECKING:
    from ..presets.model import ProviderPreset

__all__ = ["SovosTransport"]

_DOCUMENTS = "/v1/documents"
_OF_DOCUMENT = "/v1/documents/{country}/{id}/notifications?includeAcknowledged=true"
_QUEUE = "/v1/notifications/{country}"
_NOTICE = "/v1/notifications/{country}/{id}"
_SENT, _ARRIVED = "0", "1"
_KEY = "x-idempotency-Key"
#: Il gestionale di chi non ne ha configurato uno suo (``SenderSystemId``).
_SYSTEM = "DefaultSystemERP"
#: Quanto può essere lunga la busta in Base64: una richiesta arriva a 5 MB con ciò che le sta attorno.
_MAX_DATA = 4_999_000
#: Quante notifiche in una pagina: quelle che Sovos dà se non si chiede altro.
_PAGE = 50
#: Da quando un errore è una risposta di prima: gli orologi possono non andare insieme.
_BEFORE = timedelta(minutes=5)
_TURNS = 3
_WRITTEN = re.compile(r'"timestamp"\s*:\s*"?(\d{9,})')
#: Gli indirizzi protetti degli allegati sono suoi: solo lì va il token.
_OWNER = "sovos.com"
#: Il solo paese per cui descrive come si risponde a una fattura.
_FRANCE = "FR"


class SovosTransport(GenericHubTransport):
    """La «Indirect Tax API» di Sovos, per un'azienda di un paese.

    Il paese è quello con cui comincia ``company_id``, o ``extra["country"]``. ``extra["erp_system_id"]``
    è il nome del gestionale configurato presso Sovos (``SenderSystemId``), ed
    ``extra["inbound_erp_system_id"]`` quello di ciò che arriva, se è un altro.
    """

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        """Un'azienda d'esempio al posto di quella che manca: il paese si legge dal suo numero."""
        from ..rehearsal import specimen_tax_id

        missing = super().simulator_credentials(config, preset)
        if "company_id" in missing and not config.company_id:
            country = str(config.extra.get("country") or "DE").upper()
            missing["company_id"] = f"{country}{specimen_tax_id(country)}"
        return missing

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        self._company = Company("", "")
        with self._late:
            self._company = company_of(self.config.company_id, self.config.extra.get("country"))
        self._system = str(self.config.extra.get("erp_system_id") or _SYSTEM)
        self._inbound_system = str(self.config.extra.get("inbound_erp_system_id") or self._system)

    def _specimen_renderer(self, invoice: Invoice) -> InvoiceRenderer | None:
        """Il file che Sovos prende dipende dal paese dell'azienda."""
        if self._company.country == "IT":
            return get_renderer("fatturapa")
        return specimen_renderer(invoice) if self._company.country == _FRANCE else None

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        """Le pagine di Sovos dicono il tipo del contenuto anche nelle letture. Un errore porta i suoi codici."""
        headers = {"Content-Type": "application/json", **(sent.get("headers") or {})}
        return await super()._send(method, path, token, {"explain": _said, **sent, "headers": headers})

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il documento nella busta del paese dell'azienda.

        :raises ValidationError: Sovos non prende questo file per quel paese, o gli manca ciò che serve a
            consegnarlo.
        """
        invoice.validate()
        self._late.tell()
        reference = self._reference(rendered, invoice)
        envelope = enveloped(rendered, invoice, self._company, reference=reference, system=self._system, at=self._now())
        body = _packed(envelope)
        if len(body["data"]) > _MAX_DATA:
            raise ValidationError(f"{self.name}: il documento è troppo grande. Una richiesta arriva a 5 MB, e il file "
                                  "ci sta scritto due volte in Base64: ne passano circa 2,8.")
        answer = await self._delivered(body, self._idempotency_key(rendered), reference)
        document = require_receipt(self.name, answer, read_path(answer, "data.documentId"))
        if document is None:
            raise OutcomeUnknown(f"{self.name}: la risposta non porta l'identificativo del documento. Cercarlo "
                                 "prima di ritrasmettere.", raw=answer)
        return self._submitted(rendered, document, answer, f"Documento preso in carico da {self.name}")

    def _reference(self, rendered: RenderedDocument, invoice: Invoice) -> str:
        """Come il documento si chiama nelle notifiche (``SenderDocumentId``): il numero, e un pezzo della
        chiave per distinguerlo da uno corretto con lo stesso numero."""
        return f"{document_in(rendered, invoice).number}-{self._idempotency_key(rendered)[:8]}"

    async def _delivered(self, body: dict[str, str], key: str, reference: str, *,
                         document: bool = True) -> dict[str, Any]:
        """La risposta all'invio.

        Per un giorno Sovos ripete a una chiave la prima risposta, anche se era un errore che nel frattempo è
        stato risolto (un'azienda da attivare). Un errore scritto prima di adesso è quello: si riparte con
        una chiave che ne discende, sempre la stessa. Se era un errore del servizio il documento può essere
        passato, e prima si cerca.

        :raises OutcomeUnknown: Sovos ha già una richiesta per questo documento.
        """
        for turn in range(_TURNS):
            try:
                return await self._call("POST", _DOCUMENTS, json=body, headers=self._named(key), document=document)
            except ProviderError as exc:
                exc.raw["correlation_id"] = key
                if exc.raw.get("status_code") == 409:
                    raise OutcomeUnknown(f"{self.name} ha già una richiesta per questo documento. Cercarlo prima di "
                                         f"ritrasmettere. {exc}", raw=exc.raw) from None
                before = self._written_before(exc)
                if before is None or turn == _TURNS - 1:
                    raise
                theirs = isinstance(exc, OutcomeUnknown) or int(exc.raw.get("status_code") or 0) >= 500
                found = await self._found(reference) if theirs else None
                if found is not None:
                    return found
                key = _descending(key, before)
        raise AssertionError("nessun tentativo")  # pragma: no cover

    def _named(self, key: str) -> dict[str, str]:
        """La chiave, anche al posto dell'identificativo con cui l'assistenza di Sovos ritrova un invio: quello
        della guida italiana ha un altro nome, ed è obbligatorio."""
        names = [_KEY, "x-correlationId", *(["X-Sovos-Correlation-Id"] if self._company.country == "IT" else [])]
        return dict.fromkeys(names, key)

    def _written_before(self, exc: ProviderError) -> str | None:
        """L'istante di una risposta d'errore che Sovos aveva già dato."""
        written = _WRITTEN.search(str(exc.raw.get("body") or ""))
        at = moment(written[1]) if written else None
        return written[1] if written and at is not None and self._now() - at > _BEFORE else None

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Cerca il documento fra le notifiche, col nome che gli ha dato :meth:`transmit`."""
        self._late.tell()
        found = await self._found(self._reference(rendered, invoice))
        if found is not None:
            return Recovery.received(self._submitted(rendered, read_path(found, "data.documentId"), found,
                                                     f"Trovato fra le notifiche di {self.name}"))
        return Recovery.unknown(f"{self.name}: fra le notifiche il documento non c'è, o non c'è ancora. Rimandarlo non "
                                "ne crea un secondo, perché porta la stessa chiave: vale per 24 ore.",
                                safe_to_resend=True)

    async def _found(self, reference: str) -> dict[str, Any] | None:
        """Il documento che si chiama così, nella forma della risposta a un invio."""
        for one in await self._queue(_SENT, self._system, senderDocumentId=reference, includeAcknowledged="true"):
            document = identifier(read_path(one, "metadata.documentId"))
            if document and str(read_path(one, "metadata.erpDocumentId")) == reference:
                return {"data": {"documentId": document}, "notification": without_content(one)}
        return None

    # ── le notifiche ───────────────────────────────────────────────────
    async def _queue(self, direction: str, system: str, **more: str) -> list[dict[str, Any]]:
        return require_list(self.name, await self._asked(direction, system, more), "data.notifications",
                            "notificationId")

    async def _asked(self, direction: str, system: str, more: dict[str, str]) -> dict[str, Any]:
        """Una pagina della coda delle notifiche dell'azienda."""
        wanted = {"sourceSystemId": system, "taxId": self._company.number, "processType": direction, **more}
        return await self._call("GET", f"{self._path('', _QUEUE, country=self._company.country)}?{urlencode(wanted)}")

    async def _notices(self, provider_id: str) -> list[Notice]:
        """Le notifiche di un documento inviato. Leggerle non le segna."""
        path = self._path("", _OF_DOCUMENT, country=self._company.country, id=provider_id)
        try:
            listed = require_list(self.name, await self._call("GET", path), "data.notifications", "notificationId")
        except ProviderError as exc:
            if exc.raw.get("status_code") != 404:
                raise
            return []
        return [await self._read_notice(one) for one in listed if not _is_arrival(one)]

    async def _read_notice(self, raw: dict[str, Any]) -> Notice:
        """La notifica letta, col suo contenuto anche dove Sovos ne dà solo l'indirizzo."""
        found = notice_of(raw, self._company.country)
        link = identifier(raw.get("contentUrl"))
        if found.response is not None or not link:
            return found
        try:
            return notice_of(raw, self._company.country, await self._linked(link))
        except ProviderError:
            if not found.code:
                raise
            return found  # il codice c'è: manca il motivo

    async def _linked(self, link: str) -> bytes:
        """Il file a un indirizzo di Sovos: di solito è aperto, e dove l'azienda lo ha voluto protetto
        serve il token."""
        content, _name = await linked_file(
            self, link, access=self._access.headers(await self._access.token()), owner=_OWNER)
        return content

    async def check_access(self) -> bool:
        """Una lettura della coda: dice anche se l'azienda e il gestionale sono quelli."""
        self._late.tell()
        await self._queue(_SENT, self._system, page="1", perPage="1")
        return True

    # ── lo stato e le prove ────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """L'esito che le notifiche del documento raccontano, e il motivo.

        Senza notifiche è ``unknown``: è presto, o Sovos non le tiene più.
        """
        self._late.tell()
        notices = await self._notices(provider_id)
        told = {"notifications": [one.raw for one in notices]}
        chosen = deciding(notices, self._normalize)
        if chosen is None:
            return TransportStatus(
                transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN, raw=told,
                message=f"{self.name}: per questo documento non c'è una notifica con l'esito. O è presto, o è passato "
                        "il tempo per cui restano: sette giorni, uno se qualcuno le ha segnate come lette.")
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=self._normalize(chosen.word) or STATUS_UNKNOWN,
            sdi_id=next((one.sdi_id for one in reversed(notices) if one.sdi_id), None), sdi_status=chosen.word,
            message=chosen.message, raw=told)

    def parse_notification(self, payload: dict) -> Notification | None:
        """L'esito dentro una notifica mandata da Sovos. Il motivo c'è se porta il contenuto; altrimenti lo dà
        :meth:`fetch_status`. Il paese non è scritto: vale quello di questa azienda."""
        if _is_arrival(payload):
            return None
        notice = notice_of(payload, self._company.country)
        kind = kind_of(notice, self._normalize(notice.word)) if not notice.tax_only else None
        if kind is None:
            return None
        return Notification(type=kind[0], positive=kind[1], sdi_id=notice.sdi_id, message=notice.message, at=notice.at,
                            raw=payload, provider_id=identifier(read_path(payload, "metadata.documentId")))

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Le risposte di Sovos ai passi che contano, e ciò che allegano: il documento mandato e le notifiche
        dell'autorità. I PDF e le copie nel formato di Sovos restano fuori."""
        self._late.tell()
        found: list[Evidence] = []
        for notice in await self._notices(provider_id):
            if not notice.proof:
                continue
            files = [("receipt", notice.content)]
            for one in notice.response.attachments if notice.response else ():
                if not one.rendering:
                    files.append(("original" if one.original else "receipt",
                                  one.content or await self._linked(one.link)))
            for kind, content in files:
                if content and content not in [known.content for known in found]:
                    found.append(self._kept(provider_id, notice, kind, content))
        return found

    def _kept(self, provider_id: str, notice: Notice, kind: str, content: bytes) -> Evidence:
        return Evidence(self.name, provider_id, kind, content, at=notice.at, raw=notice.raw,
                        filename=safe_filename(provider_id, notice.word, suffix=_suffix(content)))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture arrivate e non ancora segnate; con ``since`` anche quelle già prese.

        Segnarne una sposta le altre: le pagine si leggono tutte prima, o si riparte dalla prima. Dove gli
        allegati stanno dentro la notifica, e non a un indirizzo, Sovos ne dà al massimo dieci per pagina
        (``limit=10``).
        """
        self._late.tell()
        page, size = int(after or 1), max(1, min(limit, _PAGE))
        answer = await self._asked(_ARRIVED, self._inbound_system, {
            "page": str(page), "perPage": str(size), "includeAcknowledged": "false" if since is None else "true"})
        listed = require_list(self.name, answer, "data.notifications", "notificationId")
        start = start_of(since) if since is not None else None
        arrived = [one for one in (notice_of(raw, self._company.country) for raw in listed)
                   if one.ready and (start is None or one.at is None or one.at >= start)]
        total = read_path(answer, "data.pageState.totalEntries")
        more = page * size < int(total) if total is not None else len(listed) == size
        return ReceivedPage(transport=self.name, next=str(page + 1) if more and listed else None,
                            documents=[self._arrived(one, confirmed=False if start is None else None)
                                       for one in arrived])

    def _arrived(self, notice: Notice, **known: Any) -> ReceivedDocument:
        return ReceivedDocument(**{"transport": self.name, "provider_id": str(notice.raw.get("notificationId")),
                                   "received_at": notice.at, "sdi_id": notice.sdi_id, "raw": notice.raw, **known})

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """La fattura di una notifica: l'originale, e dove non c'è quella nel formato del gestionale."""
        self._late.tell()
        answer = await self._call("GET", self._path("", _NOTICE, country=self._company.country, id=provider_id))
        raw = read_path(answer, "data.notification")
        if not isinstance(raw, dict):
            raise ProviderError(f"{self.name}: la risposta non porta la notifica.", raw=answer)
        content = await self._invoice_in(raw)
        return self._arrived(notice_of(raw, self._company.country), provider_id=provider_id, content=content,
                             filename=safe_filename(provider_id, suffix=_suffix(content), fallback="documento"))

    async def _invoice_in(self, raw: dict[str, Any]) -> bytes:
        """:raises ProviderError: la notifica non porta la fattura."""
        given = document_bytes(raw.get("content"))
        if given is None and raw.get("contentUrl"):
            given = await self._linked(str(raw["contentUrl"]))
        response = read_response(given)
        if given is not None and response is None:
            return given  # in Francia il contenuto può essere la fattura
        files = response.attachments if response else ()
        chosen = next((one for one in files if one.original), None) or next(
            (one for one in files if one.converted), None)
        if chosen is None:
            raise ProviderError(f"{self.name}: la notifica non porta la fattura. Fra gli allegati configurati presso "
                                "Sovos per questo gestionale manca il documento originale (Legal).",
                                raw=without_content(raw))
        return chosen.content or await self._linked(chosen.link)

    async def confirm_received(self, provider_id: str) -> None:
        """Segna la notifica come letta: esce dalla coda, e dopo un giorno Sovos la toglie."""
        self._late.tell()
        require_api(self.name, await self._call(
            "PUT", self._path("", _QUEUE, country=self._company.country), document=False,
            json=[{"status": "read", "notificationId": provider_id}]))

    # ── le risposte, in Francia ────────────────────────────────────────
    @property
    def operations(self) -> frozenset[str]:
        """Risponde a una fattura solo un'azienda francese."""
        return super().operations - (frozenset() if self._company.country == _FRANCE else {"respond"})

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a una fattura ricevuta, con un messaggio di ciclo di vita. ``collected`` dice che una propria
        è stata incassata: allora ``provider_id`` è quello dell'invio.

        ``reason`` è un codice della riforma (``DOUBLON``), e chi rifiuta o sospende lo spiega in ``note``.
        ``amount`` è IVA compresa: per ``paid`` e ``collected``, se manca, vale ciò che resta da pagare.

        La fattura si rilegge dalle notifiche, che restano sette giorni, o uno da quando sono lette. Per
        rispondere dopo, e per sapere se Sovos ha preso la risposta, c'è :meth:`respond_to`.

        :raises ValueError: il motivo o la spiegazione mancano, o il motivo non va con questa risposta.
        :raises ValidationError: questa risposta la dà l'altra parte, o alla fattura manca un dato che il
            messaggio deve portare.
        """
        code, reason, note = self._checked(response, reason, note)
        content, at = await self._discussed(provider_id, code)
        await self._answered(content, code, reason=reason, note=note, amount=amount, on=on, received_at=at)

    async def respond_to(self, invoice: bytes, response: str, *, reason: str = "", note: str = "",
                         amount: Decimal | None = None, on: date | None = None) -> str:
        """:meth:`send_response` per chi ha il file della fattura, ricevuta o mandata.

        Dà l'identificativo del messaggio. Sovos lo controlla dopo averlo preso: con quello, :meth:`fetch_status`
        dice se l'ha respinto, e perché. La stessa risposta ripetuta entro 24 ore non ne manda una seconda: due
        incassi uguali dello stesso giorno si distinguono con ``note``.
        """
        code, reason, note = self._checked(response, reason, note)
        return await self._answered(invoice, code, reason=reason, note=note, amount=amount, on=on)

    def _checked(self, response: str, reason: str, note: str) -> tuple[str, str, str]:
        """Il codice francese di una risposta, il motivo e la nota."""
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        self._late.tell()
        if self._company.country != _FRANCE:
            raise self._not_supported("respond", "Sovos descrive come si risponde a una fattura solo per la Francia")
        code = self._required("responses", ResponseShape, "respond").words[response]
        return (code, *justified(self.name, response, code, reason, note, EXPLAINED))

    async def _discussed(self, provider_id: str, code: str) -> tuple[bytes, datetime | None]:
        """La fattura a cui si risponde, e quando è arrivata. Per un incasso è di solito una mandata.

        :raises ProviderError: Sovos non la tiene più.
        """
        places = (self._sent_file, self._received_file)
        for place in places if code == COLLECTED else reversed(places):
            try:
                return await place(provider_id)
            except ProviderError as exc:
                if exc.raw.get("status_code") not in (400, 404):
                    raise
        raise ProviderError(f"{self.name}: fra le notifiche il file di questa fattura non c'è, o non c'è più. Chi lo "
                            "ha risponde con respond_to.")

    async def _received_file(self, provider_id: str) -> tuple[bytes, datetime | None]:
        document = await self.fetch_received(provider_id)
        return document.content or b"", document.received_at

    async def _sent_file(self, provider_id: str) -> tuple[bytes, None]:
        """Il documento mandato, che le notifiche allegano.

        :raises ProviderError: non c'è, col 404 di un documento che manca.
        """
        for notice in await self._notices(provider_id):
            for one in notice.response.attachments if notice.response else ():
                if one.original:
                    return one.content or await self._linked(one.link), None
        raise ProviderError(f"{self.name}: le notifiche di questo invio non portano il documento.",
                            raw={"status_code": 404})

    async def _answered(self, invoice: bytes, code: str, **said: Any) -> str:
        """Manda una risposta, e dà l'identificativo del messaggio.

        Dopo una risposta persa Sovos riconosce la chiave, e respinge il messaggio perché porta un'altra ora: il
        primo era arrivato, e si cerca.

        :raises ProviderError: il primo non si trova ancora.
        """
        sealed = sealed_answer(french_invoice_in(invoice), code, self._company, system=self._system, at=self._now(),
                               **said)
        try:
            answer = await self._delivered(_packed(sealed.envelope), sealed.key, sealed.reference, document=False)
        except OutcomeUnknown as exc:
            known = await self._found(sealed.reference)
            if known is None:
                raise ProviderError(f"{self.name}: la stessa risposta è già partita nelle ultime 24 ore, e fra le "
                                    "notifiche non c'è ancora. Ripeterla più tardi non ne manda una seconda.",
                                    raw=exc.raw) from None
            answer = known
        document = identifier(read_path(answer, "data.documentId"))
        if document is None:
            raise ProviderError(f"{self.name}: la risposta non porta l'identificativo del messaggio.", raw=answer)
        return document

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """La fattura arrivata di cui parla una notifica, da scaricare con :meth:`fetch_received`."""
        if not _is_arrival(payload) or not payload.get("notificationId"):
            return None
        notice = notice_of(payload, self._company.country)
        return self._arrived(notice, environment=self._stamp()) if notice.ready else None


def _packed(envelope: bytes) -> dict[str, str]:
    """Il corpo della richiesta che porta una busta."""
    return {"data": base64.b64encode(envelope).decode("ascii"), "dataEncoding": "base64"}


def _is_arrival(raw: dict[str, Any]) -> bool:
    """La notifica parla di un documento ricevuto."""
    return str(read_path(raw, "metadata.processType")) == _ARRIVED


def _said(resp: Any) -> str:
    """Gli errori di una risposta, ognuno col suo codice."""
    answer = json_answer(resp) or {}
    listed = answer.get("errors")
    told = [": ".join(str(one[name]) for name in ("subCode", "message") if one.get(name))
            for one in (listed if isinstance(listed, list) else []) if isinstance(one, dict)]
    return "; ".join(filter(None, told)) or str(answer.get("message") or "")


def _descending(key: str, before: str) -> str:
    """La chiave dopo quella a cui Sovos ha risposto un errore in quell'istante."""
    return str(uuid.UUID(bytes=hashlib.sha256(f"{key}\n{before}".encode()).digest()[:16], version=4))
