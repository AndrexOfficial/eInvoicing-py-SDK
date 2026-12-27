"""Storecove: chi emette, la coda degli avvisi, le prove, le risposte.

* Ogni invio porta il ``legalEntityId`` di chi emette: è ``company_id``, quando non sta già in
  ``extra["extra_fields"]``. Il destinatario Storecove lo legge nel documento.
* Gli avvisi arrivano a un indirizzo dell'applicazione oppure, se l'account è impostato così, restano
  in una coda: ``GET /webhook_instances/``. La coda mostra solo il più vecchio, e il seguente dopo che
  quello è stato tolto. Ci stanno insieme le fatture ricevute e gli esiti di quelle inviate. Una
  fattura ha quindi due identificativi, il suo e quello dell'avviso: qui viaggiano insieme,
  ``documento/avviso``.
* ``GET /document_submissions/{guid}/evidence`` dice che cosa ha risposto la rete e dà i file partiti, a
  un indirizzo che scade. Dove il documento passa da un'autorità c'è un'altra prova, ``…/clearing``.
* La risposta a una fattura ricevuta è un documento da inviare, ``invoice_response``. Anche l'incasso di una
  fattura francese lo è, ``payment_received_notification``: Storecove lo dichiara all'amministrazione.

La pagina, letta il 2026-12-26:
https://web.archive.org/web/20260716232240/https://www.storecove.com/docs/ (§3.3.4, §3.3.5, §3.4,
§5.1.8, §5.2.43, §5.2.45, §5.2.46, §5.2.57, §5.2.102, §6.1.8).
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid5

from ..._clock import european_clock
from ...errors import ProviderError
from ...naming import safe_filename, storable_name
from .._fields import identifier, strings_in
from .._http import json_bytes
from .._hub_inbound import _suffix, document_bytes, moment
from ..generic_hub import GenericHubTransport
from ..inbound import Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import EvidenceShape, ResponseShape
from ._answered import require_taken
from ._links import linked_file
from ._queue import QueuedNotice
from ._replies import require_identifier

if TYPE_CHECKING:
    from ...formats.base import RenderedDocument
    from ...models import Invoice
    from ..base import SubmissionResult, TransportConfig
    from ..presets.model import ProviderPreset

__all__ = ["QueuedNotice", "StorecoveTransport"]

_QUEUE = "/webhook_instances/"
#: Le due prove e che cosa sono: la consegna sulla rete, la risposta dell'autorità.
_PROOFS = {"sending": "delivery", "clearing": "receipt"}
#: I tipi di file che si scaricano. Il messaggio di un invio per email resta da Storecove: chi lo ha
#: ricevuto e quando sta nel riepilogo.
_FILES = frozenset({"application/xml", "application/pdf", "application/pkcs7-mime"})
#: Il documento che dice incassata una fattura francese: nella scheda è la parola di ``collected``.
_COLLECTED = "payment_received_notification"
#: Il campo che lega un documento alla sua fattura: a una ricevuta la risposta, a una inviata l'incasso.
_ABOUT = ("forDocumentGuid", "forDocumentSubmissionGuid")
#: Il codice di un motivo → l'elenco di Peppol da cui viene.
_REASON_LISTS = {
    **dict.fromkeys(("NON", "REF", "LEG", "REC", "QUA", "DEL", "PRI", "QTY", "ITM", "PAY", "UNR", "FIN", "PPD",
                     "OTH"), "OPStatusReason"),
    **dict.fromkeys(("NOA", "PIN", "NIN", "CNF", "CNP", "CNA"), "OPStatusAction")}


class StorecoveTransport(GenericHubTransport):
    """L'API di Storecove, con la coda degli avvisi."""

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        return {**super().simulator_credentials(config, preset), "company_id": "1"}

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        answer = await super()._send(method, path, token, {"explain": _problem, **sent})
        if any(field in (sent.get("json") or {}) for field in _ABOUT):
            require_taken(self.name, answer, identifier(answer.get("guid")))  # DocumentSubmissionResult
        return answer

    # ── l'invio ────────────────────────────────────────────────────────
    def _fields(self, rendered: RenderedDocument, invoice: Invoice, content: str | None) -> dict[str, Any]:
        fields = super()._fields(rendered, invoice, content)
        if self._gate.legacy or "legalEntityId" in fields:
            return fields
        company = str(self.config.company_id or "")
        if not (company.isascii() and company.isdigit()):
            raise ProviderError(f"{self.name}: ogni invio vuole il legalEntityId di chi emette, il numero che ha in "
                                "Storecove. Si passa come company_id. Il documento non è partito.")
        return {"legalEntityId": int(company), **fields}

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il documento. Una risposta senza il suo ``guid`` lascia il dubbio (``OutcomeUnknown``)."""
        return require_identifier(await super().transmit(rendered, invoice), legacy=self._gate.legacy)

    # ── la coda ────────────────────────────────────────────────────────
    async def next_notice(self) -> QueuedNotice | None:
        """L'avviso in testa alla coda, o ``None`` se è vuota. Resta lì finché non si conferma::

            while (notice := await transport.next_notice()) is not None:
                if (outcome := transport.parse_notification(notice.payload)) is not None:
                    record(outcome)
                elif (arrived := transport.parse_received(notice.payload)) is not None:
                    archive(await transport.fetch_received(arrived.provider_id))
                await transport.confirm_received(notice.provider_id)

        Un avviso che nessuno dei due riconosce è l'esito di una risposta mandata, o un documento che
        Storecove non ha saputo leggere. Chi riceve gli avvisi a un indirizzo suo non ha una coda.
        """
        answer = await self._call("GET", _QUEUE)
        if answer.get("_raw_text") == "":
            return None  # 204
        key, payload = identifier(answer.get("guid")), _opened(answer.get("body"))
        if key is None or payload is None:
            raise ProviderError(f"{self.name}: l'avviso in testa alla coda non si legge.", raw=answer)
        arrived = self.parse_received(payload)
        return QueuedNotice(f"{arrived.provider_id if arrived is not None else ''}/{key}", payload)

    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """La fattura in testa alla coda: le altre compaiono quando quella è confermata, quindi per
        averle tutte si usa ``received(confirm=True)``. L'avviso non dice quando è arrivata, e
        ``since`` non toglie niente.

        :raises ProviderError: in testa c'è l'esito di un invio. Finché resta lì nasconde le
            fatture: si legge con :meth:`next_notice` e si toglie con ``confirm_received``.
        """
        notice = await self.next_notice()
        if notice is None:
            return ReceivedPage(self.name)
        told = notice.payload
        failed = told.get("event_type") == "received_document" and told.get("event") == "failed"
        if notice.provider_id.startswith("/") and not failed:
            raise ProviderError(f"{self.name}: in testa alla coda c'è un avviso che non è una fattura ricevuta, e "
                                "nasconde quelle dopo. Si legge con next_notice e si toglie con confirm_received.",
                                raw=told)
        document = ReceivedDocument(self.name, notice.provider_id, problem=self._unread() if failed else "", raw=told)
        return ReceivedPage(self.name, [document], message=(
            f"{self.name}: la coda mostra una voce per volta. La seguente compare quando questa è confermata."))

    def _unread(self) -> str:
        return (f"{self.name}: è arrivato un documento che Storecove non ha saputo leggere. Il motivo è in "
                "raw['processing_notes']; l'avviso resta in coda finché non si toglie con confirm_received.")

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Il documento com'è arrivato dalla rete."""
        document = provider_id.partition("/")[0]
        if not document:
            raise ProviderError(self._unread())
        return replace(await super().fetch_received(document), provider_id=provider_id)

    async def confirm_received(self, provider_id: str) -> None:
        """Toglie l'avviso dalla coda. Una fattura annunciata a un indirizzo dell'applicazione non
        ne ha uno: lì non c'è niente da togliere."""
        notice = provider_id.partition("/")[2]
        if notice:
            await super().confirm_received(notice)

    # ── le prove di un documento inviato ───────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Che cosa ha risposto la rete, che cosa ha risposto l'autorità, e i file com'erano quando
        sono partiti. Vuoto finché non c'è niente.

        Il riepilogo (``.json``) è la risposta di Storecove senza gli indirizzi dei file, che
        scadono. Di un invio per email c'è solo quello: il messaggio intero non si scarica.
        """
        found: list[Evidence] = []
        for which, kind in _PROOFS.items():
            told = await self._proof_of(provider_id, which)
            if told is not None:
                found += [*self._answers_in(provider_id, which, kind, told), *await self._sent_files(provider_id, told)]
        # Lo stesso file può stare in tutte e due le prove.
        return list({(one.kind, one.content): one for one in found}.values())

    async def _proof_of(self, provider_id: str, which: str) -> dict[str, Any] | None:
        shape = self._required("evidence", EvidenceShape, "evidence")
        try:
            return await self._call("GET", f"{self._at(shape.path, provider_id)}/{which}")
        except ProviderError as exc:
            if exc.raw.get("status_code") in shape.not_yet:
                return None
            raise

    def _answers_in(self, provider_id: str, which: str, kind: str, told: dict[str, Any]) -> list[Evidence]:
        """Il riepilogo e, dove c'è, l'XML dell'access point che ha ricevuto."""
        said = told.get("evidence") or {}
        if not isinstance(said, dict) or not (said or told.get("documents")):
            raise ProviderError(f"{self.name}: la risposta non porta la prova.", raw=_without_links(told))
        kept, at = _without_links(told), moment(said.get("timestamp"))
        files = [(".json", json_bytes(kept))]
        receipt = document_bytes(said.get("xml"))
        if receipt is not None:
            files.insert(0, (".xml", receipt))
        return [Evidence(self.name, provider_id, kind, content, at=at, raw=kept,
                         filename=safe_filename(f"{provider_id}-{which}", suffix=suffix)) for suffix, content in files]

    async def _sent_files(self, provider_id: str, told: dict[str, Any]) -> list[Evidence]:
        """I file che Storecove ha scritto per chi riceve."""
        listed, found = told.get("documents"), []
        for one in listed if isinstance(listed, list) else []:
            link = identifier(one.get("document")) if isinstance(one, dict) else None
            if link and one.get("mime_type") in _FILES:
                content, name = await linked_file(self, link)
                name = storable_name(name) if name else safe_filename(provider_id, suffix=_suffix(content))
                found.append(Evidence(self.name, provider_id, "original", content, filename=name))
        return found

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Manda a chi ha emesso la fattura l'Invoice Response di Peppol.

        ``reason`` è un codice di https://docs.peppol.eu/poacc/upgrade-3/codelist/OPStatusReason/ o di
        https://docs.peppol.eu/poacc/upgrade-3/codelist/OPStatusAction/: con ``under_query``,
        ``partly_accepted`` e ``refused`` la rete lo vuole. ``note`` lo spiega a parole. ``on`` è il
        giorno da cui vale la risposta. ``amount`` non viaggia.

        ``collected`` è per una fattura francese inviata, già passata dall'amministrazione: Storecove la dichiara
        incassata per intero, oggi. Ripetuta nello stesso giorno riceve un errore, perché la prima vale già.

        :raises NotSupported: di un incasso c'è l'importo, o un giorno che non è oggi: non hanno un campo.
        """
        shape = self._required("responses", ResponseShape, "respond") if response == "collected" else None
        if shape is not None and shape.words.get(response) == _COLLECTED:
            return await self._collected(provider_id, amount, on)
        if reason and reason not in _REASON_LISTS:
            raise ValueError(f"{self.name}: il motivo (reason) è un codice di Peppol: {', '.join(_REASON_LISTS)}")
        await super().send_response(provider_id.partition("/")[0], response, reason=reason, note=note, on=on)

    async def _collected(self, provider_id: str, amount: Decimal | None, on: date | None) -> None:
        """Dichiara incassata una fattura. Gli importi Storecove li prende dalla fattura che ha."""
        today = european_clock(self._now(), 1).date()
        if amount is not None or on not in (None, today):
            raise self._not_supported("respond", "l'incasso vale per tutta la fattura, nel giorno in cui lo si "
                                                 "dichiara: per un importo o un giorno diversi non c'è un campo")
        # Due dichiarazioni sarebbero due incassi: un tentativo ripetuto porta la stessa chiave.
        key = uuid5(NAMESPACE_URL, f"einvoice:{self.name}:{_COLLECTED}:{provider_id}:{today}")
        await self._call("POST", "/document_submissions", document=False, json={
            "forDocumentSubmissionGuid": provider_id, "idempotencyGuid": str(key),
            "document": {"documentType": _COLLECTED, "paymentReceivedNotification": {"mode": "auto"}}})

    def _known_values(self, provider_id: str = "", **values: str) -> dict[str, str]:
        """Accanto al codice di un motivo vanno l'elenco da cui viene e la spiegazione."""
        listed = _REASON_LISTS.get(values.get("reason", ""), "")
        return super()._known_values(provider_id, reason_list=listed,
                                     reason_note=values.get("note", "") if listed else "", **values)


def _opened(body: Any) -> dict[str, Any] | None:
    """L'avviso dentro una voce della coda: «the webhook body that would have been pushed», un
    testo in JSON."""
    try:
        told = json.loads(body) if isinstance(body, str) else body
    except ValueError:
        return None
    return told if isinstance(told, dict) else None


def _without_links(told: dict[str, Any]) -> dict[str, Any]:
    """La prova senza gli indirizzi dei file: chi li ha apre il file, e scadono."""
    return {name: value for name, value in told.items() if name != "documents"}


def _problem(resp: Any) -> str:
    """Il motivo di un 422: un elenco di ``{"source": …, "details": …}``."""
    told = resp.json()
    return "; ".join(strings_in([one.get("details") for one in told if isinstance(one, dict)]
                                if isinstance(told, list) else None))
