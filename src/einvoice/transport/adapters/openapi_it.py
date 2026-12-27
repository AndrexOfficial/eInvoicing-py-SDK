"""Openapi (sdi.openapi.it): le fatture ricevute e le notifiche di SdI come file.

L'invio, lo stato e il file di una fattura ricevuta sono le chiamate del preset. Qui c'è ciò
che ha una forma sua:

* le notifiche di una fattura inviata si chiedono due volte. In JSON dicono il tipo, la data e
  il nome del file; l'originale di SdI arriva da solo, con ``Accept: application/xml``;
* la notifica ``supplier-invoice`` porta i dati della fattura e non il suo file;
* chi emette può avere solo il codice fiscale.

Manca ``confirm``, e non per una dimenticanza: ``downloaded`` è vero anche quando la fattura è
soltanto passata dalla notifica («automatically when received by webhook»), che per ricevere
va configurata. Un elenco di quelle non ancora scaricate ne salterebbe.

La pagina, letta il 2026-12-26: https://console.openapi.com/oas/en/sdi.openapi.json (1.2.3).
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from ...errors import ProviderError, ValidationError
from ...naming import storable_name
from .._fields import identifier, read_path
from .._hub_inbound import moment, on_day
from ..inbound import Evidence, ReceivedDocument
from ..presets.facts import EvidenceShape, InboxShape
from ._intermediary import ItalianIntermediary

__all__ = ["OpenapiTransport"]

#: Nella notifica: chi ha emesso, e i dati del documento (di un lotto, il primo).
_SELLER = "payload.fattura_elettronica_header.cedente_prestatore.dati_anagrafici"
_GENERAL = "payload.fattura_elettronica_body.0.dati_generali.dati_generali_documento"


class OpenapiTransport(ItalianIntermediary):
    """L'API SDI di Openapi, con le fatture ricevute."""

    #: Prende partite IVA e codici fiscali, anche più d'uno.
    company_parameter = "recipient"

    # ── ciò che arriva ─────────────────────────────────────────────────
    def _items(self, shape: InboxShape, answer: dict) -> list[dict[str, Any]]:
        """Le voci dell'elenco. Un rifiuto porta ``data`` vuoto: non vuol dire «nessuna fattura»."""
        if answer.get("success") is False:
            raise ProviderError(f"{self.name}: l'elenco delle fatture ricevute è stato rifiutato.", raw=answer)
        return super()._items(shape, answer)

    @staticmethod
    def _described(shape: InboxShape, fields: dict[str, Any], document: ReceivedDocument) -> ReceivedDocument:
        told = ItalianIntermediary._described(shape, fields, document)
        return replace(told, sender=told.sender or identifier(read_path(fields, "sender.business_fiscal_code")))

    async def _downloaded(self, entry: ReceivedDocument) -> ReceivedDocument:
        """Il nome è quello che ha dato SdI, nell'elenco: che lo scarico lo ripeta non è scritto."""
        document = await super()._downloaded(entry)
        return replace(document, filename=entry.filename or document.filename)

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """La fattura che ``supplier-invoice`` annuncia. Il file si scarica con
        :meth:`fetch_received`."""
        document, told = super().parse_received(payload), read_path(payload, "data.invoice")
        if document is None or not isinstance(told, dict):
            return document
        name = identifier(told.get("filename"))
        return replace(
            document, filename=storable_name(name) if name else "", received_at=moment(told.get("created_at")),
            sdi_id=identifier(told.get("file_id")),
            sender=identifier(read_path(told, f"{_SELLER}.id_fiscale_iva.id_codice")) or identifier(
                read_path(told, f"{_SELLER}.codice_fiscale")),
            number=identifier(read_path(told, f"{_GENERAL}.numero")),
            issued_on=on_day(read_path(told, f"{_GENERAL}.data")))

    # ── le prove di una fattura inviata ────────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """L'originale della notifica di SdI. In ``raw["notifications"]`` ci sono tutte quelle
        della fattura, rilette in JSON: di una alla pubblica amministrazione sono più d'una, e
        la documentazione non dice com'è fatto allora il file."""
        if self._own("evidence"):
            return await super().fetch_evidence(provider_id)
        shape = self._required("evidence", EvidenceShape, "evidence")
        answer = await self._call("GET", self._at(shape.path, provider_id), headers={"Accept": "application/json"})
        told = answer.get("data")
        if not isinstance(told, list):
            raise ProviderError(f"{self.name}: la risposta non porta le notifiche della fattura.", raw=answer)
        if not told:
            return []
        notices = [one for one in told if isinstance(one, dict)]
        return [_named(proof, notices) for proof in await super().fetch_evidence(provider_id)]


def _named(proof: Evidence, notices: list[dict[str, Any]]) -> Evidence:
    """La prova col nome e la data della sua notifica: quella dello stesso tipo, o l'unica."""
    try:
        kind = proof.sdi_receipt().kind
    except ValidationError:
        kind = ""
    same = [one for one in notices if one.get("type") == kind] or (notices if len(notices) == 1 else [])
    told: dict[str, Any] = same[-1] if same else {}
    name = identifier(told.get("file_name"))
    return replace(proof, filename=storable_name(name) if name else proof.filename,
                   at=moment(told.get("created_at")), raw={"notifications": notices})
