"""SmartBill: la fattura si scrive campo per campo, e il numero lo dà lui.

Fonti, lette il 2026-12-26: https://api.smartbill.ro/ (API V1) e, per il passaggio ad ANAF,
https://ajutor.smartbill.ro/article/1153-trimiterea-automata-a-e-facturilor-in-spv e
https://ajutor.smartbill.ro/article/984-statusurile-si-validarea-e-facturii.

* **Il numero.** La richiesta porta solo la serie, e la fattura prende il prossimo numero di quella. Da qui
  parte una fattura che ha già quel numero (:meth:`SmartBillTransport.next_numbers`): rimandarla dopo che è
  stata emessa non ne crea un'altra.
* **ANAF.** A e-Factura la manda SmartBill, da solo se nell'account è acceso l'invio automatico, altrimenti
  con un clic di una persona. L'API non dice se è partita e non dà l'esito: si leggono in SmartBill.
* **Il file.** Quello consegnato a ``transmit`` non parte: la fattura la scrive SmartBill, e il suo PDF torna in
  ``result.transmitted``. L'originale di una fattura passata da e-Factura è l'XML col sigillo di ANAF, che l'API
  non dà.
* **Lo storno.** Una nota di credito annulla per intero una fattura dell'account (``/invoice/reverse``).
* **Il limite.** Più di 30 chiamate in dieci secondi bloccano il token per dieci minuti: un invio ne fa quattro, uno
  storno cinque.

``config``: ``username`` è l'email dell'account, ``password`` il token, ``company_id`` il CIF com'è scritto
in SmartBill. In ``extra``, tutto facoltativo: ``units`` dà alle unità di misura il nome che hanno
nell'account (``{"KGM": "kg"}``); ``tax_names`` dà il nome delle cote, per categoria EN 16931, natura o
aliquota (``{"K": "SDD"}``), e serve alle righe a zero che non sono in inversione contabile;
``extra_fields`` aggiunge campi alla richiesta (``{"language": "EN"}``).
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from ...errors import (
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...money import D, q2
from .._document import document_in
from .._fields import merged
from .._http import json_bytes, require_list, require_receipt
from .._hub_inbound import _file_answer
from ..base import STATUS_ERROR, Recovery, SubmissionResult, TransportConfig
from ..environment import Environment
from ..generic_hub import GenericHubTransport
from ._reading import with_written_pdf
from ._smartbill_document import (
    TAX_NAMES,
    Place,
    invoice_body,
    nameless,
    original_of,
    places_of,
    require_portable,
)

__all__ = ["SmartBillTransport"]

_JSON = {"Content-Type": "application/json"}
#: La valuta in cui si può confrontare il totale: per le altre la pagina non dice quale sia quella di
#: ``invoiceTotalAmount``.
_LEI = "RON"
#: «La depasire, accesul este blocat timp de 10 minute»: la risposta non dice quanto manca.
_BLOCKED = 600.0
_ISSUED = ("Fattura emessa su SmartBill, che la manda ad ANAF se nell'account è acceso l'invio automatico a "
           "e-Factura. L'esito si legge in SmartBill: l'API non lo dà.")
#: Ciò che in produzione ferma la fattura prima che parta, e che il simulatore dice e basta.
_INVENTED = (" Il numero è della serie di comodo del simulatore: in produzione deve essere il prossimo di una serie "
             "dell'account (next_numbers).")
_NOT_OURS = " Il cedente non è l'azienda di company_id: in produzione questa fattura non parte."


class SmartBillTransport(GenericHubTransport):
    """L'API V1 di SmartBill Cloud: emissione, storno, annullamento, PDF."""

    def __init__(self, config: TransportConfig) -> None:
        super().__init__(config)
        self._units: dict[str, str] = {}
        self._names = dict(TAX_NAMES)
        with self._late:
            if not self.config.company_id:
                raise ProviderConfigError(f"{self.name}: serve 'company_id', il CIF dell'azienda com'è scritto in "
                                          "SmartBill.")
            self._units = self._named("units")
            self._names |= self._named("tax_names")

    def _named(self, knob: str) -> dict[str, str]:
        """Una tabella di ``extra``: ``{"KGM": "kg"}``."""
        given = self.config.extra.get(knob) or {}
        if not isinstance(given, Mapping):
            raise ProviderConfigError(f"{self.name}: extra[{knob!r}] è una tabella, con un nome di SmartBill per voce.")
        return {str(key): str(value) for key, value in given.items()}

    # ── le letture ─────────────────────────────────────────────────────
    async def _call(self, method: str, path: str, **sent: Any) -> dict:
        """Una chiamata. Dopo il blocco per troppe richieste insistere non serve."""
        try:
            return await super()._call(method, path, explain=_explained, insist=False, **sent)
        except RateLimited as exc:
            exc.retry_after = _BLOCKED if exc.retry_after is None else exc.retry_after
            raise

    async def _ask(self, path: str, **query: str) -> dict[str, Any]:
        """Una lettura. ``errorText`` scritto è un errore anche con un 200."""
        answer = await self._call("GET", path, params=self._query(**query))
        if _refused(answer):
            raise ProviderError(f"{self.name}: {_said(answer)}", raw=answer)
        return answer

    def _query(self, **query: str) -> dict[str, str]:
        return {"cif": self.config.company_id or "", **query}

    def _named_in(self, provider_id: str) -> dict[str, str]:
        """La domanda su una fattura: ``FCT/0107`` è il numero 0107 della serie ``FCT``."""
        series, _, number = provider_id.rpartition("/")
        if not series or not number:
            raise ProviderError(f"{self.name}: l'identificativo di una fattura è la serie e il numero, uniti da «/»: "
                                "questo è un altro.")
        return self._query(seriesname=series, number=number)

    async def next_numbers(self) -> dict[str, int]:
        """Il prossimo numero di ogni serie di fatture dell'account: ``{"FCT": 108}``. Una fattura da mandare
        adesso si chiama con uno di questi (``FCT108``, ``FCT-0108``, ``FCT/108``)."""
        listed = require_list(self.name, await self._ask("/series", type="f"), "list", "name")
        return {str(one["name"]): int(one["nextNumber"]) for one in listed
                if one.get("name") and str(one.get("nextNumber")).isdigit()}

    async def check_access(self) -> bool:
        """Le serie di fatture: la risposta dice anche se l'utente vede l'azienda di ``company_id``."""
        if not await self.next_numbers():
            raise ProviderError(f"{self.name}: l'azienda non ha una serie di fatture. Crearla in SmartBill.")
        return True

    async def _total_of(self, provider_id: str) -> Decimal | None:
        """Il totale, IVA compresa, della fattura che SmartBill ha emesso. ``None`` se non c'è."""
        try:
            answer = await self._call("GET", "/invoice/paymentstatus", params=self._named_in(provider_id))
        except ProviderError as exc:
            if exc.raw.get("status_code") != 400:
                raise
            return None
        value = answer.get("invoiceTotalAmount")
        return None if _refused(answer) or not isinstance(value, int | float) else q2(D(value))

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Fa emettere la fattura, e confronta numero e totale con quelli che SmartBill le ha dato.

        :raises ValidationError: la fattura porta qualcosa che SmartBill non riceve, ha un numero che non è il
            prossimo di una serie, o è di un'altra azienda. Non è stato emesso niente.
        """
        invoice.validate()
        self._late.tell()
        sale = document_in(rendered, invoice)
        original = original_of(sale).doc_id if sale.document_type.is_credit_note else None
        if original is None:
            require_portable(sale)
        if not self._simulated and not self._is_own(sale):
            raise ValidationError(f"{self.name}: il cedente non è l'azienda di company_id, e SmartBill emetterebbe la "
                                  "fattura a nome di quella.")
        upcoming = await self.next_numbers()
        place = self._place(sale.number, upcoming)
        if original is not None:
            return await self._issue(rendered, sale, place, "/invoice/reverse", {
                "seriesName": place.series, "number": await self._reversed(sale, place, original),
                "issueDate": sale.date.isoformat()})
        await self._require_names(sale)
        body = invoice_body(sale, place, units=self._units, names=self._names)
        return await self._issue(rendered, sale, place, "/invoice/v2", merged(self._added_fields("invoice"), body))

    @property
    def _simulated(self) -> bool:
        return self._gate.environment is Environment.SIMULATOR

    def _is_own(self, sale: Invoice) -> bool:
        """Il cedente è l'azienda di ``company_id``: la fattura esce comunque a nome di quella."""
        ours = re.sub(r"\D", "", self.config.company_id or "")
        theirs = re.sub(r"\D", "", sale.seller.vat_number or sale.seller.tax_code or "")
        return not ours or not theirs or ours == theirs

    def _place(self, number: str, upcoming: dict[str, int]) -> Place:
        """Serie e numero, se sono quelli che SmartBill darebbe adesso."""
        found = places_of(number, upcoming)
        ready = next((place for place in found if place.number == upcoming[place.series]), None)
        ready = ready or (None if found else self._invented(upcoming))
        if ready is not None:
            return ready
        if found:
            raise ValidationError(
                f"{self.name}: il numero lo dà SmartBill, ed è il prossimo della serie: questa fattura ne porta un "
                "altro. Se è già stata mandata, recover la trova; se è nuova, numerarla con next_numbers().")
        raise ValidationError(
            f"{self.name}: una fattura di SmartBill si chiama con una serie dell'account e il suo prossimo numero, e "
            f"questa non comincia con nessuna delle serie ({', '.join(upcoming) or 'non ce ne sono'}). Il numero lo "
            "dice next_numbers().")

    def _invented(self, upcoming: dict[str, int]) -> Place | None:
        """Nel simulatore l'account ha una serie di comodo, che prende le fatture numerate in un altro modo."""
        name = next((name for name in upcoming if self._simulated and name.startswith("SIM-")), None)
        return Place(name, str(upcoming[name])) if name else None

    async def _reversed(self, sale: Invoice, place: Place, original: str) -> str:
        """Il numero della fattura da stornare, se la nota di credito la annulla davvero tutta."""
        found = places_of(original, [place.series])
        if not found:
            raise ValidationError(f"{self.name}: lo storno prende la serie della fattura d'origine, e questa nota di "
                                  "credito ne ha un'altra.")
        if await self._total_of(found[0].key) != sale.total_document():
            raise ValidationError(f"{self.name}: SmartBill storna una fattura intera. Qui il totale è diverso dal suo, "
                                  "o quella fattura non c'è.")
        return found[0].digits

    async def _require_names(self, sale: Invoice) -> None:
        """Ogni riga a zero ha il nome della sua cota.

        :raises ProviderConfigError: ne manca uno, con quelli che l'account ha.
        """
        missing = nameless(sale, self._names)
        if not missing:
            return
        taxes = require_list(self.name, await self._ask("/tax"), "taxes", "name")
        known = ", ".join(str(tax["name"]) for tax in taxes if tax.get("name") and not tax.get("percentage"))
        raise ProviderConfigError(
            f"{self.name}: l'IVA a zero vuole il nome della cota, e per {', '.join(missing)} manca. Senza, SmartBill "
            f"scriverebbe «{TAX_NAMES['AE']}». Indicarlo con extra['tax_names'] = {{{missing[0]!r}: nome}}; l'account "
            f"ha: {known or 'nessuna'}.")

    async def _issue(self, rendered: RenderedDocument, sale: Invoice, place: Place, path: str,
                     body: dict[str, Any]) -> SubmissionResult:
        """La richiesta che crea la fattura. Se la risposta si perde, l'errore porta serie e numero."""
        try:
            answer = await self._call("POST", path, headers=_JSON, content=json_bytes(
                {"companyVatCode": self.config.company_id, **body}))
            if _refused(answer):
                raise DocumentRejected(f"{self.name}: fattura non emessa: {_said(answer)}", raw=answer)
            number = require_receipt(self.name, answer, answer.get("number"))
            if number is None:
                raise OutcomeUnknown(f"{self.name}: la risposta non porta il numero della fattura. Cercarla con "
                                     "recover prima di ritrasmettere.", raw=answer)
        except OutcomeUnknown as exc:
            exc.raw = {**exc.raw, "series": place.series, "number": place.digits}
            raise
        written = f"{answer.get('series') or place.series}/{number}"
        message = _ISSUED + ("" if place in places_of(sale.number, [place.series]) else _INVENTED) + (
            "" if self._is_own(sale) else _NOT_OURS)
        issued = await self._compared(self._submitted(rendered, written, answer, message), sale, place)
        return await with_written_pdf(issued, self.written_pdf)

    async def _compared(self, result: SubmissionResult, sale: Invoice, place: Place) -> SubmissionResult:
        """La fattura emessa è quella chiesta: il numero e, in lei, il totale."""
        series, _, number = str(result.provider_id).rpartition("/")
        wrong = [] if (series, number.lstrip("0")) == (place.series, str(place.number)) else ["il numero"]
        try:
            total = await self._total_of(str(result.provider_id)) if sale.currency == _LEI else None
        except ProviderError:
            total = None  # emessa lo è: manca solo il confronto
        if total is not None and abs(total) != sale.total_document():
            wrong.append(f"il totale ({abs(total)} invece di {sale.total_document()})")
        if wrong:
            result.status, result.raw = STATUS_ERROR, {**result.raw, "differences": wrong}
            result.message = (f"SmartBill ha emesso una fattura diversa: {', '.join(wrong)}. È nell'account e può "
                              "partire per ANAF: correggerla lì, o annullarla con cancel. Non rimandarla.")
        elif total is None:
            result.message = f"{result.message} Il totale non si è potuto confrontare: controllarlo in SmartBill."
        return result

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Guarda se la serie è andata oltre quel numero, e se la fattura che lo porta ha lo stesso totale:
        SmartBill non ha un'altra ricerca."""
        sale, upcoming = document_in(rendered, invoice), await self.next_numbers()
        series, number = str((raw or {}).get("series") or ""), str((raw or {}).get("number") or "")
        found = [Place(series, number)] if series and number.isdigit() else places_of(sale.number, upcoming)
        if not found or found[0].series not in upcoming:
            return Recovery.unknown(f"{self.name}: il numero di questa fattura non è di una serie dell'account. "
                                    "Cercarla in SmartBill prima di ritrasmettere.")
        place = found[0]
        if place.number >= upcoming[place.series]:
            return Recovery.not_received(f"{self.name}: la serie non è ancora arrivata a quel numero. Si può "
                                         "ritrasmettere.")
        total = await self._total_of(place.key)
        if total is None or abs(total) != sale.total_document():
            return Recovery.unknown(f"{self.name}: quel numero è già di una fattura, e il suo totale è diverso o non "
                                    "si legge. Controllarla in SmartBill prima di ritrasmettere.")
        return Recovery.received(await with_written_pdf(
            self._submitted(rendered, place.key, dict(raw or {}), _ISSUED), self.written_pdf))

    # ── una fattura emessa ─────────────────────────────────────────────
    async def cancel(self, provider_id: str) -> None:
        """Annulla una fattura; una già annullata resta com'è. Quella che è ad ANAF, o ci sta andando, non si
        annulla più: si storna.

        :raises ProviderError: SmartBill non la annulla, col motivo.
        """
        answer = await self._call("PUT", "/invoice/cancel", params=self._named_in(provider_id), document=False)
        if _refused(answer):
            raise ProviderError(f"{self.name}: {_said(answer)}", raw=answer)
        if "errorText" not in answer:  # c'è in ogni risposta dell'API
            raise ProviderError(f"{self.name}: SmartBill non conferma l'annullamento. Guardare la fattura in "
                                "SmartBill.", raw=answer)

    async def written_pdf(self, provider_id: str) -> bytes:
        """Il PDF della fattura. L'XML per ANAF l'API non lo dà."""
        try:
            answer = await self._call(
                "GET", "/invoice/pdf", params=self._named_in(provider_id), read=_file_answer, retries=0,
                headers={"Accept": "application/octet-stream"})
        except ProviderUnreachable as exc:
            raise ProviderError(f"{self.name}: il PDF non arriva. SmartBill risponde così anche quando la fattura non "
                                "c'è: controllare serie e numero.", raw=exc.raw) from None
        content: bytes = answer["_content"]
        if not content.startswith(b"%PDF"):
            raise ProviderError(f"{self.name}: la risposta non è un PDF.")
        return content


# ── gli errori di SmartBill ────────────────────────────────────────────────


def _refused(answer: Mapping[str, Any]) -> bool:
    return bool(str(answer.get("errorText") or "").strip() or answer.get("errors"))


def _said(answer: Mapping[str, Any]) -> str:
    """Il testo di un errore: ``errorText``, che può finire in HTML, o i messaggi di ``errors``."""
    text = str(answer.get("errorText") or "").partition("<")[0].strip()
    listed = answer.get("errors")
    told = [str(one.get("message") or one.get("code")) for one in listed if isinstance(one, dict)] if isinstance(
        listed, list) else []
    return text or "; ".join(told) or "senza descrizione"


def _explained(response: Any) -> str:
    return _said(response.json())
