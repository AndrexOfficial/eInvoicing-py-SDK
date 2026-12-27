"""Le parole degli hub: gli stessi esiti di SdI in italiano, in inglese o con la
sigla della notifica, e dove si leggono in una risposta."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

from ..enums import NotificationType
from ..errors import ProviderConfigError
from ..lifecycle import Notification
from ._fields import read_path, strings_at, strings_in
from .base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
)

__all__ = ["HubWords", "first_of"]

#: Vendor wording → our normalized statuses. Deliberately generous: hubs report
#: the same SdI outcome in Italian, English, or the raw SdI notification code.
_STATUS_MAP = {
    "sent": STATUS_PENDING, "inviato": STATUS_PENDING, "submitted": STATUS_PENDING,
    "pending": STATUS_PENDING, "in_elaborazione": STATUS_PENDING, "processing": STATUS_PENDING,
    # Consegnata: una PA ha ancora quindici giorni per rifiutarla.
    "delivered": STATUS_DELIVERED, "consegnato": STATUS_DELIVERED, "rc": STATUS_DELIVERED,
    "accepted": STATUS_ACCEPTED, "accettato": STATUS_ACCEPTED, "ne": STATUS_ACCEPTED,
    "rejected": STATUS_REJECTED, "scartato": STATUS_REJECTED, "scarto": STATUS_REJECTED,
    "ns": STATUS_REJECTED, "discarded": STATUS_REJECTED, "error": STATUS_REJECTED,
    "not_delivered": STATUS_NOT_DELIVERED, "mancata_consegna": STATUS_NOT_DELIVERED,
    "mc": STATUS_NOT_DELIVERED,
    "delivered_pa": STATUS_DELIVERED,  # Openapi SDI (`marking`)
    # `accepted-pa` is the PA's EC01, `rejected-pa` its EC02, `deadline-terms`
    # the DT; `quarantena` is retried, `invoice-error` is the last failed
    # attempt: the file never reached SdI (contract read on 2026-12-26,
    # https://console.openapi.com/oas/en/sdi.openapi.json).
    "accepted_pa": STATUS_ACCEPTED, "rejected_pa": STATUS_REJECTED, "deadline_terms": STATUS_ACCEPTED,
    "waiting": STATUS_PENDING, "quarantena": STATUS_PENDING, "invoice_error": STATUS_ERROR,
    # The outcomes of the PA flow and the final non-delivery, which used to
    # fall through to "unknown": a refusal read as nothing is a refused
    # invoice nobody re-issues.
    "dt": STATUS_ACCEPTED, "decorrenza_termini": STATUS_ACCEPTED,
    "ec01": STATUS_ACCEPTED, "ec02": STATUS_REJECTED,
    "rifiutato": STATUS_REJECTED, "rifiutata": STATUS_REJECTED, "refused": STATUS_REJECTED,
    "at": STATUS_NOT_DELIVERED, "impossibilita_recapito": STATUS_NOT_DELIVERED,
}

#: Codes that are SdI outcomes in their own right, read before the status
#: they normalize to: a PA's refusal is an outcome (the lifecycle moves to
#: REJECTED through the committente's answer), a deadline that passed is an
#: acceptance by silence, not a delivery.
_OUTCOME_NOTIFICATIONS: dict[str, tuple[NotificationType, bool]] = {
    "dt": (NotificationType.DEADLINE_PASSED, True),
    "decorrenza_termini": (NotificationType.DEADLINE_PASSED, True),
    "deadline_terms": (NotificationType.DEADLINE_PASSED, True),
    # Only SdI's own codes for a positive outcome: a hub's «accepted» may well
    # mean «SdI took the file», and reading it as the PA's acceptance would
    # close an invoice that is still waiting for one.
    "ne": (NotificationType.OUTCOME, True), "ec01": (NotificationType.OUTCOME, True),
    "accepted_pa": (NotificationType.OUTCOME, True), "rejected_pa": (NotificationType.OUTCOME, False),
    "ec02": (NotificationType.OUTCOME, False), "rifiutato": (NotificationType.OUTCOME, False),
    "rifiutata": (NotificationType.OUTCOME, False), "refused": (NotificationType.OUTCOME, False),
}

_NOTIFICATION_MAP = {
    STATUS_ACCEPTED: NotificationType.DELIVERED,
    STATUS_DELIVERED: NotificationType.DELIVERED,
    STATUS_REJECTED: NotificationType.REJECTED,
    STATUS_NOT_DELIVERED: NotificationType.NOT_DELIVERED,
}

#: Gli stati che ``extra["status_map"]`` può nominare.
_STATUSES = (STATUS_SUBMITTED, STATUS_PENDING, STATUS_DELIVERED, STATUS_ACCEPTED, STATUS_REJECTED,
             STATUS_NOT_DELIVERED, STATUS_ERROR)

#: Dove :meth:`HubWords.with_header_id` mette l'identificativo letto da
#: un'intestazione (``Location``).
_HEADER_ID = "_id_in_header"

#: First match wins when reading an id or a status out of a hub's response.
_ID_FIELDS = (_HEADER_ID, "id", "documentId", "idDocumento", "uuid", "identificativo", "token")
_STATUS_FIELDS = ("status", "stato", "statoDocumento", "sdiStatus", "esito", "notificationType")
_SDI_ID_FIELDS = ("sdiId", "identificativoSdi", "idSdi", "sdi_identifier", "identificativo_sdi")
_MESSAGE_FIELDS = ("message", "descrizione", "descrizioneEsito")

#: Dove un hub mette il documento: alla radice, o sotto uno di questi.
_SCOPES = ("", "data", "result")
#: Dove mette la notifica, quando la avvolge (Openapi: ``data.notification``).
_NOTIFICATION_SCOPES = ("data.notification", "notification")
#: Come una notifica nomina il documento. Un ``id`` nudo resta fuori: di solito
#: è quello dell'evento.
_DOCUMENT_ID_FIELDS = ("invoice_uuid", "invoiceUuid", "invoice_id", "invoiceId", "document_id", "documentId",
                       "idDocumento", "invoice.id", "document.id")


def _key(word: str) -> str:
    return word.strip().lower().replace("-", "_").replace(" ", "_")


def _moment(value: object) -> float:
    """Un istante confrontabile. Senza fuso si legge come UTC."""
    if isinstance(value, int | float):
        return float(value)
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return float("-inf")
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()


def first_of(payload: Any, fields: tuple[str, ...], scopes: tuple[str, ...] = _SCOPES) -> str | None:
    """First non-empty scalar among ``fields``, in each scope of the answer."""
    for scope in scopes:
        inner = read_path(payload, scope) if scope else payload
        if not isinstance(inner, dict):
            continue
        for field in fields:
            value = read_path(inner, field)
            if value not in (None, "") and not isinstance(value, dict | list):
                return str(value)
    return None


class HubWords:
    """Il vocabolario di un hub: quello comune più ciò che dice ``extra``."""

    def __init__(self, extra: Mapping[str, Any], name: str, *, before: Mapping[str, str] | None = None):
        self._extra = extra
        #: Le parole che nella 0.12 volevano dire altro, per chi scrive ancora così.
        self._before = before or {}
        for knob in ("status_map", "notification_match"):
            if not isinstance(extra.get(knob) or {}, Mapping):
                raise ProviderConfigError(f"{name}: extra['{knob}'] deve essere un dizionario")
        self._own = {_key(str(word)): str(status) for word, status in (extra.get("status_map") or {}).items()}
        wrong = sorted(set(self._own.values()) - set(_STATUSES))
        if wrong:
            raise ProviderConfigError(f"{name}: stati sconosciuti in extra['status_map']: "
                                      f"{', '.join(wrong)}. Ammessi: {', '.join(_STATUSES)}.")

    def _fields(self, knob: str, usual: tuple[str, ...]) -> tuple[str, ...]:
        own = self._extra.get(knob)
        return ((str(own),) if own else ()) + usual

    def normalize(self, word: str) -> str | None:
        """Lo stato del pacchetto per una parola del fornitore."""
        return self._before.get(_key(word)) or self._own.get(_key(word)) or _STATUS_MAP.get(_key(word))

    def provider_id(self, answer: dict) -> str | None:
        return first_of(answer, self._fields("id_field", _ID_FIELDS))

    def sdi_id(self, answer: dict) -> str | None:
        return first_of(answer, self._fields("sdi_id_field", _SDI_ID_FIELDS))

    def status(self, answer: dict) -> str:
        return first_of(answer, self._fields("status_field", _STATUS_FIELDS)) or ""

    def message(self, answer: dict) -> str | None:
        """Il motivo, dove il fornitore lo mette o sotto uno dei nomi consueti."""
        return self._own_message(answer) or first_of(answer, _MESSAGE_FIELDS)

    def _own_message(self, answer: dict) -> str | None:
        """Quello di ``extra["message_field"]``. Più testi si uniscono con «; »."""
        own = str(self._extra.get("message_field") or "")
        if not own:
            return None
        inner = (read_path(answer, scope) if scope else answer for scope in _SCOPES)
        listed = ("; ".join(dict.fromkeys(strings_at(where, own))) for where in inner)
        return first_of(answer, (own,)) or next(filter(None, listed), None)

    def with_header_id(self, answer: dict, headers: Mapping[str, str]) -> dict:
        """``answer`` con l'identificativo che il fornitore mette in
        un'intestazione: l'ultima parte dell'indirizzo in ``Location``."""
        value = headers.get(str(self._extra.get("id_header") or "")) or ""
        found = unquote(urlsplit(value).path.rstrip("/").rpartition("/")[2])
        return {**answer, _HEADER_ID: found} if found else answer

    def refusal(self, answer: dict) -> tuple[str, str] | None:
        """Lo stato e il motivo di un «no» dentro una risposta riuscita."""
        field = self._extra.get("error_field")
        said = "; ".join(strings_at(answer, str(field))) if field else ""
        if said:
            return STATUS_REJECTED, said
        word = self.status(answer)
        status = self.normalize(word)
        if status in (STATUS_REJECTED, STATUS_ERROR):
            return status, self.message(answer) or word
        return None

    def latest(self, answer: dict) -> dict:
        """La voce con lo stato: in una cronologia, la più recente."""
        by, where = self._extra.get("status_latest_by"), self._extra.get("status_items")
        listed = read_path(answer, str(where)) if where else answer.get("data")
        items = [item for item in listed if isinstance(item, dict)] if isinstance(listed, list) else []
        if not by or not items:
            return answer
        if _moment(read_path(items[0], str(by))) > _moment(read_path(items[-1], str(by))):
            items.reverse()  # dal più recente: a pari istante vale il primo della lista
        return sorted(items, key=lambda item: _moment(read_path(item, str(by))))[-1]

    # ── le notifiche ───────────────────────────────────────────────────
    def document_id(self, payload: dict) -> str | None:
        """Di quale documento parla una notifica: il ``provider_id`` dell'invio.

        Il campo si dice con ``extra["notification_id_field"]``; altrimenti è
        ``id_field``, se non è un ``id`` nudo, o uno dei nomi che non si
        confondono con quello dell'evento.
        """
        own, usual = self._extra.get("notification_id_field"), self._extra.get("id_field")
        if own:
            return first_of(payload, (str(own),), ("",))
        named = (str(usual),) if usual and usual != "id" else ()
        return first_of(payload, named + _DOCUMENT_ID_FIELDS, _SCOPES + _NOTIFICATION_SCOPES)

    def notification(self, payload: dict) -> Notification | None:
        """La notifica di SdI dentro un callback, o ``None`` se non lo è."""
        if not self._matches(payload):
            return None
        field = str(self._extra.get("notification_status_field") or "")
        inner = self._outcome_in(payload, field)
        if field:  # il posto è documentato: altrove non c'è un esito
            word = first_of(payload, (field,), ("",)) or ""
        else:
            word = first_of(inner, ("type", *_STATUS_FIELDS), ("",)) or self.status(payload)
        kind = self._kind(word, inner)
        if kind is None:
            return None
        return Notification(
            type=kind[0], positive=kind[1],
            sdi_id=self.sdi_id(payload) or first_of(
                inner, self._fields("sdi_id_field", _SDI_ID_FIELDS), ("", "message")),
            message=self._reason_in(payload) or self._own_message(payload) or self._own_message(inner)
            or first_of(payload, _MESSAGE_FIELDS) or _errors_in(inner),
            raw=payload, provider_id=self.document_id(payload))

    def _reason_in(self, payload: dict) -> str:
        """Il motivo, dove lo mette ``extra["notification_message_field"]``. Un
        elenco si unisce con «; »."""
        field = str(self._extra.get("notification_message_field") or "")
        return "; ".join(dict.fromkeys(filter(None, strings_at(payload, field)))) if field else ""

    def _matches(self, payload: dict) -> bool:
        """Parla di un documento inviato, per ``extra["notification_match"]``."""
        wanted = self._extra.get("notification_match") or {}
        return all(str(read_path(payload, str(path))) == str(value) for path, value in wanted.items())

    @staticmethod
    def _outcome_in(payload: dict, field: str) -> dict:
        """Il pezzo della notifica che racconta l'esito: quello che contiene
        ``field``, o quello in cui il fornitore la avvolge."""
        scopes = (field.rpartition(".")[0],) if field else _NOTIFICATION_SCOPES
        found = (read_path(payload, scope) if scope else payload for scope in scopes)
        return next((inner for inner in found if isinstance(inner, dict)), {})

    def _kind(self, word: str, inner: dict) -> tuple[NotificationType, bool] | None:
        key = _key(word)
        own = self._own.get(key)
        if own is not None:  # il fornitore lo documenta: la parola vuol dire quello
            if own == STATUS_ACCEPTED:
                return NotificationType.OUTCOME, True
            known = _NOTIFICATION_MAP.get(own)
            return (known, own != STATUS_REJECTED) if known else None
        if key == "ne" and "EC02" in strings_in(inner):
            return NotificationType.OUTCOME, False  # l'esito è dentro: è un rifiuto
        if key in _OUTCOME_NOTIFICATIONS:
            return _OUTCOME_NOTIFICATIONS[key]
        status = _STATUS_MAP.get(key)
        kind = _NOTIFICATION_MAP.get(status) if status else None
        return (kind, status != STATUS_REJECTED) if kind else None


def _errors_in(inner: dict) -> str | None:
    """«[00404] Fattura duplicata» dalla lista errori di uno scarto."""
    found = read_path(inner, "message.lista_errori.Errore")
    parts = [f"[{e.get('Codice')}] {e.get('Descrizione') or ''}".strip()
             for e in (found if isinstance(found, list) else [found]) if isinstance(e, dict)]
    return "; ".join(parts) or None
