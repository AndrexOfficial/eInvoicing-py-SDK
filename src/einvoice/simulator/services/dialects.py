"""Come scrive le risposte ogni hub: i nomi dei campi e le parole degli stati.

La maggior parte delle piattaforme non pubblica il proprio contratto. Per loro
la forma è **nostra** e lo dichiara (:attr:`Dialect.source` vuoto): i campi che
l'adattatore cerca, coi nomi che il preset dichiara. Dove il contratto è
pubblico la forma è la loro, con la pagina e il giorno in cui è stata letta
(:data:`DIALECTS`).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ...mock.model import MockEvent
from ...transport.base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
)
from ..network import SimulatedDocument, is_customer_refusal

__all__ = ["Dialect", "DIALECTS", "dialect_for"]

#: Un passo di SdI → la parola dell'hub.
_SDI_WORDS = {"T0": "SENT", "PEND": "PROCESSING", "ERR": "ERROR", "NS": "NS", "RC": "RC", "RC2": "RC",
              "MC": "MC", "AT": "AT", "NE+": "EC01", "NE-": "EC02", "DT": "DT"}
#: Sulle altre reti la parola è quella dello stato.
_WORDS = {STATUS_SUBMITTED: "SENT", STATUS_PENDING: "PROCESSING", STATUS_DELIVERED: "DELIVERED",
          STATUS_ACCEPTED: "ACCEPTED", STATUS_REJECTED: "REJECTED", STATUS_ERROR: "ERROR",
          STATUS_NOT_DELIVERED: "NOT_DELIVERED"}
#: Un fornitore che elenca le sue parole ne ha una sola per più esiti: qui le più
#: vicine, in ordine. Se non c'è nemmeno quella, lo stato manca: Pagero segnala
#: solo le parti di un file che chiedono attenzione.
_NEAREST = {
    STATUS_SUBMITTED: (STATUS_PENDING,), STATUS_PENDING: (STATUS_SUBMITTED,),
    STATUS_DELIVERED: (STATUS_ACCEPTED, STATUS_SUBMITTED), STATUS_ACCEPTED: (STATUS_DELIVERED, STATUS_SUBMITTED),
    STATUS_REJECTED: (STATUS_ERROR, STATUS_NOT_DELIVERED), STATUS_ERROR: (STATUS_REJECTED, STATUS_NOT_DELIVERED),
    STATUS_NOT_DELIVERED: (STATUS_ERROR, STATUS_REJECTED)}


def _nearest(words: Mapping[str, str], status: str) -> str | None:
    return next((words[near] for near in (status, *_NEAREST.get(status, ())) if near in words), None)


@dataclass(frozen=True)
class Dialect:
    """Come un hub scrive le sue risposte. I nomi possono essere annidati
    (``datiProcesso.stato``)."""

    id_field: str = "id"
    status_field: str = "status"
    sdi_id_field: str = "sdiId"
    message_field: str = "message"
    #: ``{"data": {…}, "success": …, "message": …, "error": …}`` attorno a tutto.
    envelope: bool = False
    #: Il codice HTTP di un invio riuscito.
    created: int = 201
    #: Passo della rete → parola; ``.pa`` in coda per la sola pubblica amministrazione.
    words: Mapping[str, str] = field(default_factory=dict)
    #: Il nostro stato → la parola del fornitore, dallo ``status_map`` del preset:
    #: la prima dell'elenco.
    by_status: Mapping[str, str] = field(default_factory=dict)
    #: Lo stesso, per chi nelle notifiche ha parole sue: nomi d'evento col punto
    #: (``DOCUMENTS.INVOICE.DELIVERED``).
    by_event: Mapping[str, str] = field(default_factory=dict)
    #: Il corpo di una notifica, quando non è quello della lettura dello stato.
    notification: Callable[[SimulatedDocument, MockEvent], dict[str, Any]] | None = None
    #: Dove il contratto è pubblicato e quando è stato letto. Vuoto = forma nostra.
    source: str = ""
    read_on: str = ""

    def word(self, document: SimulatedDocument, event: MockEvent, *, notified: bool = False) -> str | None:
        """La parola con cui questo hub racconta un passo della rete, nella lettura
        dello stato o in una notifica; ``None`` se fra quelle che dichiara non ce
        n'è una."""
        if notified and self.by_event:
            return _nearest(self.by_event, event.status)
        public = document.submission.workflow.key == "sdi.pa"
        for words in (self.words, _SDI_WORDS if document.is_sdi and not self.by_status else {}):
            found = (words.get(f"{event.key}.pa") if public else None) or words.get(event.key)
            if found:
                return found
        if self.by_status:
            return _nearest(self.by_status, event.status)
        if is_customer_refusal(event):
            return "REFUSED"
        return _WORDS.get(event.status, "PROCESSING")


def _openapi_notification(document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
    """L'evento ``customer-notification``: il messaggio di SdI riscritto in JSON.

    Manca ``invoice``, la fattura riletta in JSON, che l'adattatore non guarda.
    ``esito_committente`` è un nome nostro, preso dallo schema di SdI: l'esempio
    pubblicato è quello di uno scarto.
    """
    kind = {"RC2": "RC", "NE+": "NE", "NE-": "NE"}.get(event.key, event.key)
    submission = document.submission
    message: dict[str, Any] = {
        "identificativo_sdi": document.network_id, "nome_file": submission.filename,
        "data_ora_ricezione": submission.submitted_at.isoformat(),
        "message_id": f"{document.key}:{event.key}", "note": event.message}
    if kind == "NS":
        errors = [{"Codice": found.code, "Descrizione": found.message} for found in submission.blocking]
        message["lista_errori"] = {"Errore": errors[0] if len(errors) == 1 else errors}
    if kind == "NE":
        refused = event.notification is not None and not event.notification.positive
        message["esito_committente"] = {"Esito": "EC02" if refused else "EC01"}
    return {"event": "customer-notification", "data": {"notification": {
        "uuid": f"{document.key}:{event.key}", "invoice_uuid": document.key,
        "created_at": event.at.isoformat(), "type": kind, "message": message, "downloaded": False,
        "file_name": event.artifact.name if event.artifact else ""}}}


#: Openapi SDI 1.2.3: la risposta di ``POST /invoices`` e di
#: ``GET /invoices/{uuid}``, i valori di ``marking``, la forma degli errori e
#: l'evento ``customer-notification``.
_OPENAPI = Dialect(
    id_field="uuid", status_field="marking", envelope=True, created=200,
    notification=_openapi_notification,
    words={"T0": "waiting", "PEND": "waiting", "NS": "rejected", "RC": "delivered",
           "RC.pa": "delivered-pa", "RC2": "delivered-pa", "MC": "not-delivered",
           "AT": "not-delivered", "NE+": "accepted-pa", "NE-": "rejected-pa",
           "DT": "deadline-terms", "ERR": "invoice-error"},
    source="https://console.openapi.com/oas/en/sdi.openapi.json", read_on="2026-12-26")

#: Le piattaforme di cui si conosce la forma vera delle risposte.
DIALECTS: dict[str, Dialect] = {"openapi_it": _OPENAPI}


def dialect_for(key: str, extra: Mapping[str, Any]) -> Dialect:
    """Le risposte di un hub: quelle documentate, o le nostre coi nomi del preset."""
    known = DIALECTS.get(key)
    if known is not None:
        return known
    by_status: dict[str, str] = {}
    by_event: dict[str, str] = {}
    status_map = extra.get("status_map")
    for word, status in (status_map.items() if isinstance(status_map, Mapping) else ()):
        (by_event if "." in str(word) else by_status).setdefault(str(status), str(word))
    return Dialect(
        id_field=str(extra.get("id_field") or "id"),
        status_field=str(extra.get("status_field") or "status"),
        sdi_id_field=str(extra.get("sdi_id_field") or "sdiId"),
        message_field=str(extra.get("message_field") or "message"), by_status=by_status, by_event=by_event)
