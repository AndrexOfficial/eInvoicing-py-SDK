"""Maileva, di Docaposte (gruppo La Poste): l'invio in tre chiamate, lo stato, ciò che arriva.

Il contratto sta in tre specifiche, lette il 2026-12-26 dalle pagine di
https://www.maileva.com/catalogue-api/: envoi-et-suivi-de-factures-clients-2 (``/invoices/v2``),
reception-et-suivi-de-factures-fournisseurs (``/incoming_invoices/v1``) e
cycle-de-vie-des-factures (``/invoices_lifecycle/v1``).

* Un invio si apre in bozza, riceve il documento e parte con ``/submit``: da lì non si annulla più.
  Una bozza rimasta a metà non parte da sola.
* Lo stato dell'invio dice se Maileva lo ha lavorato. Che cosa è successo alla fattura lo dice il suo
  destinatario, con le parole della piattaforma, di Chorus Pro, del portale o della posta.
* Una risposta è un messaggio di ciclo di vita (CDAR): si crea dalla fattura, poi si manda.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ...errors import DocumentRejected, OutcomeUnknown, ProviderError, ValidationError
from ...formats.base import InvoiceRenderer, RenderedDocument
from ...models import Invoice
from ...naming import safe_filename
from .._fields import identifier, read_path, strings_at
from .._http import json_answer, json_bytes, require_api, require_list, require_receipt
from .._hub_inbound import _suffix, moment
from ..base import STATUS_UNKNOWN, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, Evidence, ReceivedPage
from ..presets.facts import EvidenceShape, ResponseShape
from ._by_rate import divided_by_rate
from ._french_invoice import specimen_renderer, warn_of_refusals
from ._lifecycle import justified

__all__ = ["DocaposteTransport"]

_API = "/invoices/v2"
_SENDINGS = f"{_API}/sendings"
_ONE = f"{_SENDINGS}/{{id}}"
_ARCHIVE = f"{_ONE}/recipients/{{recipient}}/download_archive"
_RECEIVED = "/incoming_invoices/v1/incoming_invoices/{id}"
_MESSAGES = "/invoices_lifecycle/v1/cdar_files"

_DRAFT = "DRAFT"
#: Gli stati in cui l'invio è lavorato, e a dire com'è andata è il destinatario.
_WORKED = frozenset({"PROCESSED", "PROCESSED_WITH_ERRORS", "REJECTED"})
#: La lunghezza massima del nome di un invio e di quello di un documento.
_NAME, _DOCUMENT_NAME = 256, 80
#: Gli stati HTTP con cui il documento non è preso.
_NOT_TAKEN = frozenset({400, 413, 415, 422})

#: Lo stato francese delle risposte che vogliono un motivo, e i motivi che ammette (tabella di
#: ``rejection_details.code``). ``ADR_ERR`` è scritto così nella tabella e ``TADR_ERR`` nell'elenco accanto:
#: si manda come lo dà chi chiama.
_STATES = {"partly_accepted": "206", "disputed": "207", "under_query": "208", "refused": "210"}
_REASONS = {state: tuple(codes.split()) for state, codes in {
    "210": "TX_TVA_ERR MONTANTTOTAL_ERR CALCUL_ERR NON_CONFORME DOUBLON DEST_ERR TRANSAC_INC EMMET_INC "
           "CONTRAT_TERM DOUBLE_FACT CMD_ERR ADR_ERR TADR_ERR REF_CT_ABSENT",
    "207": "COORD_BANC_ERR TX_TVA_ERR MONTANTTOTAL_ERR CALCUL_ERR NON_CONFORME DOUBLON DEST_ERR TRANSAC_INC "
           "EMMET_INC CONTRAT_TERM DOUBLE_FACT CMD_ERR ADR_ERR TADR_ERR SIRET_ERR CODE_ROUTAGE_ERR "
           "REF_CT_ABSENT REF_ERR PU_ERR REM_ERR QTE_ERR ART_ERR MODPAI_ERR QUALITE_ERR LIVR_INCOMP AUTRE",
    "206": "CMD_ERR SIRET_ERR CODE_ROUTAGE_ERR REF_CT_ABSENT REF_ERR PU_ERR REM_ERR QTE_ERR ART_ERR "
           "MODPAI_ERR QUALITE_ERR LIVR_INCOMP AUTRE",
    "208": "JUSTIF_ABS COORD_BANC_ERR CMD_ERR SIRET_ERR CODE_ROUTAGE_ERR REF_CT_ABSENT REF_ERR",
}.items()}


class DocaposteTransport(GenericHubTransport):
    """Le API di Maileva per le fatture."""

    def __init__(self, config: TransportConfig):
        super().__init__(replace(config, base_url=_host(config.base_url),
                                 sandbox_base_url=_host(config.sandbox_base_url)))

    def _specimen_renderer(self, invoice: Invoice) -> InvoiceRenderer | None:
        return specimen_renderer(invoice)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _said, **sent})

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Apre un invio, ci mette il documento e lo fa partire.

        Le opzioni di Maileva per la posta e per il portale (``mail_options``, ``portal_options``) stanno in
        ``extra["extra_fields"]``.
        """
        invoice.validate()
        self._late.tell()
        warn_of_refusals(self.name, rendered.content)
        opened = await self._call("POST", _SENDINGS, document=False, json={
            "name": rendered.filename[:_NAME], **self._added_fields(""),
            "custom_id": self._idempotency_key(rendered)})
        sending = identifier(opened.get("id"))
        if sending is None:
            raise ProviderError(f"{self.name}: la risposta all'apertura dell'invio non porta l'identificativo. Il "
                                "documento non è partito.", raw=opened)
        await self._load(sending, rendered)
        await self._submit(sending)
        return self._submitted(rendered, sending, opened, f"Documento preso in carico da {self.name}")

    async def _load(self, sending: str, rendered: RenderedDocument) -> None:
        """Mette il documento nella bozza.

        :raises DocumentRejected: Maileva non prende il file.
        :raises ProviderError: non si sa se l'ha preso. L'invio non è ancora partito.
        """
        about = {"name": rendered.filename[-_DOCUMENT_NAME:]}
        try:
            loaded = await self._call("POST", self._path("", f"{_ONE}/documents", id=sending), document=False, files={
                "metadata": (None, json_bytes(about), "application/json"),
                "document": (rendered.filename, rendered.content, "application/octet-stream")})
        except ProviderError as exc:
            if exc.raw.get("status_code") not in _NOT_TAKEN:
                raise
            raise DocumentRejected(str(exc), raw=exc.raw) from None
        if identifier(loaded.get("id")) is None:
            raise ProviderError(f"{self.name}: la risposta non dice che il documento è nell'invio. Resta una bozza, "
                                "e non è partito.", raw=loaded)

    async def _submit(self, sending: str) -> None:
        """Fa partire l'invio. Se la risposta si perde l'errore porta l'identificativo: lo legge
        :meth:`recover`."""
        try:
            answer = await self._call("POST", self._path("", f"{_ONE}/submit", id=sending))
            require_receipt(self.name, answer, None)
        except OutcomeUnknown as exc:
            exc.raw["id"] = sending
            raise

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Rilegge l'invio rimasto senza risposta, o lo cerca col suo ``custom_id``, che è lo stesso per lo
        stesso file."""
        key = self._idempotency_key(rendered)
        found = await self._opened(identifier((raw or {}).get("id")), key)
        ours = [one for one in found if one.get("custom_id") == key]
        gone = next((one for one in ours if one.get("status") != _DRAFT), None)
        if gone is not None:
            return Recovery.received(self._submitted(rendered, identifier(gone.get("id")), gone,
                                                     f"Trovato fra gli invii su {self.name}"))
        if ours:
            return Recovery.not_received(f"{self.name}: l'invio è rimasto in bozza e non è partito. Si può "
                                         "ritrasmettere: ne nasce un altro, e la bozza si cancella dal portale.")
        return Recovery.unknown(f"{self.name}: fra gli invii il documento non si trova, e la documentazione non dice "
                                "in quali campi cerca. Controllare sul portale prima di ritrasmettere.")

    async def _opened(self, sending: str | None, key: str) -> list[dict[str, Any]]:
        """L'invio con quell'identificativo, o quelli che la ricerca trova."""
        if sending is None:
            answer = await self._call("GET", self._path("", f"{_SENDINGS}?q={{key}}", key=key))
            return require_list(self.name, answer, "sendings", "id")
        try:
            return [await self._call("GET", self._path("", _ONE, id=sending))]
        except ProviderError as exc:
            if exc.raw.get("status_code") != 404:
                raise
            return []

    # ── lo stato e le prove ────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato dell'invio finché Maileva lo lavora, poi quello del destinatario."""
        told = await self._call("GET", self._path("status_path", _ONE, id=provider_id))
        word, message = str(told.get("status") or ""), None
        if word == _DRAFT:
            message = f"{self.name}: l'invio è una bozza, e non è ancora partito"
        if word in _WORKED:
            recipients = await self._recipients(provider_id)
            told = {**told, "recipients": recipients}
            if recipients:
                word, message = _outcome(recipients[0])
        return TransportStatus(transport=self.name, provider_id=provider_id, sdi_status=word or None,
                               status=self._normalize(word) or STATUS_UNKNOWN, message=message, raw=told)

    async def _recipients(self, sending: str) -> list[dict[str, Any]]:
        """I destinatari di un invio: uno, perché l'invio porta una fattura."""
        answer = await self._call("GET", self._path("", f"{_ONE}/recipients", id=sending))
        listed = answer.get("recipients")
        if not isinstance(listed, list):
            raise ProviderError(f"{self.name}: la risposta non porta i destinatari dell'invio.", raw=answer)
        return [one for one in listed if isinstance(one, dict)]

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """L'archivio della fattura mandata e quelli dei messaggi di ciclo di vita arrivati finora. Sono
        file ZIP."""
        shape = self._required("evidence", EvidenceShape, "evidence")
        found = []
        for one in await self._recipients(provider_id):
            if one.get("archive_url"):
                path = self._path("", _ARCHIVE, id=provider_id, recipient=str(one.get("id")))
                found.append(await self._archive(shape, provider_id, path, "invoice", {
                    "date": one.get("archive_date"), "recipient_id": one.get("id")}, kind="original"))
            for step in _steps(one):
                if step.get("cdar_file_id"):
                    path = self._at(shape.path, str(step["cdar_file_id"]))
                    found.append(await self._archive(shape, provider_id, path, str(step.get("code")), step))
        return found

    async def _archive(self, shape: EvidenceShape, provider_id: str, path: str, label: str,
                       about: dict[str, Any], *, kind: str = "") -> Evidence:
        content = self._content(await self._file(path, "", shape.file_accept), "")
        return Evidence(self.name, provider_id, kind or shape.kind, content, at=moment(about.get("date")), raw=about,
                        filename=safe_filename(f"{provider_id}-{label}", suffix=_suffix(content)))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture ricevute, dalla più recente.

        Il filtro sulla data c'è, ma Maileva non dice se chiede quel momento o da lì in poi: con ``since`` si
        legge finché una pagina arriva a prima di allora.
        """
        first = after or "1"  # start_index parte da 1
        page = await super().list_received(after=first, since=since, limit=limit)
        read = int(page.next) - int(first) if page.next else 0
        return replace(page, next=None) if len(page.documents) < read else page

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a una fattura ricevuta. ``collected`` dice che una inviata è stata incassata: allora
        ``provider_id`` è quello dell'invio.

        ``reason`` è un codice della riforma francese (``DOUBLON``); un testo diventa la nota di ``AUTRE``, dove la
        risposta lo ammette. ``amount`` è IVA compresa: per ``paid`` e ``collected``, se manca, vale ciò che
        resta da pagare. Vale anche per ``partly_accepted``.

        :raises ValueError: il motivo manca, o non va con questa risposta.
        :raises ValidationError: la fattura non dice quanto c'è da pagare, o l'importo non si può dividere fra
            le sue aliquote.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        shape = self._required("responses", ResponseShape, "respond")
        if response not in shape.words:
            raise self._not_supported("respond", f"{RESPONSES[response]}» non c'è fra le risposte che manda: «"
                                      + "», «".join(RESPONSES[known] for known in shape.words))
        about = {"name": f"{shape.words[response]} {provider_id}", "lifecycle_status": shape.words[response],
                 **self._explained(response, reason, note)}
        if response == "collected":
            about |= await self._collected(provider_id, amount, on)
        else:
            about |= {"incoming_invoice_id": provider_id, "role": "BY",
                      **await self._approved_or_paid(provider_id, response, amount, on)}
        origin = "import_from_invoice" if response == "collected" else "import_from_incoming_invoice"
        created = await self._call("POST", f"{_MESSAGES}/{origin}", document=False, files={
            "metadata": (None, json_bytes(about), "application/json")})
        message = identifier(created.get("id"))
        if message is None:
            raise ProviderError(f"{self.name}: la risposta non porta l'identificativo del messaggio, che non è "
                                "partito.", raw=created)
        require_api(self.name, await self._call(
            "POST", self._path("", f"{_MESSAGES}/{{id}}/submit", id=message), document=False))

    def _explained(self, response: str, reason: str, note: str) -> dict[str, Any]:
        """Il motivo e la nota. La piattaforma li controlla dopo aver preso il messaggio, e uno respinto da qui
        non si vede.

        :raises ValueError: il motivo manca, o non va con questa risposta.
        """
        code, told = justified(self.name, response, _STATES.get(response, ""), reason, note, among=_REASONS)
        return {**({"rejection_details": {"code": code}} if code else {}), **({"note": told} if told else {})}

    async def _collected(self, sending: str, amount: Decimal | None, on: date | None) -> dict[str, Any]:
        """Quanto si è incassato di una fattura inviata, aliquota per aliquota."""
        recipient = next(iter(await self._recipients(sending)), None)
        if recipient is None:
            raise ValidationError(f"{self.name}: l'invio non ha ancora un destinatario, e la fattura non risulta "
                                  "consegnata.")
        billed = recipient.get("invoice") or {}
        totals: dict[Decimal, Decimal] = {}
        for line in billed.get("tax_breakdowns") or []:
            rate = _number(line.get("tax_rate"))
            totals[rate] = totals.get(rate, Decimal(0)) + _number(line.get("amount_without_tax")) + _number(
                line.get("tax_amount"))
        if not totals:
            raise ValidationError(f"{self.name}: la fattura inviata non porta ancora le aliquote.")
        day, left = (on or self._now().date()).isoformat(), _number(billed.get("invoice_net_payable_amount"))
        return {"sending_id": sending, "recipient_id": recipient.get("id"), "role": "SE", "status_complements": [
            _amount("MEN", part, billed, tva_rate=rate.normalize(), date=day)
            for rate, part in divided_by_rate(totals, amount if amount is not None else left or None)]}

    async def _approved_or_paid(self, provider_id: str, response: str, amount: Decimal | None,
                                on: date | None) -> dict[str, Any]:
        """L'importo di un'approvazione in parte, o quello pagato."""
        if response != "paid" and (response != "partly_accepted" or amount is None):
            return {}
        answer = await self._call("GET", self._path("", _RECEIVED, id=provider_id))
        billed = answer.get("invoice")
        if not isinstance(billed, dict):
            raise ProviderError(f"{self.name}: la risposta non porta i dati della fattura, e di un importo non si "
                                "conosce la valuta.", raw=answer)
        if response != "paid":
            return {"status_complements": [_amount("MAPTTC", amount, billed)]}
        paid = amount if amount is not None else _number(billed.get("invoice_net_payable_amount")) or _number(
            billed.get("invoice_total_amount"))
        if not paid:
            raise ValidationError(f"{self.name}: la fattura non dice quanto c'è da pagare, e chi dichiara un "
                                  "pagamento ne scrive l'importo: va in amount.")
        return {"status_complements": [
            _amount("MPA", paid, billed, date=(on or self._now().date()).isoformat())]}


# ── leggere e scrivere ─────────────────────────────────────────────────


def _host(url: str | None) -> str | None:
    """L'indirizzo comune alle tre API. Quello scritto nella specifica dell'invio porta anche
    ``/invoices/v2``."""
    return url.rstrip("/").removesuffix(_API) if url else url


def _said(resp: Any) -> str:
    """Gli errori di una risposta: un elenco in ``errors``, o uno solo, con ``code`` e ``message``."""
    answer = json_answer(resp) or {}
    listed = answer.get("errors")
    told = [": ".join(str(one[name]) for name in ("code", "message") if one.get(name))
            for one in (listed if isinstance(listed, list) else [answer]) if isinstance(one, dict)]
    return "; ".join(filter(None, told))


def _steps(recipient: dict[str, Any]) -> list[dict[str, Any]]:
    """Gli stati dati da chi consegna, dal più vecchio."""
    listed = recipient.get("delivery_statuses")
    steps = [step for step in (listed if isinstance(listed, list) else []) if isinstance(step, dict)]
    return sorted(steps, key=lambda step: str(step.get("date") or ""))


def _outcome(recipient: dict[str, Any]) -> tuple[str, str | None]:
    """La parola dell'ultimo stato e il motivo. Finché chi consegna non ha detto niente vale lo stato
    del destinatario."""
    told = [step for step in _steps(recipient) if step.get("code")]
    if told:
        return str(told[-1]["code"]), identifier(told[-1].get("details"))
    reasons = strings_at(recipient, "status_details.message") or strings_at(recipient, "status_details.code")
    return str(recipient.get("status") or ""), "; ".join(dict.fromkeys(reasons)) or None


def _amount(code: str, value: Decimal | None, billed: dict[str, Any], **more: Any) -> dict[str, Any]:
    """Un importo di un messaggio di ciclo di vita, nella valuta della fattura."""
    currency = read_path(billed, "invoice_currency") or "EUR"
    return {"code": code, "amounts": {"amount": value, "amount_currency": currency, **more}}


def _number(value: Any) -> Decimal:
    """Un numero di una risposta, scritto come testo o come numero; 0 dove manca."""
    return Decimal(str(value)) if value not in (None, "") else Decimal(0)
