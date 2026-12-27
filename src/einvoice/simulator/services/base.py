"""Ciò che ogni fornitore simulato ha in comune.

Un servizio riceve una richiesta, dice a quale operazione appartiene e risponde
nella forma del suo fornitore. Non sa niente dei guasti: li mette in scena
:mod:`einvoice.simulator.provider`, che chiede al servizio soltanto come scrive
un errore.
"""
from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar

from ...errors import ProviderConfigError
from ...mock.model import MockEvent
from ...mock.token import MockToken, base36
from ...transport.providers import ProviderPreset
from ..ids import TEXT_MARK, token_expiry
from ..model import SimRequest, SimResponse, json_response, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import COMMON_OPERATIONS, Fault, Plan
from ..signing import DEFAULT_SECRET, DEFAULT_URL, signature_headers
from .fields import Route, put

if TYPE_CHECKING:
    from ..arrivals import Arrivals, SimulatedArrival

__all__ = ["Service", "Settings", "Webhook", "Limit", "sdi_filename", "keep"]

#: Gli identificativi stanno in una colonna da 120 caratteri.
_ID_MAX = 120
#: Come si sa l'esito da chi non manda notifiche (``ProviderPreset.notifications``).
_SILENT = frozenset({"polling", "answer", "none"})
#: Quante sessioni, sfide o chiavi un servizio tiene a mente.
_KEEP = 1000
_T = TypeVar("_T")
_TRANSMITTER = re.compile(
    rb"<IdPaese>\s*([A-Z]{2})\s*</IdPaese>\s*<IdCodice>\s*([A-Za-z0-9]{2,28})\s*</IdCodice>")


@dataclass(frozen=True)
class Settings:
    """Quale fornitore si simula e cosa pretende."""

    #: La chiave del preset, o del trasporto quando un preset non c'è.
    key: str
    preset: ProviderPreset | None = None
    #: I nomi dei campi e i percorsi (quelli del preset, più i propri).
    extra: Mapping[str, Any] = field(default_factory=dict)
    #: Le credenziali giuste. Una che manca qui è buona purché non sia vuota.
    credentials: Mapping[str, Any] = field(default_factory=dict)
    #: Applica i limiti di frequenza che il fornitore documenta.
    provider_limits: bool = False
    #: Il simulatore resta acceso e ricorda (il server locale): gli
    #: identificativi hanno la forma più vicina a quella vera, anche dove non
    #: ci sta lo stato del documento.
    remembers: bool = False
    #: L'azienda di chi prova: le fatture che riceve sono intestate a lei, se è una
    #: partita IVA.
    company_id: str = ""
    #: Le fatture d'esempio che arrivano da sole (:mod:`einvoice.simulator.arrivals`).
    samples: bool = True


@dataclass(frozen=True)
class Webhook:
    """Una notifica come la manderebbe il fornitore."""

    provider_id: str | None
    #: La sigla del passo (``RC``, ``NS``, ``MLR-RE``…).
    kind: str
    at: datetime
    #: Ciò che si passa a ``parse_notification`` dell'adattatore.
    payload: dict[str, Any]
    #: Il corpo e le intestazioni della richiesta HTTP che lo porterebbe.
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Limit:
    """Un limite di frequenza documentato: ``requests`` ogni ``seconds``."""

    #: Vuoto: vale per tutte le chiamate insieme.
    operations: tuple[str, ...]
    requests: int
    seconds: int


#: I periodi di :class:`~einvoice.transport.presets.facts.RateLimit`, in secondi.
_PERIODS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "month": 30 * 86400, "year": 365 * 86400}
_SENDING = re.compile(r"upload|invi[oi]\b")


def _limits_in(preset: ProviderPreset | None) -> tuple[Limit, ...]:
    """I limiti che il preset documenta. A chi si applica è scritto in parole:
    uno «solo» per gli invii vale per gli invii, uno «solo» per altro si salta."""
    found = []
    for rule in preset.rate_limits if preset else ():
        only = "solo" in rule.scope.lower()
        if not only or _SENDING.search(rule.scope.lower()):
            found.append(Limit(("send",) if only else (), rule.requests, rule.every * _PERIODS[rule.per]))
    return tuple(found)


def keep(store: dict[str, _T], key: str, value: _T, limit: int = _KEEP) -> _T:
    """Ricorda ``value`` e dimentica i più vecchi: un server acceso per mesi non cresce."""
    store[key] = value
    while len(store) > limit:
        del store[next(iter(store))]
    return value


def sdi_filename(content: bytes, progressive: str) -> str:
    """Il nome che un intermediario dà al file quando chi lo manda non ne ha uno."""
    found = _TRANSMITTER.search(content)
    sender = b"".join(found.groups()).decode("ascii") if found else "IT00000000000"
    return f"{sender}_{progressive[:5]}.xml"


class Service(ABC):
    """Un fornitore simulato, senza i guasti."""

    #: Il nome della forma (``hub``, ``aruba``…).
    shape: ClassVar[str] = "base"
    #: Le operazioni che uno scenario può nominare dopo «@».
    operations: ClassVar[tuple[str, ...]] = COMMON_OPERATIONS
    #: Quelle che si chiamano senza essere già entrati.
    open_operations: ClassVar[tuple[str, ...]] = ("auth", "refresh")
    #: Quelle che non guardano nemmeno le credenziali: lì non le si può rifiutare.
    public_operations: ClassVar[tuple[str, ...]] = ()
    #: I limiti documentati, dove questa forma li conosce operazione per operazione.
    documented_limits: ClassVar[tuple[Limit, ...]] = ()

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        self.settings = settings
        self.network = network
        self._files = 0
        #: I limiti di frequenza, applicati solo con ``provider_limits``.
        self.limits = self.documented_limits or _limits_in(settings.preset)
        #: I token che uno scenario ha fatto scadere prima del tempo.
        self._expired: dict[str, bool] = {}
        preset = settings.preset
        #: ``False`` se la documentazione dice che lo stato si va a chiedere.
        self.notifies = preset is None or preset.notifications not in _SILENT
        self._access = Route(preset.access_check.path) if preset and preset.access_check else None
        self._lookup = preset.document_lookup if preset else None
        self._lookup_route = Route(self._lookup.path) if self._lookup else None

    # ── ciò che ogni fornitore definisce ──────────────────────────────
    @abstractmethod
    def route(self, request: SimRequest) -> str | None:
        """L'operazione propria di questo fornitore; ``None`` se l'indirizzo non esiste."""

    @abstractmethod
    def authorized(self, request: SimRequest) -> bool:
        """La richiesta porta credenziali buone."""

    @abstractmethod
    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        """La risposta di un fornitore sano a una richiesta autorizzata."""

    @abstractmethod
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        """Un errore nella forma del fornitore."""

    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        """Le notifiche accadute finora. Vuoto se il fornitore non ne manda."""
        return []

    @property
    def arrivals(self) -> Arrivals | None:
        """I documenti che questo fornitore riceve; ``None`` se da qui non se ne scaricano."""
        return None

    def receive(self, content: bytes, filename: str, at: datetime | None) -> SimulatedArrival:
        """Un documento per chi prova, mandato da un suo fornitore.

        :raises ProviderConfigError: da questo fornitore non si riceve.
        """
        if self.arrivals is None:
            raise ProviderConfigError(f"{self.settings.key}: da questo fornitore non si ricevono documenti.")
        return self.arrivals.add(content, filename, at)

    def arrival_webhooks(self) -> list[Webhook]:
        """Le notifiche dei documenti arrivati. Vuoto se il fornitore non ne manda."""
        return []

    def begins(self, request: SimRequest, operation: str) -> bool:
        """Con questa richiesta comincia un invio nuovo (e il suo scenario)."""
        return operation == "send"

    def routes(self) -> list[Route | None]:
        """I percorsi che vengono dal preset, dove può stare il nome di un'azienda."""
        return [self._access, self._lookup_route]

    # ── ciò che vale per tutti ────────────────────────────────────────
    def private_parts(self, request: SimRequest) -> tuple[str, ...]:
        """I pezzi del percorso che sono di chi chiama: il registro salvato non li mostra."""
        found = [route.match(request) or {} for route in self.routes() if route is not None]
        return tuple({values["company_id"] for values in found if "company_id" in values})

    def shown(self, request: SimRequest) -> SimRequest:
        """La richiesta come la tiene il registro. Chi vuole le credenziali nel percorso le toglie."""
        return request

    def operation(self, request: SimRequest) -> str | None:
        """A cosa serve questa richiesta; ``None`` se l'indirizzo non esiste."""
        if request.method == "GET":
            if self._lookup_route and self._lookup_route.match(request) is not None:
                return "lookup"
            if self._access and self._access.match(request) is not None:
                return "access"
        return self.route(request)

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        """La risposta di un fornitore sano."""
        if operation not in self.open_operations and not self.authorized(request):
            return self.error(401, "Credenziali mancanti o non valide", operation=operation)
        if operation == "lookup":
            return self.search(request)
        if operation == "access":
            return self.account(request)
        return self.answer(request, operation, plan)

    def account(self, request: SimRequest) -> SimResponse:
        """La risposta alla chiamata di sola lettura che prova le credenziali."""
        return json_response({"data": {}})

    def search(self, request: SimRequest) -> SimResponse:
        """I documenti con quel nome, quel numero o quella chiave: la domanda da
        fare dopo un esito sconosciuto. Qui la forma è quella che il preset
        dichiara; chi ne ha una sua la riscrive."""
        rule = self._lookup
        assert rule is not None  # l'operazione esiste solo se il preset la dichiara
        asked = Route(rule.path).match(request) or {}
        entries = []
        for document in self.network.documents.values():
            number, day = document.number_and_date()
            known = {"filename": document.submission.filename, "number": number, "date": day,
                     "idempotency_key": document.notes.get("idempotency_key", "")}
            if any(name in known and known[name] != value for name, value in asked.items()):
                continue
            entry = put(put({}, rule.id_field, document.key), rule.match, known[rule.by])
            entries.append(put(entry, rule.date_field, day) if rule.date_field else entry)
        return self.listed(entries, rule.items)

    def listed(self, entries: list[dict[str, Any]], where: str) -> SimResponse:
        """Un elenco, sotto il campo ``where`` o da solo."""
        return json_response(put({}, where, entries) if where else entries)

    # ── gli errori ────────────────────────────────────────────────────
    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        """La risposta a un guasto che ferma la richiesta prima di elaborarla."""
        if fault.name == "bad_credentials":
            return self.error(401, "Credenziali non valide", operation=operation)
        if fault.name == "expired_token":
            return self.error(401, "Token scaduto", operation=operation)
        if fault.name == "forbidden":
            return self.error(403, "Permesso mancante per questa operazione", operation=operation)
        if fault.name == "rate_limited":
            return self.error(429, "Troppe richieste", operation=operation).with_headers(
                Retry_After=fault.argument)
        return self.error(fault.number, "Servizio momentaneamente non disponibile",
                          operation=operation)

    def limited(self, wait: int, operation: str) -> SimResponse:
        """La risposta a chi supera un limite documentato (:attr:`limits`)."""
        return self.error(429, "Troppe richieste", operation=operation).with_headers(
            Retry_After=str(wait))

    def gateway(self, fault: Fault) -> SimResponse:
        """Il servizio ha elaborato, ma chi gli sta davanti non ha aspettato."""
        return text_response(f"<html><head><title>{fault.number} Gateway Time-out</title></head>"
                             "<body></body></html>", fault.number)

    def unreadable(self) -> SimResponse:
        """Un 200 che non dice niente: la pagina di un filtro, un corpo troncato."""
        return text_response("<html><body>Manutenzione programmata</body></html>")

    # ── credenziali ───────────────────────────────────────────────────
    def accepts(self, name: str, value: str) -> bool:
        """Una credenziale è buona se non è vuota, o se è quella dichiarata."""
        expected = self.settings.credentials.get(name)
        return bool(value) and (expected is None or value == str(expected))

    def accepts_bearer(self, request: SimRequest, name: str = "api_key") -> bool:
        scheme, value = request.credentials()
        return scheme == "bearer" and self.accepts(name, value)

    def issue_token(self, kind: str, seconds: int) -> str:
        """Un token che vale ``seconds``, riconosciuto da qualunque simulatore."""
        return self.network.ids.token(kind, self.network.now() + timedelta(seconds=seconds))

    def token_is_valid(self, value: str, kind: str) -> bool:
        expires_at = token_expiry(value, kind)
        return expires_at is not None and expires_at > self.network.now() and value not in self._expired

    def expire(self, request: SimRequest) -> None:
        """Il token di questa richiesta non vale più: rimandarlo non serve."""
        value = request.credentials()[1]
        if value.startswith(TEXT_MARK):
            keep(self._expired, value, True)

    # ── documenti e notifiche ─────────────────────────────────────────
    def progressive(self) -> str:
        """Un progressivo mai usato: SdI scarta un nome di file già visto (00002)."""
        self._files += 1
        return base36(self._files).zfill(5)

    def file_name(self, content: bytes) -> str:
        """Un nome nuovo, valido per SdI, per un file arrivato senza."""
        return sdi_filename(content, self.progressive())

    def webhook(self, document: SimulatedDocument, event: MockEvent, payload: dict[str, Any],
                headers: Mapping[str, str] | None = None) -> Webhook:
        """Una notifica in JSON, firmata se il preset dichiara una firma."""
        return self.hook(document.key, event.key, event.at, payload, headers)

    def hook(self, key: str, kind: str, at: datetime, payload: dict[str, Any],
             headers: Mapping[str, str] | None = None) -> Webhook:
        """Come :meth:`webhook`, per ciò che non è un documento inviato."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        preset = self.settings.preset
        signed = signature_headers(
            preset.webhook_signature if preset else None, body, at=self.network.now(),
            secret=str(self.settings.credentials.get("webhook_secret") or DEFAULT_SECRET),
            url=str(self.settings.credentials.get("webhook_url") or DEFAULT_URL),
            message_id=f"{key}:{kind}")
        return Webhook(provider_id=key, kind=kind, at=at, payload=payload, body=body, headers={
            "Content-Type": "application/json", **(headers or {}), **signed})

    def remember(self, content: bytes, filename: str, plan: Plan, *, standard: str = "",
                 country: str | None = None, b2g: bool = False, **notes: Any) -> SimulatedDocument:
        """Affida il file alla rete e lo ricorda con un identificativo di testo
        (``SIM-…``) che contiene lo stato."""
        submission = self.network.submit(content, filename=filename, plan=plan,
                                         standard=standard, country=country, b2g=b2g)
        # Il nome del file porta la partita IVA: un identificativo gira, quella no.
        token = replace(MockToken.decode(submission.provider_id), filename="", extra="")
        while (key := TEXT_MARK + token.encode(_ID_MAX - len(TEXT_MARK))) in self.network.documents:
            # Lo stesso file due volte nello stesso secondo, su una rete che non
            # riconosce i duplicati: sono due documenti, con due identificativi.
            token = replace(token, submitted_at=token.submitted_at - timedelta(seconds=1))
            submission.submitted_at = token.submitted_at
        return self.network.remember(key, submission, plan, **notes)

    def find(self, key: str) -> SimulatedDocument | None:
        """Il documento dietro un identificativo di testo, anche di un altro processo."""
        token = None
        if key.startswith(TEXT_MARK):
            try:
                token = MockToken.decode(key[len(TEXT_MARK):])
            except ProviderConfigError:
                token = None
        return self.network.find(key, token)
