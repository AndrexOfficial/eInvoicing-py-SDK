"""Basware, Network API: la fattura nel loro JSON, gli esiti e gli arrivi in una coda sola.

La fattura la scrive ``_basware_document``; quelle ricevute le rilegge ``_basware_reading``. Qui ci sono le
chiamate. Fonti, lette il 2026-12-26: il riferimento,
https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/, e la guida coi comandi,
https://web.archive.org/web/20260611075114/https://developer.basware.com/en/api/network/guide.

* ``username`` e ``password`` sono quelli dell'utente di sistema che dà Basware.
* L'identificativo lo sceglie chi manda (``bumId``), insieme al gettone con cui la rete riconosce un invio ripetuto
  (``clientToken``). Qui dipendono da ciò che il documento dice: la stessa fattura porta gli stessi, e un tentativo
  ripetuto non ne crea un'altra. ``extra["attempt"]`` li cambia, per rimandare di proposito un documento che la
  rete non ha consegnato.
* Gli allegati partono prima, uno per volta. ``transmitted`` è il JSON partito, che li cita.
* Non c'è una chiamata per lo stato di un documento. Esiti e arrivi stanno in ``GET /v2/notifications`` finché non
  si tolgono: ``fetch_status`` li cerca lì, e non toglie niente.
* Un documento ricevuto ha il suo identificativo e quello della notifica: qui viaggiano insieme,
  ``documento/notifica``.
* Le altre opzioni di ``extra`` sono in :class:`~._basware_document.DocumentOptions`.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from ...errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ValidationError,
)
from ...formats.base import RenderedDocument
from ...lifecycle import Notification
from ...models import Attachment, Invoice
from ...naming import safe_filename, storable_name
from .._document import document_in
from .._fields import identifier
from .._http import json_bytes, require_api, require_receipt
from .._hub_inbound import _file_answer, _is_document, _suffix
from ..base import (
    STATUS_NOT_DELIVERED,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    TransportConfig,
    TransportStatus,
    idempotency_key,
)
from ..generic_hub import GenericHubTransport
from ..inbound import Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import InboxShape, ResponseShape
from ._basware_document import DocumentOptions, document_of, files_of
from ._basware_notices import ANSWERS, INVOICES, KINDS, WORDS, both, in_order, is_outcome, latest, said, written_at
from ._basware_reading import BaswareDocument, opened
from ._cxml_envelope import Part
from ._queue import QueuedNotice

__all__ = ["BaswareTransport", "QueuedNotice"]

_INVOICE, _FILES, _QUEUE = "/v3/invoices/{id}", "/v2/files", "/v2/notifications"
#: Quante notifiche si chiedono per volta (la rete ne ammette da 1 a 5000), e quante volte al massimo.
_PAGE, _PAGES = 1000, 100
_JSON = {"Content-Type": "application/json"}

_CODE = re.compile(r"Error\.[0-9]{3}\.[0-9]{4}")
#: Un documento con quel ``bumId`` non c'è; ce n'è già uno; il servizio (le notifiche) è spento.
_ABSENT, _TAKEN, _SWITCHED_OFF = "Error.003.0001", "Error.003.0038", "Error.001.0012"
#: Un guasto della rete: del documento non dice niente.
_BROKEN = frozenset({"Error.001.0006", "Error.001.0010", "Error.003.0032"})


class BaswareTransport(GenericHubTransport):
    """La Network API di Basware."""

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        self.options = DocumentOptions()
        self._attempt = str(self.config.extra.get("attempt") or "")
        with self._late:
            if not (self.config.username and self.config.password):
                raise ProviderConfigError(f"{self.name}: servono 'username' e 'password', l'utente di sistema che dà "
                                          "Basware")
            self.options = DocumentOptions.read(self.config.extra, self.name)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        """Ogni richiesta porta un UUID suo: senza, Basware non può cercarla. Un errore lo tiene in
        ``raw["request_id"]``, da dare all'assistenza, e ha in ``code`` il codice di Basware."""
        request = str(uuid4())
        headers = {"Accept": "application/json", "X-BW-REQUEST-ID": request, **(sent.get("headers") or {})}
        try:
            return await super()._send(method, path, token, {"explain": _problem, **sent, "headers": headers})
        except ProviderError as exc:
            found = _CODE.search(f"{exc} {exc.raw.get('body') or ''}")
            exc.raw["request_id"], exc.code = request, found[0] if found else exc.code
            told = _as_told(exc, sends=method == "POST" and path != _QUEUE)
            if told is exc:
                raise
            raise told from exc

    # ── l'invio ────────────────────────────────────────────────────────
    def preview(self, rendered: RenderedDocument, invoice: Invoice) -> bytes:
        """Il JSON che partirebbe, senza il gettone e senza i riferimenti agli allegati. Non apre connessioni.

        :raises ValidationError: ciò che manca alla fattura, o che quel JSON non sa dire.
        """
        self._late.tell()
        return json_bytes(self._drafted(rendered, invoice)[0])

    def _drafted(self, rendered: RenderedDocument, invoice: Invoice) -> tuple[dict[str, Any], tuple[Part, ...]]:
        invoice = document_in(rendered, invoice)
        invoice.validate()
        return document_of(invoice, self.options), files_of(invoice)

    def _identity(self, rendered: RenderedDocument, document: Mapping[str, Any],
                  files: Iterable[Part]) -> tuple[str, str]:
        """``bumId`` e ``clientToken`` di un documento."""
        written = replace(rendered, content=json_bytes(document))
        scope = (self.name, self.config.username, self._attempt,
                 *(part for file in files for part in (file.filename, hashlib.sha256(file.content).hexdigest())))
        return idempotency_key(written, "bumId", *scope), idempotency_key(written, "clientToken", *scope)

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Scrive la fattura nel JSON di Basware e la manda, coi suoi allegati.

        :raises ValidationError: ciò che manca, e ciò che quel JSON non sa dire. Niente è partito.
        :raises DocumentRejected: la rete l'ha respinta; o ha già questo stesso documento, e non è andato a buon
            fine.
        """
        self._late.tell()
        document, files = self._drafted(rendered, invoice)
        bum_id, token = self._identity(rendered, document, files)
        references = [{"refId": await self._uploaded(bum_id, number, file)}
                      for number, file in enumerate(files, start=1)]
        body = json_bytes({"clientToken": token, "documentType": document["documentType"],
                           **({"fileRefs": references} if references else {}), **document})
        message = f"Fattura presa in carico da {self.name}"
        try:
            answer = await self._call("POST", self._at(_INVOICE, bum_id), content=body, headers=_JSON)
            require_receipt(self.name, answer, None, plain=True)
        except OutcomeUnknown as exc:
            exc.raw["bum_id"] = bum_id
            raise
        except DocumentRejected as exc:
            if exc.code != _TAKEN:
                raise
            await self._require_alive(bum_id, exc)
            answer, message = {}, (f"{self.name} aveva già questa stessa fattura: non ne è nata un'altra. Per "
                                   "rimandarla di proposito si cambia extra['attempt']")
        result = self._submitted(rendered, bum_id, {**answer, "bum_id": bum_id}, message)
        result.transmitted = body
        return result

    async def _require_alive(self, bum_id: str, refused: DocumentRejected) -> None:
        """:raises DocumentRejected: il documento che la rete ha già non è andato a buon fine."""
        try:
            last = latest(await self._notices(), bum_id)
        except ProviderError:
            return  # il documento c'è, e questo basta
        if last is not None and WORDS[last["actionCode"]].status in (STATUS_REJECTED, STATUS_NOT_DELIVERED):
            raise DocumentRejected(
                f"{self.name}: la rete ha già questa stessa fattura, con esito {last['actionCode']} ({said(last)}). Va "
                "corretta, o rimandata uguale cambiando extra['attempt'].", raw=last, code=refused.code) from refused

    async def _uploaded(self, bum_id: str, number: int, file: Part) -> str:
        """Il riferimento che la rete dà a un allegato.

        :raises DocumentRejected: non lo prende. La fattura non è partita.
        """
        body, kind = _packed({"bumId": bum_id, "fileType": "attachmentFile"}, file)
        try:
            answer = await self._call("POST", _FILES, content=body, headers={"Content-Type": kind}, document=False)
        except ProviderError as exc:
            if isinstance(exc, DocumentRejected) or exc.raw.get("status_code") in (400, 413, 415):
                raise DocumentRejected(f"{self.name}: la rete non prende l'allegato {number}. {exc}", raw=exc.raw,
                                       code=exc.code) from exc
            raise
        found = identifier(answer.get("fileId"))
        if found is None:
            raise ProviderError(f"{self.name}: la risposta non porta il riferimento dell'allegato {number}. La "
                                "fattura non è partita.", raw=answer)
        return found

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Chiede alla rete il documento con l'identificativo che gli è stato dato."""
        bum_id = str((raw or {}).get("bum_id") or "") or self._identity(rendered, *self._drafted(rendered, invoice))[0]
        if await self._stored(bum_id) is not None:
            return Recovery.received(self._submitted(rendered, bum_id, {"bum_id": bum_id},
                                                     f"{self.name} ha il documento"))
        return Recovery.unknown(
            f"{self.name}: la rete non ha ancora un documento con questo identificativo. Rimandare la stessa fattura "
            "non ne crea una seconda, perché porta lo stesso identificativo.", safe_to_resend=True)

    async def _stored(self, bum_id: str) -> bytes | None:
        """Il documento che la rete ha con questo identificativo, nel suo JSON; ``None`` se non c'è."""
        try:
            answer = await self._call("GET", self._at(_INVOICE, bum_id), read=_file_answer)
        except ProviderError as exc:
            if exc.code == _ABSENT or exc.raw.get("status_code") == 404:
                return None
            raise
        content: bytes = answer["_content"]
        try:
            opened(content)
        except ValidationError as exc:
            raise ProviderError(f"{self.name}: la risposta non porta un documento della rete.",
                                raw={"body": content[:1000].decode("utf-8", "replace")}) from exc
        return content

    # ── la coda ────────────────────────────────────────────────────────
    async def _notices(self) -> list[dict[str, Any]]:
        """Tutta la coda, dalla notifica più vecchia. Non toglie niente."""
        shape, found = self._required("inbox", InboxShape, "receive"), []
        for page in range(1, _PAGES + 1):
            answer = await self._call("GET", f"{_QUEUE}?page={page}&pageSize={_PAGE}")
            listed = self._items(shape, answer)
            found += listed
            if answer.get("hasMoreItems") is not True or not listed:
                return in_order(found)
        raise ProviderError(f"{self.name}: in coda ci sono più di {_PAGE * _PAGES} notifiche. Quelle già registrate "
                            "si tolgono con confirm_received.")

    async def pending_notices(self) -> list[QueuedNotice]:
        """Ciò che c'è in coda, esiti e arrivi insieme, dal più vecchio. Resta lì finché non si conferma::

            for notice in await transport.pending_notices():
                if (outcome := transport.parse_notification(notice.payload)) is not None:
                    record(outcome)
                elif (arrived := transport.parse_received(notice.payload)) is not None:
                    archive(await transport.fetch_received(arrived.provider_id))
                else:
                    continue
                await transport.confirm_received(notice.provider_id)

        Un esito confermato non si rilegge più, nemmeno con ``fetch_status``: prima si registra. Ciò che nessuno dei
        due riconosce parla d'altro: un ordine, un catalogo, un servizio di Basware.
        """
        return [QueuedNotice(both(notice), notice) for notice in await self._notices()]

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Che cosa dice la coda di un documento inviato. La risposta del cliente conta più della consegna.

        Una notifica tolta con ``confirm_received`` qui non c'è più: chi legge la coda con :meth:`pending_notices`
        tiene gli esiti che ha registrato.
        """
        bum_id = provider_id.partition("/")[0]
        last = latest(await self._notices(), bum_id)
        if last is not None:
            word = str(last["actionCode"])
            return TransportStatus(self.name, provider_id, WORDS[word].status, sdi_status=word, message=said(last),
                                   raw=last)
        if await self._stored(bum_id) is None:
            return TransportStatus(self.name, provider_id, STATUS_UNKNOWN,
                                   message=f"{self.name}: la rete non ha un documento con questo identificativo")
        return TransportStatus(
            self.name, provider_id, STATUS_SUBMITTED,
            message=f"{self.name}: la rete ha il documento e in coda non ci sono esiti. Quelli già confermati non si "
                    "rileggono")

    def parse_notification(self, payload: dict) -> Notification | None:
        """L'esito di un documento inviato, da una voce della coda."""
        if not is_outcome(payload):
            return None
        word = WORDS[payload["actionCode"]]
        return Notification(type=word.kind, positive=word.positive, message=said(payload), at=written_at(payload),
                            raw=payload, provider_id=str(payload["resourceId"]))

    # ── le prove di un documento inviato ───────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """La notifica di avvenuta consegna, che dice con quale mezzo (``DeliveryMeansCode``). Vuoto finché non c'è, e
        dopo che è stata confermata: va conservata prima."""
        bum_id = provider_id.partition("/")[0]
        return [Evidence(self.name, provider_id, "delivery", json_bytes(notice), at=written_at(notice), raw=notice,
                         filename=safe_filename(f"{bum_id}-delivered", suffix=".json"))
                for notice in await self._notices()
                if is_outcome(notice, bum_id) and notice["actionCode"] == "Delivered"]

    async def fetch_validation(self, provider_id: str) -> list[Attachment]:
        """I file con cui la rete spiega come ha controllato un documento inviato: con ``InvalidContent`` dicono che
        cosa non va. Basware li dà solo per le regole di Peppol, e non sempre."""
        bum_id = provider_id.partition("/")[0]
        told = [one for notice in await self._notices() if is_outcome(notice, bum_id)
                for one in _each(notice.get("additionalActionProperties"))]
        keys = dict.fromkeys(str(one["value"]) for one in told
                             if one.get("name") == "ValidationFileReference" and one.get("value"))
        return [await self._file_of(key, "") for key in keys]

    async def _file_of(self, key: str, kind: str) -> Attachment:
        """Un file della rete. Se la risposta ne porta il nome non è pubblicato."""
        answer = await self._call("GET", self._at(f"{_FILES}/{{id}}", key), read=_file_and_type,
                                  headers={"Accept": "*/*"})
        content, mime = answer["_content"], str(answer["_mime"])
        name = str(answer["_filename"]) or safe_filename(key, suffix=_extension(content, mime))
        return Attachment(storable_name(name), content, mime or "application/octet-stream", kind or None)

    # ── ciò che arriva ─────────────────────────────────────────────────
    def _items(self, shape: InboxShape, answer: dict) -> list[dict[str, Any]]:
        """Le voci della coda. Una coda vuota può non portare l'elenco."""
        if "notifications" not in answer and answer.get("hasMoreItems") is False:
            return []
        return super()._items(shape, answer)

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        return replace(super()._entry(shape, item), provider_id=both(item))

    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture e le note di credito in coda. Ordini e cataloghi restano dove sono."""
        page = await super().list_received(after=after, since=since, limit=limit)
        return replace(page, documents=[one for one in page.documents if one.raw.get("resourceType") in INVOICES])

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """La fattura che una voce della coda annuncia."""
        shape = self._shape("inbox", InboxShape, self._documented, self.config.extra)
        if (shape is None or payload.get("actionCode") != "Received" or payload.get("resourceType") not in INVOICES
                or not (payload.get("resourceId") and payload.get("acknowledgementId"))):
            return None
        return replace(self._entry(shape, payload), environment=self._stamp())

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Il documento nel JSON della rete, che è l'originale. ``xml`` e ``invoices`` lo danno riscritto in UBL; gli
        allegati li dà :meth:`fetch_attachments`."""
        shape, bum_id = self._required("inbox", InboxShape, "receive"), provider_id.partition("/")[0]
        content = await self._require_stored(bum_id)
        found = BaswareDocument(self.name, provider_id, content=content,
                                filename=safe_filename(bum_id, suffix=".json"))
        told = json.loads(content)
        return replace(self._described(shape, told, found),
                       raw={name: value for name, value in told.items() if name != "data"})

    async def _require_stored(self, bum_id: str) -> bytes:
        content = await self._stored(bum_id)
        if content is None:
            raise ProviderError(f"{self.name}: la rete non ha un documento con questo identificativo.")
        return content

    async def fetch_attachments(self, provider_id: str) -> list[Attachment]:
        """I file di una fattura ricevuta. ``description`` è il tipo che dà la rete: ``imageFile`` è l'immagine della
        fattura, ``attachmentFile`` un allegato, ``dataFile`` dei dati. Si scaricano prima di confermare."""
        told = opened(await self._require_stored(provider_id.partition("/")[0]))
        return [await self._file_of(str(one["refId"]), str(one.get("fileType") or ""))
                for one in _each(told.get("fileRefs")) if one.get("refId")]

    async def confirm_received(self, provider_id: str) -> None:
        """Toglie una notifica dalla coda. Una già tolta va bene lo stesso.

        :raises ValueError: manca l'identificativo della notifica, la parte dopo la barra.
        """
        notice = provider_id.partition("/")[2]
        if not notice:
            raise ValueError(f"{self.name}: per confermare serve l'identificativo intero, documento/notifica")
        try:
            await super().confirm_received(notice)
        except ProviderError as exc:
            if exc.raw.get("status_code") != 404:
                raise

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Dice a chi ha emesso una fattura che è approvata o rifiutata. Basware chiede di concordarlo prima con lui.

        ``reason``, ``note``, ``amount`` e ``on`` viaggiano come testo, in ``detailedDescription``.

        :raises NotSupported: la risposta è un'altra. «Pagata» la può dire solo la rete.
        """
        shape = self._required("responses", ResponseShape, "respond")
        if response not in shape.words:
            await super().send_response(provider_id, response, reason=reason, note=note, amount=amount, on=on)
            return  # l'hub ha già detto che cosa manca
        bum_id, word = provider_id.partition("/")[0], shape.words[response]
        kind = str(opened(await self._require_stored(bum_id)).get("documentType"))
        if kind not in KINDS:
            raise self._not_supported("respond", "Si risponde solo a una fattura o a una nota di credito")
        code, description = ANSWERS[word]
        details = "; ".join(filter(None, (reason, note, f"Amount: {amount:f}" if amount is not None else "",
                                          f"Date: {on.isoformat()}" if on is not None else "")))
        # 201: che corpo abbia non è scritto.
        require_api(self.name, await self._call(shape.method, shape.path, document=False, json={
            "resourceId": bum_id, "notificationType": "BusinessDocument", "resourceType": KINDS[kind],
            "responseType": "BCN:responsecode-v1", "responseCode": code,
            "actionType": "BCN:actioncode-v1", "actionCode": word,
            "notificationCreated": str(int(self._now().timestamp() * 1000)), "description": description,
            **({"detailedDescription": details} if details else {})}))


# ── leggere una risposta ───────────────────────────────────────────────────


def _each(value: Any) -> list[dict[str, Any]]:
    return [one for one in value if isinstance(one, dict)] if isinstance(value, list) else []


def _problem(resp: Any) -> str:
    """``{"error": {"code": …, "message": …}}``."""
    error = resp.json()["error"]
    return ": ".join(str(error[name]) for name in ("code", "message") if error.get(name))


def _as_told(exc: ProviderError, *, sends: bool) -> ProviderError:
    """L'errore secondo il codice di Basware, che dice più dello stato HTTP: un allegato con un virus, o un servizio
    da far abilitare, non sono una credenziale sbagliata."""
    if exc.code == _SWITCHED_OFF and not isinstance(exc, OutcomeUnknown):
        return ProviderError(f"{exc}. È un servizio che Basware deve abilitare su questo conto.", raw=exc.raw,
                             code=exc.code)
    if not sends or exc.code is None or exc.code in _BROKEN or type(exc) not in (ProviderError, CredentialsRejected):
        return exc
    return DocumentRejected(str(exc), raw=exc.raw, code=exc.code)


def _file_and_type(resp: Any) -> dict[str, Any]:
    kind = str(resp.headers.get("Content-Type") or "").partition(";")[0].strip().lower()
    return {**_file_answer(resp), "_mime": kind}


def _extension(content: bytes, mime: str) -> str:
    """L'estensione di un file senza nome."""
    said = mimetypes.guess_extension(mime) if mime not in ("application/xml", "application/octet-stream") else None
    return said or (_suffix(content) if _is_document(content) else ".bin")


# ── mandare un file ────────────────────────────────────────────────────────


def _packed(request: Mapping[str, str], file: Part) -> tuple[bytes, str]:
    """La richiesta e il file in un corpo solo, col suo ``Content-Type``: ``multipart/mixed``, scritto come fa il
    comando ``curl`` della guida."""
    boundary = f"einvoice-{hashlib.sha256(file.content).hexdigest()[:32]}"
    pieces = (('name="request"', "application/json", json_bytes(request)),
              (f'name="file"; filename="{file.filename}"', file.mime, file.content))
    body = b"".join(
        f"--{boundary}\r\nContent-Disposition: attachment; {named}\r\nContent-Type: {mime}\r\n\r\n".encode() + content
        + b"\r\n" for named, mime, content in pieces)
    return body + f"--{boundary}--\r\n".encode(), f"multipart/mixed; boundary={boundary}"
