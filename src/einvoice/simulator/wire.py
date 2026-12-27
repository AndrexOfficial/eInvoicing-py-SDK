"""Il filo simulato: ciò che un adattatore crede sia la rete.

    wire = simulated_wire("aruba", scenario="timeout_after")
    transport = transport_for_provider("aruba", wire=wire)
    ...
    wire.log.exchanges          # cosa è partito e cosa è tornato
    wire.webhooks()             # le notifiche accadute

``transport_for_provider(chiave, environment="simulator")`` ne costruisce uno da
solo; :func:`simulator_of` lo restituisce.

**La memoria è del filo.** Due trasporti con lo stesso filo parlano con lo stesso
fornitore; un filo nuovo è un fornitore che non ha ancora visto niente. Lo stato
di un documento si legge lo stesso, perché sta nell'identificativo: fa eccezione
la PEC, dove l'identificativo è il nome del file.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from ..errors import EInvoiceError, ProviderConfigError
from ..mock.model import MockArtifact
from ..transport.base import Transport
from ..transport.presets import PROVIDER_PRESETS
from ..transport.presets.model import ProviderPreset
from .arrivals import SimulatedArrival
from .ids import IdSource
from .network import SimulatedDocument, SimulatedNetwork
from .provider import SimulatedProvider
from .recorder import ExchangeLog
from .scenarios import scenarios_for_operations
from .services import SERVICES, Service, Settings, Webhook, service_class
from .services.pec import PecMailbox

__all__ = ["SimulatedWire", "simulated_wire", "simulator_of", "simulated_providers", "simulated_scenarios"]


class SimulatedWire:
    """Un :class:`~einvoice.transport.wire.Wire` che non esce dalla macchina."""

    simulated = True

    def __init__(self, provider: SimulatedProvider) -> None:
        self.provider = provider

    def __repr__(self) -> str:
        return (f"SimulatedWire({self.provider.service.settings.key!r}, "
                f"scenario={self.provider.script.current.text!r})")

    # ── il protocollo ─────────────────────────────────────────────────
    def http(self, *, timeout: float = 30.0, verify: Any = True) -> Any:
        """Un ``httpx.AsyncClient`` le cui richieste arrivano al simulatore.

        ``verify`` è ignorato: il certificato del cliente lo guarda chi ha una
        connessione vera.
        """
        try:
            from ._httpx import simulated_client
        except ModuleNotFoundError as exc:
            if exc.name != "httpx":
                raise
            raise EInvoiceError("httpx non installato: `pip install einvoice[providers]`. Gli "
                                "adattatori lo usano anche col simulatore.") from exc
        return simulated_client(self.provider, timeout)

    def smtp(self, host: str, port: int, *, timeout: float = 30.0, security: str = "ssl",
             context: Any = None) -> Any:
        """Un collegamento come ``smtplib.SMTP`` verso la casella simulata."""
        return self.provider.mail().smtp()

    def imap(self, host: str, port: int, *, timeout: float = 30.0, security: str = "ssl",
             context: Any = None) -> Any:
        """Un collegamento come ``imaplib.IMAP4`` verso la casella simulata."""
        return self.provider.mail().imap()

    # ── guardare e comandare ──────────────────────────────────────────
    @property
    def log(self) -> ExchangeLog:
        """Gli scambi, senza credenziali."""
        return self.provider.log

    @property
    def documents(self) -> list[SimulatedDocument]:
        """I documenti che il fornitore ha preso in carico, dal più vecchio."""
        return self.provider.documents

    def document(self, provider_id: str) -> SimulatedDocument:
        """:raises ProviderConfigError: il fornitore non l'ha mai visto."""
        return self.provider.document(provider_id)

    def deliver(self, content: bytes, *, filename: str, standard: str = "") -> SimulatedDocument:
        """Consegna un file a mano, dove il canale è una persona (il portale
        dell'Agenzia, la PEC di un altro programma): la rete lo controlla e il suo
        stato si legge con ``document.key``.

        :raises ProviderConfigError: questo fornitore riceve i documenti
            dall'adattatore.
        """
        return self.provider.deliver(content, filename=filename, standard=standard)

    def report(self, provider_id: str) -> dict[str, Any]:
        """Che cosa dice la rete di un documento: le regole non rispettate
        (``findings``, col codice e il rimedio), i passi già accaduti (``events``) e
        se ne arriveranno altri (``final``).

        :raises ProviderConfigError: non è un documento di questo fornitore.
        """
        return self.provider.report(provider_id)

    def receipts(self, provider_id: str) -> list[MockArtifact]:
        """Le ricevute emesse finora: i file con cui si prova chi le legge
        (:func:`einvoice.notifications.parse_sdi_receipt`).

        :raises ProviderConfigError: non è un documento di questo fornitore.
        """
        return self.provider.receipts(provider_id)

    @property
    def arrivals(self) -> list[SimulatedArrival]:
        """I documenti che il fornitore ha ricevuto, dal più vecchio: quelli d'esempio
        (:mod:`einvoice.simulator.arrivals`) e quelli di :meth:`arrive`. Di ognuno si vede
        se è stato confermato e che cosa gli si è risposto."""
        return self.provider.arrivals

    def arrive(self, content: bytes, *, filename: str = "", at: datetime | None = None) -> SimulatedArrival:
        """Fa arrivare un documento, adesso o quando si vuole: una fattura vera di cui
        provare la lettura, una firmata, una che non si legge.

        :raises ProviderConfigError: da questo fornitore non si ricevono documenti.
        """
        return self.provider.receive(content, filename=filename, at=at)

    def arrival_webhooks(self) -> list[Webhook]:
        """Le notifiche dei documenti ricevuti: ``payload`` va a ``parse_received``.
        Vuoto se il fornitore non ne manda."""
        return self.provider.arrival_webhooks()

    def now(self) -> datetime:
        """Che ore sono per il fornitore: con un ``MockClock``, quelle del suo."""
        return self.provider.network.now()

    @property
    def mailbox(self) -> PecMailbox:
        """La casella PEC: i messaggi arrivati, e il modo di farne arrivare altri."""
        return self.provider.mailbox

    def webhooks(self, provider_id: str | None = None) -> list[Webhook]:
        """Le notifiche accadute finora: ``payload`` va a ``parse_notification``,
        ``body`` e ``headers`` a un ricevitore HTTP."""
        return self.provider.webhooks(provider_id)

    def next_scenario(self, *scenarios: str) -> None:
        """Gli scenari dei prossimi invii, uno per invio, in coda a quelli già chiesti."""
        with self.provider.lock:
            self.provider.script.next_scenario(*scenarios)

    def advance(self, delta: timedelta | None = None, **kwargs: float) -> datetime:
        """Fa passare del tempo: ``advance(days=15)``.

        :raises ProviderConfigError: il filo usa l'orologio vero (serve
            ``clock=MockClock()``).
        """
        environment = self.provider.network.environment
        if not hasattr(environment.clock, "advance"):
            raise ProviderConfigError("advance() vuole un orologio simulato: "
                                      "simulated_wire(…, clock=MockClock())")
        return environment.advance(delta, **kwargs)


def _settings(provider: str | ProviderPreset, extra: Mapping[str, Any] | None,
              credentials: Mapping[str, Any] | None, **asked: Any) -> tuple[type[Service], Settings]:
    """Il servizio da simulare e ciò che il fornitore pretende."""
    preset = provider if isinstance(provider, ProviderPreset) else PROVIDER_PRESETS.get(
        str(provider).lower())
    key = preset.key if preset else str(provider).lower()
    service = service_class(key, preset, extra)
    if service is None:
        raise ProviderConfigError(
            f"Nessun simulatore per {key!r}. Disponibili: {', '.join(simulated_providers())}")
    return service, Settings(
        key=key, preset=preset, extra={**(preset.extra if preset else {}), **(extra or {})},
        credentials=dict(credentials or {}), **asked)


def simulated_wire(provider: str | ProviderPreset, *, scenario: str | Sequence[str] | None = "auto",
                   clock: Callable[[], datetime] | None = None,
                   step: timedelta | float | str | None = None, ids: IdSource | str | None = None,
                   extra: Mapping[str, Any] | None = None,
                   credentials: Mapping[str, Any] | None = None, provider_limits: bool = False,
                   remembers: bool = False, company_id: str | None = None,
                   samples: bool = True) -> SimulatedWire:
    """Un fornitore simulato, nuovo, dietro un filo.

    :param provider: un preset, la sua chiave, o la chiave di un trasporto
        (``"hub"``, ``"peppol"``).
    :param scenario: cosa succede agli invii (:mod:`einvoice.simulator.scenarios`):
        un nome, o una sequenza con un nome per invio.
    :param clock: l'orologio; un :class:`~einvoice.mock.MockClock` si fa avanzare
        a mano. Di norma quello vero.
    :param step: la distanza fra i passi della rete, in secondi o ``"nominal"``.
        Di norma tutto subito.
    :param ids: il seme degli identificativi. A parità di seme e di orologio,
        gli stessi.
    :param extra: i nomi dei campi, uniti a quelli del preset.
    :param credentials: le credenziali giuste (``api_key``, ``username``,
        ``password``…). Senza, una qualunque non vuota va bene.
    :param provider_limits: applica i limiti di frequenza che il fornitore
        documenta, dove sono noti.
    :param remembers: il filo vive a lungo e nessun altro leggerà i suoi
        documenti: identificativi più simili a quelli veri (Fatture in Cloud).
    :param company_id: la partita IVA di chi prova, a cui intestare le fatture d'esempio
        che riceve.
    :param samples: ``False`` = arriva solo ciò che si passa a :meth:`SimulatedWire.arrive`.
    :raises ProviderConfigError: fornitore senza simulatore, o scenario che non
        si legge.
    """
    service, settings = _settings(provider, extra, credentials, provider_limits=provider_limits,
                                  remembers=remembers, company_id=company_id or "", samples=samples)
    network = SimulatedNetwork(clock=clock, ids=ids)
    pace = step if step is not None else settings.extra.get("step_seconds")
    return SimulatedWire(SimulatedProvider(service(settings, network), scenario=scenario, step=pace))


def simulator_of(transport: Transport) -> SimulatedWire:
    """Il simulatore dietro un trasporto.

    :raises ProviderConfigError: il trasporto non ne usa uno.
    """
    wire = transport._gate.inner
    if not isinstance(wire, SimulatedWire):
        raise ProviderConfigError(
            f"{transport.name}: questo trasporto non usa il simulatore. Costruirlo con "
            "environment='simulator'.")
    return wire


def simulated_scenarios(provider: str | ProviderPreset) -> dict[str, str]:
    """Gli scenari che si possono chiedere a questo fornitore → che cosa succede, in
    italiano. Dove il file lo consegna una persona non ci sono guasti del canale.

    :raises ProviderConfigError: fornitore senza simulatore.
    """
    service, _settings_read = _settings(provider, None, None)
    return scenarios_for_operations(service.operations)


def simulated_providers() -> dict[str, str]:
    """Ogni fornitore che si può simulare → la forma che lo simula."""
    presets = {key: service_class(key, preset) for key, preset in PROVIDER_PRESETS.items()}
    return dict(sorted((key, service.shape) for key, service in {**SERVICES, **presets}.items() if service))
