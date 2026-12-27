"""Il fornitore simulato: un servizio, il copione dei guasti, il registro.

Qui, e solo qui, un guasto diventa un comportamento. I servizi rispondono come
farebbe un fornitore sano; :class:`SimulatedProvider` decide se la richiesta
arriva, se viene elaborata e se la risposta torna indietro. Per questo ogni
guasto vale per tutti allo stesso modo.
"""
from __future__ import annotations

import threading
from collections import defaultdict, deque
from collections.abc import Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from ..errors import ProviderConfigError, ProviderError
from ..mock.model import MockArtifact
from .arrivals import SimulatedArrival
from .mail import MailServer
from .model import AnswerLost, NotSent, SimRequest, SimResponse
from .network import SimulatedDocument, SimulatedNetwork
from .recorder import ExchangeLog
from .scenarios import Fault, Plan, Script
from .services.base import Limit, Service, Webhook
from .services.files import FileService
from .services.pec import PecMailbox, PecService

__all__ = ["SimulatedProvider"]


class SimulatedProvider:
    """Un fornitore che risponde alle richieste, coi guasti chiesti."""

    def __init__(self, service: Service, *, scenario: str | Sequence[str] | None = "auto",
                 step: timedelta | float | str | None = 0, log: ExchangeLog | None = None,
                 lock: threading.RLock | None = None) -> None:
        self.service = service
        self.script = Script(scenario, operations=service.operations, step=step)
        self.log = log if log is not None else ExchangeLog(service.settings.key, service.shape)
        #: Un filo di posta gira in un thread, il server locale in molti.
        self.lock = lock or threading.RLock()
        self._calls: dict[Limit, deque[datetime]] = defaultdict(deque)

    @property
    def network(self) -> SimulatedNetwork:
        return self.service.network

    # ── una richiesta HTTP ────────────────────────────────────────────
    def handle(self, request: SimRequest) -> SimResponse:
        """La risposta a una richiesta.

        :raises NotSent: il collegamento non si è aperto.
        :raises AnswerLost: la richiesta è partita, la risposta no.
        """
        with self.lock:
            operation = self.service.operation(request)
            at = self.network.now()
            note = partial(self.log.add, at, operation or "unknown", self.service.shown(request),
                           private=self.service.private_parts(request))
            if operation is None:
                response = self.service.error(404, f"Indirizzo sconosciuto: {request.path}")
                note(response)
                return response
            wait = self._over_limit(operation, at)
            if wait is not None:
                response = self.service.limited(wait, operation)
                note(response, fault="provider_limit")
                return response
            plan, fault = self.draw(operation, begins=self.service.begins(request, operation))
            name = fault.name if fault else None
            try:
                response = self._play(request, operation, plan, fault)
            except (NotSent, AnswerLost) as exc:
                note(None, fault=name, outcome="not_sent" if isinstance(exc, NotSent) else "answer_lost")
                raise
            note(response, fault=name)
            return response

    def _over_limit(self, operation: str, at: datetime) -> int | None:
        """I secondi da aspettare, se un limite documentato è superato."""
        if not self.service.settings.provider_limits:
            return None
        for limit in self.service.limits:
            if limit.operations and operation not in limit.operations:
                continue
            calls, window = self._calls[limit], timedelta(seconds=limit.seconds)
            while calls and at - calls[0] >= window:
                calls.popleft()
            if len(calls) >= limit.requests:
                return max(1, int((calls[0] + window - at).total_seconds()))
            calls.append(at)
        return None

    def draw(self, operation: str, *, begins: bool = False) -> tuple[Plan, Fault | None]:
        """Lo scenario che riguarda questa operazione e il guasto che la colpisce."""
        with self.lock:
            plan = self.script.arrive(operation, begins=begins)
            return plan, self.script.fault_for(
                operation, public=operation in self.service.public_operations)

    def _play(self, request: SimRequest, operation: str, plan: Plan,
              fault: Fault | None) -> SimResponse:
        if fault is None:
            return self._respond(request, operation, plan)
        if fault.kind.phase == "connect":
            raise NotSent("Collegamento rifiutato (simulato)")
        if fault.kind.phase == "refuse":
            if fault.name == "expired_token":
                self.service.expire(request)
            return self.service.refuse(fault, operation)
        if fault.name == "timeout_before":
            raise AnswerLost("Tempo scaduto (simulato)", processed=False)
        self._respond(request, operation, plan)
        if fault.name == "timeout_after":
            raise AnswerLost("Tempo scaduto dopo la consegna (simulato)", processed=True)
        return self.service.gateway(fault) if fault.name == "gateway_timeout" \
            else self.service.unreadable()

    def _respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        try:
            return self.service.respond(request, operation, plan)
        except ProviderError as exc:
            # Il segno ``[mock:timeout]`` scritto dentro il documento.
            raise AnswerLost(str(exc), processed=False) from exc

    # ── la consegna a mano ────────────────────────────────────────────
    def deliver(self, content: bytes, *, filename: str, standard: str = "") -> SimulatedDocument:
        """Una persona consegna il file alla rete.

        :raises ProviderConfigError: questo fornitore si chiama da solo.
        """
        if not isinstance(self.service, FileService):
            raise ProviderConfigError(
                f"{self.service.settings.key}: qui il documento lo manda l'adattatore, con transmit().")
        with self.lock:
            plan, _fault = self.draw("send", begins=True)
            preset = self.service.settings.preset
            return self.service.remember(content, filename, plan, standard=standard,
                                         b2g=preset is not None and preset.kind == "national_portal")

    # ── ciò che arriva ────────────────────────────────────────────────
    def receive(self, content: bytes, *, filename: str, at: datetime | None) -> SimulatedArrival:
        """Un documento per chi prova, mandato da un suo fornitore.

        :raises ProviderConfigError: da questo fornitore non si riceve.
        """
        with self.lock:
            return self.service.receive(content, filename, at)

    @property
    def arrivals(self) -> list[SimulatedArrival]:
        """I documenti ricevuti, dal più vecchio."""
        with self.lock:
            return self.service.arrivals.all() if self.service.arrivals is not None else []

    def arrival_webhooks(self) -> list[Webhook]:
        """Le notifiche dei documenti ricevuti."""
        with self.lock:
            return self.service.arrival_webhooks()

    # ── la posta ──────────────────────────────────────────────────────
    def mail(self) -> MailServer:
        """I collegamenti SMTP e IMAP.

        :raises ProviderConfigError: questo fornitore non usa la posta.
        """
        return MailServer(self, self._pec())

    def _pec(self) -> PecService:
        if not isinstance(self.service, PecService):
            raise ProviderConfigError(
                f"{self.service.settings.key}: questo fornitore non usa la posta.")
        return self.service

    @property
    def mailbox(self) -> PecMailbox:
        """La casella PEC di chi spedisce."""
        return self._pec().mailbox

    # ── ciò che è successo ────────────────────────────────────────────
    @property
    def documents(self) -> list[SimulatedDocument]:
        """I documenti che il fornitore ha preso in carico, dal più vecchio."""
        return list(self.network.documents.values())

    def document(self, provider_id: str) -> SimulatedDocument:
        found = self.network.documents.get(provider_id)
        if found is None:
            raise ProviderConfigError(
                f"Il simulatore di {self.service.settings.key} non conosce {provider_id!r}.")
        return found

    def _known(self, provider_id: str) -> SimulatedDocument:
        """Un documento in memoria, o quello che il suo identificativo racconta."""
        found = self.network.documents.get(provider_id) or self.service.find(provider_id)
        return found if found is not None else self.document(provider_id)

    def report(self, provider_id: str) -> dict[str, Any]:
        """Che cosa dice la rete di un documento, fin qui."""
        with self.lock:
            told = self._known(provider_id).submission.to_dict(self.network.now())
            return {**told, "provider_id": provider_id}

    def receipts(self, provider_id: str) -> list[MockArtifact]:
        """Le ricevute emesse finora."""
        with self.lock:
            return [event.artifact for event in self.network.events(self._known(provider_id))
                    if event.artifact is not None]

    def webhooks(self, provider_id: str | None = None) -> list[Webhook]:
        """Le notifiche accadute finora, nell'ordine in cui arriverebbero. Nessuna
        se il preset dice che questo fornitore non ne manda."""
        with self.lock:
            if provider_id is not None:
                self.document(provider_id)  # un identificativo mai visto è un errore
            if not self.service.notifies:
                return []
            return [hook for document in self.documents if provider_id in (None, document.key)
                    for hook in self.service.webhooks(document)]
