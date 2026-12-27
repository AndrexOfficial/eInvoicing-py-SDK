"""Qvalia: un elenco per tipo di documento, il segno di lettura, la risposta di chi compra.

L'invio è quello dell'hub configurabile: percorsi e nomi stanno nella scheda. Qui c'è ciò che ha
una forma sua:

* fatture e note di credito stanno in elenchi diversi, e altri due sono per quelle che chi compra
  emette a nome di chi vende (self-billing). Un identificativo non dice in quale elenco stia: si
  cerca in uno dopo l'altro, anche per lo stato di un invio;
* ciò che arriva si elenca con la chiamata degli stati, che non porta i documenti e non segna
  niente. Chi manda, numero e data stanno solo nel file;
* un documento si segna come letto con una GET, che dà i non letti e intanto li segna. Il segno è
  uno per documento e per account: due programmi sullo stesso account si dividono i documenti;
* si risponde con una Invoice Response di Peppol.

Le pagine, lette il 2026-12-26, sono sotto https://api.qvalia.io/api-documentation/apis/:
transaction-api, transaction-api/invoice-apis, transaction-api/credit-note-apis e
partner-api/webhooks/webhook-payload.
"""
from __future__ import annotations

import copy
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ...errors import CredentialsRejected, ProviderError
from ...naming import safe_filename, storable_name
from .._fields import identifier, read_path
from .._hub_inbound import _ask, _suffix, moment
from ..base import STATUS_UNKNOWN, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import ReceivedDocument, ReceivedPage
from ..presets.facts import InboxShape
from ._invoice_response import check_answer, written_answer

__all__ = ["QvaliaTransport"]

#: Gli elenchi, col nome che hanno nei percorsi: prima quelli di ciò che si manda.
_LISTS = ("invoices", "creditnotes", "selfbillinginvoices", "selfbillingcreditnotes")
_SENT, _SELF_BILLING = _LISTS[:2], _LISTS[2:]
# I percorsi sono quelli delle fatture: per gli altri elenchi cambia il nome (:func:`_in`).
_UNREAD = "/transaction/{company_id}/invoices/incoming/readinvoices?integrationId={id}&limit=1"
_ANY = "/transaction/{company_id}/invoices/incoming/status?integrationId={id}&includeRead=true"
_ANSWERS = "/transaction/{company_id}/invoiceresponses/outgoing"
#: Il parametro che aggiunge all'elenco i documenti già letti.
_READ_TOO = "includeRead=true&"
#: ``documentType`` di una notifica: qui contano questi, gli ordini e il resto no.
_ACCOUNTED = ("Invoice", "CreditNote")


class QvaliaTransport(GenericHubTransport):
    """La Transaction API di Qvalia."""

    promises_identifier = True
    #: L'elenco dà solo i documenti non letti.
    _only_unread = False

    def _own(self, knob: str) -> bool:
        """Chi chiama ha portato la sua forma (``extra["inbox"]``…), e quella resta com'è."""
        return self.config.extra.get(knob) is not None

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _problem, **sent})

    async def _where(self, path: str, provider_id: str, lists: tuple[str, ...] = _LISTS,
                     **sent: Any) -> tuple[str, dict[str, Any]]:
        """L'elenco che ha il documento, e che cosa risponde. Vuoti se non ce l'ha nessuno.

        ``path`` è quello delle fatture. Un account può non avere il self-billing: lì un 403 vuol
        dire solo che il documento non può esserci.
        """
        missing: ProviderError | None = None
        for name in lists if provider_id else ():  # senza, il filtro cade e risponde un altro
            try:
                answer = await self._call("GET", self._at(_in(name, path), provider_id), **sent)
            except ProviderError as exc:
                if exc.raw.get("status_code") == 404:
                    missing = missing or exc
                elif not _not_enabled(name, exc):
                    raise
                continue
            if not _says_nothing(answer):
                return name, answer
        if missing is not None:
            raise missing
        return "", {}

    # ── lo stato di un invio ───────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato di una fattura o di una nota di credito. Con un ``extra["status_path"]`` di chi
        chiama si guarda solo lì."""
        documented = self.preset.extra.get("status_path") if self.preset is not None else None
        path = str(self.config.extra.get("status_path") or "")
        if not path or path != documented:
            return await super().fetch_status(provider_id)
        name, answer = await self._where(path, provider_id, _SENT)
        word = self._words.status(answer)
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=self._normalize(word) or STATUS_UNKNOWN,
            sdi_status=word or None, raw=answer, message=self._words.message(answer) if name else (
                f"{self.name}: nessun invio con questo identificativo, né fra le fatture né fra le note di credito."))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Una pagina di un elenco, dal documento più recente. Gli elenchi si leggono uno dopo
        l'altro, quindi una pagina può essere vuota e averne un'altra dopo: conta ``next``. Di un
        documento qui si sanno l'identificativo e se è già stato letto; ``raw["list"]`` dice in
        quale elenco sta."""
        if self._own("inbox"):
            return await super().list_received(after=after, since=since, limit=limit)
        shape = self._required("inbox", InboxShape, "receive")
        self._require_company_in(shape.path)
        name, _, first = (after or _LISTS[0]).partition(":")
        if name not in _LISTS or (first and not first.isdigit()):
            raise ValueError(f"{self.name}: after è il next di una pagina, non {after!r}")
        path = _in(name, shape.path)
        shape = replace(shape, path=path.replace(_READ_TOO, "") if self._only_unread else path)
        asked = _ask(shape, self.name, self.config.company_id or "", after=first or None, since=since, limit=limit,
                     now=self._now())
        message = asked.message
        try:
            answer = await self._call("GET", asked.path)
        except CredentialsRejected as exc:
            if not _not_enabled(name, exc):
                raise
            answer, message = {"data": []}, f"{self.name}: questo account non ha l'elenco «{name}»."
        items = self._items(shape, answer)
        documents = [self._entry(shape, {**item, "list": name}) for item in items]
        return ReceivedPage(transport=self.name, documents=documents, message=message,
                            next=_following(name, int(asked.after), len(items)))

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        document = super()._entry(shape, item)
        return replace(document, confirmed=bool(item["readAt"])) if "readAt" in item else document

    async def _entries(self, since: date | datetime | None, seen: set[str], *,
                       at_once: bool) -> AsyncIterator[ReceivedDocument]:
        """Chi conferma cerca i documenti non letti, e Qvalia li sa dare da soli: altrimenti ogni
        giro scorrerebbe tutto l'archivio."""
        reader = copy.copy(self)
        reader._only_unread = at_once
        async for entry in super(QvaliaTransport, reader)._entries(since, seen, at_once=at_once):
            yield entry

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Il documento in UBL. Qvalia dà così anche quello che è arrivato in CII."""
        if self._own("inbox"):
            return await super().fetch_received(provider_id)
        shape = self._required("inbox", InboxShape, "receive")
        name, answer = await self._where(shape.file_path, provider_id, read=_document_answer,
                                         headers={"Accept": shape.file_accept})
        if not name:
            raise self._nowhere()
        if answer["integrationId"] and not _same(answer["integrationId"], provider_id):
            raise ProviderError(f"{self.name}: la risposta porta un altro documento.",
                                raw={"integrationId": answer["integrationId"]})
        content = self._content(answer, "")
        filename = safe_filename(provider_id, suffix=_suffix(content), fallback="documento")
        return ReceivedDocument(self.name, provider_id, content=content, filename=storable_name(filename),
                                raw={"list": name})

    async def confirm_received(self, provider_id: str) -> None:
        """Segna il documento come letto. La chiamata dà i documenti non letti e segna quelli che
        dà: se ne chiede uno solo, col suo identificativo.

        :raises ProviderError: il documento non c'è, o la risposta ne porta un altro.
        """
        if self._own("inbox"):
            return await super().confirm_received(provider_id)
        name, answer = await self._where(_UNREAD, provider_id)
        if not name:  # fra i non letti non c'è: o ha già il segno, o non esiste
            name, _answer = await self._where(_ANY, provider_id)
            if not name:
                raise self._nowhere()
            return
        listed = answer.get("data")
        marked = [one.get("integrationId") for one in listed if isinstance(one, dict)] if isinstance(
            listed, list) else []
        if not any(_same(one, provider_id) for one in marked):
            raise ProviderError(f"{self.name}: la risposta non porta il documento da segnare come letto.",
                                raw={"integrationId": marked})

    def _nowhere(self) -> ProviderError:
        return ProviderError(f"{self.name}: fra i documenti ricevuti non ce n'è uno con questo identificativo.")

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """Qvalia avvisa di tutto ciò che arriva, ordini compresi: qui restano le fatture e le note
        di credito, col numero quando la notifica lo dice."""
        document = super().parse_received(payload)
        if document is None or not str(payload.get("documentType")).endswith(_ACCOUNTED):
            return None
        return replace(document, number=identifier(payload.get("documentId")),
                       received_at=moment(payload.get("occurredAt")))

    # ── la risposta a una fattura ──────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Manda a chi ha emesso la fattura una Invoice Response di Peppol. ``reason`` è un codice di
        Peppol (``REF``, ``QTY``, ``NOA``…), obbligatorio per sospendere, approvare in parte o
        rifiutare; ``on`` è il giorno da cui vale. ``amount`` non ha un posto nel messaggio.

        La stessa risposta mandata due volte nello stesso giorno resta una.
        """
        if self._own("responses"):
            return await super().send_response(provider_id, response, reason=reason, note=note, amount=amount, on=on)
        check_answer(self, response, reason, note)
        invoice = await self.fetch_received(provider_id)
        answer = written_answer(invoice.xml, response, reason=reason, note=note, on=on, at=self._now())
        sent = await self._call("POST", self._at(_ANSWERS, provider_id), content=answer.content, document=False,
                                headers={"Content-Type": "application/xml", "Idempotency-Key": answer.key})
        if identifier(read_path(sent, "data.integrationId")) is None:
            raise ProviderError(f"{self.name}: la risposta alla fattura non ha avuto un identificativo. Mandarla di "
                                "nuovo: la stessa, nello stesso giorno, resta una.", raw=sent)


def _in(name: str, path: str) -> str:
    """Il percorso delle fatture, per un altro elenco."""
    return path.replace(_LISTS[0], name)


def _following(name: str, first: int, found: int) -> str | None:
    """Il segno della pagina dopo. Quante voci al massimo dà una pagina non è pubblicato: un
    elenco è finito quando una pagina è vuota, non quando è corta."""
    if found:
        return f"{name}:{first + found}"
    rest = _LISTS[_LISTS.index(name) + 1:]
    return f"{rest[0]}:0" if rest else None


def _says_nothing(answer: dict[str, Any]) -> bool:
    """Un 204, o un elenco vuoto."""
    return answer.get("_raw_text") == "" or answer.get("_content") == b"" or answer.get("data") == []


def _not_enabled(name: str, exc: ProviderError) -> bool:
    """«The required integration feature or scope is not enabled on the account»."""
    return name in _SELF_BILLING and exc.raw.get("status_code") == 403


def _same(told: Any, provider_id: str) -> bool:
    """Lo stesso identificativo. È un UUID: maiuscole e minuscole non contano."""
    return str(told).lower() == provider_id.lower()


def _document_answer(resp: Any) -> dict[str, Any]:
    """Un documento in XML, col suo identificativo nell'intestazione."""
    return {"_content": resp.content, "integrationId": resp.headers.get("integrationid") or ""}


def _problem(resp: Any) -> str:
    """Il motivo di un errore: ``data`` lo dice a parole, ``metadata.description`` lo spiega."""
    told = resp.json()
    return ": ".join(str(text) for text in (told.get("data"), read_path(told, "metadata.description")) if text)
