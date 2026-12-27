"""L'hub REST configurabile: la forma di quasi tutte le piattaforme.

Percorsi, nomi dei campi e autenticazione vengono dalle stesse chiavi che legge
l'adattatore (``upload_path``, ``status_path``, ``content_field``,
``auth_scheme``…): basta il preset perché il simulatore risponda dove
l'adattatore bussa, e se un preset cambia cambiano insieme. Lo stesso vale per i
fatti dichiarati: chiave di idempotenza, ricerca di un documento, prova
dell'accesso, firma delle notifiche.

Una richiesta che il preset non descrive così è rifiutata: manca un campo fisso,
un'intestazione, il ``Content-Type``. Prova che il codice manda e legge ciò che
il preset dice. Che il preset dica il vero lo prova solo il fornitore.
"""
from __future__ import annotations

import contextlib
import email
import email.policy
import json
from collections.abc import Callable, Iterator
from email.message import EmailMessage
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from ...mock.model import MockEvent
from ...transport.base import STATUS_ERROR, STATUS_NOT_DELIVERED, STATUS_REJECTED
from ..arrivals import ARRIVAL_MARK
from ..model import SimRequest, SimResponse, decode_base64, json_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import COMMON_OPERATIONS, Plan
from .base import Service, Settings, Webhook, keep
from .dialects import dialect_for
from .elements import fields_document
from .fields import Route, put, take
from .hub_access import HubAccess
from .hub_inbox import INBOX_OPERATIONS, HubInbox

if TYPE_CHECKING:
    from ..arrivals import Arrivals

__all__ = ["HubService"]

#: Il ``Content-Type`` di un invio, per ``body_format``.
_CONTENT_TYPES = {"json": "application/json", "multipart": "multipart/form-data", "xml": "application/xml"}
_DOCUMENT_TYPE = "{document_type}"
#: Gli esiti che hanno un errore da raccontare, e i campi dove si scrive solo quello.
_WRONG = frozenset({STATUS_REJECTED, STATUS_ERROR, STATUS_NOT_DELIVERED})
_ONLY_WRONG = ("error", "reason")


class HubService(Service):
    shape = "hub"
    operations = (*COMMON_OPERATIONS, "refresh", *INBOX_OPERATIONS)

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        extra, preset = settings.extra, settings.preset
        self.access = HubAccess(self)
        self.inbox = HubInbox(self)
        self.dialect = dialect_for(settings.key, extra)
        self._form = str(extra.get("body_format") or "json").lower()
        self._as_text = str(extra.get("content_encoding") or "").lower() == "text"
        self._status_path = str(extra.get("status_path") or "/invoices/{id}")
        self._upload_route = Route(str(extra.get("upload_path") or "/invoices"))
        self._status_route = Route(self._status_path)
        self._idempotency = preset.idempotency if preset else None
        #: Chiave di idempotenza → documento già preso.
        self._keys: dict[str, SimulatedDocument] = {}

    # ── indirizzi e credenziali ───────────────────────────────────────
    def operation(self, request: SimRequest) -> str | None:
        return self.route(request)

    def route(self, request: SimRequest) -> str | None:
        """Fra i percorsi del preset che corrispondono, il più preciso."""
        if request.method == "GET":
            found = self._reading(request)
        else:
            signing_in = self.access.operation(request)
            if signing_in:
                return signing_in
            found = self.inbox.writing(request)
            if request.method == "POST" and self._upload_route.match(request) is not None:
                found.append(("send", self._upload_route))
        return max(found, key=lambda one: one[1].precision(request))[0] if found else None

    def _reading(self, request: SimRequest) -> list[tuple[str, Route]]:
        """Le operazioni che leggono e che stanno a questo indirizzo."""
        places = (("lookup", self._lookup_route), ("access", self._access), ("inbox", self.inbox.list_route),
                  ("file", self.inbox.file_route), ("status", self._status_route),
                  ("evidence", self.inbox.evidence_route))
        found = {name: route for name, route in places if route is not None and route.match(request) is not None}
        if "file" in found and ("status" in found or "evidence" in found):
            # Lo stesso indirizzo per ciò che è arrivato e per ciò che è partito.
            received = (found["file"].match(request) or {}).get("id", "").startswith(ARRIVAL_MARK)
            for name in ("status", "evidence") if received else ("file",):
                found.pop(name, None)
        return list(found.items())

    def routes(self) -> list[Route | None]:
        return [*super().routes(), self._upload_route, self._status_route, *self.inbox.routes()]

    @property
    def arrivals(self) -> Arrivals | None:
        return self.inbox.arrivals

    def arrival_webhooks(self) -> list[Webhook]:
        return self.inbox.webhooks()

    def account(self, request: SimRequest) -> SimResponse:
        """Chi prova l'accesso con l'elenco dei ricevuti trova quello."""
        listed = self.inbox.list_route
        if listed is not None and listed.match(request) is not None:
            return self.inbox.answer(request, "inbox")
        return super().account(request)

    def authorized(self, request: SimRequest) -> bool:
        return self.access.allows(request)

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if operation in self.open_operations:
            return self.access.error(status, message)
        if status == 401:
            self.access.expired = True
        if self.dialect.envelope:
            return json_response({"success": False, "message": message, "error": status,
                                  "data": None}, status)
        return self.written({"error": {"code": status, "message": message}}, status)

    def written(self, fields: dict[str, Any], status: int = 200) -> SimResponse:
        """Una risposta nel formato che il preset dichiara (``answer_format``)."""
        if str(self.settings.extra.get("answer_format") or "json").lower() == "xml":
            return fields_document(fields, status)
        if self.dialect.envelope:
            fields = {"data": fields, "success": True, "message": "", "error": None}
        return json_response(fields, status)

    def _refused(self, message: str, status: int = 400) -> SimResponse:
        """Un «no» a un invio. Chi dichiara ``error_field`` lo dice con un 200."""
        field = self.settings.extra.get("error_field")
        return self.written(put({}, str(field), message)) if field else self.error(status, message)

    def _invalid(self, why: str, status: int = 400) -> SimResponse:
        return self._refused(f"Richiesta non valida: {why}", status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("auth", "refresh"):
            return self.access.sign_in(request)
        if operation == "send":
            return self._upload(request, plan)
        if operation in INBOX_OPERATIONS:
            return self.inbox.answer(request, operation)
        values = self._status_route.match(request) or {}
        document = self.find(values.get("id", ""))
        if document is None:
            return self.error(404, "Documento non trovato")
        return self._told(document)

    # ── un invio ──────────────────────────────────────────────────────
    def _wrong(self, request: SimRequest) -> tuple[int, str] | None:
        """Ciò che nella richiesta non segue il preset, documento a parte."""
        wanted = _CONTENT_TYPES.get(self._form, _CONTENT_TYPES["json"])
        if self._form == "xml":
            wanted = str(self.settings.extra.get("content_type") or wanted)
        if not request.header("Content-Type").lower().startswith(wanted.lower()):
            return 415, f"serve Content-Type: {wanted}"
        kind = (self._upload_route.match(request) or {}).get("document_type")
        if kind is not None and kind not in self._document_types():
            return 400, f"tipo di documento «{kind}» sconosciuto: {', '.join(self._document_types())}"
        missing = self.access.missing_header(request) or self._missing_field(request)
        return (400, missing) if missing else None

    def _document_types(self) -> list[str]:
        words = self.settings.extra.get("document_types") or {}
        return [str(words.get(kind) or kind) for kind in ("invoice", "credit_note")]

    def _fields_sent(self, request: SimRequest) -> dict[str, Any]:
        return _form_fields(request) if self._form == "multipart" else request.json_object()

    def _missing_field(self, request: SimRequest) -> str:
        """Un campo fisso del preset (``extra_fields``) che non arriva."""
        if self._form == "xml":
            return ""
        declared, sent = self.settings.extra.get("extra_fields") or {}, self._fields_sent(request)
        if self._form == "multipart":  # un modulo è testo: un numero viaggia com'è scritto in JSON
            declared = {name: value if isinstance(value, str | dict | list) else json.dumps(value)
                        for name, value in declared.items()}
        missing = [_first_missing(_worded(declared, word), sent, self.access.matches)
                   for word in self._document_types()]
        return "" if "" in missing else f"il campo «{missing[0]}» manca, o non è quello dichiarato"

    def _received(self, request: SimRequest) -> tuple[bytes, str] | str:
        """Il file e il suo nome, oppure cosa manca nella richiesta."""
        extra = self.settings.extra
        name, given = str(extra.get("content_field") or ("file" if self._form == "multipart" else "content")), ""
        if self._form == "xml":
            content = request.body
        elif self._form == "multipart":
            content, given = _part(request, name)
        else:
            fields = request.json_object()
            sent = take(fields, name)
            content = (_xml_text(sent) if self._as_text else decode_base64(sent)) or b""
            given = str(take(fields, str(extra.get("filename_field") or "filename")) or "")
        if not content:
            return "il corpo è vuoto" if self._form == "xml" else f"nel campo «{name}» non c'è un file"
        return content, given or self.file_name(content)

    def _repeated(self, request: SimRequest) -> tuple[str, SimulatedDocument | None]:
        """La chiave di idempotenza della richiesta e il documento che l'ha già usata.

        Dove la documentazione non dice che cosa risponde il fornitore a una chiave
        ripetuta (``repeated`` vuoto), qui ridà la prima risposta: è scelta nostra.
        Vale anche per un identificativo scelto da chi invia e scritto nell'indirizzo."""
        rule, key = self._idempotency, (self._upload_route.match(request) or {}).get("idempotency_key", "")
        if rule is not None:
            key = request.header(rule.header) if rule.header else str(
                take(self._fields_sent(request), rule.body_field) or "")
        return key, self._keys.get(key) if key else None

    def _upload(self, request: SimRequest, plan: Plan) -> SimResponse:
        key, document = self._repeated(request)
        if document is not None and self._idempotency and self._idempotency.repeated == "refused":
            return self._invalid("la chiave di idempotenza è già stata usata", 422)
        if document is None:
            wrong = self._wrong(request)
            if wrong is not None:
                return self._invalid(wrong[1], wrong[0])
            received = self._received(request)
            if isinstance(received, str):
                return self._invalid(received)
            preset = self.settings.preset
            document = self.remember(
                received[0], received[1], plan, standard=preset.renderer if preset else "",
                b2g=preset is not None and preset.kind == "national_portal", idempotency_key=key)
            if key:
                keep(self._keys, key, document)
        return self._taken(request, document)

    def _not_sent(self, document: SimulatedDocument) -> str:
        """Perché il documento non è partito, da chi dà l'esito nella risposta
        all'invio (``notifications="answer"``): «an error will be returned and
        the document will not be sent» (Billit). Su Peppol vale anche per un
        recapito fallito; altrove quella fattura è emessa lo stesso."""
        preset, submission = self.settings.preset, document.submission
        failed = document.rejected or (submission.workflow.network, submission.scenario) == (
            "peppol", "not_delivered")
        if preset is None or preset.notifications != "answer" or not failed:
            return ""
        return submission.events()[-1].message

    def _taken(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        """«Preso in carico», con l'identificativo dove il preset lo cerca."""
        why = self._not_sent(document)
        if why:
            return self._refused(f"Documento non inviato: {why}")
        dialect, header = self.dialect, str(self.settings.extra.get("id_header") or "")
        word = None if dialect.envelope else dialect.word(document, self.network.events(document)[0])
        fields: dict[str, Any] = {} if word is None else put({}, dialect.status_field, word)
        if not header:  # per ultimo: Saphety lo mette dove altrove c'è lo stato
            put(fields, dialect.id_field, document.key)
        answer = self.written(fields, dialect.created)
        if not header:
            return answer
        # L'indirizzo del documento: la base dell'account e il percorso dello stato fino all'id.
        path = self._status_path.partition("{id}")[0]
        for name, value in (self._upload_route.match(request) or {}).items():
            path = path.replace("{" + name + "}", quote(value, safe=""))
        return answer.with_headers(**{
            header: self._upload_route.base(request) + path + quote(document.key, safe="")})

    # ── lo stato di un documento ──────────────────────────────────────
    def listed(self, entries: list[dict[str, Any]], where: str) -> SimResponse:
        if str(self.settings.extra.get("answer_format") or "json").lower() == "xml":
            return self.written(put({}, where or "data", entries))
        return super().listed(entries, where)

    def _told(self, document: SimulatedDocument) -> SimResponse:
        """Lo stato: l'ultimo passo, o tutta la storia dove il preset la legge."""
        extra, events = self.settings.extra, self.network.read(document)
        latest_by = extra.get("status_latest_by")
        if not latest_by:
            return self.written(self._status_fields(document, events[-1]))
        entries = [put(self._status_fields(document, event), str(latest_by), event.at.isoformat())
                   for event in events]
        return self.listed(entries, str(extra.get("status_items") or ""))

    def _status_fields(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
        fields = put({}, self.dialect.id_field, document.key)
        word = self.dialect.word(document, event)
        if word is not None:
            put(fields, self.dialect.status_field, word)
        proof = self.inbox.proof_key(document)
        if proof is not None and self.inbox.evidence is not None:
            put(fields, self.inbox.evidence.via, proof)
        return self._described(fields, document, event)

    def _described(self, fields: dict[str, Any], document: SimulatedDocument, event: MockEvent,
                   scope: str = "", reason: str = "") -> dict[str, Any]:
        """Aggiunge a ``fields``, sotto ``scope``, ciò che accompagna l'esito.
        ``reason`` è il posto del motivo, se è un altro."""
        within = f"{scope}." if scope else ""
        reason = reason or within + self.dialect.message_field
        # In un campo che si chiama errore (``invoice.errors.error``) si scrive solo un errore.
        told = event.status in _WRONG or not any(word in reason.lower() for word in _ONLY_WRONG)
        put(fields, f"{within}filename", document.submission.filename)
        put(fields, f"{within}updatedAt", event.at.isoformat())
        put(fields, within + (self.dialect.sdi_id_field if document.is_sdi else "networkId"), document.network_id)
        return put(fields, reason, event.message) if told else fields

    # ── le notifiche ──────────────────────────────────────────────────
    def _notification(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any] | None:
        """La notifica di un passo, con esito, identificativo, motivo e tipo dove
        li mette il preset (``notification_status_field``, ``notification_id_field``,
        ``notification_message_field``, ``notification_match``).

        Dove il preset tace la forma è nostra: quella della lettura dello stato,
        col documento in ``documentId``. In una notifica un ``id`` nudo è di
        solito quello dell'evento. ``None`` se il fornitore non ha una parola per
        questo passo: allora non avvisa.
        """
        extra, dialect = self.settings.extra, self.dialect
        word = dialect.word(document, event, notified=True)
        if word is None:
            return None
        outcome = str(extra.get("notification_status_field") or "")
        usual = "documentId" if dialect.id_field == "id" else dialect.id_field
        identifier = str(extra.get("notification_id_field") or usual)
        told: dict[str, Any] = {}
        for path, value in (extra.get("notification_match") or {}).items():
            put(told, str(path), value)
        put(told, identifier, document.key)
        put(told, outcome or dialect.status_field, word)
        if take(told, identifier) != document.key:  # l'esito sta nello stesso posto
            told["documentId"] = document.key
        return self._described(told, document, event, outcome.rpartition(".")[0],
                               str(extra.get("notification_message_field") or ""))

    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        tell = self.dialect.notification or self._notification
        told = [(event, tell(document, event)) for event in self.network.notified(document)]
        return [self.webhook(document, event, payload) for event, payload in told if payload is not None]


def _worded(value: Any, word: str) -> Any:
    """``value`` con la parola del tipo di documento al posto del segnaposto."""
    if isinstance(value, str):
        return value.replace(_DOCUMENT_TYPE, word)
    if isinstance(value, dict):
        return {name: _worded(inner, word) for name, inner in value.items()}
    return [_worded(inner, word) for inner in value] if isinstance(value, list) else value


def _xml_text(value: Any) -> bytes:
    """Un documento scritto com'è in un campo JSON; vuoto se non è XML."""
    text = value if isinstance(value, str) else ""
    return text.encode("utf-8") if text.lstrip("\ufeff \r\n\t").startswith("<") else b""


def _first_missing(declared: dict[str, Any], sent: Any, matches: Callable[[str, str], bool],
                   where: str = "") -> str:
    """Il primo campo dichiarato che non arriva uguale (``document.documentType``).
    ``matches`` confronta un testo coi suoi segnaposto (``{country_code}``)."""
    for name, value in declared.items():
        given = sent.get(name) if isinstance(sent, dict) else None
        if isinstance(value, dict):
            found = _first_missing(value, given, matches, f"{where}{name}.")
            if found:
                return found
        elif not (matches(value, given) if isinstance(value, str) and isinstance(given, str) else given == value):
            return f"{where}{name}"
    return ""


def _parts(request: SimRequest) -> Iterator[tuple[str, EmailMessage, bytes]]:
    """Nome e contenuto di ogni parte di un ``multipart/form-data``."""
    message = email.message_from_bytes(
        b"Content-Type: " + request.header("Content-Type").encode("latin-1", "replace")
        + b"\r\n\r\n" + request.body, policy=email.policy.HTTP)
    for part in message.walk():
        name, content = part.get_param("name", header="Content-Disposition"), part.get_payload(decode=True)
        if isinstance(name, str) and isinstance(content, bytes):
            yield name, part, content


def _part(request: SimRequest, name: str) -> tuple[bytes, str]:
    """Il contenuto e il nome del file della parte ``name``."""
    return next(((content, part.get_filename() or "") for given, part, content in _parts(request)
                 if given == name), (b"", ""))


def _form_fields(request: SimRequest) -> dict[str, Any]:
    """I campi di un modulo che non sono file. Un campo annidato è una parte
    ``application/json`` (RFC 7578 §4.4); il resto è testo («001»)."""
    fields: dict[str, Any] = {}
    for name, part, content in _parts(request):
        if part.get_filename():
            continue
        fields[name] = content.decode("utf-8", "replace")
        if part.get_content_type() == "application/json":
            with contextlib.suppress(ValueError):
                fields[name] = json.loads(fields[name])
    return fields
