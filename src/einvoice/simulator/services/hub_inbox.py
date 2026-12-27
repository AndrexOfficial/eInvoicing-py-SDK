"""Ciò che arriva a un hub, le prove di ciò che è partito, le risposte.

I percorsi e i nomi sono quelli delle forme che legge l'adattatore
(:class:`~einvoice.transport.presets.facts.InboxShape` e le altre due), del preset o di
chi porta le sue in ``extra``. Qui si leggono di nuovo, senza il suo codice.

Dove la forma non dice abbastanza la scelta è nostra: l'elenco è in JSON, il file dentro
un campo è in base64, una conferma riuscita è un 204.
"""
from __future__ import annotations

import base64
import io
import re
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import quote, urlencode

from ..._clock import european_clock
from ...signer import is_p7m
from ...transport.presets.facts import EvidenceShape, InboxShape, ResponseShape, shape_of
from ..arrivals import ARRIVAL_MARK, Arrivals, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument
from .base import Webhook
from .elements import fields_document
from .fields import Route, extract, put

if TYPE_CHECKING:
    from .hub import HubService

__all__ = ["HubInbox", "INBOX_OPERATIONS"]

_T = TypeVar("_T", InboxShape, EvidenceShape, ResponseShape)
#: Le operazioni che uno scenario può nominare dopo «@»: l'elenco, il file, la conferma,
#: le prove di un documento inviato, la risposta a uno ricevuto.
INBOX_OPERATIONS = ("inbox", "file", "confirm", "evidence", "respond")
#: Il segno di una pagina, e il parametro che lo porta in un indirizzo intero.
_PAGE_MARK, _PAGE_FIELD = f"{TEXT_MARK}PAGE-", "simulator_from"
#: L'identificativo di una prova, dove non è quello del documento (``via``).
_PROOF_MARK = f"{TEXT_MARK}EV-"
#: Come si legge una voce che l'elenco porta e che non è un documento ricevuto.
_OTHER = "SIM-OTHER"


class _Wrong(Exception):
    """La richiesta non segue la forma: con quale stato si rifiuta, e perché."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class HubInbox:
    """La parte di :class:`~.hub.HubService` che riceve e che risponde."""

    def __init__(self, service: HubService) -> None:
        self._service = service
        self._network = service.network
        self.inbox = self._shape("inbox", InboxShape)
        self.evidence = self._shape("evidence", EvidenceShape)
        self.responses = self._shape("responses", ResponseShape)
        #: Vuoto dove il fornitore non riceve.
        self.arrivals = Arrivals(service.settings, service.network) if self.inbox else None
        self.list_route = Route(self.inbox.path) if self.inbox else None
        self.file_route = Route(self.inbox.file_path) if self.inbox else None
        self.evidence_route = Route(self.evidence.path) if self.evidence else None
        self._confirm_route = Route(self.inbox.confirm_path) if self.inbox and self.inbox.confirm_path else None
        self._respond_route = Route(self.responses.path) if self.responses else None

    def _shape(self, knob: str, kind: type[_T]) -> _T | None:
        """La forma di chi chiama, o quella del preset."""
        settings = self._service.settings
        return shape_of(knob, kind, settings.preset, settings.extra)

    def routes(self) -> list[Route | None]:
        return [self.list_route, self.file_route, self.evidence_route, self._confirm_route, self._respond_route]

    # ── a che cosa serve una richiesta ────────────────────────────────
    def writing(self, request: SimRequest) -> list[tuple[str, Route]]:
        """Le operazioni che scrivono e che stanno a questo indirizzo."""
        found: list[tuple[str, Route]] = []
        if self.inbox and self._confirm_route and request.method == self.inbox.confirm_method:
            found.append(("confirm", self._confirm_route))
        if self.responses and self._respond_route and request.method == self.responses.method:
            found.append(("respond", self._respond_route))
        found = [(name, route) for name, route in found if route.match(request) is not None]
        if len(found) == 2 and found[0][1].precision(request) == found[1][1].precision(request):
            # Lo stesso indirizzo: decide il corpo.
            confirming = self.inbox is not None and _said(self.inbox.confirm_body, request) is not None
            return found[:1] if confirming else found[1:]
        return found

    def answer(self, request: SimRequest, operation: str) -> SimResponse:
        """La risposta a una delle :data:`INBOX_OPERATIONS`."""
        reply = {"inbox": self._listing, "file": self._file, "confirm": self._confirm, "evidence": self._proofs,
                 "respond": self._respond}[operation]
        try:
            return reply(request)
        except _Wrong as exc:
            return self._service.error(exc.status, str(exc), operation=operation)

    # ── l'elenco ──────────────────────────────────────────────────────
    def _listing(self, request: SimRequest) -> SimResponse:
        """Una pagina dell'elenco dei documenti ricevuti."""
        shape, route, arrivals = self.inbox, self.list_route, self.arrivals
        assert shape is not None and route is not None and arrivals is not None
        asked = route.match(request) or {}
        start = self._start(shape, asked)
        found = [arrival for arrival in arrivals.all() if arrival.at >= start
                 and not (shape.queue and arrival.confirmed)]
        entries = [self._entry(shape, arrival) for arrival in found]
        if shape.only:  # l'elenco porta anche altro: i documenti inviati
            entries += [_fixed(put({}, shape.id_field, document.key), dict.fromkeys(shape.only, _OTHER))
                        for document in self._network.documents.values()]
        size, first = self._page(shape, asked, request)
        page, more = entries[first:first + size], first + size < len(entries)
        if not page and shape.empty_when:
            return json_response(_fixed({}, shape.empty_when))
        if not shape.items and not (shape.next_field or shape.more_field):
            return json_response(page)
        answer = put({}, shape.items or "data", page)
        if shape.more_field:
            put(answer, shape.more_field, more)
        if shape.next_field:
            put(answer, shape.next_field, self._mark(shape, request, first + size) if more else None)
        return json_response(answer)

    def _start(self, shape: InboxShape, asked: Mapping[str, str]) -> datetime:
        """Da quando si guarda. :raises _Wrong: un istante che non si legge, o troppo lontano."""
        now = self._network.now()
        start: datetime | None = None
        try:
            for name, text in asked.items():
                if not text or not name.startswith(("since", "until", "days")):
                    continue
                read = _when(name, text, shape.time_format, now)
                if not name.startswith("until"):
                    start = read
                elif read > now + timedelta(days=1):
                    raise _Wrong(400, f"{name}: è nel futuro")
        except ValueError as exc:
            raise _Wrong(400, f"periodo non valido: {exc}") from exc
        if start is None and shape.default_days:
            raise _Wrong(400, "manca il periodo da cui partire")
        if start is not None and shape.max_days and start < now - timedelta(days=shape.max_days + 1):
            raise _Wrong(400, f"si va indietro al massimo di {shape.max_days} giorni")
        return start if start is not None else datetime.min.replace(tzinfo=UTC)

    @staticmethod
    def _page(shape: InboxShape, asked: Mapping[str, str], request: SimRequest) -> tuple[int, int]:
        """Quante voci e a partire da quale."""
        try:
            size = int(asked.get("limit") or shape.page_size)
            if not 1 <= size <= shape.page_size:
                raise _Wrong(400, f"una pagina ha da 1 a {shape.page_size} voci, non {size}")
            if "{page}" in shape.path:
                first = (int(asked.get("page") or shape.first_page) - shape.first_page) * size
            elif "{offset}" in shape.path:
                first = int(asked.get("offset") or 0)
            else:
                mark = asked.get("cursor") or request.query.get(_PAGE_FIELD, "")
                first = int(mark.removeprefix(_PAGE_MARK) or 0)
        except ValueError as exc:
            raise _Wrong(400, f"pagina non valida: {exc}") from exc
        if first < 0:
            raise _Wrong(400, "pagina non valida")
        return size, first

    @staticmethod
    def _mark(shape: InboxShape, request: SimRequest, first: int) -> str:
        """Il segno della pagina seguente, o il suo indirizzo intero."""
        if "{cursor}" in shape.path:
            return f"{_PAGE_MARK}{first}"
        query = {**request.query, _PAGE_FIELD: f"{_PAGE_MARK}{first}"}
        return f"https://{request.host}{request.path}?{urlencode(query, quote_via=quote)}"

    @staticmethod
    def _entry(shape: InboxShape, arrival: SimulatedArrival) -> dict[str, Any]:
        """Un documento ricevuto come lo racconta l'elenco."""
        facts = arrival.facts()
        told = {shape.filename_field: arrival.filename, shape.at_field: _written_at(shape, arrival.at),
                shape.sender_field: facts.get("sender"), shape.number_field: facts.get("number"),
                shape.date_field: facts.get("date"), shape.sdi_id_field: arrival.sdi_id or None,
                shape.confirmed_field: arrival.confirmed}
        entry = _fixed(put({}, shape.id_field, arrival.key), shape.only)
        for path, value in told.items():
            if path:
                put(entry, path, value)
        return entry

    # ── un documento ──────────────────────────────────────────────────
    def _arrival(self, key: str) -> SimulatedArrival:
        found = self.arrivals.find(key) if self.arrivals else None
        if found is None:
            raise _Wrong(404, "Documento non trovato")
        return found

    def _file(self, request: SimRequest) -> SimResponse:
        shape, route = self.inbox, self.file_route
        assert shape is not None and route is not None
        _accepted(request, shape.file_accept)
        arrival = self._arrival((route.match(request) or {}).get("id", ""))
        arrival.confirmed = arrival.confirmed or shape.marks_on_read
        content, name = arrival.content, arrival.filename
        if shape.zipped:
            content, name = _archive(arrival.key, content), f"{arrival.key}.zip"
        if not shape.file_field:
            return _download(content, name)
        entry = self._entry(shape, arrival)
        return json_response(put(entry, shape.file_field, base64.b64encode(content).decode("ascii")))

    def _confirm(self, request: SimRequest) -> SimResponse:
        shape, route = self.inbox, self._confirm_route
        assert shape is not None and route is not None
        said = _said(shape.confirm_body, request)
        if said is None:
            raise _Wrong(400, "il corpo della conferma non è quello dichiarato")
        self._arrival({**(route.match(request) or {}), **said}.get("id", "")).confirmed = True
        return SimResponse(204)

    # ── le prove di un documento inviato ──────────────────────────────
    def proof_key(self, document: SimulatedDocument) -> str | None:
        """L'identificativo della prova da scrivere nello stato, dove la forma lo vuole
        (``via``). ``None`` finché una prova non c'è."""
        shape = self.evidence
        if shape is None or not shape.via or not self._artifacts(shape, document):
            return None
        return f"{_PROOF_MARK}{document.key}"

    def _artifacts(self, shape: EvidenceShape, document: SimulatedDocument) -> list[tuple[str, bytes, datetime]]:
        """Nome, contenuto e istante delle prove emesse fin qui."""
        events = [event for event in self._network.events(document) if event.artifact is not None]
        if shape.kind == "original":  # il documento, come lo conserva l'autorità
            name = document.submission.filename
            return [(name, document.content, event.at) for event in events[-1:] if document.content]
        found = []
        for event in events:
            artifact = event.artifact
            assert artifact is not None  # filtrato sopra
            if artifact.content.lstrip().startswith(b"<"):
                found.append((artifact.name, artifact.content, event.at))
            else:  # il riepilogo di una rete di cui non riproduciamo il formato
                told = {"document": document.key, "step": event.key, "at": event.at.isoformat(),
                        "status": event.status, "message": event.message}
                found.append((f"{artifact.name.rpartition('.')[0]}.xml", fields_document(told).body, event.at))
        return found

    def _proofs(self, request: SimRequest) -> SimResponse:
        shape, route = self.evidence, self.evidence_route
        assert shape is not None and route is not None
        _accepted(request, shape.file_accept)
        key = (route.match(request) or {}).get("id", "")
        if shape.via:
            if not key.startswith(_PROOF_MARK):
                raise _Wrong(404, f"non è l'identificativo di una prova: sta in {shape.via}, nello stato")
            key = key.removeprefix(_PROOF_MARK)
        document = self._service.find(key)
        found = self._artifacts(shape, document) if document is not None else []
        if document is None or not found:
            raise _Wrong(404 if document is None else next(iter(shape.not_yet), 404), "Non c'è ancora una prova")
        if shape.zipped:
            found = [(f"{key}.zip", _archive(key, content), at) for _name, content, at in found]
        if not shape.file_field:
            name, content, _at = found[-1]
            return _download(content, name)
        entries = [self._proof(shape, *one) for one in found]
        return json_response(put({}, shape.items, entries) if shape.items else entries[-1])

    @staticmethod
    def _proof(shape: EvidenceShape, name: str, content: bytes, at: datetime) -> dict[str, Any]:
        entry = put({}, shape.file_field, base64.b64encode(content).decode("ascii"))
        for path, value in ((shape.filename_field, name), (shape.at_field, _written_at(shape, at))):
            if path:
                put(entry, path, value)
        return entry

    # ── le risposte ───────────────────────────────────────────────────
    def _respond(self, request: SimRequest) -> SimResponse:
        shape, route = self.responses, self._respond_route
        assert shape is not None and route is not None
        said = _said(shape.body, request)
        if said is None:
            raise _Wrong(400, "il corpo della risposta non è quello dichiarato")
        told = {**(route.match(request) or {}), **said}
        # Una parola scritta nel corpo com'è, senza segnaposto, è l'unica che c'è.
        word = told.get("word") or (next(iter(shape.words.values())) if len(shape.words) == 1 else "")
        meaning = next((ours for ours, theirs in shape.words.items() if theirs == word), None)
        if meaning is None:
            raise _Wrong(400, f"risposta «{word}» sconosciuta: {', '.join(shape.words.values())}")
        if meaning in shape.reason_for and not told.get("reason"):
            raise _Wrong(400, f"la risposta «{word}» vuole un motivo")
        kept = {name: value for name, value in told.items() if value and name not in ("id", "company_id")}
        self._answered(told.get("id", "")).append({**kept, "word": word})
        return self._service.written({}, 200)

    def _answered(self, key: str) -> list[dict[str, str]]:
        """Le risposte già date a un documento: chi vende dice di aver incassato di uno suo."""
        if self.arrivals and key.startswith(ARRIVAL_MARK):
            return self._arrival(key).responses
        document = self._service.find(key)
        if document is None:
            raise _Wrong(404, "Documento non trovato")
        given: list[dict[str, str]] = document.notes.setdefault("responses", [])
        return given

    # ── le notifiche ──────────────────────────────────────────────────
    def webhooks(self) -> list[Webhook]:
        """Le notifiche dei documenti arrivati, dove il fornitore ne manda."""
        shape = self.inbox
        if shape is None or self.arrivals is None or not shape.notification_match:
            return []
        told = []
        for arrival in self.arrivals.all():
            payload = put(_fixed({}, shape.notification_match), shape.notification_id_field, arrival.key)
            told.append(self._service.hook(arrival.key, "IN", arrival.at, payload))
        return told


# ── leggere ────────────────────────────────────────────────────────────


def _fixed(entry: dict[str, Any], fields: Mapping[str, str]) -> dict[str, Any]:
    for path, value in fields.items():
        put(entry, path, value)
    return entry


def _said(declared: Mapping[str, Any], request: SimRequest) -> dict[str, str] | None:
    """I valori dei segnaposto nel corpo; ``None`` se il corpo non è quello dichiarato."""
    return extract(dict(declared), request.json()) if declared else {}


def _when(name: str, text: str, written: str, now: datetime) -> datetime:
    """L'istante scritto in un parametro. :raises ValueError: non si legge."""
    if name == "days":
        return now - timedelta(days=int(text))
    if name.endswith("_ms"):
        return datetime.fromtimestamp(int(text) / 1000, UTC)
    read = datetime.strptime(text, written if name.endswith("_at") else "%Y-%m-%d")
    return read if read.tzinfo else read.replace(tzinfo=UTC)


def _written_at(shape: InboxShape | EvidenceShape, at: datetime) -> str:
    """Un istante come lo scrive questo fornitore."""
    local = at.astimezone(UTC) if shape.utc_offset is None else european_clock(at, shape.utc_offset)
    if shape.at_format:
        return local.strftime(shape.at_format)
    return local.isoformat() if shape.utc_offset is None else local.replace(tzinfo=None).isoformat()


def _accepted(request: SimRequest, accept: str) -> None:
    """:raises _Wrong: la richiesta non dice di volere il formato dichiarato."""
    if accept != "*/*" and accept.lower() not in request.header("Accept").lower():
        raise _Wrong(406, f"serve Accept: {accept}")


# ── scrivere ───────────────────────────────────────────────────────────


def _download(content: bytes, name: str) -> SimResponse:
    """Un file, col suo nome."""
    kind = ("application/zip" if content.startswith(b"PK") else
            "application/pkcs7-mime" if is_p7m(content) else "application/xml")
    plain = re.sub(r"[^\w.\-]", "_", name, flags=re.ASCII)
    return SimResponse(200, {"Content-Type": kind, "Content-Disposition": f'attachment; filename="{plain}"'},
                       content)


def _archive(key: str, content: bytes) -> bytes:
    """Il documento e il sigillo dell'autorità in un archivio. Il sigillo è finto e lo dice."""
    seal = fields_document({"document": key, "note": "Sigillo scritto dal simulatore di einvoice: non è una firma"})
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in ((f"{key}.xml", content), (f"semnatura_{key}.xml", seal.body)):
            archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), data)
    return packed.getvalue()
