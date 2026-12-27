"""Finago Apix: la firma nell'indirizzo, lo ZIP, le risposte in XML, ciò che arriva.

Le forme sono quelle del loro wiki, letto il 2026-12-26
(https://wiki.apix.fi/rest-api-for-external-usage): i parametri di ogni chiamata, la firma
SHA-256 dei loro valori, le risposte sempre con un 200, l'elenco del mese in corso e di quello
prima, lo scarico che risponde vuoto quando la firma non va bene.

Nostro è ciò che le pagine non dicono: una richiesta vale un quarto d'ora, un permesso negato ha
le prime due cifre dell'operazione, nell'archivio di ciò che arriva c'è solo l'XML. I dati
dell'azienda, che da loro ripetono anche il TransferKey, qui non lo portano.
"""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from xml.etree import ElementTree

from ..arrivals import Arrivals, SimulatedArrival
from ..model import SimRequest, SimResponse, text_response, xml_response
from ..network import SimulatedNetwork
from ..scenarios import Plan
from .base import Settings
from .hub import HubService

__all__ = ["ApixService"]

_OPERATIONS = {("PUT", "invoices"): "send", ("GET", "getcompanyinfo"): "access",
               ("GET", "list2"): "inbox", ("GET", "download"): "file"}
#: I parametri che si firmano, nell'ordine. ``markreceived`` è facoltativo.
_SIGNED = {"send": ("soft", "ver", "TraID", "t"), "access": ("TraID", "t"), "inbox": ("TraID", "t"),
           "file": ("markreceived", "SID", "t"), "confirm": ("markreceived", "SID", "t")}
#: Le prime due cifre di ``StatusCode``, dagli esempi del wiki: 1000, 5000, 2700.
_SYSTEM = {"send": "10", "access": "50", "inbox": "27"}
_WRONG, _DENIED, _MISFORMED = "01", "04", "12"
#: Il file non passa i controlli: è l'esempio di rifiuto della pagina.
_INVALID = "4701"
_DIGEST = re.compile(r"SHA-256:[0-9a-f]{64}")
_RECENT = timedelta(minutes=15)
_LISTED = 500
_Values = Mapping[str, object]


class ApixService(HubService):
    """L'API e il terminale: qui rispondono allo stesso filo."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._arrivals = Arrivals(settings, network)

    @property
    def arrivals(self) -> Arrivals:
        return self._arrivals

    def route(self, request: SimRequest) -> str | None:
        found = _OPERATIONS.get((request.method, request.segments[-1] if request.segments else ""))
        return "confirm" if found == "file" and request.query.get("markreceived") == "yes" else found

    # ── la firma ──────────────────────────────────────────────────────
    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        missing = [name for name in (*_SIGNED[operation], "d") if not request.query.get(name)]
        if missing and missing != ["markreceived"]:
            return self._no(operation, _MISFORMED, f"Missing parameter: {', '.join(missing)}")
        return super().respond(request, operation, plan)

    def authorized(self, request: SimRequest) -> bool:
        """La firma torna, l'istante è di adesso e chi chiama è chi dice."""
        query, operation = request.query, self.route(request) or ""
        try:
            at = datetime.strptime(query["t"], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            return False
        if len(query["t"]) != 14 or abs(self.network.now() - at) > _RECENT:
            return False
        if "TraID" in _SIGNED[operation] and not self.accepts("username", query["TraID"]):
            return False
        key = self._key_for(query)
        if key is None:
            return _DIGEST.fullmatch(query["d"]) is not None
        signed = "+".join([*(query[name] for name in _SIGNED[operation] if name in query), key])
        return query["d"] == f"SHA-256:{hashlib.sha256(signed.encode('utf-8')).hexdigest()}"

    def _key_for(self, query: Mapping[str, str]) -> str | None:
        """La chiave della firma. ``None`` quando chi prova ne usa una sua e non l'ha dichiarata."""
        if "SID" in query:
            return _storage_key(query["SID"])
        declared = self.settings.credentials.get("password")
        if declared is not None:
            return str(declared)
        return "simulator" if query["TraID"] == "simulator" else None

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        """Un «no» dell'applicazione ha comunque un 200. Gli altri sono del protocollo."""
        if operation not in _SIGNED or status == 429 or status >= 500:
            return text_response(message, status, "text/plain; charset=utf-8")
        return self._no(operation, _DENIED if status in (401, 403) else _WRONG, message)

    @staticmethod
    def _no(operation: str, code: str, message: str) -> SimResponse:
        system = _SYSTEM.get(operation)
        return SimResponse(200) if system is None else _written("ERR", system + code, message)

    def account(self, request: SimRequest) -> SimResponse:
        return _written("OK", "5000", "OK", [{
            "UniqueID": "SIM-COMPANY", "TransferId": request.query["TraID"], "y-tunnus": "1234567-8",
            "Name": "Azienda d'esempio", "Language": "fi_FI", "Saldo": "250"}])

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "send":
            return self._upload(request, plan)
        return self._incoming() if operation == "inbox" else self._stored(request)

    # ── l'invio ───────────────────────────────────────────────────────
    def _upload(self, request: SimRequest, plan: Plan) -> SimResponse:
        if request.header("Content-Type") != "application/octet-stream":
            return self._no("send", _MISFORMED, "Content-Type must be application/octet-stream")
        files = _unpacked(request.body)
        documents = [(name, content) for name, content in files if name.lower().endswith(".xml")]
        if len(documents) != 1:
            return self._no("send", _WRONG, f"The ZIP must contain one datafile, found {len(documents)}")
        (name, content), preset = documents[0], self.settings.preset
        document = self.remember(content, name, plan, standard=preset.renderer if preset else "")
        why = self._not_sent(document)
        if why:
            return _written("ERR", _INVALID, f"Error: The invoice datafile fails validation. Reason: {why}",
                            [{"Saldo": "250", "CostInCredits": "0"}])
        number, _day = document.number_and_date()
        return _written("OK", "1000", "OK", [
            {"BatchID": document.key, "Saldo": "250", "CostInCredits": "1", "NetworkedInvoices": "1", "Letters": "0",
             "LetterPages": "0", "AcceptedDocument": "1"},
            {"AcceptedDocumentID": number, "ValidateText": f"Document InvoiceID {number} OK"}])

    # ── ciò che arriva ────────────────────────────────────────────────
    def _incoming(self) -> SimResponse:
        """Il mese in corso e quello prima. Oltre il massimo restano fuori per primi i già presi."""
        month = self.network.now().date().replace(day=1)
        first = (month - timedelta(days=1)).replace(day=1)
        found = [arrival for arrival in self._arrivals.all() if arrival.at.date() >= first]
        kept = sorted(found, key=lambda one: one.confirmed)[:_LISTED] if len(found) > _LISTED else found
        return _written("OK", "2700", "", [self._listed(arrival) for arrival in kept])

    @staticmethod
    def _listed(arrival: SimulatedArrival) -> _Values:
        facts = arrival.facts()
        return {
            "DocumentID": facts.get("number"), "SenderVAT": facts.get("sender"),
            "DocumentDate": str(facts.get("date") or "").replace("-", ""),
            "TransferStatus": "RETRIEVED" if arrival.confirmed else "NEW", "DocumentName": arrival.filename,
            "CreatedDate": f"{arrival.at:%Y%m%d}", "Currency": "EUR", "StorageKey": _storage_key(arrival.key),
            "StorageID": arrival.key, "StorageStatus": "RECEIVED" if arrival.confirmed else "UNRECEIVED",
            "DocumentOrigin": "eInvoice"}

    def _stored(self, request: SimRequest) -> SimResponse:
        """L'archivio di un documento. Chi non dice ``markreceived=no`` lo segna come preso."""
        arrival = self._arrivals.find(request.query["SID"])
        if arrival is None:
            return SimResponse(200)
        arrival.confirmed = arrival.confirmed or request.query.get("markreceived") != "no"
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(zipfile.ZipInfo(arrival.filename), arrival.content)
        return SimResponse(200, {"Content-Type": "application/octet-stream"}, packed.getvalue())


def _storage_key(storage: str) -> str:
    """La chiave di dodici cifre di un documento, uguale in ogni processo."""
    return str(int(hashlib.sha256(storage.encode("utf-8")).hexdigest(), 16) % 10 ** 12).zfill(12)


def _unpacked(body: bytes) -> list[tuple[str, bytes]]:
    """I file di uno ZIP; vuoto se non lo è."""
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            return [(name, archive.read(name)) for name in archive.namelist()]
    except (zipfile.BadZipFile, ValueError):
        return []


def _written(status: str, code: str, text: str, groups: Iterable[_Values] = ()) -> SimResponse:
    """Una risposta come la scrive Apix. Un valore vuoto non si scrive."""
    root = ElementTree.Element("Response", version="1.0")
    ElementTree.SubElement(root, "Status").text = status
    ElementTree.SubElement(root, "StatusCode").text = code
    if text:
        ElementTree.SubElement(root, "FreeText", language="en").text = text
    content = ElementTree.SubElement(root, "Content")
    for group in groups:
        within = ElementTree.SubElement(content, "Group")
        for name, value in group.items():
            if value:
                ElementTree.SubElement(within, "Value", type=name).text = str(value)
    return xml_response(ElementTree.tostring(root, encoding="utf-8", xml_declaration=True))
