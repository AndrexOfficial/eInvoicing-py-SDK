"""FattureInCloud transports (API v2) — two, because there are two integrations.

:class:`FattureInCloudTransport` (``"fattureincloud"``) parte dalla fattura
(:class:`~einvoice.models.Invoice`): Good when FIC is the system of record — the
invoice also appears in the customer's FIC account as a native document.

:class:`FattureInCloudXmlTransport` (``"fattureincloud_xml"``) parte dalla
FatturaPA già scritta. Use it when the host already rendered and persisted the
XML: i dati sono quelli del file, e basta quello.

**In tutti e due i casi il file che va a SdI lo scrive Fatture in Cloud.** L'API
riceve i dati della fattura, non un file: «Fatture in Cloud doesn't let you send
your XML as-is to the SDI»
(https://developers.fattureincloud.it/docs/guides/externally-generated-xml/, letta
il 2026-12-26). Il trasporto crea il documento, scarica la FatturaPA che ne esce,
la confronta e la manda solo se tipo, numero, data, cedente, totale e IVA
coincidono, e se ci sono bollo, ritenute, casse, riferimenti, periodi e allegato che
la fattura porta. Quel file è in ``result.transmitted`` (e, come testo, in
``result.raw["xml"]``), ed è il documento da conservare.
Ciò che l'API non sa portare è rifiutato per nome prima di creare qualcosa: che cosa
passa, e con quale campo, è in ``docs/TRANSPORT.md``.

Le fatture ricevute sono in :mod:`einvoice.transport._fic_inbox`.

``config``: ``api_key`` (il token) e ``company_id``. ``extra``: ``vat_ids``,
facoltativo, l'``id`` dell'aliquota per IVA o natura (``{"22": 0, "N4": 1234}``)
quando l'account ne ha più d'una con la stessa natura e il riferimento normativo
della riga non basta a sceglierla.

**Un invio fermo a metà** ha ``resumable``: il documento è nell'account e non è
partito. Si riprende con :meth:`~FattureInCloudTransport.resend`, che rilegge il file e
lo confronta, o con :meth:`~FattureInCloudTransport.send_existing`, che manda e basta;
``transmit`` ne creerebbe un secondo. I messaggi sono scritti per chi emette la fattura:
ciò che serve a un programma è in ``raw`` (``retry``, ``reason``, ``send_error``,
``differences``).

**In prova** l'invio a SdI porta ``options.dry_run``: Fatture in Cloud fa i suoi
controlli e non spedisce
(https://developers.fattureincloud.it/docs/guides/e-invoice-management/, letta il
2026-12-26). Il documento resta però nell'account, col suo numero: serve
un'azienda di prova, e chi chiama lo dichiara con ``confirm_test_credentials=True``.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from functools import partial
from typing import Any, ClassVar, Unpack
from urllib.parse import quote

from ..errors import DocumentRejected, OutcomeUnknown, ProviderConfigError, ProviderError
from ..errors import ValidationError as ValidationError
from ..formats.base import RenderedDocument
from ..models import Invoice
from ..money import D as D
from ..signer import unwrap_signed_file
from ._document import document_in, invoice_in
from ._fic_amounts import Row, item_rows, largest_rounding, swaps_cents
from ._fic_attributes import Attributes, attributes_of
from ._fic_document import (
    DOCUMENT_TYPES,
    country_of,
    differences,
    issued_document,
    require_portable,
    split_number,
)
from ._fic_inbox import FicInbox
from ._fic_vat import pick_rounding_type, vat_ids, vat_key
from ._fic_words import MESSAGES, PANEL_WORDS, explain
from ._fields import identifier
from ._http import (
    RequestOptions,
    json_bytes,
    request,
    request_json,
    require_api,
    require_list,
    require_receipt,
)
from ._legacy import vocabulary
from .base import (
    STATUS_ACCEPTED,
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

_DEFAULT_BASE = "https://api-v2.fattureincloud.it"
#: ``ei_status`` (``models/schemas/IssuedDocument.yaml``). ``no_response`` è la
#: decorrenza dei termini, che vale come accettazione. ``sent`` vuol dire
#: «inviata»: che un privato l'abbia ricevuta, Fatture in Cloud non lo dice.
_STATUS_MAP = {
    "attempt": STATUS_PENDING, "not_sent": STATUS_PENDING, "sent": STATUS_PENDING,
    "pending": STATUS_PENDING, "processing": STATUS_PENDING,
    "missing": STATUS_ERROR, "error": STATUS_ERROR,
    "discarded": STATUS_REJECTED, "rejected": STATUS_REJECTED, "manual_rejected": STATUS_REJECTED,
    "not_delivered": STATUS_NOT_DELIVERED,
    "accepted": STATUS_ACCEPTED, "manual_accepted": STATUS_ACCEPTED, "no_response": STATUS_ACCEPTED,
}
#: Le parole che la 0.12 leggeva in un altro modo.
_STATUS_BEFORE = {"not_sent": STATUS_SUBMITTED, "delivered": STATUS_ACCEPTED, "error": STATUS_REJECTED}
_DRY_RUN = "In prova Fatture in Cloud controlla il documento e non lo manda a SdI: resta nell'account di prova"
#: Il documento è nell'account ma non è partito: si riprende con ``resend``.
_NOT_LEFT = frozenset({"not_sent", "error"})
#: Gli stati per cui Fatture in Cloud ha un motivo (``e_invoice/error_reason``).
_WITH_REASON = frozenset({"discarded", "error"})
#: Oltre questa differenza una riga di arrotondamento nasconderebbe un prezzo sbagliato.
_ROUNDING_MAX = Decimal("1")


class FattureInCloudTransport(FicInbox):
    name = "fattureincloud"
    preset_transports = ("fattureincloud", "fattureincloud_xml", "sdi")
    default_preset = "fattureincloud"
    production_urls = (_DEFAULT_BASE,)
    simulator_defaults: ClassVar[dict[str, Any]] = {"api_key": "simulator", "company_id": "1"}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config = self.config
        if not config.api_key:
            raise ProviderConfigError("Fatture in Cloud: manca il token di accesso.")
        if not config.company_id:
            raise ProviderConfigError("Fatture in Cloud: manca il numero dell'azienda.")
        self.base = str(self.route(config.base_url, live=_DEFAULT_BASE)).rstrip("/")
        self._words = vocabulary(self._gate.legacy, _STATUS_MAP, _STATUS_BEFORE)
        self._vat_types: list[dict[str, Any]] | None = None

    # ── le chiamate ────────────────────────────────────────────────────
    def _signed(self, options: RequestOptions) -> RequestOptions:
        # Con un file il tipo del corpo lo scrive httpx, insieme al suo separatore.
        body = {} if options.get("files") else {"Content-Type": "application/json"}
        return {**options, "timeout": self.config.timeout, "wire": self.wire, "explain": explain,
                "headers": {"Authorization": f"Bearer {self.config.api_key}", **body, "Accept": "application/json"}}

    async def _json(self, method: str, url: str, **options: Unpack[RequestOptions]) -> dict[str, Any]:
        try:
            return await request_json(method, url, **self._signed(options))
        except ProviderError as exc:
            raise self._without_company(exc) from None

    def _without_company(self, exc: ProviderError) -> ProviderError:
        """Lo stesso errore, senza il numero dell'azienda nell'indirizzo che mostra."""
        path = f"/c/{quote(str(self.config.company_id), safe='')}/"
        exc.args = tuple(arg.replace(path, "/c/…/") if isinstance(arg, str) else arg for arg in exc.args)
        for name in ("url", "location"):
            if isinstance(exc.raw.get(name), str):
                exc.raw[name] = exc.raw[name].replace(path, "/c/…/")
        return exc

    def _url(self, path: str) -> str:
        return f"{self.base}/c/{quote(str(self.config.company_id), safe='')}{path}"

    def _document_url(self, doc_id: str, path: str = "") -> str:
        return self._url(f"/issued_documents/{quote(doc_id, safe='')}{path}")

    async def _listed(self, url: str, what: str, **options: Unpack[RequestOptions]) -> list[dict[str, Any]]:
        """Un elenco che non è mai vuoto: senza voci la risposta è un'altra, e
        presa per buona farebbe dare la colpa alla fattura."""
        answer = await self._json("GET", url, **options)
        data = answer.get("data")
        rows = [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
        if not rows:
            raise ProviderError(f"Fatture in Cloud: la risposta non porta {what}. Nessun documento è partito.",
                                raw=answer)
        return rows

    async def _vat_ids(self, invoice: Invoice, rows: list[Row]) -> dict[str, int]:
        """L'``id`` di ogni aliquota delle righe: l'IVA si manda per ``id``.

        :raises ProviderConfigError: come :func:`~einvoice.transport._fic_vat.pick_vat_type`.
        """
        given = {str(k): int(v) for k, v in (self.config.extra.get("vat_ids") or {}).items()}
        if self._vat_types is None and any(vat_key(row.line) not in given for row in rows):
            self._vat_types = await self._listed(self._url("/info/vat_types"), "le aliquote",
                                                 params={"fieldset": "detailed"})
        entries = self._vat_types or []
        ids = vat_ids([row.line for row in rows if not row.not_taxable], given, entries, invoice.date)
        for line in (row.line for row in rows if row.not_taxable and vat_key(row.line) not in ids):
            ids[vat_key(line)] = pick_rounding_type(line, entries, invoice.date)
        return ids

    async def _country(self, invoice: Invoice) -> str:
        """Il nome del paese del cliente, come lo scrive Fatture in Cloud."""
        iso = country_of(invoice)
        if iso == "IT":
            return "Italia"
        for country in await self._listed(f"{self.base}/info/detailed_countries", "i paesi"):
            if iso in (country.get("iso"), country.get("fiscal_iso")):
                return str(country["name"])
        raise ProviderConfigError(f"Fatture in Cloud non conosce il paese {iso!r} del cliente.")

    async def written_xml(self, doc_id: str) -> str:
        """La FatturaPA che Fatture in Cloud ha scritto per il documento, con il suo allegato."""
        return await self._written(doc_id, attached=True)

    async def _written(self, doc_id: str, *, attached: bool) -> str:
        """``include_attachment``: senza chiederlo, un allegato non è promesso
        (https://developers.fattureincloud.it/docs/guides/e-invoice-management/, letta il
        2026-12-27)."""
        options: RequestOptions = {"params": {"include_attachment": "true"}} if attached else {}
        try:
            response = await request("GET", self._document_url(doc_id, "/e_invoice/xml"), **self._signed(options))
        except ProviderError as exc:
            raise self._without_company(exc) from None
        return str(response.text)

    def _attributes(self, rendered: RenderedDocument, invoice: Invoice) -> Attributes:
        """Ciò che la fattura porta e che l'API riceve solo come elemento della FatturaPA."""
        return attributes_of(invoice)

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Crea il documento, controlla il file che ne esce, lo manda a SdI.

        ``rendered`` non viaggia: serve a chi chiama per confrontare.

        :raises ValidationError: la fattura porta qualcosa che da qui si
            perderebbe, o un numero che Fatture in Cloud non sa scrivere.
        :raises ProviderConfigError: manca l'aliquota da usare, o ce n'è più d'una
            (``extra["vat_ids"]``).
        :raises OutcomeUnknown: la risposta non porta l'id del documento, che può
            essere nato: lo cerca :meth:`recover`.
        """
        invoice.validate()
        invoice = document_in(rendered, invoice)
        require_portable(invoice)  # prima di chiedere le aliquote: niente è partito
        attributes = self._attributes(rendered, invoice)
        ids = await self._vat_ids(invoice, item_rows(invoice, attributes))
        country, token = await self._country(invoice), await self._uploaded(invoice)
        created = await self._create(invoice, attributes, partial(
            issued_document, invoice, ids, country, attributes, attachment_token=token))
        data = created.get("data")
        doc_id = require_receipt("Fatture in Cloud", created, data.get("id") if isinstance(data, dict) else None)
        if doc_id is None:
            raise OutcomeUnknown("Fatture in Cloud ha risposto senza dire quale documento ha creato. Prima di ripetere "
                                 "l'invio va controllato se la fattura è già nell'account.", raw=created)
        return await self._handed_over(doc_id, invoice, {"created": created}, attributes)

    async def _uploaded(self, invoice: Invoice) -> str | None:
        """Carica l'allegato, se c'è, e rende il gettone con cui il documento lo prende
        (https://developers.fattureincloud.it/docs/guides/upload-attachments/, letta il
        2026-12-27)."""
        if not invoice.attachments:
            return None
        attachment = invoice.attachments[0]  # uno solo: gli altri li ferma ``require_portable``
        answer = await self._json(
            "POST", self._url("/issued_documents/attachment"), data={"filename": attachment.filename},
            files={"attachment": (attachment.filename, attachment.content, attachment.mime)}, document=False)
        data = answer.get("data")
        token = identifier(data.get("attachment_token") if isinstance(data, dict) else None)
        if token is None:
            raise ProviderError("Fatture in Cloud: la risposta non porta l'allegato caricato. Nessun documento è "
                                "partito.", raw=answer)
        return token

    async def _create(self, invoice: Invoice, attributes: Attributes,
                      document: Callable[..., Mapping[str, Any]]) -> dict[str, Any]:
        """Crea il documento. I prezzi con più di due decimali Fatture in Cloud li
        arrotonda prima di fare i conti: se per questo rifiuta il totale, non ha creato
        niente, e il documento riparte nella forma senza niente da arrotondare. Quando il
        totale torna e gli imponibili no, quella forma è la prima."""
        url = self._url("/issued_documents")
        first = document(plain=swaps_cents(invoice, item_rows(invoice, attributes)))
        try:
            return await self._json("POST", url, content=json_bytes(first))
        except DocumentRejected as exc:
            second = document(plain=True)
            if '"totals"' not in str(exc.raw.get("body")) or second == first:
                raise
            if largest_rounding(item_rows(invoice, attributes, plain=True)) > _ROUNDING_MAX:
                exc.args = (f"{exc}. Fatture in Cloud arrotonda i prezzi a due decimali, e qui il totale cambia di più "
                            "di un euro: servono prezzi con due decimali, oppure una riga sola con il totale e la "
                            "quantità nella descrizione.",)
                raise
        return await self._json("POST", url, content=json_bytes(second))

    async def _handed_over(self, doc_id: str, invoice: Invoice, raw: dict[str, Any],
                           attributes: Attributes) -> SubmissionResult:
        """Il documento c'è: il suo file è riletto, confrontato e mandato. Da qui in
        poi un errore non deve perderne l'id, perché rifare tutto ne creerebbe un
        secondo."""
        try:
            raw["xml"] = await self._written(doc_id, attached=bool(invoice.attachments))
            # Un'azienda di prova ha una partita IVA sua, e il simulatore non ha un'azienda.
            wrong = differences(invoice, raw["xml"], seller=self._gate.environment is Environment.PRODUCTION,
                                attributes=attributes)
            if wrong:
                return self._held(doc_id, wrong, raw)
            raw["sent"] = await self.send_existing(doc_id)
        except ProviderError as exc:
            return self._not_sent(doc_id, exc, raw)
        return SubmissionResult(
            transport=self.name, status=STATUS_SUBMITTED, provider_id=doc_id, raw=raw,
            transmitted=raw["xml"].encode("utf-8"),
            message=_DRY_RUN if self._dry_run else "Creato su FattureInCloud e inviato a SdI")

    def _held(self, doc_id: str, wrong: list[str], raw: dict[str, Any]) -> SubmissionResult:
        """La fattura scritta non è quella chiesta: resta ferma."""
        return SubmissionResult(
            transport=self.name, status=STATUS_ERROR, provider_id=doc_id,
            message=f"Fatture in Cloud ha scritto una fattura diversa: {'; '.join(wrong)}. Non è stata mandata a "
                    "SdI. Il documento è nell'account: va corretto o eliminato dal pannello, poi l'invio si riprende.",
            raw={**raw, "differences": wrong}, resumable=True)

    def _not_sent(self, doc_id: str, exc: ProviderError, raw: dict[str, Any]) -> SubmissionResult:
        """Creato e non partito, o forse partito: allora prima si legge lo stato
        (:meth:`fetch_status`), e si riprende solo se è ancora ``not_sent``."""
        unknown = exc.status == STATUS_UNKNOWN
        message = (f"Il documento è su Fatture in Cloud e l'invio a SdI ha un esito sconosciuto: {exc}. Va controllato "
                   "lo stato: se la fattura non risulta inviata, l'invio si riprende da lì, senza creare un altro "
                   "documento." if unknown else
                   f"Il documento è su Fatture in Cloud ma l'invio a SdI non è riuscito: {exc}. L'invio si riprende da "
                   "lì, senza creare un altro documento.")
        return SubmissionResult(
            transport=self.name, status=STATUS_UNKNOWN if unknown else STATUS_ERROR, provider_id=doc_id,
            message=message,
            raw={**raw, "send_error": str(exc), "reason": exc.reason, "retry": "send_existing"},
            # La risposta persa è quella dell'invio: il file può essere a SdI.
            transmitted=raw["xml"].encode("utf-8") if unknown and "xml" in raw else None, resumable=True)

    @property
    def _dry_run(self) -> bool:
        """L'invio porta ``options.dry_run``: solo in una prova chiesta per nome."""
        return self._gate.sandbox_parameter is not None

    async def send_existing(self, doc_id: str) -> dict:
        """Manda a SdI un documento già creato (``e_invoice/send``): la seconda
        metà di :meth:`transmit`, da ritentare da sola. In prova lo fa
        controllare e basta."""
        url, sent = self._gate.marked(self._document_url(doc_id, "/e_invoice/send"), {"json": {"data": {}}})
        answer = await self._json("POST", url, **sent)
        require_receipt("Fatture in Cloud", answer, None)  # la pagina di un sito non è un invio
        return answer

    # ── dopo l'invio ───────────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        # ``ei_status`` c'è solo nella forma estesa.
        answer = await self._json("GET", self._document_url(provider_id), params={"fieldset": "detailed"})
        data = answer.get("data")
        word = str((data.get("ei_status") if isinstance(data, dict) else "") or "").lower()
        message = _DRY_RUN if self._dry_run and word == "not_sent" else MESSAGES.get(word)
        if word in _WITH_REASON:
            why = await self._reason(provider_id)
            answer["error_reason"] = why
            message = " ".join(str(why[k]) for k in ("code", "reason") if why.get(k)) or message
        return TransportStatus(transport=self.name, provider_id=provider_id,
                               status=self._words.get(word, STATUS_UNKNOWN), sdi_status=word or None,
                               message=message, raw=answer, resumable=word in _NOT_LEFT and not self._dry_run)

    async def check_access(self) -> bool:
        """I dati dell'azienda (``GET /c/{id}/company/info``): sola lettura, e
        dice anche se il token vede proprio quell'azienda."""
        require_api("Fatture in Cloud", await self._json("GET", self._url("/company/info")))
        return True

    async def _reason(self, doc_id: str) -> dict[str, Any]:
        """Il motivo dello scarto. Se non si legge, lo stato resta valido."""
        try:
            answer = await self._json("GET", self._document_url(doc_id, "/e_invoice/error_reason"))
        except ProviderError:
            return {}
        data = answer.get("data")
        return data if isinstance(data, dict) else {}

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca il documento per numero, sezionale e data."""
        invoice = document_in(rendered, invoice)
        number, numeration = split_number(invoice.number)
        answer = await self._json("GET", self._url("/issued_documents"), params={
            "type": DOCUMENT_TYPES.get(invoice.document_type, "invoice"), "fieldset": "detailed",
            "q": f"number = {number} and date = '{invoice.date.isoformat()}'"})
        found = [d for d in require_list("Fatture in Cloud", answer, "data", "id")
                 if str(d.get("numeration") or "") == numeration]
        if not found:
            return Recovery.not_received("Su Fatture in Cloud non c'è nessun documento con il numero e la data di "
                                         "questa fattura: si può inviare.")
        if len(found) > 1:
            return Recovery.unknown(f"Su Fatture in Cloud ci sono {len(found)} documenti con il numero e la data di "
                                    "questa fattura: va controllato nel pannello qual è quello giusto.")
        # ``require_list`` ha già voluto l'``id`` di ogni documento.
        doc_id, word = str(identifier(found[0].get("id"))), str(found[0].get("ei_status") or "not_sent")
        if word in _NOT_LEFT:
            return Recovery.received(SubmissionResult(
                transport=self.name, provider_id=doc_id, status=STATUS_ERROR, resumable=True,
                message="Il documento è su Fatture in Cloud ma non è partito per SdI: l'invio si riprende da lì, senza "
                        "creare un altro documento.",
                raw={"document": found[0], "retry": "send_existing"}))
        return Recovery.received(await self._already_left(doc_id, word, found[0], attached=bool(invoice.attachments)))

    async def _already_left(self, doc_id: str, word: str, document: dict[str, Any], *,
                            attached: bool) -> SubmissionResult:
        """Un documento già mandato, col file che SdI ha ricevuto. Se non si legge, si
        rilegge con :meth:`written_xml`."""
        result = SubmissionResult(transport=self.name, provider_id=doc_id, status=STATUS_SUBMITTED,
                                  message=f"La fattura è già su Fatture in Cloud, con lo stato «{PANEL_WORDS[word]}»."
                                  if word in PANEL_WORDS else "La fattura è già su Fatture in Cloud.",
                                  raw={"document": document})
        try:
            result.raw["xml"] = await self._written(doc_id, attached=attached)
        except ProviderError as exc:
            # Che sia partito resta vero: manca solo la copia da conservare.
            result.message = f"{result.message} Il suo file non si è letto ({exc}): si può scaricare dal pannello."
        else:
            result.transmitted = result.raw["xml"].encode("utf-8")
        return result

    async def resend(self, rendered: RenderedDocument, invoice: Invoice, *,
                     raw: dict | None = None) -> SubmissionResult:
        """Riprende il documento già creato, se c'è: il suo file è riletto,
        confrontato e mandato. Non ne nasce un secondo, nemmeno se quello di prima
        è stato corretto nel pannello.

        :raises ProviderError: nell'account ci sono più documenti con lo stesso
            numero e la stessa data, o la ricerca non è riuscita.
        """
        found = await self.recover(rendered, invoice, raw=raw)
        if found.state == "unknown":
            raise ProviderError(found.message)
        if found.result is None:
            return await self.transmit(rendered, invoice)
        if not found.result.resumable:
            return found.result
        invoice = document_in(rendered, invoice)
        return await self._handed_over(str(found.result.provider_id), invoice, dict(found.result.raw),
                                       self._attributes(rendered, invoice))


class FattureInCloudXmlTransport(FattureInCloudTransport):
    """La FatturaPA già scritta, portata su Fatture in Cloud.

    The rendered file is the source: il documento si crea con ciò che c'è scritto
    lì dentro, anche quando chi chiama non ha più la fattura da cui è nato, e la
    FatturaPA di Fatture in Cloud è confrontata con quella. SdI riceve la sua, con
    la sua firma: è in ``result.transmitted``.
    """

    name = "fattureincloud_xml"

    def _attributes(self, rendered: RenderedDocument, invoice: Invoice) -> Attributes:
        """Quelli del file: ci sono anche CIG, CUP, convenzioni e SAL, che il modello non ha."""
        return attributes_of(invoice, unwrap_signed_file(rendered.filename, rendered.content)[1])

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Come :meth:`FattureInCloudTransport.transmit`, coi dati del file.

        :raises ValidationError: il file non si legge, o porta qualcosa che
            l'API non riceve.
        """
        invoice.validate()
        result = await super().transmit(rendered, invoice_in(rendered))
        if result.status == STATUS_SUBMITTED and not self._dry_run:
            result.message = f"{result.message}. Il file da conservare è quello scritto da Fatture in Cloud"
        result.filename = rendered.filename
        return result

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        return await super().recover(rendered, invoice_in(rendered), raw=raw)

    async def resend(self, rendered: RenderedDocument, invoice: Invoice, *,
                     raw: dict | None = None) -> SubmissionResult:
        result = await super().resend(rendered, invoice_in(rendered), raw=raw)
        result.filename = rendered.filename
        return result
