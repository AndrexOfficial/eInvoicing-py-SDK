"""SABIS: la «Universali sąsaja» del settore pubblico lituano, coi suoi stati e i suoi codici.

Percorsi, campi, stati e codici d'errore sono quelli della specifica SABIS_TS_ISA-P17 (v7.00 e v7.01) e
della sua OpenAPI, lette il 2026-12-26 da https://sabis.nbfc.lt/universali-sasaja/. Con
``provider_limits`` valgono anche le pause fra due elenchi.

Una fattura che SABIS non accetta riceve subito un 400, e non resta registrata: così per le regole EN 16931,
per un numero già usato, per ``unknown_recipient``. I registri di SABIS qui non ci sono: un contratto che
manca, o la fattura che una nota di credito corregge, passano. Per vedere quei rifiuti si scrive il codice
nello scenario, ``rejected:SB103BR031012B``. ``rejected`` da solo è un ente che respinge la fattura
(``REJECTED``), come ``refused``; una consegna mancata in SABIS non esiste, e con ``not_delivered`` la fattura
resta presentata.

Uno stato dato con ``/invoice-states`` a una fattura **inviata** la cambia: chi prova fa anche la parte
dell'ente, e può vedere il giro di una fattura da correggere. Nostri sono il corpo di un errore che non parla
della fattura e i testi di uno scarto.
"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

from ..._clock import european_clock
from ...errors import EInvoiceError
from ...models import Invoice
from ...parsing import parse_invoice
from ..arrivals import ARRIVAL_MARK, Arrivals, SimulatedArrival
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork, standard_of
from ..scenarios import Plan
from .base import Settings
from .fields import Route
from .hub import HubService
from .hub_access import _basic

__all__ = ["SabisService"]

_TOKEN_SECONDS, _TOO_SOON = 299, 459
_MAX_LINES, _NOTE_LENGTH = 300, 500
#: Passo della rete → stato della fattura. Gli altri non ne cambiano nessuno.
_STATES = {"C2": "PROVIDED", "IMR-AB": "CHECKED", "IMR-AP": "ACCEPTED", "IMR-RE": "REJECTED", "MLR-RE": "REJECTED",
           "IMR-PD": "PAYDED"}
_KNOWN = ("PROVIDED", "CHECKED", "APPROVED", "RETURNED_TO_SUPPLIER", "RETURNED_TO_BUYER", "REJECTED", "ACCEPTED",
          "PAYDED")
_EXPLAINED = ("RETURNED_TO_SUPPLIER", "RETURNED_TO_BUYER", "REJECTED")
#: Quanto passa fra due richieste dello stesso elenco, da qualunque lato lo si guardi.
_PAUSES = {"/invoices/changes": timedelta(minutes=10), "/invoice-states": timedelta(minutes=5)}
#: Il codice di un rifiuto chiesto con lo scenario ``rejected``, quando chi chiama non ne scrive uno.
_ON_REQUEST = "MOCK-REJECTED"

_ONE, _LIST, _LAST = Route("/invoices/{uid}"), Route("/invoices/changes"), Route("/invoice-states")
_SEND, _WITHDRAW = Route("/invoices"), Route("/invoice-supplier-states")


class _Refused(Exception):
    """Un no di SABIS: ``(codice, testo)`` di ogni errore; il codice può mancare."""

    def __init__(self, *errors: tuple[str, str], status: int = 400) -> None:
        super().__init__(errors)
        self.errors, self.status = errors, status


class SabisService(HubService):
    """L'accesso, l'invio, le correzioni, gli elenchi e gli stati."""

    operations = (*HubService.operations, "changes")  # type: ignore[assignment]

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._arrivals = Arrivals(settings, network)
        self._listed_at: dict[str, datetime] = {}

    def route(self, request: SimRequest) -> str | None:
        if request.method == "POST":
            return self.access.operation(request) or next((operation for operation, place in (
                ("send", _SEND), ("respond", _LAST), ("respond", _WITHDRAW)) if place.match(request) is not None), None)
        if request.method != "GET":
            return None
        if _LIST.match(request) is not None:
            return "lookup" if request.query.get("partyType") == "SUPPLIER" else "inbox"
        one = _ONE.match(request)
        if one is not None:
            return "file" if one["uid"].startswith(ARRIVAL_MARK) else "status"
        return "changes" if _LAST.match(request) is not None else None

    @property
    def arrivals(self) -> Arrivals:
        return self._arrivals

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if operation in self.open_operations:
            return self.access.error(status, message)
        if status == 401:
            self.access.expired = True
        return json_response([{"errorText": message}], status)

    def search(self, request: SimRequest) -> SimResponse:
        return self.answer(request, "lookup", Plan())

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("auth", "refresh"):
            return self._token(request)
        try:
            if operation == "send":
                return json_response({"invoiceUID": self._present(request.json_object(), plan)})
            if operation == "respond":
                return self._mark(request)
            if operation in ("status", "file"):
                return json_response(self._one((_ONE.match(request) or {}).get("uid", "")))
            return json_response(list(self._listed(request, whole=operation != "changes")))
        except _Refused as exc:
            return json_response([{**({"code": code} if code else {}), "errorText": text} for code, text in exc.errors],
                                 exc.status)

    def _token(self, request: SimRequest) -> SimResponse:
        """ID e codice di accesso in ``Basic``; un corpo non serve."""
        if not self.access._is_client(_basic(request) or ("", "")):
            return self.access.refused("invalid_client", "cliente sconosciuto, o codice di accesso sbagliato", 401)
        self.access.expired = False
        return json_response({"access_token": self.issue_token("access", _TOKEN_SECONDS), "token_type": "Bearer",
                              "expires_in": _TOKEN_SECONDS})

    # ── l'invio ───────────────────────────────────────────────────────
    def _present(self, given: dict[str, Any], plan: Plan) -> str:
        """Registra una fattura, o la versione corretta di una restituita, e ne dà l'identificativo."""
        written, corrects = given.get("eInvoice"), str(given.get("invoiceUID") or "")
        content = written.encode("utf-8") if isinstance(written, str) else b""
        sale = _read(content)
        if sale is None or standard_of(content) != "ubl":
            raise _Refused(("", "content=eInvoice: serve una fattura Peppol BIS Billing 3.0"))
        if len(sale.lines) > _MAX_LINES:
            raise _Refused(("SB103BR031019B", f"Sąskaitoje nurodyta daugiau nei {_MAX_LINES} eilučių."))
        before = self._returned(corrects, sale) if corrects else None
        self._check_unique(sale, corrects)
        name = self.file_name(content)
        if before is None:
            document = self.remember(content, name, plan, standard="ubl", country="LT", b2g=True)
            self._check(document, sale)
            return document.key
        submission = self.network.submit(content, filename=name, plan=plan, standard="ubl", country="LT", b2g=True)
        self._check(SimulatedDocument(before.key, submission, plan), sale)
        # È sempre la stessa fattura: cambia il file, e la storia continua.
        before.notes = {"before": self._history(before)}
        before.submission, before.plan, before.pending_reads = submission, plan, plan.pending_reads
        return before.key

    def _returned(self, uid: str, sale: Invoice) -> SimulatedDocument:
        """La fattura che questa corregge. :raises _Refused: non c'è, o non aspetta una correzione."""
        found = self.find(uid)
        if found is None or _refused(found):
            raise _Refused(("SB103BR031036B", f"Sąskaitos su InvoiceUID = {uid} nėra SABIS sistemoje."))
        if self._history(found)[-1]["state"] != "RETURNED_TO_SUPPLIER":
            raise _Refused(("SB103BR031093B", f'Sąskaitos su InvoiceUID = {uid} būsena nėra "Grąžinta tikslinimui" '
                                              "(RETURNED_TO_SUPPLIER), todėl negali būti patikslinta."))
        first = _read(found.content)
        if first is not None and first.document_type.is_credit_note != sale.document_type.is_credit_note:
            raise _Refused(("SB103BR031100B", "Negali būti tikslinant pateikiama sąskaita, nes pradinės sąskaitos "
                                              "požymis skiriasi nuo naujo nurodyto požymio."))
        return found

    def _check_unique(self, sale: Invoice, corrects: str) -> None:
        """Un numero vale una volta l'anno per chi emette, se la prima fattura non è stata respinta."""
        for document in self.network.documents.values():
            other = None if _refused(document) or document.key == corrects else _read(document.content)
            if other is None or (other.number, other.date.year, _code(other, "seller")) != (
                    sale.number, sale.date.year, _code(sale, "seller")):
                continue
            state = self._history(document)[-1]["state"]
            if state == "REJECTED":
                continue
            if (other.date, _code(other, "buyer")) == (sale.date, _code(sale, "buyer")):
                raise _Refused(("SB103BR031035B", (
                    f"Sistemoje jau užregistruota sąskaita su numeriu „{sale.number}“, išrašymo data „{sale.date}“, "
                    f"tiekėjo kodu „{_code(sale, 'seller')}“ ir pirkėjo kodu „{_code(sale, 'buyer')}“, bet jos būsena "
                    f"yra „{state}“ ir jos duomenų negalima keisti.")))
            raise _Refused(("SB103BR031008B", f"Tais pačiais metais jau yra išrašyta sąskaita Nr. {sale.number}."))

    @staticmethod
    def _check(document: SimulatedDocument, sale: Invoice) -> None:
        """:raises _Refused: chi compra non c'è, o la fattura non rispetta una regola. Non resta registrata."""
        submission = document.submission
        errors = [(one.code, one.message) if one.code.startswith("SB") else (
            "", f"content=[{one.code}]-{one.message}") for one in submission.blocking if one.code != _ON_REQUEST]
        if submission.scenario == "unknown_recipient":
            errors = [("SB103BR031009B", "Sistemoje nėra užregistruotas pirkėjas su sąskaitoje nurodytu kodu "
                                         f'"{_code(sale, "buyer")}"')]
        if errors and document.rejected:
            document.notes["refused"] = True
            raise _Refused(*errors)

    # ── la storia di una fattura ──────────────────────────────────────
    def _state(self, state: str, at: datetime, note: str = "") -> dict[str, Any]:
        """Uno stato, con l'ora scritta come nell'esempio della specifica."""
        return {"date": european_clock(at, 2).isoformat(timespec="microseconds"), "state": state,
                **({"note": note} if note else {}), "system": "SABIS"}

    def _history(self, document: SimulatedDocument, *, read: bool = False) -> list[dict[str, Any]]:
        """Gli stati di una fattura inviata: quelli della rete, poi quelli dati a mano."""
        told = list(document.notes.get("before") or ())
        for event in (self.network.read if read else self.network.events)(document):
            if event.key in _STATES:
                word = _STATES[event.key]
                told.append(self._state(word, event.at, event.message if word == "REJECTED" else ""))
        return told + list(document.notes.get("marked") or ())

    def _arrival(self, uid: str) -> SimulatedArrival | None:
        return self.arrivals.find(uid) if uid.startswith(ARRIVAL_MARK) else None

    def _past(self, arrival: SimulatedArrival) -> list[dict[str, Any]]:
        """Gli stati di una fattura ricevuta: presentata, poi ciò che ha detto chi la riceve."""
        return [self._state("PROVIDED", arrival.at), *(
            self._state(one["word"], datetime.fromisoformat(one["at"]), one.get("reason", ""))
            for one in arrival.responses)]

    def _mark(self, request: SimRequest) -> SimResponse:
        """``/invoice-states`` per chi compra, ``/invoice-supplier-states`` per chi emette."""
        items, withdrawn = request.json_object().get("items"), _WITHDRAW.match(request) is not None
        if not isinstance(items, list) or not items:
            raise _Refused(("", "items: size must be between 1 and 2147483647"))
        marks = [(str(item.get("invoiceUID") or ""), _checked(state, ("REJECTED",) if withdrawn else _KNOWN))
                 for item in items for state in item.get("dataStates") or [{}]]
        for uid, (word, note) in marks:
            arrival, document = None if withdrawn else self._arrival(uid), self.find(uid)
            if arrival is not None:
                arrival.responses.append({"word": word, "at": self.network.now().isoformat(),
                                          **({"reason": note} if note else {})})
            elif document is not None and not _refused(document):
                document.notes.setdefault("marked", []).append(self._state(word, self.network.now(), note))
            else:
                raise _Refused(("", f"Sąskaitos su InvoiceUID = {uid} nėra SABIS sistemoje."))
        return SimResponse(200)

    # ── gli elenchi ───────────────────────────────────────────────────
    def _one(self, uid: str) -> dict[str, Any]:
        arrival = self._arrival(uid)
        if arrival is not None:
            return _data(uid, arrival.content, self._past(arrival))
        document = self.find(uid)
        if document is None or _refused(document):
            raise _Refused(("", f"Sąskaitos su InvoiceUID = {uid} nėra SABIS sistemoje."))
        return _data(uid, document.content, self._history(document, read=True))

    def _all(self, side: str, *, read: bool) -> Iterator[tuple[str, bytes, list[dict[str, Any]]]]:
        """Le fatture dell'organizzazione: identificativo, file, storia."""
        if side != "SUPPLIER":
            for arrival in self.arrivals:
                yield arrival.key, arrival.content, self._past(arrival)
        if side != "BUYER":
            for document in self.network.documents.values():
                if not _refused(document):
                    yield document.key, document.content, self._history(document, read=read)

    def _listed(self, request: SimRequest, *, whole: bool) -> Iterator[dict[str, Any]]:
        """Le fatture (``whole``), o solo i loro stati, che ne hanno preso uno da quel giorno."""
        self._pause("/invoices/changes" if whole else "/invoice-states")
        asked = request.query
        try:
            since = date.fromisoformat(asked.get("date", ""))
        except ValueError:
            raise _Refused(("", "date: must not be null")) from None
        state, last = asked.get("state"), asked.get("lastState") == "true"
        for uid, content, history in self._all(asked.get("partyType", ""), read=not whole):
            fresh = [one for one in history if date.fromisoformat(one["date"][:10]) >= since
                     and state in (None, one["state"])]
            if not fresh or (last and state != history[-1]["state"]):
                continue
            yield _data(uid, content, history) if whole else {"dataStates": fresh, "invoiceUID": uid}

    def _pause(self, method: str) -> None:
        """:raises _Refused: con ``provider_limits``, l'elenco si chiede prima che sia passata la sua pausa."""
        now, last = self.network.now(), self._listed_at.get(method)
        if self.settings.provider_limits and last is not None and now - last < _PAUSES[method]:
            raise _Refused(("", "Too Many Requests"), status=_TOO_SOON)
        self._listed_at[method] = now


def _refused(document: SimulatedDocument) -> bool:
    """SABIS non l'ha registrata: a chi l'ha mandata è arrivato un 400."""
    return bool(document.notes.get("refused"))


def _data(uid: str, content: bytes, history: list[dict[str, Any]]) -> dict[str, Any]:
    return {"dataInvoice": {"eInvoice": content.decode("utf-8", "replace"), "invoiceUID": uid},
            "dataStates": history, "invoiceUID": uid}


def _checked(state: Any, allowed: tuple[str, ...]) -> tuple[str, str]:
    """Lo stato e la nota. :raises _Refused: uno stato non ammesso, senza data o senza la nota che vuole."""
    given = state if isinstance(state, dict) else {}
    word, note = str(given.get("state") or ""), str(given.get("note") or "")
    try:
        dated = datetime.fromisoformat(str(given.get("date") or "")).tzinfo is not None
    except ValueError:
        dated = False
    if word not in allowed or not dated:
        raise _Refused(("", "dataStates: state e date sono obbligatori, con uno stato ammesso e una data col fuso"))
    if len(note) > _NOTE_LENGTH or (word in _EXPLAINED and not note.strip()):
        raise _Refused(("", f"note: obbligatoria con lo stato {word}, al massimo {_NOTE_LENGTH} caratteri"))
    return word, note


def _read(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None


def _code(sale: Invoice, side: str) -> str:
    """Il codice di un'azienda (``PartyLegalEntity/CompanyID``), o la sua partita IVA."""
    party = sale.seller if side == "seller" else sale.buyer
    return party.registration_number or party.normalized_vat() or party.tax_code or ""
