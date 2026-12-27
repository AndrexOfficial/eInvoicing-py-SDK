"""Sage E-Invoicing: la fattura si crea, poi il suo file si carica a un indirizzo che dà Sage.

Il contratto sta sotto https://developer.sage.com/e-invoicing/docs/v1.15.0/, letto il 2026-12-26:
``guides/send-e-invoices/send-an-e-invoice`` per l'invio, ``guides/receive-e-invoices/*`` per ciò che
arriva, ``guides/invoice-lifecycle/*`` per stati e risposte, ``guides/notifications/*`` per gli avvisi,
``resources/best-practices`` per i tentativi.

* La creazione porta gli indirizzi di chi invia e di chi riceve, e dichiara il file. La risposta dà un
  indirizzo che vale cinque minuti e basta da solo: lì il token non si manda. Senza il file una fattura
  resta «New» e non parte.
* ``Idempotency-Key`` è la stessa per lo stesso documento, e va anche in ``erpInvoiceId``: con quello la
  si ritrova dopo una risposta persa.
* Uno stato che non passa non cambia ``currentStatus``: si vede solo nella cronologia.
* Una notifica dice di quale fattura parla e non il suo stato, che si rilegge.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlsplit

from ..._notice import notice
from ...enums import NotificationType
from ...errors import CredentialsRejected, OutcomeUnknown, ProviderError
from ...formats.base import InvoiceRenderer, RenderedDocument
from ...lifecycle import Notification
from ...models import Invoice
from ...naming import safe_filename
from .._address import is_loopback
from .._document import document_in
from .._fields import identifier, read_path
from .._http import json_answer, json_bytes, request, require_api, require_list
from .._hub_access import HubAccess
from .._hub_inbound import _suffix, filled_path, moment, start_of, storable_name
from ..base import Recovery, SubmissionResult, TransportConfig, TransportStatus, idempotency_key
from ..environment import Environment
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, ReceivedDocument, ReceivedPage
from ..presets.facts import InboxShape, ResponseShape
from . import _sage_words as words
from ._by_rate import divided_by_rate
from ._french_invoice import french_invoice_in, refusals, specimen_renderer
from ._links import linked_file

__all__ = ["SageTransport"]

_JSON_API = "application/vnd.api+json"
_ALL, _ONE = "/datasets/{company_id}/e-invoices", "/datasets/{company_id}/e-invoices/{id}"
_POINTS = "/datasets/{company_id}/accesspoints"
#: A chi è destinato il token: è questo che sceglie la produzione o la prova.
_AUDIENCE, _TRIAL_AUDIENCE = "snet-cloudops/network/api", "snet-cloudops/sbx/network/api"
#: Un periodo cercato è di tre mesi al massimo, e tre mesi possono essere 89 giorni.
_PERIOD = timedelta(days=88)
_INSTANT = "%Y-%m-%dT%H:%M:%SZ"
#: Dopo quanto una fattura rimasta senza file non lo avrà più. L'indirizzo vale cinque minuti; il
#: resto è margine nostro per un file arrivato e ancora in mano all'antivirus.
_EMPTY_AFTER = timedelta(hours=1)
#: Quante fatture rimaste vuote si saltano in un invio.
_EMPTY_MAX = 5


class _SageAccess(HubAccess):
    """L'accesso di Sage ID, con l'``audience`` dell'ambiente."""

    def _prepare_sign_in(self, base: str) -> None:
        trial = self._hub._gate.environment is Environment.SANDBOX
        audience = str(self._extra.get("audience") or (_TRIAL_AUDIENCE if trial else _AUDIENCE))
        self._extra = {**self._extra, "token_fields": {"audience": audience, **(self._extra.get("token_fields") or {})}}
        super()._prepare_sign_in(base)


class SageTransport(GenericHubTransport):
    """L'API di Sage E-Invoicing, per l'azienda (``dataset``) di ``company_id``."""

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        with self._late:
            self._access = _SageAccess(self, self.base)

    def _specimen_renderer(self, invoice: Invoice) -> InvoiceRenderer | None:
        return specimen_renderer(invoice)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _said, **sent})

    async def _write(self, path: str, body: bytes, key: str, *, document: bool = True) -> dict:
        return await self._call("POST", path, content=body, document=document,
                                headers={"Content-Type": _JSON_API, "Idempotency-Key": key})

    # ── il punto di accesso ────────────────────────────────────────────
    async def check_access(self) -> bool:
        """Le credenziali e il punto di accesso.

        :raises ProviderError: l'accesso funziona, e da questa azienda non si può inviare.
        """
        self._late.tell()
        self._chosen(await self._points())
        return True

    async def _points(self) -> dict[str, str]:
        """I punti di accesso collegati all'azienda, col loro nome."""
        answer = require_api(self.name, await self._call("GET", self._path("", _POINTS)))
        return {str(point.get("id")): str(read_path(point, "attributes.name"))
                for point in require_list(self.name, answer, "data", "attributes.status")
                if read_path(point, "attributes.status") == "CONNECTED"}

    def _chosen(self, points: dict[str, str]) -> str:
        """Quello di ``extra["access_point_id"]``, o l'unico collegato."""
        chosen = str(self.config.extra.get("access_point_id") or "")
        if chosen in points:
            return chosen
        if len(points) == 1 and not chosen:
            return next(iter(points))
        listed = ", ".join(f"{name} ({point})" for point, name in points.items()) or "nessuno"
        raise ProviderError(f"{self.name}: serve il punto di accesso con cui è registrato l'indirizzo di chi invia, in "
                            f"extra['access_point_id']. Collegati a questa azienda: {listed}.")

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Crea la fattura e carica il suo file. Un avviso dice che cosa le manca per le regole francesi.

        :raises ValidationError: il file non è una UBL né un Factur-X, o manca un indirizzo francese.
        """
        invoice.validate()
        self._late.tell()
        attachment, xml = words.attachment_of(rendered)
        document = document_in(replace(rendered, content=xml), invoice)
        by_buyer, key = words.from_buyer(xml), self._idempotency_key(rendered)
        routing = words.routing_of(document, by_buyer)
        self._look_at_the_rules(xml)
        point = str(self.config.extra.get("access_point_id") or "") or self._chosen(await self._points())
        body = json_bytes({"data": {"type": "e-Invoice", "attributes": {
            "attachments": [attachment], **routing, "accessPointId": point,
            "eInvoiceTypeCode": words.type_code(document, by_buyer), "erpInvoiceId": key}}})
        for _empty in range(_EMPTY_MAX):
            created = await self._write(self._path("", _ALL), body, key)
            provider_id = self._created(created)
            if await self._loaded(provider_id, created, rendered, attachment["mimetype"]):
                return self._submitted(rendered, provider_id, words.without_links(created),
                                       f"Fattura creata su {self.name} e file caricato")
            # Quella fattura è rimasta vuota per sempre: ne serve un'altra, con un'altra chiave.
            key = idempotency_key(rendered, self.name, self.config.company_id, provider_id)
        raise ProviderError(f"{self.name}: la fattura è stata creata {_EMPTY_MAX} volte e il file non è mai arrivato. "
                            "Nessuna di queste è partita: scrivere all'assistenza di Sage.")

    def _look_at_the_rules(self, xml: bytes) -> None:
        """Le regole francesi: Sage le applica in produzione, e il suo punto di accesso di prova quasi no.
        La versione che usa lei può essere un'altra (``french-ubl-validation``): decide lei."""
        why = refusals(french_invoice_in(xml))
        if why:
            notice(f"{self.name}: per le regole francesi (FNFE-MPE, versione 1.4.0.4) questa fattura non è in regola: "
                   f"{'; '.join(why)}. Parte lo stesso, e in produzione può essere respinta.")

    def _created(self, answer: dict) -> str:
        """L'identificativo della fattura appena creata."""
        found = identifier(read_path(answer, "data.id"))
        if found is None:
            raise OutcomeUnknown(
                f"{self.name}: la risposta alla creazione non porta l'identificativo. La fattura può esserci, ancora "
                "senza il suo file: verificare prima di ritrasmettere.", raw=words.without_links(answer))
        return found

    async def _loaded(self, provider_id: str, created: dict, rendered: RenderedDocument, kind: str) -> bool:
        """Carica il file. Falso se l'indirizzo è scaduto e la fattura è rimasta senza.

        Con la stessa chiave Sage può ridare la risposta della prima volta, e il suo indirizzo.
        """
        listed = read_path(created, "data.attributes.attachments")
        links = [one.get("uploadUrl") for one in listed if isinstance(one, dict)] if isinstance(listed, list) else []
        try:
            await self._put(next(filter(None, links), ""), rendered.content, kind)
        except ProviderError as exc:
            if exc.raw.get("status_code") != 403:
                raise _about(provider_id, exc) from None
        else:
            return True
        record = await self._record(provider_id)
        if words.holds_file(record):
            return True
        since = moment(read_path(record, "meta.createdAt")) or moment(read_path(created, "data.meta.createdAt"))
        if since is not None and self._now() - since > _EMPTY_AFTER:
            return False
        raise ProviderError(
            f"{self.name}: la fattura è creata, ma l'indirizzo per caricare il file è scaduto e il file non risulta "
            "arrivato. Così non parte. Rimandarla fra un'ora: se è ancora vuota se ne crea un'altra.",
            raw={"id": provider_id, "status_code": 403})

    async def _put(self, link: str, content: bytes, kind: str) -> None:
        """Il file, all'indirizzo che ha dato Sage. L'indirizzo basta da solo: il token non parte, e
        lui non finisce in un errore."""
        address = urlsplit(link)
        origin = f"{address.scheme}://{address.netloc}"
        if not address.netloc or (address.scheme != "https" and not is_loopback(origin)):
            raise ProviderError(f"{self.name}: la risposta non porta un indirizzo https per caricare il file.")
        # In prova si va solo a un indirizzo dichiarato, e questo lo dichiara Sage.
        origin = str(self.route(origin, field="uploadUrl", declared=True)).rstrip("/")
        try:
            await request("PUT", f"{origin}{address.path}{'?' if address.query else ''}{address.query}",
                          content=content, headers={"Content-Type": kind}, wire=self.wire, timeout=self.config.timeout)
        except ProviderError as exc:
            raise _without_address(self.name, exc) from None

    # ── ciò che Sage sa di una fattura ─────────────────────────────────
    async def _record(self, provider_id: str) -> dict[str, Any]:
        answer = await self._call("GET", self._path("", _ONE, id=provider_id))
        found = read_path(answer, "data")
        if not isinstance(read_path(found, "attributes"), dict):
            raise ProviderError(f"{self.name}: la risposta non porta la fattura.", raw=words.without_links(answer))
        return dict(found)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato, coi motivi di chi l'ha dato. Dice anche se l'ultimo passaggio non è riuscito, pure per
        una risposta mandata a una fattura ricevuta."""
        told = await super().fetch_status(provider_id)
        record = read_path(told.raw, "data")
        status, why = words.stopped(record) if isinstance(record, dict) else (None, "")
        reasons = words.told_reasons(read_path(record, "attributes.currentStatus"))
        return replace(told, status=status or told.status, message="; ".join(filter(None, (reasons, why))) or None,
                       raw=words.without_links(told.raw))

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Cerca la fattura: con l'identificativo, se l'errore lo porta, o con la chiave del documento."""
        known = identifier(read_path(raw or {}, "id"))
        record = await self._record(known) if known else await self._sent_as(self._idempotency_key(rendered))
        if record is not None and words.holds_file(record):
            return Recovery.received(self._submitted(
                rendered, identifier(record.get("id")), words.without_links(record),
                f"Trovata fra le fatture create su {self.name}"))
        return Recovery.unknown(
            f"{self.name}: la fattura " + ("è creata, ma il suo file non risulta arrivato" if record else "non c'è")
            + ". Rimandarla non ne crea una seconda, perché porta la stessa chiave.", safe_to_resend=True)

    async def _sent_as(self, key: str) -> dict[str, Any] | None:
        """La fattura creata con questa chiave, da tre mesi a oggi. Fra più d'una, quella col file."""
        until = self._now() + timedelta(days=1)  # i due orologi possono non andare d'accordo
        asked = (f"erpInvoiceId eq '{key}' and createdAt ge {until - _PERIOD:{_INSTANT}} "
                 f"and createdAt le {until:{_INSTANT}}")
        answer = await self._call("GET", f"{self._path('', _ALL)}?filter={quote(asked, safe='')}")
        found = [words.record_in(item) for item in require_list(self.name, answer, "data", "id")]
        return next(filter(words.holds_file, found), next(iter(found), None))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture create nell'azienda da un giorno in poi, tranne quelle inviate.

        Sage cerca tre mesi per volta e decide lui quante metterne in una pagina: un periodo più lungo
        si legge a pezzi, seguendo ``next``.
        """
        shape, now = self._required("inbox", InboxShape, "receive"), self._now()
        self._require_company_in(shape.path)
        mark, _, path = (after or "").partition(" ")
        start = moment(mark) if mark else start_of(since) if since is not None else now - _PERIOD
        if start is None:
            raise ValueError(f"{self.name}: after non è un segno di questo elenco")
        if start >= now and not path:
            return ReceivedPage(self.name)
        until = start if path else min(start + _PERIOD, now)  # di una pagina il segno porta già la fine
        answer = await self._call("GET", path or filled_path(shape.path, {
            "company_id": self.config.company_id or "", "since_at": f"{start:{_INSTANT}}",
            "until_at": f"{until:{_INSTANT}}"}))
        records = [words.record_in(item) for item in self._items(shape, answer)]
        link = identifier(read_path(answer, shape.next_field)) if read_path(answer, shape.more_field) else None
        end = f"{until:{_INSTANT}}"
        return ReceivedPage(
            self.name, [self._entry(shape, record) for record in records if words.came_in(record)],
            next=f"{end} {self._own_link(link, path or shape.path)}" if link else end if now - until >= timedelta(
                seconds=1) else None,
            message="" if after or since is not None else
            f"{self.name}: gli ultimi {_PERIOD.days} giorni. Per andare più indietro, since.")

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        found = super()._entry(shape, item)
        return replace(found, sender=found.sender or identifier(read_path(
            item, "attributes.sender.accessPointAddress")), raw=words.without_links(item))

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        shape = self._required("inbox", InboxShape, "receive")
        record = await self._record(provider_id)
        content, name = await self._file_of(record)
        return replace(self._entry(shape, record), content=content, filename=storable_name(
            name or safe_filename(provider_id, suffix=_suffix(content), fallback="documento")))

    async def _file_of(self, record: dict[str, Any]) -> tuple[bytes, str]:
        """La fattura e il nome del suo file: la UBL dove c'è, poi il Factur-X, poi l'originale."""
        def order(one: dict[str, Any]) -> int:
            role = {"FacturX": 1, "Original_Document": 2}.get(str(one.get("filetype")), 3)
            return 0 if "xml" in str(one.get("mimetype")) else role

        listed = read_path(record, "attributes.attachments")
        ready = [one for one in listed if isinstance(one, dict) and one.get("downloadUrl")
                 and order(one) < 3] if isinstance(listed, list) else []
        if not ready:
            raise ProviderError(f"{self.name}: il file di questa fattura non è ancora disponibile.",
                                raw=words.without_links(record))
        chosen = min(ready, key=order)
        content, given = await linked_file(self, str(chosen["downloadUrl"]))
        return content, str(chosen.get("filename") or given)

    # ── le notifiche ───────────────────────────────────────────────────
    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """L'avviso di una fattura arrivata. ``raw["datasetid"]`` dice a quale azienda."""
        provider_id = identifier(payload.get("subject"))
        if provider_id is None or not str(payload.get("type")).endswith("einvoice.received"):
            return None
        return ReceivedDocument(self.name, provider_id, raw=payload, environment=self._stamp())

    def parse_notification(self, payload: dict) -> Notification | None:
        """L'avviso che lo stato di una fattura è cambiato. Quale sia lo dice :meth:`fetch_status`: Sage
        chiede di non prenderlo da qui, perché gli avvisi si ripetono e arrivano in disordine."""
        provider_id = identifier(payload.get("subject"))
        if provider_id is None or not str(payload.get("type")).endswith("einvoice.statusupdated"):
            return None
        return Notification(type=NotificationType.RECEIPT, provider_id=provider_id, at=moment(payload.get("time")),
                            message="Lo stato è cambiato: leggerlo con fetch_status.", raw=payload)

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a una fattura ricevuta. ``collected`` dice che una inviata è stata incassata.

        ``reason`` è un codice della riforma francese (``DOUBLON``). ``amount`` è IVA compresa: Sage
        vuole l'imponibile di ogni aliquota, che si ricava dal file della fattura. «In carico» e
        «approvata» non portano altro, nemmeno la nota. L'esito arriva dopo, in :meth:`fetch_status`.

        Ripetere la stessa risposta nello stesso giorno non ne registra una seconda. Due incassi uguali
        lo stesso giorno si distinguono con ``note``.

        :raises ValueError: manca il motivo, o è di un'altra risposta.
        :raises ValidationError: l'importo non si può dividere fra le aliquote della fattura.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        shape = self._required("responses", ResponseShape, "respond")
        if response not in shape.words:
            raise self._not_supported("respond", f"{RESPONSES[response]}» non c'è fra le risposte che manda: «"
                                      + "», «".join(RESPONSES[known] for known in shape.words))
        if response in shape.reason_for and not reason:
            raise ValueError(f"{self.name}: la risposta {response!r} vuole un motivo (reason)")
        attributes: dict[str, Any] = {"statusCode": shape.words[response]}
        more = await self._attributes(response, provider_id, words.reason_code(response, reason) if reason else "",
                                      note, amount)
        if more:
            attributes["statusAttributes"] = more
        body = json_bytes({"data": {"type": "e-InvoiceStatus", "attributes": attributes}})
        day = (on or self._now().date()).isoformat()
        key = idempotency_key(RenderedDocument("status", body, _JSON_API, ""), self.name, self.config.company_id,
                              provider_id, day, note)
        require_api(self.name, await self._write(self._at(shape.path, provider_id), body, key, document=False))

    async def _attributes(self, response: str, provider_id: str, code: str, note: str,
                          amount: Decimal | None) -> dict[str, Any]:
        """Ciò che accompagna una risposta, nel posto che ha per ognuna (``statusAttributes``)."""
        if response == "refused":  # qui il testo è obbligatorio
            return {"rejectionData": [{"reasonCode": code, "notes": note or code}]}
        if response == "disputed":
            return {"disputeData": [_filled(reasonCode=code, notes=note)]}
        if response == "under_query":
            return {"suspendedData": _filled(reasonCode=code, reasonText=note)}
        if response == "partly_accepted":
            return {"partiallyApprovedData": [_filled(motifCode=code, motifNote=note, approvedTotalAmount=amount)]}
        if response in ("paid", "collected"):
            return {"paymentData": await self._payment(provider_id, amount)}
        return {}

    async def _payment(self, provider_id: str, amount: Decimal | None) -> list[dict[str, Any]]:
        """L'imponibile pagato per ogni aliquota."""
        content, _name = await self._file_of(await self._record(provider_id))
        invoice = ReceivedDocument(self.name, provider_id, content=content).invoices()[0]
        net: dict[Decimal, Decimal] = {}
        gross: dict[Decimal, Decimal] = {}
        for line in invoice.vat_summary():
            net[line.vat_rate] = net.get(line.vat_rate, Decimal(0)) + line.taxable
            gross[line.vat_rate] = gross.get(line.vat_rate, Decimal(0)) + line.taxable + line.tax
        return [{"netAmount": (part * net[rate] / gross[rate]).quantize(Decimal("0.01")), "vatRate": rate,
                 "currencyCode": invoice.currency} for rate, part in divided_by_rate(gross, amount)]


# ── gli errori ─────────────────────────────────────────────────────────


def _filled(**fields: Any) -> dict[str, Any]:
    return {name: value for name, value in fields.items() if value not in (None, "")}


def _said(resp: Any) -> str:
    """Titolo, dettaglio e posto di ogni errore (JSON:API)."""
    found = []
    for error in read_path(json_answer(resp), "errors") or ():
        where = ", ".join(str(value) for value in (error.get("source") or {}).values() if value)
        told = ": ".join(str(error[name]) for name in ("title", "detail") if error.get(name))
        found.append(f"{told} ({where})" if where else told)
    return "; ".join(filter(None, found))


def _without_address(name: str, exc: ProviderError) -> ProviderError:
    """L'errore di un caricamento, senza l'indirizzo. Un 403 riguarda quell'indirizzo: il token è buono."""
    code = exc.raw.get("status_code")
    kind = ProviderError if isinstance(exc, CredentialsRejected) else type(exc)
    why = f"HTTP {code}" if code else "nessuna risposta"
    end = ("Può essere arrivato lo stesso: verificare prima di ritrasmettere." if isinstance(exc, OutcomeUnknown)
           else "La fattura è creata e senza il file non parte.")
    return kind(f"{name}: il file della fattura non è stato caricato ({why}). {end}",
                raw={"status_code": code} if code else {}, retry_after=exc.retry_after)


def _about(provider_id: str, exc: ProviderError) -> ProviderError:
    """Lo stesso errore, con la fattura di cui parla: :meth:`SageTransport.recover` la rilegge."""
    exc.raw = {**exc.raw, "id": provider_id}
    return exc
