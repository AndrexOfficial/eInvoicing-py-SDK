"""Fattura per tutti: chiave e password nel percorso, un ``errorCode`` in ogni risposta.

Le forme sono quelle della «Documentazione API di fatturapertutti V1.3.20»
(https://fatturapertutti.it/Portals/1/Demo%20api%20fxt%20V1_3_21.html), letta il 2026-12-26: le tre
chiamate, i loro campi, i limiti di un file e di un elenco, i codici d'errore.

Sono nostri, perché la pagina non li dice: la risposta a un invio riuscito (``errorCode`` ed
``errorMessage``, come le altre), lo stato HTTP di un errore (200, tranne per chi non arriva all'API),
l'ora italiana. L'elenco degli stati finisce con «ecc..»: di una mancata consegna e del rifiuto di
una PA la pagina non dà la parola, e qui lo stato resta vuoto.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import unquote

from ..._clock import european_clock
from ...mock.model import MockEvent
from ...signer import is_p7m
from ...transport.base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
)
from ..arrivals import Arrivals, SimulatedArrival
from ..model import SimRequest, SimResponse, decode_base64, json_response
from ..network import SimulatedDocument, SimulatedNetwork, is_customer_refusal, standard_of
from ..scenarios import Plan
from .base import Settings
from .hub import HubService

__all__ = ["FatturaPerTuttiService"]

_PATH = re.compile(r"/(?P<what>upload|statodocumento|listadocumenti)/(?P<key>[^/]*)/(?P<password>[^/]*)"
                   r"(?:/(?P<process>[^/]*))?$")
_DATA = "data:text/xml;base64,"
_BODY = re.compile(rb"<(?:[\w.\-]+:)?FatturaElettronicaBody[\s>/]")
_WHEN = "%Y-%m-%dT%H:%M:%S"
_ITALY = 1
_MAX_FILE, _MOST, _LONGEST = 5 * 1024 * 1024, 5000, timedelta(days=366)
#: Il codice di ciò che ferma una richiesta prima che si guardi che cosa chiede.
_STOPPED = {401: (-5, "Accesso negato!"), 403: (-34, "Funzione non attiva!"),
            429: (-1, "Accesso negato! Sono stati eseguiti troppi accessi!")}
_MAINTENANCE = (-3, "Server in manutenzione!")
_WORDS = {STATUS_SUBMITTED: "firmato", STATUS_PENDING: "firmato", STATUS_DELIVERED: "consegnato",
          STATUS_ACCEPTED: "accettato", STATUS_REJECTED: "scartato"}


def _italian(at: datetime) -> str:
    return european_clock(at, _ITALY).strftime(_WHEN)


def _word(event: MockEvent) -> str:
    """Lo stato di un documento dopo questo passo della rete; vuoto dove la pagina non dà una parola."""
    if event.key == "DT":
        return "decorrenza termine"
    return "" if is_customer_refusal(event) else _WORDS.get(event.status, "")


class FatturaPerTuttiService(HubService):
    """L'invio, lo stato di una fattura per data e numero, l'elenco dei due cicli."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._purchases = Arrivals(settings, network, lambda key, _content, at: f"{_italian(at)}/{key}")

    # ── indirizzi e credenziali ───────────────────────────────────────
    def route(self, request: SimRequest) -> str | None:
        found = _PATH.search(request.path)
        if found is None or request.method != "POST" or (found["what"] == "upload") != (found["process"] is not None):
            return None
        if found["what"] != "listadocumenti":
            return "send" if found["what"] == "upload" else "status"
        sent = request.json_object()
        if sent.get("ciclo") == "V":
            return "evidence" if sent.get("fileXml") else "access"
        return "file" if sent.get("fileXml") else "inbox"

    def authorized(self, request: SimRequest) -> bool:
        key, password = self.private_parts(request)
        return self.accepts("api_key", key) and self.accepts("password", password)

    def private_parts(self, request: SimRequest) -> tuple[str, ...]:
        found = _PATH.search(request.path)
        return (unquote(found["key"]), unquote(found["password"])) if found else ()

    def shown(self, request: SimRequest) -> SimRequest:
        """La richiesta come la tiene il registro: nel percorso, le parole della pagina."""
        found = _PATH.search(request.path)
        if found is None:
            return request
        path = f"{request.path[:found.start('key')]}{{apiKey}}/{{password}}{request.path[found.end('password'):]}"
        return replace(request, path=path)

    @property
    def arrivals(self) -> Arrivals:
        return self._purchases

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if status == 404:
            return json_response({"message": message}, status)
        code, said = _STOPPED.get(status) or (_MAINTENANCE if status >= 500 else (-2, message))
        return self._no(code, said, status if status == 429 or status >= 500 else 200)

    @staticmethod
    def _no(code: int, said: str, status: int = 200) -> SimResponse:
        return json_response({"errorCode": code, "errorMessage": said}, status)

    @staticmethod
    def _yes(**fields: Any) -> SimResponse:
        return json_response({"errorCode": 0, "errorMessage": "", **fields})

    def account(self, request: SimRequest) -> SimResponse:
        return self._listed(request.json_object())

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if not request.header("Content-Type").lower().startswith("application/json"):
            return self._no(-2, "La richiesta va codificata in formato JSON")
        if operation == "send":
            return self._upload(request, plan)
        sent = request.json_object()
        return self._state(sent) if operation == "status" else self._listed(sent)

    # ── l'invio ───────────────────────────────────────────────────────
    def _upload(self, request: SimRequest, plan: Plan) -> SimResponse:
        sent, found = request.json_object(), _PATH.search(request.path)
        if found is None or found["process"] != "2":  # 0 e 1 lasciano il documento fermo nella console
            return self._no(-25, "Tipo processo non valido! Il simulatore conosce solo il 2")
        name, file = str(sent.get("fileName") or ""), str(sent.get("fileXml") or "")
        content = decode_base64(file[len(_DATA):]) if file.startswith(_DATA) else None
        if not name:
            return self._no(-2, "fileName obbligatorio")
        if not content or is_p7m(content) or standard_of(content) != "fatturapa" or len(_BODY.findall(content)) != 1:
            return self._no(-15, "Tipo file errato!")
        if len(content) > _MAX_FILE:
            return self._no(-16, "La dimensione del file eccede il massimo consentito!")
        submission = self.network.submit(content, filename=name, plan=plan, standard="fatturapa")
        number, day = SimulatedDocument("", submission).number_and_date()
        if any(not document.rejected for document in self._sales(day, number)):
            return self._no(-2, "Il documento è già presente e non può più essere modificato")
        self.network.remember(f"{day}/{number}", submission, plan, code=self.network.ids.text())
        return self._yes()

    def _sales(self, day: str, number: str) -> list[SimulatedDocument]:
        """Le fatture inviate con quella data e quel numero: più d'una, dopo uno scarto."""
        return [document for document in self.network.documents.values() if document.key == f"{day}/{number}"]

    # ── lo stato ──────────────────────────────────────────────────────
    def _state(self, sent: dict[str, Any]) -> SimResponse:
        day, number = str(sent.get("data") or ""), str(sent.get("numero") or "")
        if set(sent) != {"data", "numero"} or not re.fullmatch(r"\d{4}-\d\d-\d\d", day) or not number:
            return self._no(-2, "Il simulatore conosce solo la domanda con data e numero")
        told = [self._state_of(document) for document in self._sales(day, number)]
        if not told:
            return self._no(-28, "Nessun documento trovato con i parametri indicati!")
        return self._yes(count=len(told), statoDoc=told)

    def _state_of(self, document: SimulatedDocument) -> dict[str, Any]:
        event = self.network.read(document)[-1]
        day, _, number = document.key.partition("/")
        return {"id": document.notes["code"], "data": day, "numero": number, "stato": _word(event),
                "dataStato": _italian(event.at), "identificativoSdi": document.network_id,
                "note": event.message if event.status in (STATUS_REJECTED, STATUS_NOT_DELIVERED) else ""}

    # ── l'elenco ──────────────────────────────────────────────────────
    def _listed(self, sent: dict[str, Any]) -> SimResponse:
        wrong = _wrong_question(sent)
        if wrong:
            return self._no(-2, wrong)
        first, last = str(sent.get("dataDal") or "0"), str(sent.get("dataAl") or "9")
        backwards, mark = sent.get("ordineDocumenti") == 1, str(sent.get("dataCreazione") or "")
        number = str(sent.get("numero") or "")
        found = sorted((item for item in self._items(sent) if first[:10] <= item["dataDocumento"] <= last[:10]
                        and number in ("", item["numeroDocumento"])),
                       key=lambda item: str(item["dataCreazione"]), reverse=backwards)
        if mark:
            found = [item for item in found
                     if (item["dataCreazione"] <= mark if backwards else item["dataCreazione"] >= mark)]
        found = found[:min(int(sent.get("totaleDocumenti") or _MOST), _MOST)]
        if not found:
            return self._no(-28, "Nessun documento trovato con i parametri indicati!")
        return self._yes(totaleDocumenti=len(found), dimensioneFiles=sum(one["dimensioneFileXml"] for one in found),
                         documento=found, dataCreazione=found[-1]["dataCreazione"])

    def _items(self, sent: dict[str, Any]) -> Iterator[dict[str, Any]]:
        if sent["ciclo"] == "A":
            for arrival in self._purchases.all():
                yield {**self._bought(arrival), **_file(sent, arrival.filename, arrival.content)}
            return
        for document in self.network.documents.values():
            told, created = self._state_of(document), _italian(document.submission.submitted_at)
            yield {"tipo": "TD01", "tipoDocumento": "Fattura", "dataDocumento": told["data"],
                   "numeroDocumento": told["numero"], **told, "code": told["id"], "dataCreazione": created,
                   **_file(sent, document.submission.filename, document.content)}

    @staticmethod
    def _bought(arrival: SimulatedArrival) -> dict[str, Any]:
        """Una fattura d'acquisto. Quale stato abbia la pagina non lo dice."""
        facts, (created, _, code) = arrival.facts(), arrival.key.partition("/")
        seller = arrival.invoice.seller.name if arrival.invoice else ""
        return {"tipo": "TD01", "tipoDocumento": "Fattura", "data": created[:10], "numero": code[-4:],
                "dataDocumento": facts.get("date") or created[:10], "numeroDocumento": facts.get("number") or "",
                "partitaIva": facts.get("sender") or "", "soggetto": seller, "stato": "", "dataStato": created,
                "identificativoSdi": arrival.sdi_id, "note": "", "code": code, "dataCreazione": created}


def _file(sent: dict[str, Any], name: str, content: bytes) -> dict[str, Any]:
    written = base64.b64encode(content).decode("ascii") if sent.get("base64") else content.decode("utf-8", "replace")
    return {"nomeFileXml": name, "dimensioneFileXml": len(content), "fileXml": written if sent.get("fileXml") else ""}


def _wrong_question(sent: dict[str, Any]) -> str:
    """Ciò che non va nella domanda, o niente."""
    if sent.get("ciclo") not in ("A", "V"):
        return "ciclo obbligatorio: A o V"
    if ("dataDal" in sent) != ("dataAl" in sent):
        return "dataDal e dataAl vanno insieme"
    times: dict[str, datetime] = {}
    for name in ("dataDal", "dataAl", "dataCreazione"):
        if name in sent:
            try:
                times[name] = datetime.strptime(str(sent[name]), _WHEN)
            except ValueError:
                return f"{name}: serve yyyy-MM-ddTHH:mm:ss"
    if "dataDal" in times and times["dataAl"] - times["dataDal"] > _LONGEST:
        return "Il periodo richiesto non può essere superiore a 12 mesi"
    return ""
