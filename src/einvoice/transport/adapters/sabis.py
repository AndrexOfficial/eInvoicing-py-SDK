"""SABIS: le fatture al settore pubblico lituano, da mandare e da ricevere.

Il contratto è la «Universali sąsaja» di NBFC, che si apre da https://sabis.nbfc.lt/universali-sasaja/:
la specifica SABIS_TS_ISA-P17 v7.00 del 16/1/2026, con la sua OpenAPI, e la v7.01 del 16/12/2026,
progetto per il 2027, che pubblica i codici d'errore dell'invio. Tutto letto il 2026-12-26.

* **L'invio** si decide subito: la risposta è l'identificativo (``invoiceUID``), o un 400 coi motivi.
  Una fattura uguale a una già registrata, per numero, data e aziende, è rifiutata.
* **Una fattura restituita** (``RETURNED_TO_SUPPLIER``) si corregge e si rimanda con
  :meth:`SabisTransport.send_corrected`: resta la stessa, col suo identificativo.
* **Gli elenchi** vanno a giorni e si chiedono di rado: quello delle fatture una volta ogni 10 minuti,
  quello degli stati ogni 5, qualunque siano i parametri. Oltre, SABIS risponde 459.
* **Ciò che arriva** sta nell'elenco delle fatture presentate, che le porta già intere. Una corretta ci
  torna con l'identificativo di prima. Nell'XML SABIS riscrive i campi che tiene nel suo database: il
  file può non essere byte per byte quello di chi l'ha emessa.
"""
from __future__ import annotations

import base64
import re
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from ..._clock import european_clock, start_of
from ...errors import EInvoiceError, OutcomeUnknown, ProviderError, RateLimited, ValidationError
from ...formats.base import RenderedDocument
from ...models import Invoice, Party
from ...naming import safe_filename
from ...parsing import detect_standard, parse_invoice
from .._fields import identifier, read_path
from .._http import request_json, require_api, require_receipt
from .._hub_access import HubAccess
from .._hub_inbound import document_bytes, moment
from .._tokens import AccessToken
from ..base import STATUS_UNKNOWN, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..environment import Environment
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, ReceivedDocument, ReceivedPage

__all__ = ["SabisTransport"]

_INVOICES, _STATES = "/invoices", "/invoice-states"
_CHANGES, _SUPPLIER_STATES = f"{_INVOICES}/changes", "/invoice-supplier-states"
#: Lo stato HTTP di chi chiede un elenco troppo presto, e quanti secondi passano fra due richieste.
_TOO_SOON, _PAUSE, _STATES_PAUSE = 459, 600.0, 300.0
#: Quanto dura un token, se la risposta non lo dice.
_TOKEN_SECONDS = 299.0
#: Un codice d'errore di SABIS, e che cosa vuol dire (specifica v7.01, §2.2.2.5).
_CODE = re.compile(r"\bSB\d+BR\d+B\b")
_REASONS = {
    "SB103BR031009B": "in SABIS non c'è un ente col codice di chi compra",
    "SB103BR031098B": "l'ente che compra non è più attivo in SABIS",
    "SB103BR031104B": "l'ente che compra è stato cancellato dal registro",
    "SB103BR031105B": "l'azienda che emette è stata cancellata dal registro",
    "SB103BR031012B": "in SABIS non c'è un contratto concluso con quel numero fra le due aziende",
    "SB103BR031013B": "la categoria IVA di uno sconto o di un supplemento non è ammessa",
    "SB103BR031015B": "una categoria IVA del riepilogo non è ammessa",
    "SB103BR031016B": "un'aliquota IVA del riepilogo non è ammessa",
    "SB103BR031035B": "c'è già una fattura con lo stesso numero, la stessa data e le stesse aziende",
    "SB103BR031055B": "la fattura che la nota di credito corregge non è in SABIS",
    "SB103BR031039B": "la fattura che la nota di credito corregge è di altre aziende, o è in uno stato che non lo "
                      "ammette",
    "SB103BR031036B": "la fattura da correggere non è in SABIS",
    "SB103BR031093B": "la fattura da correggere non è stata restituita a chi l'ha emessa",
    "SB103BR031100B": "la versione corretta non è dello stesso genere della prima",
    "SB103BR031008B": "quest'anno c'è già una fattura con quel numero",
    "SB103BR031019B": "la fattura ha più di 300 righe",
}
#: La parola del pacchetto → lo stato che dà chi compra, e quelli che vogliono un motivo.
_ANSWERS = {"under_query": "RETURNED_TO_SUPPLIER", "refused": "REJECTED", "accepted": "ACCEPTED", "paid": "PAYDED"}
_EXPLAINED = ("under_query", "refused")
_NOTE_LENGTH = 500
_RETURNED = "Si corregge e si rimanda con send_corrected, che tiene l'identificativo."
_DAYS = 30
#: Quanto prima dell'invio si cerca una fattura, se i due orologi non vanno insieme.
_SLACK = timedelta(minutes=10)


class _SabisAccess(HubAccess):
    """Il token in cambio di ID e codice di accesso, in ``Basic`` e senza corpo."""

    async def _sign_in(self) -> AccessToken:
        asked, named = time.monotonic(), ":".join(self._client).encode()
        url, sent = self._hub._gate.marked(self._url, {"headers": {
            "Accept": "application/json", "Authorization": f"Basic {base64.b64encode(named).decode('ascii')}"}})
        answer = await request_json("POST", url, access=True, timeout=self._hub.config.timeout,
                                    wire=self._hub.wire, **sent)
        if not answer.get("access_token"):
            raise ProviderError(f"{self._name}: l'accesso è riuscito e la risposta non porta un token")
        lasts = answer.get("expires_in")
        seconds = float(lasts) if isinstance(lasts, int | float) and lasts > 0 else _TOKEN_SECONDS
        return AccessToken(str(answer["access_token"]), asked + seconds - min(60.0, seconds / 10))


class SabisTransport(GenericHubTransport):
    """La «Universali sąsaja» di SABIS, per un'organizzazione: chi emette, chi compra, o tutti e due."""

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        with self._late:
            self._access = _SabisAccess(self, self.base)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        try:
            return await super()._send(method, path, token, {"explain": _said, **sent})
        except ProviderError as exc:
            if exc.raw.get("status_code") == _TOO_SOON:
                wait = _STATES_PAUSE if path.startswith(_STATES) else _PAUSE
                raise RateLimited(f"{self.name}: questo elenco si può chiedere una volta ogni {wait / 60:.0f} minuti, "
                                  "con qualunque parametro.", raw=exc.raw, retry_after=wait) from exc
            found = _CODE.search(str(exc.raw.get("body") or ""))
            exc.code = found[0] if found else exc.code
            raise

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Presenta la fattura all'ente.

        :raises ValidationError: il documento non è una fattura in UBL.
        :raises DocumentRejected: SABIS l'ha rifiutata, e non l'ha registrata. ``code`` è il primo dei
            suoi codici; un errore delle regole EN 16931 e Peppol non ne ha uno.
        """
        return await self._presented(rendered, invoice)

    async def send_corrected(self, rendered: RenderedDocument, invoice: Invoice, provider_id: str) -> SubmissionResult:
        """Rimanda, corretta, una fattura che l'ente ha restituito (``RETURNED_TO_SUPPLIER``).

        Gli errori sono quelli di :meth:`transmit`. Dopo un esito sconosciuto ``raw`` ricorda di quale
        fattura si parla: :meth:`recover` e :meth:`resend` lo leggono lì.
        """
        return await self._presented(rendered, invoice, provider_id)

    async def _presented(self, rendered: RenderedDocument, invoice: Invoice, corrects: str = "") -> SubmissionResult:
        invoice.validate()
        self._late.tell()
        sale, sent_at = self._sale(rendered), self._now()
        sent = self._upload(rendered, invoice)
        if corrects:
            sent["json"]["invoiceUID"] = corrects
        try:
            answer = await self._call("POST", self._path("upload_path", _INVOICES), **sent)
            uid = require_receipt(self.name, answer, self._words.provider_id(answer))
            if uid is None:
                raise OutcomeUnknown(f"{self.name}: la risposta non porta l'identificativo della fattura. Potrebbe "
                                     "essere registrata: usare recover prima di ritrasmettere.", raw=answer)
        except OutcomeUnknown as exc:
            exc.raw.update({"sent_at": sent_at.isoformat(), **({"provider_id": corrects} if corrects else {})})
            raise
        return self._submitted(rendered, uid, answer, f"XML caricato su {self.name}" + self._missing(sale))

    def _sale(self, rendered: RenderedDocument) -> Invoice:
        """La fattura com'è scritta nel file: è quella che legge SABIS."""
        try:
            if detect_standard(rendered.content) == "ubl":
                return parse_invoice(rendered.content)
            raise ValidationError(f"{self.name} prende una fattura in UBL, secondo Peppol BIS Billing 3.0")
        except ValidationError as exc:
            if self._former is None:
                raise
            # Chi scrive come nella 0.12 si aspetta un errore del fornitore.
            raise ProviderError(f"{exc}. Il documento non è partito.") from exc

    def _missing(self, sale: Invoice) -> str:
        """Ciò che la SABIS vera non accetta e il simulatore sì, perché non ha i registri per giudicare."""
        doubts = "; ".join(_doubts(sale)) if self._gate.environment is Environment.SIMULATOR else ""
        return f". Attenzione, la SABIS vera la rifiuterebbe: {doubts}" if doubts else ""

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura fra quelle presentate, dal numero, dalla data e da chi compra. Usa l'elenco
        che si può chiedere una volta ogni 10 minuti."""
        told = raw or {}
        sale, sent_at = self._sale(rendered), moment(told.get("sent_at"))
        if told.get("provider_id"):
            return await self._recover_corrected(rendered, str(told["provider_id"]))
        since = _day(sent_at - _SLACK) if sent_at else min(sale.date, _day(self._now()))
        found = [item for item in await self._listed("SUPPLIER", since) if _is(item, sale)
                 and not (sent_at and (at := _presented_at(item)) and at < sent_at - _SLACK)]
        standing = [item for item in found if _state(item).get("state") != "REJECTED"]
        if standing or (found and sent_at):
            item = (standing or found)[-1]
            return Recovery.received(self._submitted(rendered, _uid(self.name, item), _facts(item),
                                                     f"Trovata fra le fatture presentate su {self.name}"))
        if found:
            return Recovery.unknown(
                f"{self.name}: c'è una fattura uguale, già respinta. Può essere questa o una mandata prima: guardarla "
                "sul portale prima di ritrasmettere.")
        return Recovery.not_received(f"{self.name}: la fattura non è fra quelle presentate. Si può ritrasmettere: se "
                                     "intanto fosse arrivata, SABIS rifiuterebbe la seconda.")

    async def _recover_corrected(self, rendered: RenderedDocument, uid: str) -> Recovery:
        item = await self._invoice(uid)
        if _state(item).get("state") == "RETURNED_TO_SUPPLIER":
            return Recovery.not_received(f"{self.name}: la fattura è ancora da correggere. Si può rimandare, con "
                                         "send_corrected.")
        return Recovery.received(self._submitted(rendered, uid, _facts(item), f"{self.name} ha la versione corretta"))

    async def resend(self, rendered: RenderedDocument, invoice: Invoice, *,
                     raw: dict | None = None) -> SubmissionResult:
        corrects = str((raw or {}).get("provider_id") or "")
        if not corrects:
            return await super().resend(rendered, invoice, raw=raw)
        found = await self.recover(rendered, invoice, raw=raw)
        return found.result if found.result is not None else await self.send_corrected(rendered, invoice, corrects)

    async def cancel(self, provider_id: str, reason: str) -> None:
        """Ritira una fattura inviata: per SABIS è respinta (``REJECTED``), e il suo numero torna libero.

        :raises ValueError: il motivo manca, o passa i 500 caratteri.
        """
        await self._mark(_SUPPLIER_STATES, provider_id, "REJECTED", self._note("REJECTED", reason, True))

    # ── lo stato ───────────────────────────────────────────────────────
    async def _invoice(self, uid: str) -> dict[str, Any]:
        answer = await self._call("GET", self._path("status_path", f"{_INVOICES}/{{id}}", id=uid))
        if not isinstance(answer.get("dataStates"), list):
            raise ProviderError(f"{self.name}: la risposta non è quella dell'API. Controllare l'indirizzo e le "
                                "credenziali.", raw=answer)
        return answer

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato di una fattura. Per i controlli periodici SABIS vuole :meth:`fetch_statuses`."""
        return self._told(provider_id, await self._invoice(provider_id))

    async def fetch_statuses(self, *, since: date | datetime) -> list[TransportStatus]:
        """Le fatture inviate che hanno cambiato stato da quel giorno, ognuna col suo ultimo stato. SABIS lo
        ammette una volta ogni 5 minuti, e chiede di partire dal giorno dell'ultima lettura."""
        answer = await self._call("GET", f"{_STATES}?date={_day(start_of(since))}&partyType=SUPPLIER")
        return [self._told(_uid(self.name, item), item) for item in self._rows(answer)]

    def _told(self, provider_id: str, item: dict[str, Any]) -> TransportStatus:
        state = _state(item)
        word, note = str(state.get("state") or ""), identifier(state.get("note"))
        if word == "RETURNED_TO_SUPPLIER":
            note = f"{note}. {_RETURNED}" if note else _RETURNED
        return TransportStatus(self.name, provider_id, self._normalize(word) or STATUS_UNKNOWN,
                               sdi_status=word or None, message=note, raw=_facts(item))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def _listed(self, side: str, since: date) -> list[dict[str, Any]]:
        """Le fatture presentate da quel giorno, dalla più vecchia."""
        answer = await self._call("GET", f"{_CHANGES}?date={since}&state=PROVIDED&partyType={side}"
                                         "&noDimensions=true&noSteps=true")
        far = start_of(since)
        return sorted(self._rows(answer), key=lambda item: _presented_at(item) or far)

    def _rows(self, answer: dict[str, Any]) -> list[dict[str, Any]]:
        """Le voci di un elenco, che sta alla radice della risposta (vedi :func:`.._http.json_answer`)."""
        listed = answer.get("data")
        if not isinstance(listed, list):
            raise ProviderError(f"{self.name}: la risposta non porta un elenco. Controllare l'indirizzo e le "
                                "credenziali.", raw=answer)
        return [item for item in listed if isinstance(item, dict)]

    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture presentate all'ente da quel giorno, coi file. SABIS le dà tutte insieme: ``after`` e
        ``limit`` qui non servono. Lo stato di oggi è in ``raw["dataStates"]``."""
        if self.config.extra.get("inbox") is not None:  # l'elenco lo descrive chi chiama
            return await super().list_received(after=after, since=since, limit=limit)
        start = start_of(since) if since is not None else self._now() - timedelta(days=_DAYS)
        items = await self._listed("BUYER", _day(start))
        return ReceivedPage(
            self.name, [self._received(item) for item in items], message="" if since is not None else
            f"{self.name}: gli ultimi {_DAYS} giorni. Per andare più indietro, since.")

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        if self.config.extra.get("inbox") is not None:
            return await super().fetch_received(provider_id)
        found = self._received(await self._invoice(provider_id))
        if found.content is None:
            raise ProviderError(f"{self.name}: la risposta non porta un documento.", raw=found.raw)
        return found

    def _received(self, item: dict[str, Any]) -> ReceivedDocument:
        uid, sale = _uid(self.name, item), _written(item)
        return ReceivedDocument(
            self.name, uid, content=document_bytes(read_path(item, "dataInvoice.eInvoice")),
            filename=safe_filename(uid, suffix=".xml", fallback="fattura"), received_at=_presented_at(item),
            sender=_code_of(sale.seller) if sale else None, number=sale.number if sale else None,
            issued_on=sale.date if sale else None, raw=_facts(item))

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Dà uno stato a una fattura ricevuta: da correggere (``under_query``), respinta, accettata, pagata.

        ``reason`` e ``note`` arrivano insieme a chi l'ha emessa, e per le prime due ne serve uno. L'importo
        e la data non viaggiano. ``under_query`` chiede una versione corretta.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        if response not in _ANSWERS:
            raise self._not_supported("respond", f"{RESPONSES[response]}» non c'è fra le risposte che manda: «"
                                      + "», «".join(RESPONSES[known] for known in _ANSWERS))
        said = "; ".join(filter(None, (reason.strip(), note.strip())))
        await self._mark(_STATES, provider_id, _ANSWERS[response], self._note(response, said, response in _EXPLAINED))

    def _note(self, answer: str, note: str, required: bool) -> str:
        """La nota di uno stato. :raises ValueError: manca dove serve, o è troppo lunga."""
        if required and not note.strip():
            raise ValueError(f"{self.name}: {answer!r} vuole un motivo")
        if len(note) > _NOTE_LENGTH:
            raise ValueError(f"{self.name}: il motivo ha al massimo {_NOTE_LENGTH} caratteri")
        return note.strip()

    async def _mark(self, path: str, uid: str, state: str, note: str) -> None:
        """Dà uno stato a una fattura. SABIS risponde sì con un corpo vuoto."""
        given = {"state": state, "date": european_clock(self._now(), 2).isoformat(timespec="milliseconds"),
                 **({"note": note} if note else {})}
        require_api(self.name, await self._call("POST", path, document=False, json={
            "items": [{"invoiceUID": uid, "dataStates": [given]}]}))


# ── leggere ────────────────────────────────────────────────────────────────


def _said(resp: Any) -> str:
    """I motivi di un rifiuto: per un codice noto in italiano, altrimenti il testo di SABIS."""
    told = [(identifier(one.get("code")), str(one["errorText"])) for one in resp.json()]
    return "; ".join(f"{_REASONS.get(code, text)} ({code})" if code else text for code, text in told)


def _day(when: datetime) -> date:
    """Il giorno di un istante, sull'orologio lituano."""
    return european_clock(when, 2).date()


def _uid(name: str, item: dict[str, Any]) -> str:
    found = identifier(item.get("invoiceUID"))
    if found is None:
        raise ProviderError(f"{name}: una fattura dell'elenco è senza identificativo (invoiceUID).", raw=_facts(item))
    return found


def _facts(item: dict[str, Any]) -> dict[str, Any]:
    """La risposta senza la fattura, che ha già il suo posto."""
    return {key: value for key, value in item.items() if key != "dataInvoice"}


def _states(item: dict[str, Any]) -> list[tuple[datetime | None, dict[str, Any]]]:
    listed = item.get("dataStates")
    return [(moment(one.get("date")), one) for one in listed if isinstance(one, dict)] if isinstance(
        listed, list) else []


def _state(item: dict[str, Any]) -> dict[str, Any]:
    """L'ultimo stato di una fattura. In che ordine sta la storia non è scritto: conta la data, e a pari data
    il posto."""
    states = _states(item)
    dated = [(at, one) for at, one in states if at is not None]
    return sorted(dated, key=lambda state: state[0])[-1][1] if dated else states[-1][1] if states else {}


def _presented_at(item: dict[str, Any]) -> datetime | None:
    """Quando è stata presentata, o ripresentata corretta."""
    return max((at for at, one in _states(item) if at is not None and one.get("state") == "PROVIDED"), default=None)


def _written(item: dict[str, Any]) -> Invoice | None:
    """La fattura di una voce, o ``None`` se l'XML non si legge."""
    content = document_bytes(read_path(item, "dataInvoice.eInvoice"))
    try:
        return parse_invoice(content) if content else None
    except (EInvoiceError, ValueError):
        return None


def _code_of(party: Party) -> str | None:
    """Il codice dell'azienda, con cui la conosce SABIS, o la sua partita IVA."""
    return party.registration_number or party.vat_number or party.tax_code or None


def _is(item: dict[str, Any], sale: Invoice) -> bool:
    """La fattura di quella voce è questa: numero, data e chi compra."""
    found = _written(item)
    if found is None or (found.number, found.date) != (sale.number, sale.date):
        return False
    known = ((found.buyer.registration_number, sale.buyer.registration_number),
             (found.buyer.vat_number, sale.buyer.vat_number))
    return next((theirs == ours for theirs, ours in known if theirs and ours), True)


def _doubts(sale: Invoice) -> Iterator[str]:
    if not any(reference.kind == "contract" for reference in sale.references):
        yield "manca il numero del contratto (DocumentReference di tipo contract; ŽODINĖ se è a voce)"
    for party, who in ((sale.seller, "chi emette"), (sale.buyer, "chi compra")):
        if not party.registration_number:
            yield f"{who} è senza codice (registration_number)"
    if sale.document_type.is_credit_note and not any(one.kind == "invoice" for one in sale.references):
        yield "la nota di credito non dice quale fattura corregge"
