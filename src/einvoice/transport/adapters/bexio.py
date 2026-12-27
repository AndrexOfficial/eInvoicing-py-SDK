"""bexio (Svizzera): la fattura si crea campo per campo, si confronta da bozza e poi si emette.

Fonte, letta il 2026-12-26: https://docs.bexio.com/ (API v2 e v3).

* **L'invio.** ``POST /2.0/kb_invoice`` crea una bozza, che qui si confronta con la fattura (numero, data,
  totale, IVA); solo se è la stessa ``/issue`` la emette. Una bozza diversa resta ferma nell'account.
* **Il file.** Quello consegnato a ``transmit`` non parte: la fattura è il PDF che scrive bexio, e torna in
  ``result.transmitted``. È quello da conservare.
* **Il numero.** Con la numerazione automatica accesa lo dà bexio, e la fattura deve avere già il prossimo
  (:meth:`BexioTransport.next_number`). Con quella spenta vale il numero della fattura.
* **La consegna.** Emessa, la fattura è nell'account: al cliente arriva con l'email di bexio (``extra["email"]``
  o :meth:`BexioTransport.send_email`), o per mano di chi la scarica (:meth:`BexioTransport.written_pdf`). Il PDF
  porta la parte QR quando il conto l'ha accesa in bexio. Per eBill l'API non ha una chiamata.
* **Il cliente.** La fattura vuole un contatto dell'account: si cerca per nome e CAP, e se non c'è si crea.
* **L'accesso.** OAuth2 col consenso di chi usa bexio: ``api_key`` è il suo token, che chi chiama rinnova su
  https://auth.bexio.com/realms/bexio/protocol/openid-connect/token (serve lo scope ``offline_access``). Gli altri
  scope sono ``kb_invoice_edit``, ``contact_edit`` e, per scegliere il conto da un IBAN, ``bank_account_show``.

In ``extra``, tutto facoltativo: ``tax_ids``, ``unit_ids``, ``payment_type_ids`` e ``contact_ids`` danno il numero
che nell'account hanno un'aliquota (``{"8.1": 17, "0": 4}``), un'unità di misura (``{"MTR": 9}``), una modalità di
pagamento (``{"MP08": 5}``) e un cliente (per partita IVA, codice fiscale, email o nome); ``create_contacts: False``
non crea contatti; ``position_fields`` aggiunge campi a ogni riga (``{"account_id": 98}``, il conto dei ricavi) ed
``extra_fields`` alla fattura; ``email``, con ``subject`` e ``message``, fa partire l'email appena la fattura è
emessa: nel testo deve esserci «[Network Link]».
"""
from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ...errors import OutcomeUnknown, ProviderConfigError, ProviderError, RateLimited, ValidationError
from ...formats.base import RenderedDocument
from ...models import Invoice
from .._document import document_in
from .._fields import identifier, merged
from .._http import json_bytes, require_receipt
from ..base import STATUS_ERROR, STATUS_UNKNOWN, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..environment import Environment
from ..generic_hub import GenericHubTransport
from ._bexio_account import BexioAccount, upcoming
from ._bexio_document import address_lines, differences, invoice_data, reference_of, require_portable, texts
from ._reading import with_written_pdf

__all__ = ["BexioTransport"]

_INVOICES = "/2.0/kb_invoice"
_JSON = {"Content-Type": "application/json"}
#: «The placeholder "[Network Link]" must be part of the text».
_LINK = "[Network Link]"
_EMAIL = frozenset({"subject", "message", "attach_pdf"})
#: Il limite è al minuto: vale quando la risposta non porta ``RateLimit-Reset``.
_A_MINUTE = 60.0
#: Campo della fattura e impostazione che dà il valore consueto.
_USUAL = {"logopaper_id": "default_logopaper_id", "language_id": "default_language_id",
          "bank_account_id": "default_client_bank_account_new_id", "payment_type_id": "default_payment_type_id"}
#: ``kb_item_status_id``.
_DRAFT, _CANCELED = "7", "19"
_MESSAGES = {
    _DRAFT: "La fattura è una bozza su bexio e non è stata emessa: usare resend",
    "8": "La fattura è emessa e aspetta il pagamento", "31": "La fattura è emessa e non è stata pagata",
    "16": "La fattura è pagata in parte", "9": "La fattura è pagata",
    _CANCELED: "La fattura è stata annullata in bexio"}
_ISSUED = "Fattura emessa su bexio, che ne ha scritto il PDF: è il documento da conservare."
#: Ciò che in produzione ferma la fattura, e che il simulatore dice e basta: il suo account è di comodo.
_NOT_OURS = " Chi vende non è l'azienda dell'account: in produzione questa fattura non parte."


class BexioTransport(GenericHubTransport):
    """L'API di bexio: bozza, confronto, emissione, email, PDF."""

    def __init__(self, config: TransportConfig) -> None:
        # Nella documentazione l'indirizzo finisce con la versione; qui la portano i percorsi.
        typed = (config.base_url or "").rstrip("/").removesuffix("/2.0")
        super().__init__(replace(config, base_url=typed or None))
        self._account = BexioAccount(self, {})
        self._email: dict[str, Any] = {}
        with self._late:
            self._account = BexioAccount(self, self.config.extra, casual=self._simulated and not self.config.extra.get(
                "simulated_account"))
            self._email = self._email_texts()

    def _email_texts(self) -> dict[str, Any]:
        given = self.config.extra.get("email") or {}
        ready = isinstance(given, Mapping) and set(given) <= _EMAIL and given.get("subject") and _LINK in str(
            given.get("message"))
        if given and not ready:
            raise ProviderConfigError(f"{self.name}: extra['email'] vuole 'subject' e 'message', e nel testo ci deve "
                                      f"essere «{_LINK}», dove bexio mette il collegamento alla fattura.")
        return dict(given)

    @property
    def _simulated(self) -> bool:
        return self._gate.environment is Environment.SIMULATOR

    # ── le chiamate ────────────────────────────────────────────────────
    async def _call(self, method: str, path: str, **sent: Any) -> dict:
        """Una chiamata. Chi insiste mentre bexio risponde 429 viene bloccato: quanto aspettare lo dice
        ``RateLimit-Reset``."""
        waits = [_A_MINUTE]

        def noted(response: Any) -> str:
            left = str(response.headers.get("RateLimit-Reset") or "")
            waits.extend([float(left)] if left.isdigit() else [])
            return ""  # il corpo si mostra intero: un 422 può dire di più di «Unprocessable Entity»

        try:
            return await super()._call(method, path, explain=noted, insist=False, **sent)
        except RateLimited as exc:
            exc.retry_after = waits[-1] if exc.retry_after is None else exc.retry_after
            raise

    async def _done(self, path: str, **sent: Any) -> None:
        """Un'azione su una fattura: la risposta è ``{"success": true}``."""
        answer = await self._call("POST", path, **sent)
        if answer.get("success") is not True:
            raise ProviderError(f"{self.name}: bexio non conferma l'operazione. Guardare la fattura in bexio.",
                                raw=answer)

    async def next_number(self) -> str | None:
        """Il numero che bexio darà alla prossima fattura («RE-00042»). ``None``: la numerazione automatica è
        spenta e lo sceglie chi chiama, o il suo formato ha segni che la pagina non spiega."""
        settings = await self._account.settings()
        return upcoming(settings) if settings.get("use_automatic_enumeration") else None

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Crea la bozza, la confronta con la fattura e la emette.

        :raises ValidationError: la fattura porta qualcosa che bexio non riceve, o ha un numero, un totale o un
            conto che l'account non può scrivere. Non è nata nessuna fattura.
        :raises ProviderConfigError: un'aliquota, un'unità o il cliente non si riconoscono fra quelli dell'account.
        """
        invoice.validate()
        self._late.tell()
        sale = document_in(rendered, invoice)
        require_portable(sale)
        if not self._simulated and not await self._account.owns(sale):
            raise ValidationError(f"{self.name}: chi vende non è l'azienda di questo account, e bexio emetterebbe la "
                                  "fattura a nome di quella.")
        try:
            body = await self._body(sale)
        except ProviderConfigError:
            self._account.forget()
            raise
        draft = await self._call("POST", _INVOICES, headers=_JSON, content=json_bytes(body))
        provider_id = require_receipt(self.name, draft, identifier(draft.get("id")))
        if provider_id is None:
            raise OutcomeUnknown(f"{self.name}: la risposta non porta il numero della bozza. Cercarla con recover "
                                 "prima di ritrasmettere.", raw=draft)
        return await self._handed_over(rendered, sale, provider_id, draft)

    async def _body(self, sale: Invoice) -> dict[str, Any]:
        """La richiesta: i valori consueti dell'account, ``extra_fields``, e sopra i dati della fattura. Il
        cliente per ultimo, perché può essere da creare."""
        account, settings = self._account, await self._account.settings()
        usual = {field: settings.get(knob) for field, knob in _USUAL.items()} | self._added_fields("invoice")
        data: dict[str, Any] = {
            **self._numbered(sale, settings), "currency_id": await account.currency(sale),
            **invoice_data(sale, taxes=await account.taxes(sale), units=await account.units(sale),
                           added=account.tables["position_fields"]),
            "bank_account_id": await account.bank_account(sale, required=not self._simulated),
            "payment_type_id": await account.payment_type(sale), "contact_address_manual": address_lines(sale.buyer),
            **texts(sale, await account.language(usual.get("language_id")) if sale.references else "")}
        user = int((await self._call("GET", "/3.0/users/me"))["id"])
        data |= {"user_id": user, "contact_id": await account.contact(sale, user)}
        return merged({name: value for name, value in usual.items() if value is not None},
                      {name: value for name, value in data.items() if value is not None})

    def _numbered(self, sale: Invoice, settings: Mapping[str, Any]) -> dict[str, str]:
        """``document_nr``, che si manda solo se la numerazione automatica è spenta."""
        number = sale.number.strip()
        if not settings.get("use_automatic_enumeration"):
            return {"document_nr": number}
        if upcoming(settings) not in (number, None):
            raise ValidationError(
                f"{self.name}: nell'account il numero lo dà bexio, ed è il prossimo: questa fattura ne porta un altro. "
                "Se è già stata mandata, recover la trova; se è nuova, numerarla con next_number().")
        return {}

    async def _handed_over(self, rendered: RenderedDocument, sale: Invoice, provider_id: str,
                           draft: dict[str, Any]) -> SubmissionResult:
        """La bozza c'è: si confronta e si emette. Da qui un errore non ne perde il numero, perché rifare tutto
        ne creerebbe una seconda."""
        wrong = differences(sale, draft)
        if wrong:
            return self._kept(rendered, provider_id, {**draft, "differences": wrong}, STATUS_ERROR, (
                f"bexio ha scritto una fattura diversa: {'; '.join(wrong)}. È rimasta una bozza ({provider_id}): "
                "correggerla in bexio e usare resend, o eliminarla."))
        try:
            await self._done(f"{_INVOICES}/{provider_id}/issue")
        except ProviderError as exc:
            unknown = exc.status == STATUS_UNKNOWN
            told = "ha un esito sconosciuto" if unknown else "non è riuscita"
            return self._kept(
                rendered, provider_id, {**draft, "issue_error": str(exc), "reason": exc.reason},
                STATUS_UNKNOWN if unknown else STATUS_ERROR,
                f"La bozza {provider_id} è su bexio, ma l'emissione {told}: {exc}. Riprenderla con resend, non con "
                "transmit: ne creerebbe un'altra.")
        result = self._submitted(rendered, provider_id, draft, _ISSUED)
        if self._simulated and not await self._account.owns(sale):
            result.message = f"{result.message}{_NOT_OURS}"
        return await with_written_pdf(await self._mailed(result, sale), self.written_pdf)

    def _kept(self, rendered: RenderedDocument, provider_id: str, raw: dict[str, Any], status: str,
              message: str) -> SubmissionResult:
        """Una bozza che non è diventata una fattura."""
        result = self._submitted(rendered, provider_id, raw, message)
        result.status, result.resumable = status, True
        return result

    async def _mailed(self, result: SubmissionResult, sale: Invoice) -> SubmissionResult:
        """L'email al cliente, se chi chiama l'ha chiesta. Se non parte la fattura resta emessa."""
        if not self._email:
            return result
        to = (sale.buyer.email or "").strip()
        if not to:
            result.message = f"{result.message} Il cliente non ha un indirizzo email: consegnarla in un altro modo."
            return result
        try:
            await self.send_email(str(result.provider_id), to=to, **self._email)
        except ProviderError as exc:
            result.raw = {**result.raw, "email_error": str(exc)}
            result.message = (f"{result.message} L'email al cliente non risulta partita ({exc}): guardare in bexio, e "
                              "nel caso ripeterla con send_email.")
        else:
            result.message = f"{result.message} L'email al cliente è partita."
        return result

    # ── dopo l'invio ───────────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        status = await super().fetch_status(provider_id)
        status.message = _MESSAGES.get(status.sdi_status or "", status.message)
        status.resumable = status.sdi_status == _DRAFT
        return status

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura per ``api_reference``, che porta numero e data. Quelle annullate non contano."""
        reference = reference_of(document_in(rendered, invoice))
        listed = await self._account.search(f"{_INVOICES}/search", api_reference=reference)
        found = [one for one in listed
                 if one.get("api_reference") == reference and str(one.get("kb_item_status_id")) != _CANCELED]
        if not found:
            return Recovery.not_received(f"{self.name}: nell'account non c'è questa fattura. Si può ritrasmettere.")
        if len(found) > 1:
            return Recovery.unknown(f"{self.name}: nell'account ci sono {len(found)} fatture con questo numero e "
                                    "questa data. Controllarle in bexio.")
        provider_id = str(found[0]["id"])
        if str(found[0].get("kb_item_status_id")) != _DRAFT:
            return Recovery.received(await with_written_pdf(
                self._submitted(rendered, provider_id, found[0], _ISSUED), self.written_pdf))
        return Recovery.received(self._kept(
            rendered, provider_id, found[0], STATUS_ERROR,
            f"La bozza {provider_id} è su bexio e non è stata emessa: riprenderla con resend, non con transmit."))

    async def resend(self, rendered: RenderedDocument, invoice: Invoice, *,
                     raw: dict | None = None) -> SubmissionResult:
        """Riprende la bozza già creata, se c'è: la rilegge, la confronta e la emette. Non ne nasce una seconda.

        :raises ProviderError: nell'account ci sono più fatture con lo stesso numero e la stessa data, o la ricerca
            non è riuscita.
        """
        found = await self.recover(rendered, invoice, raw=raw)
        if found.state == "unknown":
            raise ProviderError(found.message)
        if found.result is None:
            return await self.transmit(rendered, invoice)
        if not found.result.resumable:
            return found.result
        provider_id = str(found.result.provider_id)
        return await self._handed_over(rendered, document_in(rendered, invoice), provider_id,
                                       await self._call("GET", f"{_INVOICES}/{_known(provider_id)}"))

    # ── una fattura emessa ─────────────────────────────────────────────
    async def send_email(self, provider_id: str, *, to: str, subject: str, message: str,
                         attach_pdf: bool = True) -> None:
        """Manda la fattura per email. ``message`` contiene «[Network Link]», dove bexio mette il collegamento.
        Nel periodo di prova bexio scrive solo all'indirizzo di chi ha il token.

        :raises OutcomeUnknown: la risposta si è persa: l'email può essere partita.
        """
        await self._done(f"{_INVOICES}/{_known(provider_id)}/send", json={
            "recipient_email": to, "subject": subject, "message": message, "attach_pdf": attach_pdf})

    async def mark_as_sent(self, provider_id: str) -> None:
        """Segna la fattura come consegnata, quando la consegna è avvenuta fuori da bexio."""
        await self._done(f"{_INVOICES}/{_known(provider_id)}/mark_as_sent", document=False)

    async def cancel(self, provider_id: str) -> None:
        """Annulla una fattura emessa: una nota di credito l'API non la fa."""
        await self._done(f"{_INVOICES}/{_known(provider_id)}/cancel", document=False)

    async def written_pdf(self, provider_id: str) -> bytes:
        """Il PDF che bexio ha scritto: la fattura che il cliente riceve."""
        answer = await self._call("GET", f"{_INVOICES}/{_known(provider_id)}/pdf")
        try:
            content = base64.b64decode(str(answer.get("content") or ""), validate=True)
        except (binascii.Error, ValueError):
            content = b""
        if not content:
            raise ProviderError(f"{self.name}: la risposta non porta il PDF della fattura.")
        return content


def _known(provider_id: str) -> str:
    """Il numero di una fattura («integer»): un'altra cosa porterebbe a un altro percorso."""
    if not re.fullmatch(r"\d+", str(provider_id), re.ASCII):
        raise ProviderError("bexio: l'identificativo di una fattura è un numero, e questo è un altro.")
    return str(provider_id)
