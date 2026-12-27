"""Tradeshift: il profilo del documento, lo stato, le fatture ricevute, la risposta.

* Chi manda dà al documento un identificativo suo, un UUID, e dice a quale profilo si attiene
  (``documentProfileId``). Quale va bene dipende da chi riceve: lo sceglie chi integra, con
  ``extra["document_types"]``, e lo prova con :meth:`TradeshiftTransport.validate_document`.
* Lo stato sta nei metadati del documento (``UnifiedState``). Il motivo di una consegna fallita sta
  nell'elenco degli invii.
* Una fattura ricevuta si segna con un'etichetta, ``einvoice``, e l'elenco porta quelle che non ce
  l'hanno. L'etichetta si vede nell'interfaccia di Tradeshift: chi la toglie rivede la fattura fra
  quelle da prendere.
* Una risposta è un ``ApplicationResponse`` di UBL. Il riferimento dice che si può accettare,
  rifiutare e contestare, e pubblica un codice solo, ``BusinessAccept``: qui si manda quello.

La pagina, letta il 2026-12-26: https://developers.tradeshift.com/rest/docs/api.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..._xml import serialize
from ...errors import ProviderError
from ...parsing import parse_invoice
from .._fields import identifier, strings_in, xml_fields
from .._http import json_answer, require_api
from .._hub_inbound import _fields_answer, moment, on_day
from ..base import STATUS_NOT_DELIVERED, Recovery, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import Evidence, ReceivedDocument
from ..presets.facts import InboxShape, ResponseShape
from ._replies import require_identifier

if TYPE_CHECKING:
    from ...formats.base import RenderedDocument
    from ...models import Invoice
    from ..base import SubmissionResult, TransportConfig
    from ..presets.model import ProviderPreset

__all__ = ["TradeshiftTransport"]

_JSON = {"Accept": "application/json"}
_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
#: I campi di un invio che la pagina descrive. In uno fallito c'è anche il motivo, in un campo di
#: cui non dice il nome.
_OF_A_DISPATCH = frozenset({"DispatchId", "ObjectId", "Created", "SenderUserId", "DispatchState", "LastStateChange",
                            "ReceiverConnectionId", "DispatchChannel"})
_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_PREFIXES = {"": f"{_UBL}ApplicationResponse-2", "cac": f"{_UBL}CommonAggregateComponents-2",
             "cbc": f"{_UBL}CommonBasicComponents-2"}


class TradeshiftTransport(GenericHubTransport):
    """La External API di Tradeshift."""

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        return {**super().simulator_credentials(config, preset), "document_types": {
            "invoice": "tradeshift.invoice.ubl.1.0", "credit_note": "tradeshift.creditnote.ubl.1.0"}}

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        if path.startswith("/documents?"):  # l'elenco non ammette text/xml
            sent = {**sent, "headers": _JSON}
        return await super()._send(method, path, token, {"explain": _problem, **sent})

    # ── un invio ───────────────────────────────────────────────────────
    def _document_type(self, rendered: RenderedDocument, invoice: Invoice) -> str:
        """Il ``documentProfileId``."""
        profile = super()._document_type(rendered, invoice)
        if profile in ("invoice", "credit_note"):
            raise ProviderError(
                f"{self.name}: manca il profilo del documento (documentProfileId). Si sceglie fra quelli di Tradeshift "
                "e si passa in extra['document_types'], per esempio {'invoice': 'ubl.invoice.2.1.de', 'credit_note': "
                "'ubl.creditnote.2.1.de'}. Il documento non è partito.")
        return profile

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il documento. Una risposta senza ``DocumentId`` lascia il dubbio (``OutcomeUnknown``)."""
        return require_identifier(await super().transmit(rendered, invoice), legacy=self._gate.legacy)

    async def validate_document(self, rendered: RenderedDocument, invoice: Invoice, *,
                                receiver: str = "") -> list[str]:
        """Gli errori che Tradeshift trova nel documento col profilo scelto; vuoto se non ce ne sono.
        Non manda niente.

        :param receiver: l'identificativo dell'azienda di chi riceve. Aggiunge le regole concordate
            con lei, e vuole una connessione attiva fra le due.
        """
        path = self._at("/documents/validate?documentProfileId={profile}&receiverCompanyId={receiver}", "",
                        profile=self._document_type(rendered, invoice), receiver=receiver)
        answer = await self._call("POST", path, document=False, content=rendered.content, read=_fields_answer,
                                  headers={"Content-Type": "text/xml", "Accept": "text/plain"},
                                  keep=lambda resp: resp.status_code == 400)
        if answer.get("_raw_text") == "":
            return []  # 204
        return _problems(require_api(self.name, answer)) or [
            str(answer.get("_raw_text") or "Il documento non è valido")[:500]]

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato del documento e, se la consegna è fallita, il motivo."""
        found = await super().fetch_status(provider_id)
        if found.status != STATUS_NOT_DELIVERED:
            return found
        return replace(found, message=await self._reason(provider_id) or found.message)

    async def _reason(self, provider_id: str) -> str:
        path = self._at("/documents/dispatches?documentId={id}", provider_id)
        try:
            told = await self._call("GET", path, headers=_JSON, read=json_answer)
        except ProviderError:
            return ""  # lo stato si sa già
        failed = [one for one in _each(told.get("data", told)) if "DispatchState" in one]
        return "; ".join(text for one in failed for name, value in one.items()
                         if name not in _OF_A_DISPATCH for text in strings_in(value))[:500]

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Chiede il documento col suo identificativo, che viene dal contenuto del file.

        :raises ProviderError: la risposta non porta i dati del documento, e non si sa se è arrivato.
        """
        key = self._idempotency_key(rendered)
        try:
            await self._file(self._at("/documents/{id}", key), "", "text/xml")
        except ProviderError as exc:
            if exc.raw.get("status_code") != 404:
                raise
            return Recovery.not_received(f"{self.name}: nessun documento ha questo identificativo. "
                                         "Si può ritrasmettere.")
        told = await self._call("GET", self._at("/documents/{id}/metadata", key))
        found = identifier(told.get("DocumentId"))
        if found is None:
            raise ProviderError(f"{self.name}: la risposta non porta i dati del documento.", raw=told)
        return Recovery.received(self._submitted(rendered, found, told, f"Trovato fra i documenti di {self.name}"))

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """L'ultimo invio come lo registra Tradeshift, col canale e l'istante. Vuoto finché non è
        concluso."""
        proofs = [(proof, xml_fields(proof.content) or {}) for proof in await super().fetch_evidence(provider_id)]
        return [replace(proof, at=moment(told.get("LastStateChange")), raw=told) for proof, told in proofs
                if told.get("DispatchState") == "COMPLETED"]

    # ── ciò che arriva ─────────────────────────────────────────────────
    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        """La data del documento sta fra le voci di ``ItemInfos``, ognuna col suo tipo."""
        days = [one.get("value") for one in _each(item.get("ItemInfos")) if one.get("type") == "document.issuedate"]
        return replace(super()._entry(shape, item), issued_on=on_day(days[0]) if days else None)

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Accetta una fattura ricevuta. ``reason`` e ``note`` diventano la descrizione della risposta;
        ``amount`` e ``on`` non hanno un posto.

        :raises NotSupported: la risposta è un'altra, o il documento è una nota di credito: i loro
            codici non sono pubblicati. Si risponde dall'interfaccia di Tradeshift.
        """
        shape = self._required("responses", ResponseShape, "respond")
        if response not in shape.words:
            await super().send_response(provider_id, response, reason=reason, note=note, amount=amount, on=on)
            return  # l'hub ha già detto che cosa manca
        invoice = parse_invoice((await self.fetch_received(provider_id)).xml)
        if invoice.document_type.is_credit_note:
            raise self._not_supported("respond", "Il codice per una nota di credito non è pubblicato")
        ours = await self._call("GET", "/account/info", headers=_JSON, read=_fields_answer)
        theirs = await self._call("GET", self._at("/documents/{id}/sendercompany", provider_id),
                                  headers={"Accept": "text/plain"}, read=_text_answer)
        parties = [(self._company(ours.get("CompanyAccountId"), "di chi risponde"), invoice.buyer.display_name()),
                   (self._company(theirs.get("_raw_text"), "di chi ha mandato la fattura"),
                    invoice.seller.display_name())]
        said = "; ".join(filter(None, (reason, note))) or "Invoice accepted"
        require_api(self.name, await self._call(  # 204: di un sì non c'è altro da leggere
            shape.method, self._at(shape.path, provider_id), document=False, headers={"Content-Type": "text/xml"},
            content=_answer(shape.words[response], said, invoice, parties, self._now())))

    def _company(self, value: Any, whose: str) -> str:
        """L'identificativo di un'azienda in Tradeshift."""
        found = str(value or "").strip()
        if not _UUID.fullmatch(found):
            raise ProviderError(f"{self.name}: Tradeshift non dice qual è l'azienda {whose}, e la risposta deve "
                                "nominarla. Non è partita.")
        return found


# ── leggere ────────────────────────────────────────────────────────────────


def _each(value: Any) -> Iterator[Mapping[str, Any]]:
    """Le voci di un elenco. Uno di una voce sola può essere la voce."""
    for one in value if isinstance(value, list) else [value]:
        if isinstance(one, Mapping):
            yield one


def _text_answer(resp: Any) -> dict[str, Any]:
    return {"_raw_text": resp.text}


def _problems(told: Mapping[str, Any]) -> list[str]:
    """I messaggi di un errore. Fra i dettagli c'è anche la traccia del programma: quella no."""
    said = [told.get("Message"), *(one.get("Value") for one in _each(told.get("ErrorDetail"))
                                   if one.get("Key") != "stacktrace")]
    said += [one.get("Message") or "; ".join(strings_in(dict(one))) for one in _each(told.get("ValidationError"))]
    return list(dict.fromkeys(text.strip() for text in said if isinstance(text, str) and text.strip()))


def _problem(resp: Any) -> str:
    return "; ".join(_problems(_fields_answer(resp) or {}))


# ── scrivere ───────────────────────────────────────────────────────────────


def _answer(word: str, said: str, invoice: Invoice, parties: list[tuple[str, str]], at: datetime) -> bytes:
    """La risposta, come l'esempio della pagina. ``parties``: chi risponde e chi riceve la risposta."""
    root = ET.Element("ApplicationResponse")

    def put(parent: ET.Element, path: str, text: str, **attributes: str) -> None:
        """Scrive ``text`` in fondo a ``path``. Un livello che c'è già si riusa."""
        *levels, last = path.split("/")
        for name in levels:
            found = parent.find(name)
            parent = ET.SubElement(parent, name) if found is None else found
        ET.SubElement(parent, last, attributes).text = text

    put(root, "cbc:UBLVersionID", "2.0")
    put(root, "cbc:CustomizationID", "urn:tradeshift.com:ubl-2.0-customizations:2010-06")
    put(root, "cbc:ProfileID", "urn:www.cenbii.eu:profile:bii04:ver1.0", schemeID="CWA 16073:2010",
        schemeAgencyID="CEN/ISSS WS/BII", schemeVersionID="1")
    put(root, "cbc:ID", str(uuid4()))
    put(root, "cbc:IssueDate", f"{at:%Y-%m-%d}")
    put(root, "cbc:IssueTime", f"{at:%H:%M:%S}")
    for side, (company, name) in zip(("cac:SenderParty", "cac:ReceiverParty"), parties, strict=True):
        put(root, f"{side}/cac:PartyIdentification/cbc:ID", company, schemeID="TS:ID")
        put(root, f"{side}/cac:PartyName/cbc:Name", name)
    response, reference = "cac:DocumentResponse/cac:Response", "cac:DocumentResponse/cac:DocumentReference"
    put(root, f"{response}/cbc:ReferenceID", "1")
    put(root, f"{response}/cbc:ResponseCode", word, listID="urn:tradeshift.com:api:1.0:responsecode")
    put(root, f"{response}/cbc:Description", said)
    put(root, f"{reference}/cbc:ID", invoice.number or "")
    put(root, f"{reference}/cbc:IssueDate", invoice.date.isoformat())
    put(root, f"{reference}/cbc:DocumentTypeCode", "Invoice", listID="urn:tradeshift.com:api:1.0:documenttypecode")
    return serialize(root, _PREFIXES)
