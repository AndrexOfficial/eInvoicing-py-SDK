"""Tickstar, cioè Galaxy Gateway: la fattura in una busta di Peppol, lo stato, ciò che arriva.

Il contratto è la Transaction API 2.1.30, letta il 2026-12-26
(https://app.swaggerhub.com/apis/galaxygateway/Transaction-API/2.1.30). Lì ogni documento, in
partenza o in arrivo, è una «transazione».

* ``POST /transactions`` prende la busta (SBDH) con l'UBL dentro. La busta si identifica con la
  chiave di idempotenza, che dipende solo dal documento: la stessa fattura mandata di nuovo
  entro 14 giorni riceve la prima risposta.
* Lo stato sta in tre voci. ``transmissionStatus`` dice se la consegna è riuscita, ``state`` se
  la piattaforma ci lavora ancora, ``correlations`` che cosa ha risposto chi l'ha ricevuta
  (Message Level Status). Un suo «no» arriva dopo la consegna.
* ``GET /transactions`` elenca tutto ciò che arriva dalla rete, anche ordini e conferme: qui
  restano le fatture.

``extra["mls_type"]`` chiede a chi riceve ogni conferma (``ALWAYS_SEND``) o solo quelle negative
(``FAILURE_ONLY``, che vale anche quando non si dice niente).
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from ...enums import NotificationType
from ...errors import ProviderConfigError, ProviderError
from ...formats.base import RenderedDocument
from ...lifecycle import Notification
from ...models import Invoice
from ...naming import safe_filename, storable_name
from .._fields import identifier, read_path
from .._http import require_api, require_list
from ..base import (
    STATUS_DELIVERED,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    Recovery,
    TransportConfig,
    TransportStatus,
)
from ..generic_hub import GenericHubTransport
from ..inbound import Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import InboxShape
from ._sbdh import PARTICIPANT_SCHEME, enveloped, is_invoice_type

__all__ = ["GalaxyGatewayTransport"]

_TRANSACTION = "/transactions/{id}"
_ARTEFACTS = f"{_TRANSACTION}/artefacts?type={{kind}}&limit=50"
_ARTEFACT = f"{_TRANSACTION}/artefacts/{{artefact}}"
_CONFIRMATIONS = ("ALWAYS_SEND", "FAILURE_ONLY")
#: Gli stati in cui la piattaforma ci lavora ancora: una consegna fallita può riuscire.
_AT_WORK = frozenset({"PROCESSING", "QUARANTINED", "MANUAL_ERROR"})
#: Il motivo di un «no» che parla della consegna e non del documento.
_NOT_DELIVERABLE = "FD"
_NOTIFIED = {STATUS_REJECTED: NotificationType.REJECTED, STATUS_NOT_DELIVERED: NotificationType.NOT_DELIVERED}


class GalaxyGatewayTransport(GenericHubTransport):
    """La Transaction API di Galaxy Gateway."""

    promises_identifier = True

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        self._confirmations = str(self.config.extra.get("mls_type") or "")
        with self._late:
            if self._confirmations not in ("", *_CONFIRMATIONS):
                raise ProviderConfigError(f"{self.name}: extra['mls_type'] {self._confirmations!r} non previsto: "
                                          f"{', '.join(_CONFIRMATIONS)}")

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _problem, **sent})

    # ── l'invio ────────────────────────────────────────────────────────
    def _upload(self, rendered: RenderedDocument, invoice: Invoice) -> dict[str, Any]:
        envelope = enveloped(rendered.content, instance_id=self._idempotency_key(rendered), at=self._now(),
                             mls_type=self._confirmations)
        return {**super()._upload(rendered, invoice), "content": envelope}

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la busta per identificativo. Se non la trova il documento si può rimandare lo
        stesso: per 14 giorni la chiave è quella."""
        key = self._idempotency_key(rendered)
        answer = await self._call("GET", f"/transactions?direction=OUTBOUND&messageIdentifier={key}&limit=50")
        for item in require_list(self.name, answer, "items", "transactionId"):
            if read_path(item, "metadata.messageIdentifier") == key:
                return Recovery.received(self._submitted(
                    rendered, identifier(item.get("transactionId")), item,
                    f"Trovato fra le transazioni di {self.name}"))
        return await super().recover(rendered, invoice, raw=raw)

    # ── lo stato ───────────────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        told = await super().fetch_status(provider_id)
        status, message = self._outcome(told.raw, told.status)
        return replace(told, status=status, message=message or told.message)

    def _outcome(self, transaction: dict[str, Any], status: str) -> tuple[str, str]:
        """Lo stato col suo motivo, contando la risposta di chi ha ricevuto e i tentativi che la
        piattaforma farà ancora."""
        for answer in _listed(transaction, "correlations"):
            refused = self._normalize(str(answer.get("status") or "")) == STATUS_REJECTED
            if answer.get("type") == "MLS" and refused:
                reason = read_path(answer, "mlsDetail.reason") or {}
                found = STATUS_NOT_DELIVERED if reason.get("code") == _NOT_DELIVERABLE else STATUS_REJECTED
                return found, str(reason.get("text") or "") or "Respinta da chi l'ha ricevuta"
        if status == STATUS_NOT_DELIVERED and transaction.get("state") in _AT_WORK:
            return STATUS_PENDING, "; ".join(filter(None, (
                "La consegna non è riuscita, e la piattaforma ci lavora ancora", _failure(transaction))))
        failed = status == STATUS_NOT_DELIVERED or transaction.get("outcome") == "FAILED"
        return status, _failure(transaction) if failed else ""

    def parse_notification(self, payload: dict) -> Notification | None:
        """L'esito di una fattura inviata. L'avviso porta la transazione intera."""
        found = super().parse_notification(payload)
        if found is None or not _is_invoice(payload):
            return None
        status, message = self._outcome(payload, STATUS_NOT_DELIVERED if (
            found.type is NotificationType.NOT_DELIVERED) else STATUS_DELIVERED)
        if status == STATUS_PENDING:
            return None  # la piattaforma ci riprova: non è ancora un esito
        kind = _NOTIFIED.get(status, found.type)
        return replace(found, type=kind, positive=status != STATUS_REJECTED, message=message or found.message)

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        page = await super().list_received(after=after, since=since, limit=limit)
        invoices = [document for document in page.documents if _is_invoice(document.raw)]
        others = len(page.documents) - len(invoices)
        message = (f"{self.name}: in questa pagina altri {others} documenti arrivati non sono fatture (ordini, "
                   "conferme, risposte). Restano sulla piattaforma, da confermare a chi li legge." if others else "")
        return replace(page, documents=invoices, message="\n".join(filter(None, (page.message, message))))

    def _own_link(self, link: str, path: str) -> str:
        """La pagina seguente: del collegamento serve il segno, l'indirizzo è quello già chiamato."""
        return f"{path.partition('?')[0]}?{urlsplit(link).query}"

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        document = super()._entry(shape, item)
        problem = "" if item.get("outcome") != "FAILED" else (
            f"{self.name} non l'ha accettata, e può averla già respinta al mittente: "
            f"{_failure(item) or 'motivo non detto'}")
        return replace(document, sender=(document.sender or "").removeprefix(f"{PARTICIPANT_SCHEME}::") or None,
                       confirmed=_is_acknowledged(item), problem=problem)

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Il documento nella busta con cui è arrivato. Uno che la piattaforma non ha accettato
        ha il file e anche ``problem``: il mittente può averne già avuto il rifiuto."""
        shape = self._required("inbox", InboxShape, "receive")
        document = self._entry(shape, await self._call("GET", self._at(_TRANSACTION, provider_id)))
        found = await self._artefacts(provider_id, "INBOUND_SOURCE")
        if not found:
            raise ProviderError(f"{self.name}: di questo documento non c'è il file. Dopo la cancellazione "
                                "(PURGED) la piattaforma ne tiene solo i dati.", raw=document.raw)
        answer = await self._file(self._at(_ARTEFACT, provider_id, artefact=str(found[0]["artefactId"])), "", "*/*")
        name = answer["_filename"] or safe_filename(provider_id, suffix=".xml", fallback="documento")
        return replace(document, content=self._content(answer, ""), filename=storable_name(name))

    async def confirm_received(self, provider_id: str) -> None:
        """Una transazione si conferma una volta sola: la seconda è un ``409``, e se il segno
        c'è già va bene così."""
        try:
            await super().confirm_received(provider_id)
        except ProviderError as exc:
            if exc.raw.get("status_code") != 409 or not _is_acknowledged(
                    await self._call("GET", self._at(_TRANSACTION, provider_id))):
                raise

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        found = super().parse_received(payload)
        return found if found is not None and _is_invoice(payload) else None

    # ── la prova di consegna ───────────────────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Le risposte dell'access point che ha ricevuto, una per tentativo. Vuoto finché la
        consegna non è riuscita."""
        transaction = require_api(self.name, await self._call("GET", self._at(_TRANSACTION, provider_id)))
        if self._normalize(self._words.status(transaction)) != STATUS_DELIVERED:
            return []
        proofs = []
        for artefact in await self._artefacts(provider_id, "C2_C3_AP_RESPONSE"):
            path = self._at(_ARTEFACT, provider_id, artefact=str(artefact["artefactId"]))
            answer = await self._file(path, "", "*/*")
            require_api(self.name, {"_raw_text": answer["_content"][:1000].decode("utf-8", "replace")})
            name = answer["_filename"] or safe_filename(f"{provider_id}_{artefact['artefactId']}", suffix=(
                ".xml" if answer["_content"].lstrip().startswith(b"<") else ".mime"))
            proofs.append(Evidence(self.name, provider_id, "delivery", answer["_content"],
                                   filename=storable_name(name), raw=artefact))
        return proofs

    async def _artefacts(self, provider_id: str, kind: str) -> list[dict[str, Any]]:
        """I file di un tipo che la piattaforma tiene ancora per una transazione."""
        answer = await self._call("GET", self._at(_ARTEFACTS, provider_id, kind=kind))
        if not isinstance(answer.get("items"), list):
            raise ProviderError(f"{self.name}: la risposta non porta l'elenco dei file di un documento.", raw=answer)
        return [one for one in _listed(answer, "items")
                if one.get("artefactId") and one.get("type") == kind and not one.get("purged")]


def _listed(fields: dict[str, Any], name: str) -> Iterator[dict[str, Any]]:
    found = fields.get(name)
    return (one for one in (found if isinstance(found, list) else []) if isinstance(one, dict))


def _is_invoice(transaction: dict[str, Any]) -> bool:
    return is_invoice_type(str(read_path(transaction, "metadata.documentIdentifier") or ""))


def _is_acknowledged(transaction: dict[str, Any]) -> bool:
    return transaction.get("state") == "ACKNOWLEDGED" or bool(transaction.get("acknowledged"))


def _failure(transaction: dict[str, Any]) -> str:
    """L'ultimo errore fra gli eventi: è lì che la piattaforma spiega un esito negativo."""
    errors = [one for one in _listed(transaction, "events") if one.get("level") == "ERROR"]
    if not errors:
        return ""
    last = sorted(errors, key=lambda one: str(one.get("time") or ""))[-1]
    return ": ".join(dict.fromkeys(str(text) for text in (
        last.get("description"), read_path(last, "details.description")) if text))


def _problem(resp: Any) -> str:
    """Il motivo di un errore, che arriva come ``application/problem+json``."""
    told = resp.json()
    return ": ".join(str(told[name]) for name in ("title", "detail") if told.get(name))
