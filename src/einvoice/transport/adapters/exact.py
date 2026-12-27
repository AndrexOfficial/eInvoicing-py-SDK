"""Exact Online (Paesi Bassi, Belgio): la fattura si crea campo per campo, si confronta e poi si registra.

Fonti, lette il 2026-12-26: https://start.exactonline.nl/docs/HlpRestAPIResources.aspx e, per ogni risorsa,
https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx (``SalesInvoiceSalesInvoices``,
``SalesInvoicePrintedSalesInvoices``, ``CRMAccounts``). Limiti, durata del token e forma degli errori vengono dalle
pagine dell'assistenza di Exact, https://support.exactonline.com/, lette negli estratti di un motore di ricerca.

* **L'invio.** ``POST SalesInvoices`` crea una fattura aperta, che qui si rilegge e si confronta (cliente, totali, IVA,
  righe, testi). Solo se è la stessa ``POST PrintedSalesInvoices`` la registra e la manda: da lì non si riapre più.
* **Il file.** Quello consegnato a ``transmit`` non parte: il documento lo scrive Exact, e torna in
  ``result.transmitted``. È quello da conservare.
* **Il numero** lo dà Exact, e nessuna pagina dice quale sarà il prossimo. Con ``extra["accept_number"] = True`` si
  tiene il suo, che torna in ``raw["InvoiceNumber"]``; quello della fattura resta scritto nella descrizione. Altrimenti
  i due devono essere uguali: una fattura che ne riceve un altro resta aperta, si rinumera e si riprende con
  :meth:`ExactTransport.resend`.
* **La consegna.** ``extra["send_via"]``: ``peppol`` (il valore consueto), ``email``, ``postbox``, ``account`` (come
  dice la scheda del cliente) o ``none``. Peppol deve essere attivo nell'azienda. Il riferimento del cliente, o il
  numero del suo ordine, va in ``YourRef``.
* **I codici.** Registro, codici IVA, articoli e cliente sono quelli dell'azienda, e si cercano. Dove andrebbe bene più
  d'uno lo dice chi chiama; un'aliquota a zero lo vuole sempre. Un cliente che non c'è si crea.
* **L'accesso.** OAuth2 col consenso di chi usa Exact: ``api_key`` è il suo token, che vale dieci minuti e che chi
  chiama rinnova su ``/api/oauth2/token``. ``company_id`` è il numero dell'azienda (``division``): lo dice
  :meth:`ExactTransport.divisions`, e per chiederlo basta uno «0».
* **Il paese.** L'indirizzo è quello dei Paesi Bassi. Per il Belgio ``base_url="https://start.exactonline.be"``.
* **Il limite.** 60 chiamate al minuto per azienda: un invio ne fa una quindicina.

In ``extra``, tutto facoltativo: ``journal`` e ``credit_journal`` (il registro); ``item`` (l'articolo delle righe
libere: un codice, o uno per unità di misura, ``{"C62": "DIENST", "HUR": "UREN"}``) e ``item_codes``
(``{"ART-1": "0010"}``); ``vat_codes`` (per natura, categoria EN 16931 o aliquota: ``{"21": "4", "K": "6"}``);
``unit_codes`` (``{"HUR": "uur"}``); ``payment_conditions`` (``{"MP08": "CC"}``); ``account_codes`` (il codice di un
cliente, per partita IVA, codice fiscale, email o nome); ``create_accounts: False`` non crea clienti e
``account_fields`` ne completa la scheda; ``extra_fields``, ``line_fields`` e ``print_fields`` aggiungono campi alla
fattura, a ogni riga e alla stampa (``{"DocumentLayout": …}``). ``status_map`` dà un significato ai testi di
``InvoiceStatusInformation``, che Exact non pubblica.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ...errors import (
    DocumentRejected,
    EInvoiceError,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    RateLimited,
    ValidationError,
)
from ...formats.base import RenderedDocument
from ...models import Invoice
from .._document import document_in
from .._fields import identifier, merged
from .._http import json_bytes, redact, require_api, require_receipt
from ..base import (
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    TransportConfig,
    TransportStatus,
)
from ..environment import Environment
from ..generic_hub import GenericHubTransport
from ._exact_account import ExactAccount
from ._exact_customer import customer_for, is_customer, other_details
from ._exact_document import (
    OTHER_TEXT,
    bare,
    differences,
    header_differences,
    header_of,
    is_ours,
    lines_of,
    other_number,
    reference_of,
    require_portable,
    spaced,
)
from ._exact_odata import day_of, entity_in, entries_in, known_id, literal, one_guid, refused, said
from ._exact_printing import ANSWERS, FINAL, WAYS, delivery, print_request, written_document
from ._reading import with_written_pdf

if TYPE_CHECKING:
    from ..presets.model import ProviderPreset

__all__ = ["ExactTransport"]

_INVOICES, _LINES = "salesinvoice/SalesInvoices", "salesinvoice/SalesInvoiceLines"
_PRINTED = "salesinvoice/PrintedSalesInvoices"
_JSON = {"Content-Type": "application/json"}
_HEADER = ("InvoiceID", "InvoiceNumber", "InvoiceDate", "Status", "InvoiceStatusInformation", "Type", "Journal",
           "Currency", "AmountFC", "AmountFCExclVat", "VATAmountFC", "DueDate", "Description", "YourRef", "InvoiceTo")
_LINE = ("LineNumber", "ItemCode", "Quantity", "UnitPrice", "AmountFC", "VATAmountFC", "Description")
#: ``Status``: «10 = draft», «20 = open», «50 = processed».
_OPEN, _BOOKED = ("10", "20"), "50"
_STATES = {"10": STATUS_PENDING, "20": STATUS_PENDING, "50": STATUS_SUBMITTED}
#: ``InvoiceNumber`` è un ``Int32``.
_NUMBER, _GREATEST = re.compile(r"[1-9]\d{0,9}", re.ASCII), 2 ** 31 - 1
#: Il limite è al minuto e al giorno: il secondo non dice quando finisce.
_A_MINUTE = 60.0
_SIMULATED_DIVISION = "123456"
_RESUME = "Riprenderla con resend, non con transmit: ne creerebbe un'altra."
_ANY_ITEM = ("In produzione ogni riga vuole un articolo dell'azienda: se ne vende più d'uno, indicarlo con "
             "extra['item'] o extra['item_codes'].")


class ExactTransport(GenericHubTransport):
    """Le API REST di Exact Online: fattura aperta, confronto, registrazione, invio."""

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        """Il numero dell'azienda ha solo cifre."""
        given = super().simulator_credentials(config, preset)
        return {**given, "company_id": _SIMULATED_DIVISION} if "company_id" in given else given

    def __init__(self, config: TransportConfig) -> None:
        # Nella documentazione l'indirizzo finisce con la versione; qui la portano i percorsi.
        typed = (config.base_url or "").rstrip("/").removesuffix("/api/v1")
        super().__init__(replace(config, base_url=typed or None))
        self._account = ExactAccount(self, {})
        self._way = "peppol"
        with self._late:
            if not re.fullmatch(r"\d{1,10}", self.config.company_id or "", re.ASCII):
                raise ProviderConfigError(f"{self.name}: 'company_id' è il numero dell'azienda in Exact (division).")
            self._account = ExactAccount(self, self.config.extra, casual=self._casual)
            self._way = str(self.config.extra.get("send_via") or "peppol").lower()
            if self._way not in WAYS:
                raise ProviderConfigError(f"{self.name}: extra['send_via'] è uno fra {', '.join(WAYS)}.")

    @property
    def _casual(self) -> bool:
        """L'azienda è quella di comodo del simulatore: ciò che in produzione ferma la fattura si dice e basta. Con
        ``extra["simulated_account"]`` vale tutto come in produzione."""
        return self._gate.environment is Environment.SIMULATOR and not self.config.extra.get("simulated_account")

    @property
    def _accepts(self) -> bool:
        return self.config.extra.get("accept_number") is True

    # ── le chiamate ────────────────────────────────────────────────────
    async def _call(self, method: str, path: str, **sent: Any) -> dict:
        """Una chiamata. Chi insiste dopo un 429 resta fermo più a lungo."""
        spent_today: list[bool] = []

        def explained(response: Any) -> str:
            spent_today.append(str(response.headers.get("X-RateLimit-Remaining") or "") == "0")
            return said(response)

        try:
            return await super()._call(method, path, explain=explained, insist=False, **sent)
        except RateLimited as exc:
            if exc.retry_after is None and not any(spent_today):
                exc.retry_after = _A_MINUTE
            raise

    async def _post(self, resource: str, body: dict[str, Any]) -> dict:
        """Una scrittura. Un 500 con un motivo torna come risposta: è un rifiuto, non un guasto."""
        return await self._call("POST", self._account.at(resource), headers=_JSON, content=json_bytes(body),
                                keep=refused)

    async def _alter(self, method: str, provider_id: str, **sent: Any) -> None:
        """Cambia o elimina una fattura aperta."""
        path = f"{self._account.at(_INVOICES)}(guid'{known_id(provider_id)}')"
        require_api(self.name, await self._call(method, path, document=False, **sent))

    def _reason(self, answer: Mapping[str, Any]) -> str:
        return redact(said(answer), [self.config.api_key] if self.config.api_key else [])[:600]

    async def _headers(self, where: str) -> list[dict[str, Any]]:
        found = await self._account.entries(_INVOICES, *_HEADER, where=where)
        if not all(identifier(one.get("InvoiceID")) for one in found):
            raise ProviderError(f"{self.name}: una fattura trovata in Exact è senza identificativo.")
        return [{name: one.get(name) for name in _HEADER} for one in found]

    async def _current(self, provider_id: str) -> dict[str, Any]:
        """La testata della fattura, com'è adesso in Exact."""
        found = await self._headers(one_guid("InvoiceID", known_id(provider_id)))
        if not found:
            raise ProviderError(f"{self.name}: in Exact questa fattura non c'è.")
        return found[0]

    async def _search(self, sale: Invoice) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Questa fattura, se in Exact c'è già, e le altre che ne hanno il numero. Si cerca per numero e data, scritti
        nella descrizione, e per il numero di Exact dove i due devono essere uguali."""
        where = f"startswith(Description,{literal(reference_of(sale))}) eq true"
        numbered = not self._casual and not self._accepts and _is_exact_number(sale)
        found = await self._headers(f"{where} or InvoiceNumber eq {sale.number.strip()}" if numbered else where)
        ours = [one for one in found if is_ours(sale, one, same_number=numbered)]
        return ours, [one for one in found if one not in ours]

    async def divisions(self) -> dict[str, str]:
        """Le aziende che vede chi ha dato il token: ``{"123456": "Voorbeeld BV"}``."""
        me, _more = entries_in(self.name, await self._call("GET", "/api/v1/current/Me?$select=CurrentDivision"))
        current = str(me[0].get("CurrentDivision") if me else "")
        if not re.fullmatch(r"\d+", current, re.ASCII):
            raise ProviderError(f"{self.name}: la risposta non dice in quale azienda si lavora.")
        listed = await self._account.entries("system/Divisions", "Code", "CustomerName", "Description",
                                             division=current)
        return {str(one["Code"]): str(one.get("Description") or one.get("CustomerName") or "") for one in listed
                if one.get("Code") is not None}

    async def check_access(self) -> bool:
        """L'azienda di ``company_id`` è fra quelle che il token vede."""
        self._late.tell()
        await self._account.division()
        return True

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Crea la fattura, la confronta, la registra e la manda.

        :raises ValidationError: la fattura porta qualcosa che Exact non riceve, non è dell'azienda o c'è già. Non è
            stato creato niente.
        :raises ProviderConfigError: il registro, un codice IVA, un articolo o il cliente non si riconoscono fra
            quelli dell'azienda.
        """
        invoice.validate()
        self._late.tell()
        sale = document_in(rendered, invoice)
        notes: list[str] = []
        require_portable(sale)
        try:
            await self._require_new(sale, notes)
            body = await self._body(sale, notes)
        except ProviderConfigError:
            self._account.forget()
            raise
        provider_id = await self._created(sale, body)
        return await self._handed_over(rendered, sale, provider_id, notes, customer=str(body["InvoiceTo"]))

    def _stop(self, notes: list[str], why: str, kind: type[EInvoiceError] = ValidationError) -> None:
        """Un motivo per non mandare la fattura. Nel simulatore, con l'azienda di comodo, si dice e basta."""
        if not self._casual:
            raise kind(f"{self.name}: {why}")
        notes.append(f"In produzione questa fattura non parte: {why}")

    async def _require_new(self, sale: Invoice, notes: list[str]) -> None:
        """Ciò che ferma la fattura prima che nasca."""
        if not self._accepts and not _is_exact_number(sale):
            self._stop(notes, "il numero lo dà Exact, ed è un numero intero. Per tenere il suo, che torna in "
                              "raw['InvoiceNumber'], serve extra['accept_number'] = True.")
        if not await self._account.owns(sale):
            self._stop(notes, "chi vende non è l'azienda di company_id, e Exact farebbe la fattura a nome di quella.")
        if not await self._account.receives_payment(sale):
            self._stop(notes, "il conto su cui si chiede il pagamento non è fra quelli dell'azienda, e la fattura ne "
                              "porterebbe un altro. Aggiungerlo in Exact, o togliere l'IBAN dalla fattura.")
        ours, others = await self._search(sale)
        if ours:
            self._stop(notes, "è già in Exact. Se è rimasta aperta la riprende resend; a che punto è lo dice recover.")
        # I numeri possono ricominciare ogni anno, e ogni registro ha i suoi.
        journal = await self._account.journal(sale)
        if any(str(one["Journal"]).strip() == journal.strip() and str(day_of(one["InvoiceDate"]))[:4] == str(
                sale.date.year) for one in others):
            self._stop(notes, "in Exact quel numero è già di un'altra fattura.")

    async def _body(self, sale: Invoice, notes: list[str]) -> dict[str, Any]:
        """La richiesta: ``extra_fields``, e sopra i dati della fattura. Il cliente per ultimo, perché può essere da
        creare. È lui anche ``InvoiceTo``: la sua scheda può nominare un altro a cui fatturare."""
        account = self._account
        items, vat_codes = await account.items(sale), await account.vat_codes(sale)
        other_unit = await account.other_unit(sale, items)
        if other_unit:
            raise ProviderConfigError(f"{self.name}: {other_unit}")
        if self._casual and not (account.given.get("item") or account.tables["item_codes"]):
            notes.append(_ANY_ITEM)
        data = {"Journal": await account.journal(sale), **header_of(sale), **await self._condition(sale, notes),
                "SalesInvoiceLines": lines_of(sale, items, vat_codes, account.tables["line_fields"])}
        customer = await customer_for(account, sale, self._way)
        other = other_details(customer, sale.buyer)
        if other:
            notes.append("Del cliente la fattura porta ciò che dice la sua scheda in Exact, e lì è diverso: "
                         f"{', '.join(other)}.")
        return merged(self._added_fields("invoice"), {**data, "OrderedBy": customer["ID"], "InvoiceTo": customer["ID"]})

    async def _condition(self, sale: Invoice, notes: list[str]) -> dict[str, str]:
        """La condizione di pagamento, dove non vale quella del cliente."""
        try:
            code = await self._account.payment_condition(sale)
        except ProviderConfigError as exc:
            self._stop(notes, str(exc).removeprefix(f"{self.name}: "), ProviderConfigError)
            code = None
        return {"PaymentCondition": code} if code else {}

    async def _created(self, sale: Invoice, body: dict[str, Any]) -> str:
        """Crea la fattura, e ne dà l'identificativo.

        :raises OutcomeUnknown: non si sa se è nata. La trova :meth:`recover`.
        """
        answer = await self._post(_INVOICES, body)
        if not said(answer):
            provider_id = require_receipt(self.name, answer, identifier(entity_in(answer).get("InvoiceID")))
            if provider_id is None:
                raise OutcomeUnknown(f"{self.name}: la risposta non porta l'identificativo della fattura. Cercarla con "
                                     "recover prima di ritrasmettere.", raw=answer)
            return provider_id
        why = self._reason(answer)
        try:
            found = [] if self._casual else (await self._search(sale))[0]
            doubt = "in Exact ce n'è più d'una con questo numero e questa data" if len(found) > 1 else ""
        except ProviderError as exc:
            found, doubt = [], f"non si è potuto guardare se la fattura c'è ({bare(exc)})"
        if doubt:
            raise OutcomeUnknown(f"{self.name}: Exact ha risposto con un errore ({bare(why)}), e {doubt}. Cercarla con "
                                 "recover.", raw=answer)
        if found:
            return str(found[0]["InvoiceID"])
        raise DocumentRejected(f"{self.name}: Exact non ha creato la fattura: {why}", raw=answer)

    async def _compared(self, sale: Invoice, provider_id: str, customer: str) -> tuple[dict[str, Any], list[str]]:
        """La testata della fattura in Exact, e in che cosa non è quella di partenza. ``customer`` è la scheda a cui
        doveva andare; vuoto, si guarda di chi è quella che ha."""
        header = await self._current(provider_id)
        lines = await self._account.entries(_LINES, *_LINE, where=one_guid("InvoiceID", known_id(provider_id)))
        theirs = str(header["InvoiceTo"] or "")
        right = theirs == customer if customer else await is_customer(self._account, theirs, sale)
        return header, [*([] if right else ["il cliente"]), *differences(sale, header, lines)]

    async def _handed_over(self, rendered: RenderedDocument, sale: Invoice, provider_id: str, notes: list[str], *,
                           customer: str = "") -> SubmissionResult:
        """La fattura è aperta in Exact: si confronta e si registra. Da qui un errore non ne perde l'identificativo,
        perché rifare tutto ne creerebbe una seconda."""
        try:
            header, wrong = await self._compared(sale, provider_id, customer)
            if wrong == [OTHER_TEXT] and not customer:  # rinumerata dopo la creazione
                await self._alter("PUT", provider_id, headers=_JSON, content=json_bytes(
                    {"Description": header_of(sale)["Description"]}))
                header, wrong = await self._compared(sale, provider_id, customer)
        except ProviderError as exc:
            return self._kept(
                rendered, {"InvoiceID": provider_id, "compare_error": str(exc)}, STATUS_ERROR,
                f"La fattura è in Exact e non è registrata: non si è potuta confrontare ({bare(exc)}). {_RESUME}")
        number = "" if self._casual or self._accepts else other_number(sale, header)
        if wrong or number:
            return self._kept(rendered, {**header, "differences": [*wrong, *(["il numero"] if number else [])]},
                              STATUS_ERROR, _different(wrong, number))
        return await self._booked(rendered, sale, header, notes)

    def _kept(self, rendered: RenderedDocument, raw: dict[str, Any], status: str, message: str) -> SubmissionResult:
        """Una fattura rimasta aperta."""
        result = self._submitted(rendered, str(raw["InvoiceID"]), raw, message)
        result.status, result.resumable = status, True
        return result

    # ── la registrazione ───────────────────────────────────────────────
    async def _booked(self, rendered: RenderedDocument, sale: Invoice, header: dict[str, Any],
                      notes: list[str]) -> SubmissionResult:
        """Stampa la fattura: Exact la registra, ne scrive il documento e la manda."""
        provider_id = str(header["InvoiceID"])
        try:
            answer = await self._post(_PRINTED, print_request(
                self._way, provider_id, sale.date, self._account.tables["print_fields"]))
        except ProviderError as exc:
            unknown = exc.status == STATUS_UNKNOWN
            told = "non si sa se è registrata" if unknown else "non è registrata"
            return self._kept(rendered, {**header, "print_error": str(exc), "reason": exc.reason},
                              STATUS_UNKNOWN if unknown else STATUS_ERROR,
                              f"La fattura è in Exact, e {told}: {bare(exc)}. {_RESUME}")
        done = {name: value for name, value in entity_in(answer).items() if name in ANSWERS and value}
        try:
            after = await self._current(provider_id)
        except ProviderError as exc:
            after = {**header, "Status": None, "read_error": str(exc)}
        state, why = str(after["Status"]), done.get("DocumentCreationError") or self._reason(answer)
        raw = {**after, **done, **({"print_error": str(why)} if why else {})}
        if state != _BOOKED and not any(name.endswith("Success") for name in done):
            told = "non è registrata" if state in _OPEN else "non si sa se è registrata"
            return self._kept(rendered, raw, STATUS_ERROR if state in _OPEN else STATUS_UNKNOWN,
                              f"La fattura è in Exact, e {told}: {bare(why) or 'la risposta non si legge'}. {_RESUME}")
        return await self._told(rendered, sale, raw, delivery(
            self._way, done if entity_in(answer) or why else None), notes)

    async def _told(self, rendered: RenderedDocument, sale: Invoice, raw: dict[str, Any], sent: tuple[str, str],
                    notes: list[str]) -> SubmissionResult:
        """Il risultato di una fattura registrata, col documento che Exact ha scritto. ``sent``: lo stato e la frase di
        :func:`delivery`."""
        status, message = sent
        wrong = [] if raw.get("read_error") else self._changed(sale, raw)
        if wrong:
            status, raw = STATUS_ERROR, {**raw, "differences": wrong}
            message = f"{message} Exact l'ha registrata diversa: {'; '.join(wrong)}. {FINAL}"
        elif raw.get("read_error"):
            message = f"{message} Non si è potuta rileggere: controllare in Exact numero e data."
        elif self._accepts:
            message = f"{message} Il numero che le ha dato Exact è in raw['InvoiceNumber']."
        if raw.get("print_error"):
            message = f"{message} Exact dice: {raw['print_error']}"
        return await self._issued(rendered, raw, status, " ".join([message, *notes]))

    def _changed(self, sale: Invoice, after: Mapping[str, Any]) -> list[str]:
        """In che cosa la fattura registrata non è più quella confrontata."""
        number = "" if self._casual or self._accepts else other_number(sale, after)
        return [*(["il numero"] if number else []), *(["la data"] if day_of(after["InvoiceDate"]) != sale.date else []),
                *header_differences(sale, after)]

    async def _issued(self, rendered: RenderedDocument, raw: dict[str, Any], status: str,
                      message: str) -> SubmissionResult:
        result = self._submitted(rendered, str(raw["InvoiceID"]), raw, message)
        result.status = status
        return await with_written_pdf(
            result, lambda provider_id: written_document(self._account, provider_id, raw.get("Document")),
            what="file", method="written_file")

    # ── dopo l'invio ───────────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """A che punto è. Che cosa ne sia stato con Peppol lo dice ``InvoiceStatusInformation``, coi testi che Exact non
        pubblica: valgono se li spiega ``extra["status_map"]``, altrimenti lo stato è ``unknown`` e il testo è nel
        messaggio."""
        header = await self._current(provider_id)
        state, text = str(header["Status"] or ""), spaced(str(header["InvoiceStatusInformation"] or ""))
        known = {**_STATES, **{str(word): str(means) for word, means in (
            self.config.extra.get("status_map") or {}).items()}}
        word, told = text or state, {_BOOKED: "La fattura è registrata in Exact."}.get(state, "")
        if state in _OPEN:
            told = "La fattura è in Exact e non è registrata: usare resend."
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=known.get(word, STATUS_UNKNOWN),
            sdi_status=word if word in known else None, raw=header, resumable=state in _OPEN,
            message=f"{told} Exact dice: {text}".strip() if text else told)

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura: per identificativo se ``raw`` lo porta, altrimenti per numero e data."""
        sale, before = document_in(rendered, invoice), dict(raw or {})
        provider_id = identifier(before.get("InvoiceID"))
        found = await self._headers(one_guid("InvoiceID", known_id(provider_id))) if provider_id else (
            await self._search(sale))[0]
        if not found:
            return Recovery.not_received(f"{self.name}: in Exact non c'è questa fattura. Si può ritrasmettere.")
        if len(found) > 1:
            return Recovery.unknown(f"{self.name}: in Exact ci sono {len(found)} fatture con questo numero e questa "
                                    "data. Controllarle lì.")
        header = found[0]
        if str(header["Status"]) in _OPEN:
            return Recovery.received(self._kept(rendered, header, STATUS_ERROR,
                                                f"La fattura è in Exact e non è registrata. {_RESUME}"))
        # Se è partita lo sa solo la risposta alla stampa.
        done = {name: before[name] for name in ANSWERS if before.get(name)}
        status, message = delivery(self._way, done or None)
        text = spaced(str(header["InvoiceStatusInformation"] or ""))
        return Recovery.received(await self._issued(
            rendered, {**header, **done}, status, f"{message} Exact dice: {text}" if text else message))

    async def resend(self, rendered: RenderedDocument, invoice: Invoice, *,
                     raw: dict | None = None) -> SubmissionResult:
        """Riprende la fattura rimasta aperta: la rilegge, la confronta e la registra. Non ne nasce una seconda. Se
        intanto è stata rinumerata serve ``raw`` del primo invio.

        :raises ProviderError: in Exact ci sono più fatture con lo stesso numero e la stessa data, o la ricerca non è
            riuscita.
        """
        sale = document_in(rendered, invoice)
        require_portable(sale)
        found = await self.recover(rendered, invoice, raw=raw)
        if found.state == "unknown":
            raise ProviderError(found.message)
        if found.result is None:
            return await self.transmit(rendered, invoice)
        if not found.result.resumable:
            return found.result
        return await self._handed_over(rendered, sale, str(found.result.provider_id), [])

    async def discard(self, provider_id: str) -> None:
        """Elimina una fattura rimasta aperta.

        :raises ProviderError: è già registrata, e si annulla solo con una nota di credito.
        """
        if str((await self._current(provider_id))["Status"]) not in _OPEN:
            raise ProviderError(f"{self.name}: la fattura è registrata, e non si elimina più. Serve una nota di "
                                "credito.")
        await self._alter("DELETE", provider_id)

    async def written_file(self, provider_id: str) -> bytes:
        """Il documento che Exact ha scritto per una fattura registrata: l'XML, se c'è, o il PDF."""
        return await written_document(self._account, provider_id)


def _is_exact_number(sale: Invoice) -> bool:
    number = sale.number.strip()
    return bool(_NUMBER.fullmatch(number)) and int(number) <= _GREATEST


def _different(wrong: list[str], number: str) -> str:
    """Perché una fattura resta aperta, e come se ne esce."""
    if wrong:
        told = [*wrong, *([f"il numero (Exact {number})"] if number else [])]
        return (f"Exact ha scritto una fattura diversa: {'; '.join(told)}. Non è registrata: correggerla in Exact e "
                "usare resend, o eliminarla con discard.")
    return (f"Exact {number}, e la fattura non è registrata. Darle il numero di raw['InvoiceNumber'], se c'è, o "
            "accettare quello di Exact con extra['accept_number'] = True, e usare resend.")
