"""Maventa: ciò che arriva, i file accanto a una fattura, le risposte a chi l'ha emessa.

L'invio, lo stato e l'elenco dei documenti ricevuti sono le chiamate della scheda. Qui c'è ciò che
ha una forma sua:

* una fattura ricevuta si scarica nel formato in cui è stata scritta, se il pacchetto lo legge,
  altrimenti in Peppol BIS Billing 3.0. Convertita perde gli allegati, e di una fattura italiana,
  francese o polacca anche altri dati;
* il motivo di un invio fallito sta fra i passi della fattura (``actions``);
* accanto a una fattura inviata ci sono le sue prove: l'UPO e l'originale registrato da KSeF, o il
  file consegnato per un'azienda registrata in Germania;
* si risponde con una Invoice Response di Peppol. Una fattura arrivata dalla rete francese si
  rifiuta con un motivo della riforma.

Le pagine, lette il 2026-12-26, sono sotto https://documentation.maventa.com/:
integration-guide/invoice-receiving, integration-guide/peppol/invoice-response,
integration-guide/peppol/document-exchange, services-and-reach (france, germany, italy, poland) e
api-specification/rest-api/invoices-api.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from ...errors import ProviderError
from ...models import Attachment
from ...naming import safe_filename, storable_name
from .._fields import identifier, read_path
from .._hub_inbound import _suffix, moment
from ..base import STATUS_NOT_DELIVERED, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import Evidence, ReceivedDocument
from ..presets.facts import InboxShape
from ._invoice_response import check_answer, written_answer

__all__ = ["MaventaTransport"]

_INVOICE = "/v1/invoices/{id}"
_AS_FORMAT = f"{_INVOICE}?return_format={{format}}"
_FRENCH = f"{_INVOICE}/responses/fr"
_DOCUMENTS, _RECEIVERS = "/v1/documents", "/v1/lookup/receivers"

#: Peppol BIS Billing 3.0: Maventa ci converte tutto ciò che arriva.
_USUAL = "PEPPOLBIS30"
_SYNTAXES = ("UBL", "CII", "EXTUBL", "EXTCII")
#: I formati di ``return_format`` che il pacchetto legge.
_READABLE = frozenset({
    _USUAL, "SIUBL20", "FA3", "FATTURAPA12",
    *(f"{name}{syntax}" for name in ("XRECHNUNG23", "XRECHNUNG30", "AFNORXPZ12012") for syntax in _SYNTAXES)})
#: Gli errori di un formato che per quella fattura non c'è.
_NO_FORMAT = ("invalid_format", "invoice_download_api_error")

#: ``type`` di un file accanto a una fattura inviata → che prova è.
_PROOFS = {"UPO": "receipt", "CLEARED_DOCUMENT": "original"}
#: Gli errori di chi non ha, o non ha ancora, un file consegnato.
_NOT_DELIVERED = ("invoice_not_sent", "invoice_sending_failed", "no_delivered_document")

#: I motivi con cui si rifiuta una fattura della rete francese (XP Z12-012, fra aziende).
_FRENCH_REASONS = frozenset({
    "TX_TVA_ERR", "MONTANTTOTAL_ERR", "CALCUL_ERR", "NON_CONFORME", "DOUBLON", "DEST_ERR", "TRANSAC_INC", "EMMET_INC",
    "CONTRAT_TERM", "DOUBLE_FACT", "CMD_ERR", "ADR_ERR", "REF_CT_ABSENT"})
#: La stessa risposta mandata un'altra volta, e un rifiuto francese dopo quello che c'è già.
_REPEATED, _FINAL = "document_duplicate_transmission_id", "invoice_response_already_terminal"


class MaventaTransport(GenericHubTransport):
    """L'API REST di Maventa."""

    promises_identifier = True

    def _own(self, knob: str) -> bool:
        """Chi chiama ha portato la sua forma (``extra["inbox"]``…), e quella resta com'è."""
        return self.config.extra.get(knob) is not None

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _problem, **sent})

    async def _invoice(self, provider_id: str) -> dict[str, Any]:
        """La scheda di una fattura, inviata o ricevuta, senza il suo contenuto."""
        told = await self._call("GET", self._at(_INVOICE, provider_id))
        if str(told.get("id") or "").lower() != provider_id.lower():
            raise ProviderError(f"{self.name}: la risposta non porta la fattura chiesta.", raw=told)
        return told

    async def _stored(self, provider_id: str, key: Any) -> dict[str, Any]:
        """Uno dei file che stanno accanto a una fattura."""
        name = identifier(key)
        if name is None:
            raise ProviderError(f"{self.name}: un file della fattura è senza identificativo.")
        return await self._file(self._at(f"{_INVOICE}/files/{{file}}", provider_id, file=name), "", "*/*")

    # ── lo stato di un invio ───────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato di un invio. Di uno fallito dice anche perché, strada per strada."""
        status = await super().fetch_status(provider_id)
        if status.message or status.status != STATUS_NOT_DELIVERED:
            return status
        errors = [str(step["message"]).strip(" .") for step in _listed(status.raw, "actions")
                  if step.get("type") == "ERROR" and step.get("message")]
        return replace(status, message="; ".join(dict.fromkeys(errors)) or None)

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """La fattura nel formato in cui è stata scritta, se il pacchetto lo legge, altrimenti in
        Peppol BIS Billing 3.0: ``raw["return_format"]`` dice quale. Con
        ``extra={"return_format": "FATTURAPA12"}`` si chiede sempre quello.

        Gli allegati che non stanno nel file li dà :meth:`fetch_attachments`.
        """
        if self._own("inbox"):
            return await super().fetch_received(provider_id)
        shape = self._required("inbox", InboxShape, "receive")
        told = await self._invoice(provider_id)
        chosen, written = str(self.config.extra.get("return_format") or ""), str(told.get("source_format")).upper()
        wanted = chosen or (written if written in _READABLE else _USUAL)
        try:
            answer = await self._in_format(provider_id, wanted)
        except ProviderError as exc:
            if chosen or wanted == _USUAL or _code(exc) not in _NO_FORMAT:
                raise
            wanted = _USUAL
            answer = await self._in_format(provider_id, wanted)
        content = self._content(answer, "")
        name = str(answer.get("_filename") or "") or safe_filename(provider_id, suffix=_suffix(content),
                                                                   fallback="documento")
        document = ReceivedDocument(self.name, provider_id, content=content, raw={**told, "return_format": wanted})
        return replace(self._described(shape, told, document), filename=storable_name(name))

    async def _in_format(self, provider_id: str, wanted: str) -> dict[str, Any]:
        """Il file della fattura in un formato di ``return_format``."""
        return await self._file(self._at(_AS_FORMAT, provider_id, format=wanted), "", "application/xml")

    async def fetch_attachments(self, provider_id: str) -> list[Attachment]:
        """I file che Maventa tiene accanto a una fattura ricevuta: gli allegati di chi l'ha emessa e
        la sua immagine in PDF, se c'è. Una fattura scaricata nel formato in cui è stata scritta gli
        allegati li porta già dentro.
        """
        found = []
        for one in _listed(await self._invoice(provider_id), "files"):
            answer = await self._stored(provider_id, one.get("id"))
            name = str(one.get("filename") or answer.get("_filename") or one["id"])
            found.append(Attachment(storable_name(name), bytes(answer["_content"]),
                                    str(one.get("mimetype") or "application/octet-stream")))
        return found

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """L'avviso di una fattura arrivata, con numero, mittente e istante. Lo stesso avviso può
        ripetersi per un giorno."""
        document = super().parse_received(payload)
        if document is None or self._own("inbox"):
            return document
        return replace(document, number=identifier(read_path(payload, "event_data.invoice_number")),
                       sender=identifier(read_path(payload, "event_data.sender_name")),
                       received_at=moment(payload.get("event_timestamp")))

    # ── le prove di un documento inviato ───────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Ciò che Maventa conserva di una fattura inviata. Per KSeF l'UPO (``receipt``) e l'originale
        registrato (``original``). Per un'azienda registrata in Germania il file consegnato
        (``original``), se la fattura è partita dal 17 dicembre 2026 in poi, su una rete o per email
        con l'XML allegato.

        Vuoto per tutti gli altri, e finché la fattura non è partita.
        """
        if self._own("evidence"):
            return await super().fetch_evidence(provider_id)
        found = [await self._proof_in(provider_id, _PROOFS[one["type"]], one, one.get("id"))
                 for one in _listed(await self._invoice(provider_id), "files") if str(one.get("type")) in _PROOFS]
        if found:
            return found
        try:
            delivered = await self._call("GET", self._at(f"{_INVOICE}/delivered_document", provider_id))
        except ProviderError as exc:
            if _code(exc) not in _NOT_DELIVERED:
                raise
            return []
        return [await self._proof_in(provider_id, "original", delivered, delivered.get("file_id"))]

    async def _proof_in(self, provider_id: str, kind: str, one: dict[str, Any], key: Any) -> Evidence:
        answer = await self._stored(provider_id, key)
        content = self._content(answer, "")
        name = str(one.get("filename") or answer.get("_filename") or "") or safe_filename(
            provider_id, suffix=_suffix(content), fallback="prova")
        return Evidence(self.name, provider_id, kind, content, filename=storable_name(name),
                        at=moment(one.get("created_at")), raw=one)

    # ── la risposta a una fattura ──────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Manda a chi ha emesso la fattura una Invoice Response di Peppol. ``reason`` è un codice di
        Peppol (``REF``, ``QTY``, ``NOA``…), obbligatorio per sospendere, approvare in parte o
        rifiutare; ``on`` è il giorno da cui vale. ``amount`` non ha un posto nel messaggio.

        Una fattura arrivata dalla rete francese si può solo rifiutare, una volta per tutte, con un
        motivo della riforma (``DOUBLON``, ``CMD_ERR``…) e una nota.

        :raises ProviderError: chi ha emesso la fattura non riceve risposte su Peppol. Non è partito
            niente.
        """
        if self._own("responses"):
            return await super().send_response(provider_id, response, reason=reason, note=note, amount=amount, on=on)
        if response == "refused" and reason in _FRENCH_REASONS:
            return await self._refuse_in_france(provider_id, reason, note)
        check_answer(self, response, reason, note)
        invoice = self._content(await self._in_format(provider_id, _USUAL), "")
        answer = written_answer(invoice, response, reason=reason, note=note, on=on, at=self._now())
        await self._require_reader(answer.to)
        try:
            sent = await self._call(
                "POST", _DOCUMENTS, document=False, files={"file": ("response.xml", answer.content, "text/xml")},
                data={"recipient_eia": answer.to, "recipient_operator": "PEPPOL", "transmission_id": answer.key})
        except ProviderError as exc:
            if _code(exc) != _REPEATED:
                raise
            return  # la stessa risposta è già partita
        if identifier(sent.get("id")) is None:
            raise ProviderError(f"{self.name}: la risposta alla fattura non ha avuto un identificativo. Mandarla di "
                                "nuovo: la stessa, nello stesso giorno, resta una.", raw=sent)

    async def _refuse_in_france(self, provider_id: str, reason: str, note: str) -> None:
        try:
            await self._call("POST", self._at(f"{_FRENCH}/refused", provider_id), document=False,
                             json={"reason_code": reason, **({"comment": note} if note else {})})
        except ProviderError as exc:
            if _code(exc) != _FINAL:
                raise
            # Ripetuto dopo una risposta persa, lo stesso rifiuto è già registrato.
            told = await self._call("GET", self._at(_FRENCH, provider_id))
            if not any((one.get("type"), one.get("reason_code")) == ("REFUSED", reason) and one.get("status") != "ERROR"
                       for one in _listed(told, "data")):
                raise

    async def _require_reader(self, address: str) -> None:
        """:raises ProviderError: chi vende non è registrato per ricevere risposte."""
        found = await self._call("GET", f"{_RECEIVERS}?network=PEPPOL&eia={quote(address, safe='')}"
                                        "&document_type=INVOICE_RESPONSE")
        if not isinstance(found.get("data"), list):
            raise ProviderError(f"{self.name}: la ricerca del destinatario non porta un elenco. La risposta alla "
                                "fattura non è partita.", raw=found)
        if not found["data"]:
            raise ProviderError(f"{self.name}: chi ha emesso la fattura non riceve risposte su Peppol. La risposta "
                                "non è partita: avvisarlo in un altro modo.")


def _listed(told: dict[str, Any], name: str) -> list[dict[str, Any]]:
    """Le voci di un elenco della scheda; vuoto se l'elenco non c'è."""
    found = told.get(name)
    return [one for one in found if isinstance(one, dict)] if isinstance(found, list) else []


def _code(exc: ProviderError) -> str:
    """Il codice di un errore di Maventa (``no_delivered_document``), o vuoto."""
    try:
        told = json.loads(exc.raw.get("body") or "")
    except ValueError:
        return ""
    return str(told.get("code") or "") if isinstance(told, dict) else ""


def _problem(resp: Any) -> str:
    """Il motivo di un errore: il codice, la spiegazione e i dettagli."""
    told = resp.json()
    details = told.get("details")
    said = (told.get("code"), told.get("message"), *(details if isinstance(details, list) else ()))
    return ": ".join(str(text) for text in said if text)
