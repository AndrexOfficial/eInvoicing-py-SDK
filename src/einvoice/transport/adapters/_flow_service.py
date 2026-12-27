"""Il «Flow Service» della norma francese XP Z12-013: come un'azienda parla con la sua plateforme agréée.

Il contratto è l'allegato A della norma, versione 1.3.0, in https://github.com/fnfempe/France_RFE sotto
``FNFE_RFE_INVOICE/Z.notes_&_docs/XP_Z12_013_Annex``, letto il 2026-12-26.

* Tutto è un flusso: una fattura, o un messaggio di ciclo di vita. Un flusso si manda, si cerca e si scarica.
* L'``acknowledgement`` dice se la piattaforma ha preso un flusso. Che cosa è successo a una fattura lo dicono
  i messaggi di ciclo di vita (:mod:`._lifecycle`), che arrivano tutti insieme: di quale fattura parla uno,
  si sa solo aprendolo.
* Un flusso ricevuto non si segna come preso: chi legge riparte da una data.
"""
from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, TypeVar
from urllib.parse import parse_qsl, urlencode

from ..._clock import european_clock, start_of
from ...errors import OutcomeUnknown, ProviderError, ValidationError
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...naming import safe_filename, storable_name
from .._fields import identifier, read_path
from .._http import ODD_ANSWER, json_answer, json_bytes, require_api, require_receipt
from .._hub_inbound import _suffix, moment
from ..base import STATUS_UNKNOWN, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import ResponseShape
from ._answered import require_taken
from ._french_invoice import FrenchInvoice, french_invoice_in
from ._lifecycle import Step, amounts_of, deciding, justified, lifecycle_message, read_lifecycle
from ._reading import read_again

__all__ = ["FlowServiceTransport", "InvoiceOutcome"]

_V = TypeVar("_V")

_IN = ["In"]
#: Le fatture che arrivano: quelle di un fornitore, e quelle che un cliente emette al posto di chi legge.
_INVOICES = ["SupplierInvoice", "CustomerInvoice"]
_SALE, _PURCHASE = "CustomerInvoice", "SupplierInvoice"
#: I messaggi su una fattura di chi legge, e su una che ha emesso al posto di chi vende.
_ABOUT_SALES, _ABOUT_PURCHASES = "CustomerInvoiceLC", "SupplierInvoiceLC"
_LIFECYCLE = "CDAR"

#: Che cosa ha fatto la piattaforma di un flusso. La terza parola è ``Error``, coi suoi motivi.
_TAKEN, _CHECKING = "Ok", "Pending"
_ALREADY_SENT = "AlreadyExistingFlow"
#: Le risposte che dà una parte sola.
_PAID, _COLLECTED = "211", "212"

_FULL, _NAME_MAX = 100, 255
#: Quanto si va indietro se chi legge non dice da quando.
_RECENT = timedelta(days=30)
#: La precisione di un istante nella norma. Si riparte da un attimo prima: il confronto esclude l'estremo.
_TICK = timedelta(milliseconds=1)
_MARKS = frozenset({"updatedAfter", "updatedBefore", "cursor"})
#: Quanti messaggi e quante fatture si tengono in memoria, per non riscaricarli.
_REMEMBERED = 20_000


@dataclass(frozen=True)
class InvoiceOutcome:
    """Uno stato di una fattura inviata, detto da un messaggio di ciclo di vita."""

    #: Il numero, la data e il SIREN di chi vende: insieme dicono quale fattura è.
    number: str
    issued_on: date | None
    seller: str
    #: Uno degli stati di :class:`~einvoice.transport.base.TransportStatus`.
    status: str
    #: Il codice francese (``205``) e che cosa vuol dire, col motivo se c'è.
    code: str
    message: str
    at: datetime | None
    #: Il flusso che porta il messaggio.
    flow_id: str
    #: È il rifiuto di una copia: la prima fattura con questo numero resta valida.
    duplicate: bool = False


class FlowServiceTransport(GenericHubTransport):
    """Una plateforme agréée che parla il Flow Service."""

    #: Ciò che sta fra l'indirizzo della piattaforma e ``/v1/flows``.
    service = ""

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        self._flows = f"{self.service}/v1/flows"
        # Un messaggio e una fattura non cambiano: scaricati una volta, restano.
        self._opened: dict[str, list[Step]] = {}
        self._invoices: dict[str, FrenchInvoice] = {}

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _said, **sent})

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda la fattura. Ciò che sta in ``extra["extra_fields"]`` va fra i dati del flusso
        (``flowProfile``).

        :raises ValidationError: il file non è una UBL, una CII o un PDF Factur-X, o la piattaforma lo
            respingerebbe.
        """
        invoice.validate()
        self._late.tell()
        about = french_invoice_in(rendered.content)
        self._accepts(about)
        answer = await self._deliver(rendered.content, rendered.filename, about.syntax, self._added_fields(""))
        flow = require_receipt(self.name, answer, answer.get("flowId"))
        if flow is None:
            raise OutcomeUnknown(f"{self.name}: la risposta non porta l'identificativo del flusso. Cercarlo prima di "
                                 "ritrasmettere.", raw=answer)
        _keep(self._invoices, flow, about)
        return self._submitted(rendered, flow, answer, f"Fattura presa in carico da {self.name}")

    def _accepts(self, invoice: FrenchInvoice) -> None:
        """Ciò che la piattaforma controlla e da qui si vede già.

        :raises ValidationError: la respingerebbe.
        """

    async def _deliver(self, content: bytes, filename: str, syntax: str, more: dict[str, Any] | None = None, *,
                       document: bool = True) -> dict[str, Any]:
        """Un flusso: i suoi dati in JSON e il file."""
        name = filename[-_NAME_MAX:]
        kind = "application/pdf" if content.startswith(b"%PDF") else "application/xml"
        about = {"name": name, "flowSyntax": syntax, **(more or {}), "trackingId": self._tracking(content, name),
                 "sha256": hashlib.sha256(content).hexdigest()}
        return await self._call("POST", self._flows, document=document, files={
            "flowInfo": (None, json_bytes(about), "application/json"), "file": (name, content, kind)})

    def _tracking(self, content: bytes, name: str) -> str:
        """Il nome con cui un flusso si ritrova: lo stesso file ha sempre lo stesso."""
        return self._idempotency_key(RenderedDocument(_LIFECYCLE, content, "application/xml", name))

    # ── cercare e scaricare ────────────────────────────────────────────
    async def _page(self, wanted: dict[str, Any], start: dict[str, str],
                    limit: int = _FULL) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
        """Una pagina di flussi, e da dove parte la seguente."""
        body: dict[str, Any] = {"limit": limit, "where": {
            **wanted, **{name: value for name, value in start.items() if name != "cursor"}}}
        if start.get("cursor"):
            body["cursor"] = start["cursor"]
        answer = await read_again(lambda: self._call("POST", f"{self._flows}/search", json=body, document=False))
        found = answer.get("results")
        if not isinstance(found, list) or not all(
                isinstance(one, dict) and identifier(one.get("flowId")) for one in found):
            raise ProviderError(f"{self.name}: la risposta alla ricerca non porta l'elenco dei flussi, e non dice se "
                                "ce ne sono.", raw=answer)
        return found, self._following(start, answer, found)

    def _following(self, start: dict[str, str], answer: dict[str, Any],
                   found: list[dict[str, Any]]) -> dict[str, str] | None:
        """Da dove parte la pagina seguente, ``None`` se è l'ultima.

        La norma dà un segno (``nextCursor``): se manca, l'elenco è finito. Chi non ne dà mai dice quanti flussi
        sono in tutto, e si riparte dall'istante dell'ultimo: quelli di quell'istante tornano una seconda volta.

        :raises ProviderError: i flussi non sono in ordine, o una pagina intera è dello stesso istante.
        """
        if answer.get("nextCursor"):
            return {**start, "cursor": str(answer["nextCursor"])}
        if start.get("cursor") or len(found) >= self._how_many(answer):
            return None
        instants = [at for at in (moment(one.get("updatedAt")) for one in found) if at is not None]
        ordered, following = bool(found) and len(instants) == len(found), dict(start)
        if ordered and instants == sorted(instants):
            following["updatedAfter"] = _written(instants[-1] - _TICK)
        elif ordered and instants == sorted(instants, reverse=True):
            following["updatedBefore"] = _written(instants[-1] + _TICK)
        if following == start:
            raise ProviderError(f"{self.name}: l'elenco dei flussi ha altre pagine, e questa non dice da dove "
                                "riprendere. Restringere la ricerca con since.")
        return following

    def _how_many(self, answer: dict[str, Any]) -> int:
        """Quanti flussi trova una ricerca in tutto, zero se la risposta non lo dice."""
        try:
            return int(answer.get("total") or 0)
        except ODD_ANSWER as exc:
            raise ProviderError(f"{self.name}: la risposta alla ricerca non dice con un numero quanti flussi ci sono, "
                                "e possono esserci altre pagine.", raw=answer) from exc

    async def _all(self, wanted: dict[str, Any], since: datetime) -> AsyncIterator[dict[str, Any]]:
        """I flussi cambiati dopo un istante, ognuno una volta."""
        seen: set[str] = set()
        start: dict[str, str] | None = {"updatedAfter": _written(since)}
        while start is not None:
            found, start = await self._page(wanted, start)
            for one in found:
                if one["flowId"] not in seen:
                    seen.add(one["flowId"])
                    yield one

    def _one(self, flow_id: str, wanted: str) -> str:
        return self._path("", f"{self._flows}/{{id}}?docType={wanted}", id=flow_id)

    async def _original(self, flow_id: str) -> tuple[bytes, str]:
        """Il file di un flusso com'è stato mandato, e il nome che gli dà la risposta."""
        answer = await self._file(self._one(flow_id, "Original"), "", "*/*")
        return self._content(answer, ""), str(answer.get("_filename") or "")

    async def _about(self, flow_id: str) -> FrenchInvoice:
        """I dati della fattura di un flusso."""
        if flow_id not in self._invoices:
            _keep(self._invoices, flow_id, french_invoice_in((await self._original(flow_id))[0]))
        return self._invoices[flow_id]

    async def _told_by(self, flow_id: str) -> list[Step]:
        """Gli stati in un messaggio di ciclo di vita. Uno che non si legge, o non c'è più, non dice niente e
        non nasconde gli altri: possono parlare di un'altra fattura."""
        if flow_id not in self._opened:
            try:
                steps = read_lifecycle((await self._original(flow_id))[0])
            except ValidationError:
                return []
            except ProviderError as exc:
                if exc.raw.get("status_code") != 404:
                    raise
                return []
            _keep(self._opened, flow_id, steps)
        return self._opened[flow_id]

    async def _steps(self, flow_id: str, flow: dict[str, Any]) -> list[tuple[dict[str, Any], Step]]:
        """Ciò che i messaggi dicono di una fattura, ognuno col flusso che lo porta."""
        invoice, name = await self._about(flow_id), str(flow.get("name") or "")
        since = (moment(flow.get("submittedAt")) or self._now() - _RECENT) - timedelta(minutes=1)
        wanted = {"flowType": [_ABOUT_PURCHASES if invoice.self_billed else _ABOUT_SALES], "flowDirection": _IN}
        return [(told, step) async for told in self._all(wanted, since)
                for step in await self._told_by(told["flowId"]) if step.concerns(invoice, name)]

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Cerca il flusso col suo ``trackingId``, che è lo stesso per lo stesso file. Fra più d'uno vale
        quello che la piattaforma ha preso."""
        key = self._tracking(rendered.content, rendered.filename[-_NAME_MAX:])
        found, _following = await self._page({"trackingId": key}, {})
        ours = sorted((one for one in found if one.get("trackingId") == key),
                      key=lambda one: _word(one) != _TAKEN)
        if ours:
            return Recovery.received(self._submitted(rendered, identifier(ours[0]["flowId"]), ours[0],
                                                     f"Trovato fra i flussi inviati a {self.name}"))
        return Recovery.unknown(f"{self.name}: il flusso non c'è, o non c'è ancora. Rimandarlo non crea una seconda "
                                "fattura: la piattaforma respinge quella che ha lo stesso numero, e la prima resta "
                                "valida.", safe_to_resend=True)

    async def check_access(self) -> bool:
        """Una ricerca: l'``healthcheck`` risponde anche a chi non ha accesso."""
        self._late.tell()
        await self._page({"flowType": _INVOICES, "flowDirection": _IN}, {}, 1)
        return True

    # ── lo stato e le prove ────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Se la piattaforma ha preso il flusso, ciò che i messaggi di ciclo di vita dicono della fattura.

        Per trovarli si aprono quelli di tutte le fatture, da quando è partita questa: chi ne manda tante
        legge :meth:`outcomes`.
        """
        self._late.tell()
        flow = await self._call("GET", self._one(provider_id, "Metadata"))
        word, message, steps = _word(flow), _why(flow), []
        if word == _TAKEN:
            steps = await self._steps(provider_id, flow)
            chosen = deciding(step for _told, step in steps)
            message = f"{self.name} ha preso la fattura, e non ha ancora detto altro"
            if chosen is not None:
                word, message = chosen.word, chosen.message
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=self._normalize(word) or STATUS_UNKNOWN,
            sdi_status=word or None, message=message or None, raw={**flow, "lifecycles": [
                {"flowId": told["flowId"], "code": step.word, "message": step.message,
                 "at": step.at.isoformat() if step.at else None} for told, step in steps]})

    async def outcomes(self, *, since: date | datetime) -> AsyncIterator[InvoiceOutcome]:
        """Gli stati di tutte le vendite, da un giorno in poi, man mano che la piattaforma li elenca.

        Una lettura al giorno costa quanto un solo :meth:`fetch_status`. Una fattura ha più stati, e qui
        passano tutti: l'ultimo non è sempre quello che conta (una fattura rifiutata resta rifiutata).
        """
        self._late.tell()
        async for told in self._all({"flowType": [_ABOUT_SALES], "flowDirection": _IN}, start_of(since)):
            for step in await self._told_by(told["flowId"]):
                yield InvoiceOutcome(
                    step.number, step.issued_on, next(iter(sorted(step.sellers)), ""),
                    self._normalize(step.word) or STATUS_UNKNOWN, step.word, step.message, step.at, told["flowId"],
                    step.of_a_copy)

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """I messaggi di ciclo di vita della fattura, dal deposito in poi, come sono arrivati."""
        self._late.tell()
        flow = await self._call("GET", self._one(provider_id, "Metadata"))
        if not _word(flow):
            raise ProviderError(f"{self.name}: la risposta non dice se la piattaforma ha preso il flusso.", raw=flow)
        if _word(flow) != _TAKEN:
            return []
        found: dict[str, Evidence] = {}
        for told, step in await self._steps(provider_id, flow):
            if told["flowId"] not in found:
                content, name = await self._original(told["flowId"])
                found[told["flowId"]] = Evidence(
                    self.name, provider_id, "receipt", content, at=step.at, raw=told,
                    filename=storable_name(name or safe_filename(provider_id, step.code, suffix=".xml")))
        return list(found.values())

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture arrivate, anche quelle che un cliente ha emesso al posto di chi legge: allora
        ``raw["flowType"]`` è ``CustomerInvoice``, ed è una vendita."""
        self._late.tell()
        start = dict(parse_qsl(after)) if after else {
            "updatedAfter": _written(start_of(since) if since is not None else self._now() - _RECENT)}
        if not start or not _MARKS.issuperset(start):
            raise ValueError(f"{self.name}: after non è un segno di questo elenco")
        found, following = await self._page({"flowType": _INVOICES, "flowDirection": _IN}, start,
                                            max(1, min(limit, _FULL)))
        return ReceivedPage(
            self.name, [ReceivedDocument(self.name, str(one["flowId"]), raw=one,
                                         filename=storable_name(str(one.get("name") or "")) if one.get("name") else "",
                                         received_at=moment(one.get("submittedAt"))) for one in found],
            next=urlencode(following) if following else None,
            message="" if after or since is not None else
            f"{self.name}: gli ultimi {_RECENT.days} giorni. Per andare più indietro, since.")

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        self._late.tell()
        content, name = await self._original(provider_id)
        return ReceivedDocument(self.name, provider_id, content=content, filename=storable_name(
            name or safe_filename(provider_id, suffix=_suffix(content), fallback="documento")))

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a una fattura ricevuta con un messaggio di ciclo di vita. ``collected`` dice che una
        propria è stata incassata: allora ``provider_id`` è quello dell'invio.

        ``reason`` è un codice della riforma (``DOUBLON``); un testo diventa la nota di ``AUTRE``, dove la
        risposta lo ammette. ``amount`` è IVA compresa: per ``paid`` e ``collected``, se manca, vale ciò che
        resta da pagare. Vale anche per ``partly_accepted``.

        :raises ValueError: il motivo manca, o non va con questa risposta.
        :raises ValidationError: questa risposta la dà l'altra parte, o alla fattura manca un dato che il
            messaggio deve portare.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        self._late.tell()
        code = self._required("responses", ResponseShape, "respond").words[response]
        reason, note = justified(self.name, response, code, reason, note)
        flow = require_api(self.name, await self._call("GET", self._one(provider_id, "Metadata")))
        selling = self._sells(flow, code)
        invoice, now = await self._about(provider_id), self._now()
        content = lifecycle_message(invoice, code, from_buyer=not selling, at=now, reason=reason, note=note,
                                    received_at=moment(flow.get("submittedAt")),
                                    amounts=amounts_of(invoice, code, amount, on or european_clock(now, 1).date()))
        answer = await self._deliver(content, safe_filename(invoice.number, code, suffix=".xml"), _LIFECYCLE,
                                     document=False)
        require_taken(self.name, answer, answer.get("flowId"))

    def _sells(self, flow: dict[str, Any], code: str) -> bool:
        """Chi risponde è chi vende.

        :raises ValidationError: a questa fattura non è lui che dà questa risposta.
        """
        kind, arrived = flow.get("flowType"), flow.get("flowDirection") in _IN
        if kind not in (_SALE, _PURCHASE):
            raise ValidationError(f"{self.name}: questo flusso non è una fattura, o la piattaforma la sta ancora "
                                  "controllando.")
        if code == _COLLECTED and kind != _SALE:
            raise ValidationError(f"{self.name}: l'incasso lo dichiara chi vende, e questa fattura è un acquisto.")
        if code == _PAID and kind != _PURCHASE:
            raise ValidationError(f"{self.name}: il pagamento lo dichiara chi compra, e questa fattura è una vendita.")
        if code not in (_PAID, _COLLECTED) and not arrived:
            raise ValidationError(f"{self.name}: questa risposta la dà chi riceve la fattura, e questa l'ha mandata "
                                  "l'azienda stessa.")
        return bool(kind == _SALE)


# ── leggere e scrivere ─────────────────────────────────────────────────


def _said(resp: Any) -> str:
    """L'errore di una risposta: il codice e il testo."""
    answer = json_answer(resp) or {}
    return ": ".join(str(answer[name]) for name in ("errorCode", "errorMessage") if answer.get(name))


def _word(flow: dict[str, Any]) -> str:
    """Che cosa ha fatto la piattaforma di un flusso: ``Ok``, ``Pending`` o ``Error``."""
    return str(read_path(flow, "acknowledgement.status") or "")


def _why(flow: dict[str, Any]) -> str:
    """Perché un flusso non è stato preso, con le parole della piattaforma."""
    if _word(flow) == _CHECKING:
        return "La piattaforma sta ancora controllando il flusso"
    listed = read_path(flow, "acknowledgement.details")
    details = [one for one in listed if isinstance(one, dict)] if isinstance(listed, list) else []
    told = [": ".join(str(one[name]) for name in ("reasonCode", "reasonMessage") if one.get(name)) for one in details]
    if any(one.get("reasonCode") == _ALREADY_SENT for one in details):
        told.append("La stessa fattura era già stata mandata: vale l'altro flusso")
    return "; ".join(filter(None, told))


def _written(when: datetime) -> str:
    """Un istante come lo vuole la norma, al millesimo."""
    instant = when.astimezone(UTC)
    return f"{instant:%Y-%m-%dT%H:%M:%S}.{instant.microsecond // 1000:03d}Z"


def _keep(store: dict[str, _V], key: str, value: _V) -> None:
    """Mette da parte un valore; quando sono troppi esce il più vecchio."""
    store[key] = value
    if len(store) > _REMEMBERED:
        del store[next(iter(store))]
