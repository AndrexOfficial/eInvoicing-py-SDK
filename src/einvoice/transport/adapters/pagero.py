"""Pagero: l'esito di un invio, le fatture ricevute, le risposte.

* La File API prende il file e lo lavora dopo. Mostra i pezzi (``fileparts``) in lavorazione, fermi
  o annullati; quando è andato tutto bene non ne restano, e la fattura è un documento della Document
  API, con la risposta di chi l'ha ricevuta.
* Le prove e le fatture vere stanno nello stesso account e le distingue il modo di invio. Gli elenchi
  si chiedono col modo dell'ambiente: una prova non deve segnare come presa una fattura vera.
* Una risposta è un documento da inviare, nel formato di Pagero (:mod:`._puf_response`).
* Un'azienda sta in una regione, e le chiamate vanno all'indirizzo di quella:
  ``extra["region"]``, ``europe1`` se manca, ``europe2`` per la Francia.

Le pagine, lette il 2026-12-26:
https://app.swaggerhub.com/apis-docs/pagero-api/file-api/2.7.0,
https://pagero.github.io/document-api-doc/ (1.7.3),
https://app.swaggerhub.com/apis-docs/pagero-api/company-api/1.0.1,
https://pagero.github.io/partners/partner-integration-guidelines/ e
https://pagero.github.io/partners/apis/api-regional-support/.
"""
from __future__ import annotations

import mimetypes
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from ..._clock import start_of
from ...errors import ProviderConfigError, ProviderError, ValidationError
from ...models import Attachment
from ...naming import safe_filename, storable_name
from ...parsing import parse_invoice
from .._fields import identifier, read_path, strings_in
from .._http import json_bytes, require_list
from .._hub_access import one_of
from .._hub_inbound import _suffix, moment
from ..base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_UNKNOWN,
    Recovery,
    TransportStatus,
)
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import EvidenceShape, InboxCalls, InboxShape, ResponseShape
from ._answered import require_taken
from ._by_rate import divided_by_rate
from ._puf_response import Amount, answers_to, check_answer, subject_of, written_response
from ._replies import file_bytes, require_identifier

if TYPE_CHECKING:
    from ...formats.base import RenderedDocument
    from ...models import Invoice
    from ..base import SubmissionResult, TransportConfig
    from ..presets.model import ProviderPreset

__all__ = ["PageroTransport"]

_T = TypeVar("_T", InboxShape, EvidenceShape, ResponseShape)
_FILES, _DOCUMENTS, _COMPANIES = "/file/v2/files", "/document/v1/documents", "/company/v1/companies"
#: Quante voci dà al massimo una pagina della File API.
_PAGE = 100
#: «offset» più «limit» non va oltre: più in là l'elenco si riprende da una data.
_DEEPEST = 10_000
#: Il numero di una risposta: in Francia al massimo venti caratteri.
_LONGEST_KEY = 20
_REGION = re.compile(r"[a-z]+\d+")
_USUAL_REGION = "europe1"

#: Sta qui e non nella scheda perché l'elenco vuole anche il modo di invio, che cambia con l'ambiente, e
#: l'azienda, quando c'è (:meth:`PageroTransport._required`). «Invoice» comprende le note di credito.
_INBOX = InboxCalls(
    path=f"{_DOCUMENTS}?direction=Received&documentType=Invoice&showFetchedOnly=false&createTimeFrom={{since_at}}"
         "&sort=createTime&offset={offset}&limit={limit}",
    items="items", at_field="createTime", sender_field="documentInfo.senderParty.name",
    number_field="documentInfo.documentIdentifier", date_field="documentInfo.issueDate",
    confirmed_field="isFetched", queue=True, page_size=1000,
    file_path=f"{_DOCUMENTS}/{{id}}/targetdocument",
    confirm_path=f"{_DOCUMENTS}/fetch", confirm_body={"ids": ["{id}"]},
    source="https://pagero.github.io/document-api-doc/", verified_on="2026-12-26")

#: Come Pagero chiama un documento senza una risposta, nei filtri di ``latestBusinessStatus``.
_UNANSWERED = "NoStatus"
#: ``latestBusinessStatus``, dove dice più di «consegnata».
_ANSWERED = {
    **dict.fromkeys(("Accepted", "ConditionallyAccepted", "PartiallyAccepted", "PaymentApproved", "PaymentInitiated",
                     "Paid", "PaymentReceived"), STATUS_ACCEPTED),
    "Rejected": STATUS_REJECTED,
    # In Francia: presa dalla piattaforma di chi emette, partita, presa da quella di chi riceve.
    **dict.fromkeys(("Submitted", "IssuedByPlatform", "ReceivedByPlatform"), STATUS_PENDING)}


class PageroTransport(GenericHubTransport):
    """La File API, la Document API e la Company API di Pagero Online."""

    #: L'indirizzo è quello di Pagero, e lo sceglie la regione.
    _by_region = False

    def __init__(self, config: TransportConfig) -> None:
        super().__init__(config)
        with self._late:
            if not _REGION.fullmatch(self._region):
                raise ProviderConfigError(f"{self.name}: extra['region'] è il codice di una regione di Pagero, come "
                                          "europe1 o europe2")
            #: Quale file si scarica di una fattura ricevuta: nel formato di chi riceve o di chi emette.
            self._received_format = one_of(self.config.extra, "received_format", ("target", "source"), self.name)

    # ── le chiamate ────────────────────────────────────────────────────
    @property
    def _region(self) -> str:
        return str(self.config.extra.get("region") or _USUAL_REGION)

    def route(self, typed: str | None, *, live: str | None = None, test: str | None = None,
              field: str = "base_url", declared: bool = False, simulated: str | None = None) -> str | None:
        if field == "base_url" and live and typed in (None, "", live):
            self._by_region = True
            # Una regione scritta male la rifiuta il costruttore.
            if self._region != _USUAL_REGION and _REGION.fullmatch(self._region):
                typed, live = None, live.replace("https://api.", f"https://api.{self._region}.")
        return super().route(typed, live=live, test=test, field=field, declared=declared, simulated=simulated)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _problem, **sent})

    @property
    def _mode(self) -> str:
        """Il modo con cui partono i documenti: quello della prova, o quello di ``extra_fields``."""
        mark = self._gate.sandbox_parameter
        return str(mark.value if mark else self._added_fields("invoice").get("sendMode") or "Production")

    async def check_access(self) -> bool:
        """Le aziende che l'utente vede: fra loro c'è quella della configurazione, nella regione
        a cui vanno le chiamate."""
        seen = require_list(self.name, await self._call("GET", _COMPANIES), "data", "id")
        wanted = self.config.company_id
        if not wanted and len(seen) > 1:
            raise ProviderError(f"{self.name}: l'utente vede {len(seen)} aziende. Dire per quale si invia, "
                                "con company_id.")
        ours = next((one for one in seen if not wanted or str(one.get("id")) == wanted), None)
        if ours is None:
            raise ProviderError(f"{self.name}: l'azienda indicata in company_id non è fra quelle che l'utente vede.")
        region = str(read_path(ours, "region.id") or _USUAL_REGION)
        if self._by_region and region != self._region:
            raise ProviderError(f"{self.name}: l'azienda sta nella regione {region} e le chiamate vanno a "
                                f"{self._region}. Aggiungere extra={{'region': {region!r}}}.")
        return True

    def _of_company(self, path: str) -> str:
        """Un elenco limitato all'azienda della configurazione; senza, quelle che l'utente vede."""
        return path.replace("?", "?companyId={company_id}&", 1) if self.config.company_id else path

    # ── un invio ───────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il file. Una risposta senza il suo ``id`` lascia il dubbio (``OutcomeUnknown``)."""
        return require_identifier(await super().transmit(rendered, invoice), legacy=self._gate.legacy)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Il pezzo del file che chiede attenzione o, quando non ce n'è, il documento che ne è nato
        con l'ultima risposta di chi l'ha ricevuto.

        Alcuni operatori rispondono a Pagero solo se la consegna fallisce: una fattura consegnata
        può tornare in errore. Le trova tutte insieme :meth:`fetch_problems`.
        """
        answer = await self._call("GET", self._path("status_path", f"{_FILES}/{{id}}/fileparts", id=provider_id))
        parts = require_list(self.name, answer, "items", "status")
        if parts:
            return self._part_status(provider_id, parts[0], answer)
        document = await self._sent(provider_id)
        if document is None:
            return TransportStatus(
                transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN, raw=answer,
                message=f"{self.name}: la fattura non è in lavorazione e non è fra i documenti. Se è appena partita "
                        "compare fra poco; dopo 90 giorni Pagero non la tiene più.")
        word = identifier(read_path(document, "latestBusinessStatus.businessStatus")) or _UNANSWERED
        message = identifier(read_path(document, "latestBusinessStatus.description"))
        if document.get("sendMode") == "Certification":
            message = "Lavorata senza errori. È una prova, e Pagero non la consegna"
        return TransportStatus(transport=self.name, provider_id=provider_id, sdi_status=word, message=message,
                               status=_ANSWERED.get(word, STATUS_DELIVERED), raw=document)

    def _part_status(self, provider_id: str, part: dict[str, Any], raw: dict[str, Any]) -> TransportStatus:
        word, message = str(part["status"]), _why(part.get("error"))
        if word == "AwaitingInteraction" and not message:
            message = "Ferma: Pagero aspetta un intervento, per esempio gli allegati. Si fa nel portale"
        return TransportStatus(transport=self.name, provider_id=provider_id, sdi_status=word, message=message or None,
                               status=self._normalize(word) or STATUS_UNKNOWN, raw=raw)

    async def fetch_problems(self, *, since: date | datetime | None = None) -> list[TransportStatus]:
        """Le fatture inviate che chiedono attenzione, in errore o ferme, anche fra quelle che
        sembravano consegnate. Pagero consiglia di chiederle a intervalli regolari.

        :param since: solo quelle cambiate da allora.
        """
        path = self._of_company(f"/file/v2/fileparts?sendMode={self._mode}&status=AwaitingInteraction,Error"
                                "&modifiedTimeFrom={start}&sort=createTime")
        start = f"{start_of(since):%Y-%m-%dT%H:%M:%SZ}" if since is not None else ""
        return [self._part_status(str(read_path(part, "file.id") or ""), part, part)
                async for part in self._every(self._at(path, "", start=start), "status")]

    async def _every(self, path: str, field: str) -> AsyncIterator[dict[str, Any]]:
        """Ogni voce di un elenco della File API."""
        offset = 0
        while True:
            page = require_list(self.name, await self._call("GET", f"{path}&offset={offset}&limit={_PAGE}"),
                                "items", field)
            for one in page:
                yield one
            if len(page) < _PAGE:
                return
            offset += _PAGE

    async def _sent(self, file_id: str) -> dict[str, Any] | None:
        """Il documento nato da un file inviato, o ``None`` se non c'è ancora."""
        path = self._path("", f"{_DOCUMENTS}?fileId={{id}}&direction=Sent&limit=1", id=file_id)
        found = require_list(self.name, await self._call("GET", path), "items", "id")
        return found[0] if found else None

    async def _document(self, document_id: str) -> dict[str, Any]:
        """Un documento, con la storia delle risposte."""
        told = await self._call("GET", self._path("", f"{_DOCUMENTS}/{{id}}", id=document_id))
        if not isinstance(told.get("documentInfo"), dict):
            raise ProviderError(f"{self.name}: la risposta non porta i dati del documento.", raw=told)
        return told

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca il file fra quelli mandati con lo stesso nome (``senderReference``) e lo riconosce
        dal contenuto: lo stesso nome può tornare un altro anno."""
        kind = str(self._added_fields("invoice").get("documentType") or "Invoice")
        path = self._of_company(f"{_FILES}?sendMode={{mode}}&documentType={{kind}}&senderReference={{name}}")
        async for one in self._every(self._at(path, "", mode=self._mode, kind=kind, name=rendered.filename), "id"):
            if one.get("senderReference") != rendered.filename:
                continue
            key = str(one["id"])
            there = await self._payload(key)
            if there == rendered.content:
                return Recovery.received(
                    self._submitted(rendered, key, one, f"Trovato fra i file inviati a {self.name}"))
            if not _is_invoice(there):  # preso per un altro file farebbe partire la fattura due volte
                raise ProviderError(f"{self.name}: un file inviato ha questo nome, e al suo posto è arrivato altro. "
                                    "Riprovare prima di ritrasmettere.")
        return Recovery.not_received(f"{self.name}: il file non è fra quelli inviati. Si può ritrasmettere.")

    async def _payload(self, file_id: str) -> bytes:
        """Il file com'è partito."""
        return self._content(await self._file(self._path("", f"{_FILES}/{{id}}/payload", id=file_id), "", "*/*"), "")

    # ── ciò che arriva ─────────────────────────────────────────────────
    @staticmethod
    def _shape(knob: str, kind: type[_T], preset: ProviderPreset | None, extra: Mapping[str, Any]) -> _T | None:
        found = GenericHubTransport._shape(knob, kind, preset, extra)
        return _INBOX if found is None and isinstance(_INBOX, kind) else found

    def _required(self, knob: str, kind: type[_T], operation: str) -> _T:
        shape = super()._required(knob, kind, operation)
        if not isinstance(shape, InboxShape) or shape is not _INBOX:
            return shape
        modes = "Test,Certification" if self._gate.sandbox_parameter else self._mode
        return replace(shape, path=f"{self._of_company(shape.path)}&sendMode={modes}")

    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture non ancora prese, dalla più vecchia. Pagero le tiene 90 giorni."""
        started, _, offset = (after or "").rpartition("|")
        page = await super().list_received(after=offset or None, since=moment(started) or since, limit=limit)
        if page.next is None or not page.documents:
            return page
        mark = f"{started}|{page.next}"
        if int(page.next) + min(limit, _INBOX.page_size) > _DEEPEST:
            last = page.documents[-1].received_at
            restart = last.isoformat(timespec="seconds") if last is not None else ""
            if restart == started:
                raise ProviderError(f"{self.name}: l'elenco delle fatture ricevute non va oltre questo punto. "
                                    "Confermare quelle già lette, o partire da un giorno più vicino con since.")
            mark = f"{restart}|0"
        return replace(page, next=mark)

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Il file nel formato configurato in Pagero per chi riceve. Dove non c'è, o non è una fattura
        che si legge, quello che ha mandato chi l'ha emessa: ``raw["format"]`` dice quale è
        (``target`` o ``source``). Con ``extra={"received_format": "source"}`` si parte da quello.

        Gli allegati che non stanno nel file li dà :meth:`fetch_attachments`.
        """
        try:
            return await self._received_as(provider_id, self._received_format)
        except ProviderError as exc:
            if not _absent(exc):
                raise
        return await self._received_as(provider_id, "source" if self._received_format == "target" else "target")

    async def _received_as(self, provider_id: str, which: str) -> ReceivedDocument:
        answer = await self._file(self._at(f"{_DOCUMENTS}/{{id}}/{which}document", provider_id), "", "*/*")
        content = self._content(answer, "")
        name = str(answer.get("_filename") or "") or safe_filename(provider_id, suffix=_suffix(content))
        return ReceivedDocument(self.name, provider_id, content=content, filename=storable_name(name),
                                raw={"format": which})

    async def fetch_attachments(self, provider_id: str) -> list[Attachment]:
        """Gli allegati di una fattura ricevuta, con la rappresentazione in PDF se c'è. Quello con
        ``description="legal"`` è l'originale che fa fede, dove Pagero ne indica uno.

        Si scaricano prima di confermare la fattura.
        """
        listed = (await self._document(provider_id)).get("attachments")
        found = []
        for one in listed if isinstance(listed, list) else []:
            key = identifier(one.get("id")) if isinstance(one, dict) else None
            if key is None:
                raise ProviderError(f"{self.name}: un allegato è senza identificativo.")
            answer = await self._file(self._at(f"{_DOCUMENTS}/{{id}}/attachments/{{attachment}}/payload", provider_id,
                                               attachment=key), "", "*/*")
            name = storable_name(str(one.get("name") or key))
            found.append(Attachment(name, file_bytes(self.name, answer, name), mimetypes.guess_type(name)[0]
                                    or "application/octet-stream", "legal" if one.get("legal") is True else None))
        return found

    async def confirm_received(self, provider_id: str) -> None:
        """Segna una fattura come presa (``isFetched``).

        :raises ProviderError: Pagero non la dà fra quelle segnate.
        """
        if self.config.extra.get("inbox") is not None:
            return await super().confirm_received(provider_id)
        told = await self._call("POST", f"{_DOCUMENTS}/fetch", json={"ids": [provider_id]}, document=False)
        marked = told.get("ids")
        if isinstance(marked, list) and provider_id in marked:
            return
        if (await self._document(provider_id)).get("isFetched") is not True:
            raise ProviderError(f"{self.name}: la fattura non risulta segnata come presa. Riprovare: resta "
                                "nell'elenco.", raw=told)

    # ── le prove di un documento inviato ───────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """La fattura com'è stata consegnata (``original``) e il racconto di Pagero: come e a chi l'ha
        distribuita, e la storia delle risposte (``delivery``). Vuoto finché è in lavorazione."""
        sent = await self._sent(provider_id)
        if sent is None:
            return []
        key = str(sent["id"])
        told = await self._document(key)
        found = [Evidence(self.name, provider_id, "delivery", json_bytes(told), raw=told,
                          at=moment(told.get("createTime")), filename=safe_filename(provider_id, suffix=".json"))]
        try:
            file = await self._received_as(key, "target")
        except ProviderError as exc:
            if not _absent(exc):
                raise
            return found  # l'ha stampata, o scritta in un formato che non è una fattura
        assert file.content is not None
        return [*found, Evidence(self.name, provider_id, "original", file.content, filename=file.filename)]

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a una fattura ricevuta; ``collected`` dice che una inviata è stata incassata.

        ``reason`` è un codice di Peppol (``OPStatusReason``, ``OPStatusAction``) e, fra due parti
        francesi, quello della riforma (``TX_TVA_ERR``). Lo vogliono ``under_query``, ``disputed``,
        ``partly_accepted`` e ``refused``. ``note`` lo spiega; in Francia chi rifiuta o sospende la
        deve scrivere. ``disputed`` c'è solo in Francia. ``amount``, IVA compresa, e ``on``, il giorno del
        pagamento, viaggiano solo in Francia; senza ``amount``, ``collected`` vale tutta la fattura.

        Pagero lavora la risposta dopo averla presa: se si ferma è fra quelle di :meth:`fetch_problems`.

        :raises ValueError: la risposta o il motivo sono sconosciuti, o il motivo manca.
        :raises ValidationError: il motivo non va con la risposta nel paese della fattura, manca la
            spiegazione, o l'importo non si può dividere fra le aliquote.
        """
        check_answer(response, reason)
        collected = response == "collected"
        told = await self._sent(provider_id) if collected else await self._document(provider_id)
        if told is None:
            raise ProviderError(f"{self.name}: la fattura non è fra i documenti inviati, o è ancora in lavorazione.")
        subject = subject_of(told)
        if subject.turkish:
            raise self._not_supported("respond", "in Turchia il numero della risposta segue una serie "
                                                 "dell'amministrazione: rispondere dal portale")
        if response not in answers_to(subject):
            raise self._not_supported("respond", f"{RESPONSES[response]}: questa risposta c'è solo in Francia")
        amounts = await self._amounts(provider_id, told, amount, collected) if subject.french else []
        key = uuid4().hex[:_LONGEST_KEY]
        content = written_response(subject, response, key=key, reason=reason, note=note, amounts=amounts,
                                   paid_on=on or self._now().date(), at=self._now())
        # Fra i tipi di documento c'è ApplicationResponse, di chi compra, e DocumentStatus: che cosa voglia
        # l'avviso di chi vende non è scritto. Il campo è facoltativo, e lì resta vuoto.
        fields = {**self._added_fields("invoice"), "documentType": "" if collected else "ApplicationResponse",
                  "senderReference": f"{key}.xml", "sendingCompanyId": self.config.company_id or ""}
        answer = await self._call("POST", self._path("upload_path", _FILES), document=False,
                                  data={name: str(value) for name, value in fields.items() if value},
                                  files={"payload": (f"{key}.xml", content, "application/xml")})
        require_taken(self.name, answer, identifier(answer.get("id")))  # «File successfully created»

    async def _amounts(self, provider_id: str, told: dict[str, Any], amount: Decimal | None,
                       collected: bool) -> list[Amount]:
        """Gli importi di una risposta francese. Quello incassato va diviso per aliquota: con quei
        numeri l'amministrazione conta l'IVA."""
        if not collected and amount is None:
            return []
        currency = identifier(read_path(told, "documentInfo.amounts.currency"))
        if currency is None:
            raise ProviderError(f"{self.name}: la risposta non porta la valuta della fattura.", raw=told)
        if not collected:
            return [Amount(amount or Decimal(0), currency)]
        totals: dict[Decimal, Decimal] = {}
        for row in parse_invoice(await self._payload(provider_id)).vat_summary():
            totals[row.vat_rate] = totals.get(row.vat_rate, Decimal(0)) + row.taxable + row.tax
        # Un incasso annullato è un importo negativo.
        sign = -1 if amount is not None and amount < 0 else 1
        parts = divided_by_rate(totals, None if amount is None else amount * sign)
        return [Amount(value * sign, currency, rate) for rate, value in parts]


def _is_invoice(content: bytes) -> bool:
    try:
        parse_invoice(content)
    except ValidationError:
        return False
    return True


def _absent(exc: ProviderError) -> bool:
    """La risposta è un «non c'è», o un file che non è una fattura (EDIFACT, X12). Un accesso
    rifiutato, un servizio che non risponde o che manda una pagina web sono altro."""
    if type(exc) is not ProviderError:
        return False
    if "status_code" in exc.raw:
        return bool(exc.raw["status_code"] == 404)
    body = str(exc.raw.get("body") or "").lstrip()
    return bool(body) and body[0] not in "<{"


def _why(error: Any) -> str:
    """Il motivo per cui un file si è fermato."""
    if not isinstance(error, dict):
        return ""
    listed = error.get("documentErrors")
    details = [one.get("description") or one.get("title") for one in listed if isinstance(one, dict)] \
        if isinstance(listed, list) else []
    return "; ".join(strings_in([error.get("description"), *details, error.get("additionalInformation")]))


def _problem(resp: Any) -> str:
    """Il motivo di un errore: un testo, un oggetto o un elenco di oggetti."""
    told = resp.json()
    if isinstance(told, str):
        return told
    listed = [one for one in (told if isinstance(told, list) else [told]) if isinstance(one, dict)]
    return "; ".join(strings_in([[one.get(name) for name in ("description", "technicalMessage", "technicalDescription")]
                                 for one in listed]))
