"""Transport adapter layer.

A transport delivers a :class:`~einvoice.formats.base.RenderedDocument` over a
channel — SdI (via intermediary/provider), a PEPPOL Access Point, a portal API,
or a plain file export — and normalizes outcomes (esiti) into
:class:`~einvoice.lifecycle.Notification`. Signing and conservazione are pluggable
via the :class:`Signer` / :class:`ArchiveStore` protocols.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import inspect
import logging
import os
import re
import sys
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Container, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

from ..errors import (
    CredentialsRejected,
    EInvoiceError,
    NotSupported,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice
from ._gate import Gate
from ._guard import Traffic, counted
from ._http import ODD_ANSWER, request_json
from .environment import Environment, is_real
from .events import RequestListener
from .inbound import OPERATIONS, RESPONSES, Evidence, ReceivedDocument, ReceivedPage
from .trial import Trial, is_simulated
from .wire import Wire

if TYPE_CHECKING:
    from ..formats.base import InvoiceRenderer
    from .diagnosis import Diagnosis
    from .presets.model import ProviderPreset

# Normalized transport statuses.
STATUS_EXPORTED = "exported"
STATUS_SUBMITTED = "submitted"
STATUS_PENDING = "pending"
STATUS_DELIVERED = "delivered"
STATUS_ACCEPTED = "accepted"
STATUS_REJECTED = "rejected"
STATUS_NOT_DELIVERED = "not_delivered"
STATUS_ERROR = "error"
STATUS_UNKNOWN = "unknown"


#: ``extra`` keys whose value is a credential (``p12``, ``client_key_password``,
#: ``sign_credential``, ``app_key``…): masked in ``repr``.
_SECRET_EXTRA = re.compile(
    r"pass(word|phrase)?|secret|token|api[_-]?key|credential|p12|pfx|private|pin\b|(^|[_-])key$",
    re.IGNORECASE,
)
#: ``https://utente:password@host``.
_URL_USER = re.compile(r"//[^/@\s]*@")
#: Le credenziali dell'accesso. Un fornitore ne vuole una forma sola: una chiave,
#: utente e password, identificativo e segreto dell'applicazione.
ACCESS_CREDENTIALS = frozenset({
    "api_key", "access_token", "username", "password", "client_id", "client_secret"})


@dataclass
class TransportConfig:
    """Come si raggiunge un fornitore: ambiente, indirizzo, credenziali.

    ``extra`` porta ciò che vale per un trasporto solo; ogni adattatore elenca le
    sue chiavi. Il ``repr`` non mostra i segreti.
    """

    name: str
    base_url: str | None = None
    api_key: str | None = None
    username: str | None = None
    password: str | None = None
    company_id: str | None = None
    sandbox: bool = True
    timeout: float = 30.0
    extra: dict = field(default_factory=dict)
    #: L'ambiente chiesto per nome, anche ``"test"`` (una prova, la più vicina al
    #: vero che si può garantire). ``None`` = lo dice ``sandbox``.
    environment: Environment | None = None
    #: Chi apre le connessioni. ``None`` = la rete vera.
    wire: Wire | None = None
    #: L'indirizzo di prova avuto dal fornitore, quando non è pubblico. Vale
    #: solo con l'ambiente ``sandbox``, dove prende il posto di ``base_url``.
    #: Si può mettere anche in ``extra``, con lo stesso nome.
    sandbox_base_url: str | None = None
    #: «Queste credenziali sono di prova»: serve dove prova e produzione hanno
    #: lo stesso indirizzo e la documentazione non dice come riconoscerle, e
    #: per un ``sandbox_base_url`` che sta sull'host della produzione.
    confirm_test_credentials: bool = False
    #: Chiamato per ogni richiesta con un
    #: :class:`~einvoice.transport.events.RequestEvent`, senza dati né segreti.
    on_request: RequestListener | None = None

    def __repr__(self) -> str:
        """Everything but the secrets.

        A configuration ends up in a log line, an exception or a debugger far
        more often than anyone plans, and the generated ``repr`` printed the API
        key, the mailbox password and the bytes of the PKCS#12 with its key.
        """
        def masked(key: object, value: object) -> object:
            if value in (None, "", b""):
                return value
            if isinstance(value, bytes | bytearray):
                return "***"
            name = str(key)
            # ``p12_path``, ``key_file``: where a secret is, not the secret.
            if _SECRET_EXTRA.search(name) and not name.endswith(("_path", "_file")):
                return "***"
            if name == "headers" and isinstance(value, dict):
                # Un'intestazione del fornitore è quasi sempre una credenziale,
                # e il suo nome non sempre lo dice.
                return dict.fromkeys(value, "***")
            if isinstance(value, dict):
                return {k: masked(k, v) for k, v in value.items()}
            if isinstance(value, str) and "://" in value:
                return _URL_USER.sub("//***@", value)
            return value

        extra = {k: masked(k, v) for k, v in self.extra.items()}
        return (f"TransportConfig(name={self.name!r}, base_url={masked('base_url', self.base_url)!r}, "
                f"api_key={masked('api_key', self.api_key)!r}, username={self.username!r}, "
                f"password={masked('password', self.password)!r}, "
                f"company_id={self.company_id!r}, sandbox={self.sandbox!r}, "
                f"timeout={self.timeout!r}, extra={extra!r}, "
                f"environment={str(self.environment) if self.environment else None!r}, "
                f"sandbox_base_url={masked('sandbox_base_url', self.sandbox_base_url)!r})")


# Back-compat alias.
ProviderConfig = TransportConfig


@dataclass
class SubmissionResult:
    """La ricevuta di un invio. ``status`` è una delle parole ``STATUS_*``."""

    transport: str
    status: str
    provider_id: str | None = None
    sdi_id: str | None = None
    filename: str | None = None
    message: str | None = None
    raw: dict = field(default_factory=dict)
    #: Dove è finito il documento: ``production``, ``sandbox``, ``simulator``.
    #: ``None`` = non si sa: un adattatore scritto fuori dal pacchetto ha aperto
    #: le connessioni da sé, senza ``self.wire``.
    environment: str | None = None
    #: Il documento partito davvero, quando non è quello consegnato: Fatture in
    #: Cloud scrive la propria FatturaPA. È quello da conservare. ``None`` = è
    #: partito il documento consegnato, o non è partito niente.
    transmitted: bytes | None = field(default=None, repr=False)
    #: Il fornitore ha creato il documento ma non l'ha mandato: si riprende con
    #: :meth:`Transport.resend`, che non ne crea un altro.
    resumable: bool = False

    @property
    def real(self) -> bool | None:
        """Il documento è vero: è andato in produzione. ``None`` = non si sa."""
        return is_real(self.environment)


@dataclass
class TransportStatus:
    """A che punto è un documento inviato, letto dal fornitore.

    ``sdi_status`` è la parola del fornitore, ``status`` quella del pacchetto.
    """

    transport: str
    provider_id: str | None
    status: str
    sdi_id: str | None = None
    sdi_status: str | None = None
    message: str | None = None
    raw: dict = field(default_factory=dict)
    #: L'ambiente a cui è stato chiesto lo stato.
    environment: str | None = None
    #: Il fornitore ha il documento ma non l'ha mandato: si riprende con
    #: :meth:`Transport.resend`.
    resumable: bool = False

    @property
    def real(self) -> bool | None:
        """Lo stato è di un documento vero. ``None`` = non si sa."""
        return is_real(self.environment)


InvoiceStatus = TransportStatus  # back-compat alias


@dataclass
class Recovery:
    """Che cosa si sa di un invio dall'esito sconosciuto (vedi
    :meth:`Transport.recover`)."""

    #: ``received``: il fornitore ha il documento, e ``result`` lo dice.
    #: ``not_received``: il fornitore non lo trova. ``unknown``: da qui non si
    #: può sapere.
    state: str
    #: Che cosa è risultato e che cosa fare, in una o due frasi.
    message: str
    result: SubmissionResult | None = None
    #: Rimandare **lo stesso** documento non ne crea un secondo.
    safe_to_resend: bool = False

    @classmethod
    def received(cls, result: SubmissionResult) -> Recovery:
        return cls("received", result.message or "Il fornitore ha il documento.", result)

    @classmethod
    def not_received(cls, message: str) -> Recovery:
        return cls("not_received", message, safe_to_resend=True)

    @classmethod
    def unknown(cls, message: str, *, safe_to_resend: bool = False) -> Recovery:
        return cls("unknown", message, safe_to_resend=safe_to_resend)


def idempotency_key(rendered: RenderedDocument, *scope: str | None) -> str:
    """Un UUID che dipende solo dal documento: lo stesso file ha la stessa
    chiave anche in un altro processo, uno corretto ne ha un'altra.

    Ha la forma della versione 4, l'unica che alcuni fornitori accettano
    (Avalara risponde 400 alle altre).
    """
    named = "\n".join(("einvoice", *(s or "" for s in scope), hashlib.sha256(rendered.content).hexdigest()))
    return str(uuid.UUID(bytes=hashlib.sha256(named.encode("utf-8")).digest()[:16], version=4))


@runtime_checkable
class Signer(Protocol):
    """Applies a qualified electronic signature (CAdES ``.p7m`` / XAdES)."""

    def sign(self, content: bytes, *, filename: str) -> tuple[bytes, str]:
        """Return ``(signed_bytes, signed_filename)``."""
        ...


@runtime_checkable
class ArchiveStore(Protocol):
    """Stores the document for conservazione a norma / audit."""

    async def store(self, rendered: RenderedDocument, invoice: Invoice, *,
                    result: SubmissionResult | None = None) -> str:
        """Return an archive reference (path / id)."""
        ...


def plain_filename(name: str) -> str:
    """``name`` if it is a bare file name, else :class:`ValidationError`.

    The transports that write to disk join it to their folder: a name with a
    separator or ``..`` in it (a ``RenderedDocument`` built by hand, a number
    used as a name) would write somewhere else.
    """
    from ..errors import ValidationError

    text = str(name or "")
    if (not text or text in (".", "..") or os.path.basename(text) != text
            or "/" in text or "\\" in text or "\x00" in text):
        raise ValidationError(f"nome di file non ammesso: {text!r} (solo il nome, senza cartelle)")
    return text


class FileArchive:
    """Minimal :class:`ArchiveStore` — writes the document to a directory.

    NOT certified conservazione a norma (that's a regulated 10-year service);
    a usable default for dev / audit export and a template for a real adapter.
    """

    def __init__(self, directory: str):
        self.directory = directory

    async def store(self, rendered, invoice, *, result=None) -> str:
        os.makedirs(self.directory, exist_ok=True)
        path = os.path.join(self.directory, plain_filename(rendered.filename))
        with open(path, "wb") as fh:
            fh.write(rendered.content)
        return path


_LOG = logging.getLogger("einvoice.transport")
_INTERRUPTED = ("invio interrotto quando il documento era già partito: può essere arrivato. Usare recover "
                "prima di ritrasmettere")
#: I metodi di ogni canale. Restituiscono sempre qualcosa da aspettare, anche se
#: chi li scrive non usa ``async def``.
_CONTRACT = frozenset({"transmit", "fetch_status", "recover", "check_access", "list_received",
                       "fetch_received", "confirm_received", "fetch_evidence", "send_response"})
#: Quelli che chiedono al fornitore di un documento, dal suo identificativo.
_ABOUT_ONE = frozenset({"fetch_status", "fetch_received", "confirm_received", "fetch_evidence", "send_response"})
#: Ogni funzione facoltativa e il metodo che la fa: chi non lo riscrive non ce l'ha.
_METHODS = {
    "status": "fetch_status", "notify": "parse_notification", "recover": "recover", "access": "check_access",
    "receive": "list_received", "confirm": "confirm_received", "evidence": "fetch_evidence",
    "respond": "send_response"}


def _stamped(method: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """``method`` con l'ambiente scritto sul risultato, se non c'è già, e con un
    :class:`~einvoice.errors.ProviderError` al posto dell'inciampo su una risposta
    che non ha la forma documentata: un ``AttributeError`` dopo l'invio farebbe
    credere che niente sia partito."""
    @functools.wraps(method)
    async def call(self: Transport, *args: Any, **kwargs: Any) -> Any:
        with counted() as traffic:
            try:
                answer = await method(self, *args, **kwargs)
            except EInvoiceError:
                raise
            except asyncio.CancelledError as exc:
                if traffic.documents:
                    _interrupted(self.name, exc)
                raise
            except ODD_ANSWER as exc:
                # Se niente è partito l'errore è di chi chiama. Un'eccezione che
                # l'adattatore si è scritto da sé passa com'è.
                if not traffic.asked or type(exc).__module__.partition(".")[0] not in sys.stdlib_module_names:
                    raise
                raise _odd_answer(self.name, exc, sent=traffic.documents > 0) from exc
        for found in _results_in(answer):
            if getattr(found, "environment", "") is None:
                with contextlib.suppress(AttributeError):  # un risultato che non si riscrive resta com'è
                    found.environment = self._stamp()
        return answer
    return call


def _results_in(answer: Any) -> Iterable[Any]:
    """Ciò che in una risposta porta l'ambiente: ``recover`` ha il risultato dentro la
    sua, un elenco ha i suoi documenti."""
    if isinstance(answer, Recovery):
        return (answer.result,)
    if isinstance(answer, ReceivedPage):
        return (answer, *answer.documents)
    return answer if isinstance(answer, list) else (answer,)


def _not_simulated(method: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Un metodo che non chiede a un fornitore vero di un documento simulato: chi passa
    dalle prove alla produzione ha ancora i loro identificativi da parte."""
    @functools.wraps(method)
    async def call(self: Transport, provider_id: str, *args: Any, **kwargs: Any) -> Any:
        gate = self.__dict__.get("_gate")
        if gate is None or gate.environment is Environment.SIMULATOR or not is_simulated(provider_id):
            return await method(self, provider_id, *args, **kwargs)
        why = f"{gate.name}: questo documento è di una prova simulata e il fornitore non lo conosce. "
        if method.__name__ != "fetch_status":
            raise ProviderError(why + "Si chiede con environment='simulator'.")
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN,
            environment=Environment.SIMULATOR.value,
            message=why + "Il suo stato si chiede con environment='simulator'.")
    return call


def _interrupted(name: str, exc: BaseException) -> None:
    """Chi interrompe un invio riceve la sua eccezione, non un ``OutcomeUnknown``:
    che il documento era partito lo dicono il log e una nota sull'eccezione."""
    if _INTERRUPTED in getattr(exc, "__notes__", ()):
        return  # l'ha già detto una chiamata annidata
    exc.add_note(_INTERRUPTED)
    _LOG.warning("%s: %s", name, _INTERRUPTED)


def may_have_left(transport: Any, traffic: Traffic) -> bool:
    """Durante un invio non finito un documento può essere partito: è stato
    contato, o le connessioni di questo canale non si vedono."""
    stamp = getattr(transport, "_stamp", None)
    return traffic.documents > 0 or stamp is None or stamp() is None


def _odd_answer(name: str, exc: Exception, *, sent: bool) -> ProviderError:
    # Il testo dell'eccezione può citare la risposta: resta nella causa.
    what = f"{name}: la risposta del fornitore non ha la forma attesa ({type(exc).__name__})."
    if not sent:
        return ProviderError(what)
    return OutcomeUnknown(f"{what} Il documento potrebbe essere arrivato: usare recover prima di ritrasmettere.")


class Transport(ABC):
    """Un canale. La configurazione passa da un cancello (:mod:`._gate`) che
    decide l'ambiente, sceglie gli indirizzi e rifiuta una prova che finirebbe
    in produzione.

    Gli attributi di classe qui sotto dicono al cancello cosa sa l'adattatore;
    uno scritto fuori dal pacchetto può non dichiararne nessuno, e in prova
    raggiunge solo ``sandbox_base_url``.
    """

    name: str = "base"

    #: I preset serviti (valori di ``ProviderPreset.transport``): da quelli si
    #: legge se il fornitore ha un ambiente di prova.
    preset_transports: ClassVar[tuple[str, ...]] = ()
    #: Il preset di riferimento quando la configurazione porta un altro nome.
    default_preset: ClassVar[str | None] = None
    #: Indirizzi che l'adattatore conosce oltre a quelli del preset.
    production_urls: ClassVar[tuple[str, ...]] = ()
    sandbox_urls: ClassVar[tuple[str, ...]] = ()
    #: Per un canale che ne ha uno solo (il mock non esce mai dalla macchina).
    only_environment: ClassVar[Environment | None] = None
    #: ``False`` per chi non apre connessioni (l'export su file).
    opens_connections: ClassVar[bool] = True
    #: Chi deve risultare trasmittente nel file (``IdTrasmittente``), quando il
    #: canale lo impone: ``get_renderer("fatturapa", transmitter=transport.transmitter)``.
    transmitter: ClassVar[tuple[str, str] | None] = None
    #: ``False`` per chi non può avere un indirizzo di prova (la PEC).
    can_reach_sandbox: ClassVar[bool] = True
    #: L'``extra`` del preset vale sotto a quello della configurazione.
    merges_preset_extra: ClassVar[bool] = False
    #: Le funzioni di :data:`~einvoice.transport.inbound.OPERATIONS` che un metodo c'è
    #: ma non sa fare: lo stato di un file che consegna una persona.
    without: ClassVar[frozenset[str]] = frozenset()
    #: Ciò che il simulatore usa al posto di una credenziale mancante.
    simulator_defaults: ClassVar[dict[str, Any]] = {
        "api_key": "simulator", "username": "simulator", "password": "simulator"}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Vale anche per un adattatore scritto fuori dal pacchetto.
        for name, method in tuple(vars(cls).items()):
            if (name in _CONTRACT and callable(method)) or (
                    not name.startswith("_") and inspect.iscoroutinefunction(method)):
                stamped = _stamped(method)
                setattr(cls, name, _not_simulated(stamped) if name in _ABOUT_ONE else stamped)

    def __init__(self, config: TransportConfig):
        self.config = config

    @property
    def config(self) -> TransportConfig:
        """La configurazione, coerente con l'ambiente: una copia di quella
        passata, che resta com'era."""
        return self._gate.config

    @config.setter
    def config(self, config: TransportConfig) -> None:
        self._gate = Gate(type(self), config)

    @property
    def environment(self) -> Any:
        """L'ambiente del trasporto, un :class:`~einvoice.transport.environment.Environment`
        (si confronta anche con la stringa: ``== "sandbox"``). ``"unknown"`` quando
        l'ambiente non è stato chiesto per nome e l'indirizzo è di chi chiama, o il
        documento è un file che consegnerà una persona."""
        return self.__dict__.get("_environment", self._gate.named)

    @environment.setter
    def environment(self, value: Any) -> None:
        self._environment = value

    @property
    def trial(self) -> Trial | None:
        """Dove si fa la prova e perché lì, per chi l'ha chiesta con
        ``environment="test"``. ``None`` negli altri casi."""
        return self._gate.trial

    @property
    def preset(self) -> ProviderPreset | None:
        """Il preset che descrive questo fornitore, se c'è."""
        return self._gate.preset

    @property
    def wire(self) -> Wire:
        """Chi apre le connessioni di questo trasporto, con i controlli
        dell'ambiente. Un adattatore non ne usa altri."""
        return self._gate.wire

    def route(self, typed: str | None, *, live: str | None = None, test: str | None = None,
              field: str = "base_url", declared: bool = False,
              simulated: str | None = None) -> str | None:
        """L'indirizzo da usare nell'ambiente chiesto (vedi :meth:`._gate.Gate.route`).

        :raises SandboxUnavailable: in prova, quando non è un indirizzo di
            prova documentato o dichiarato.
        """
        return self._gate.route(typed, live=live, test=test, field=field, declared=declared,
                                simulated=simulated)

    async def request_json(self, method: str, url: str, *, headers: dict | None = None, json: Any = None,
                           data: Any = None, content: bytes | None = None, files: Any = None,
                           params: dict | None = None, access: bool = False) -> dict:
        """Una richiesta HTTP con le regole del pacchetto, per chi scrive un
        adattatore.

        Passa da :attr:`wire`, quindi dai controlli dell'ambiente e dai log. Un
        invio non si ripete da solo, i segreti non entrano negli errori, e la
        causa di un errore è la sua classe (:mod:`einvoice.errors`). La risposta è
        un dizionario: un elenco sta sotto ``data``, ciò che non è JSON sotto
        ``_raw_text``. ``access=True`` è la chiamata di accesso: se la risposta si
        perde, nessun documento è partito.
        """
        return await request_json(method, url, headers=headers, json=json, data=data, content=content,
                                  files=files, params=params, access=access, timeout=self.config.timeout,
                                  wire=self.wire)

    @classmethod
    def declared_sandbox_url(cls, config: TransportConfig) -> str | None:
        """L'indirizzo di prova dichiarato per nome da chi chiama."""
        declared = config.sandbox_base_url or (config.extra or {}).get("sandbox_base_url")
        return str(declared) if declared else None

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        """Le credenziali di comodo da usare nel simulatore, se mancano."""
        return cls.simulator_defaults

    def _specimen_renderer(self, invoice: Invoice) -> InvoiceRenderer | None:
        """Con che cosa :func:`~einvoice.transport.rehearse` scrive il documento d'esempio, se il renderer
        della scheda non basta."""
        return None

    def _now(self) -> datetime:
        """Adesso, sull'orologio di chi risponde: il simulatore può averne uno suo."""
        clock = getattr(self._gate.inner, "now", None)
        return (clock() if callable(clock) else datetime.now(UTC)).astimezone(UTC)

    def _stamp(self) -> str | None:
        gate = self.__dict__.get("_gate")
        return gate.environment.value if gate is not None and gate.vouched and gate.known else None

    # ── che cosa sa fare ───────────────────────────────────────────────
    @property
    def operations(self) -> frozenset[str]:
        """Ciò che questo trasporto sa fare, fra le chiavi di
        :data:`~einvoice.transport.inbound.OPERATIONS`. Il resto solleva
        :class:`~einvoice.errors.NotSupported` senza chiamare nessuno."""
        return self.operations_for(self.preset, self.config.extra)

    @classmethod
    def operations_for(cls, preset: ProviderPreset | None,
                       extra: Mapping[str, Any] | None = None) -> frozenset[str]:
        """:attr:`operations` senza costruire il trasporto: con questo fornitore e
        queste opzioni."""
        own = {word for word, method in _METHODS.items()
               if getattr(cls, method) is not getattr(Transport, method)}
        if preset is None or not preset.contract_gap(extra or {}):
            own.add("send")
        return frozenset(own - cls.without)

    def _not_supported(self, operation: str, why: str = "") -> NotSupported:
        """L'errore di chi non ha una funzione. ``why`` è il motivo, quando ne manca una parte."""
        preset = self.preset
        # Dove la ricezione c'è già, che il fornitore prenda anche una conferma non è detto: non si promette.
        offered = (preset is not None and "receive" in preset.supports and operation in ("receive", "confirm")
                   and "receive" not in self.operations)
        said = f"«{why}»" if why else f"questo trasporto non sa farlo: «{OPERATIONS[operation]}»"
        more = " Il fornitore lo offre, e questo pacchetto non sa ancora usarlo." if offered else ""
        docs = f" Documentazione: {preset.docs_url}." if preset is not None and preset.docs_url else ""
        return NotSupported(f"{self.name}: {said}.{more}{docs}")

    # ── la diagnosi ────────────────────────────────────────────────────
    async def check(self, *, access: bool = True) -> Diagnosis:
        """Che cosa farebbe un invio, senza mandare niente: l'ambiente, gli
        indirizzi, le credenziali che mancano e, dove il fornitore documenta una
        chiamata di sola lettura, se l'accesso riesce. ``access=False`` non apre
        connessioni. Un accesso rifiutato è nel risultato, non un'eccezione.
        """
        from .diagnosis import diagnose

        return await diagnose(self, access=access)

    async def check_access(self) -> bool:
        """Prova le credenziali con la chiamata di sola lettura che il fornitore
        documenta. ``False`` = non ne documenta una, e niente è stato provato.

        :raises ProviderError: l'accesso non è riuscito, col motivo.
        """
        return False

    def addresses(self) -> tuple[str, ...]:
        """Gli indirizzi a cui vanno le richieste di questo trasporto."""
        return tuple(self._gate.addresses)

    @abstractmethod
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult: ...

    @abstractmethod
    async def fetch_status(self, provider_id: str) -> TransportStatus: ...

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Che fine ha fatto un invio dall'esito sconosciuto. Non rimanda mai
        niente: chiede al fornitore, dove si può, e dice che cosa fare.

        È la strada unica dopo :class:`~einvoice.errors.OutcomeUnknown`, per
        ogni canale::

            try:
                result = await transport.transmit(rendered, invoice)
            except OutcomeUnknown as exc:
                save(rendered, exc.raw)          # poi, dopo qualche minuto:
                found = await transport.recover(rendered, invoice, raw=exc.raw)
                if found.result is not None:
                    result = found.result        # era arrivato
                elif found.safe_to_resend:
                    result = await transport.transmit(rendered, invoice)
                else:
                    ask_a_person(found.message)

        ``rendered`` è **lo stesso** documento dell'invio, non uno prodotto di
        nuovo: nome del file e contenuto sono ciò che lo fa riconoscere.
        ``raw`` è quello dell'errore: porta la sessione KSeF e il ``Message-ID``
        della PEC. Conviene aspettare qualche minuto, perché un documento appena
        preso può non essere ancora nell'elenco.
        """
        return Recovery.unknown(
            f"{self.name}: questo fornitore non documenta un modo di cercare un documento inviato. "
            "Aspettare la notifica o controllare nel suo pannello prima di ritrasmettere.")

    async def resend(self, rendered: RenderedDocument, invoice: Invoice, *,
                     raw: dict | None = None) -> SubmissionResult:
        """Riprova un invio dall'esito sconosciuto, quando una persona lo chiede.

        Prima cerca il documento (:meth:`recover`). Se il fornitore ce l'ha, il
        risultato è il suo e non parte niente; se non lo trova, o se da qui non si
        può sapere, lo rimanda. Dove non si può sapere decide chi chiama, dopo
        aver guardato nel pannello del fornitore.

        Non serve dopo uno scarto di SdI: lì il documento va corretto e mandato con
        :meth:`transmit`.

        :raises ProviderError: la ricerca non è riuscita. Non è partito niente.
        """
        found = await self.recover(rendered, invoice, raw=raw)
        return found.result if found.result is not None else await self.transmit(rendered, invoice)

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Una pagina dei documenti ricevuti, senza i file.

        :param after: ``next`` della pagina precedente.
        :param since: solo ciò che è arrivato da allora, dove il fornitore sa dirlo.
        :param limit: quante voci. Un fornitore può darne meno, o averne un numero fisso
            per pagina.
        :raises NotSupported: da qui non si ricevono documenti.
        """
        raise self._not_supported("receive")

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Un documento ricevuto, col suo file: quello originale, com'è arrivato.

        :raises NotSupported: da qui non si ricevono documenti.
        """
        raise self._not_supported("receive")

    async def confirm_received(self, provider_id: str) -> None:
        """Segna un documento come preso, dove il fornitore tiene il segno: dopo averlo
        registrato, non prima. Ripeterlo non fa danni.

        :raises NotSupported: questo fornitore non tiene il segno.
        """
        raise self._not_supported("confirm")

    async def received(self, *, since: date | datetime | None = None, confirm: bool = False,
                       skip: Container[str] = ()) -> AsyncIterator[ReceivedDocument]:
        """I documenti ricevuti, uno alla volta, col loro file.

        Uno che non si scarica arriva lo stesso, con ``problem`` al posto del file: non
        nasconde quelli dopo. Credenziali rifiutate, troppe richieste e un servizio che
        non risponde fermano invece tutto, perché varrebbero anche per gli altri. Dove il
        fornitore ammette poche letture al minuto (Aruba, Fatture in Cloud, Invoicetronic)
        si aspetta che il limite passi, e si riprende.

        :param skip: i ``provider_id`` dei documenti che chi chiama ha già: non si
            riscaricano e non si confermano. Serve dove lo scarico si paga o conta fra
            poche richieste, e ``since`` torna indietro di qualche giorno.
        :param confirm: dà solo i documenti non ancora presi, e segna ognuno come
            preso quando chi legge chiede il seguente, cioè quando ha finito col
            precedente. Chi si interrompe lo ritrova la volta dopo. L'ultimo si
            conferma alla fine del ciclo: uscire con ``break`` non lo conferma.
        :raises NotSupported: da qui non si ricevono documenti, o con ``confirm`` il
            fornitore non tiene il segno (``"confirm" in transport.operations``).
        """
        if confirm and "confirm" not in self.operations:
            raise self._not_supported("confirm")
        seen: set[str] = set()
        while True:
            taken = 0
            async for entry in self._entries(since, seen, at_once=confirm):
                seen.add(entry.provider_id)
                if entry.provider_id in skip:
                    continue
                document = await self._downloaded(entry)
                yield document
                if confirm and not document.problem:
                    await self.confirm_received(document.provider_id)
                    taken += 1
            if not taken:  # ne possono essere arrivati altri, o l'elenco ne dà pochi per volta
                return

    async def _entries(self, since: date | datetime | None, seen: set[str], *,
                       at_once: bool) -> AsyncIterator[ReceivedDocument]:
        """Le voci mai viste. ``at_once`` legge tutte le pagine prima di dare la prima:
        confermare un documento può spostare le pagine che restano."""
        kept: list[ReceivedDocument] = []
        after: str | None = None
        while True:
            page = await self.list_received(after=after, since=since)
            fresh = [entry for entry in page.documents
                     if entry.provider_id not in seen and not (at_once and entry.confirmed)]
            if at_once:
                kept += fresh
            else:
                for entry in fresh:
                    yield entry
            if page.next is None or page.next == after:
                break
            after = page.next
        for entry in {entry.provider_id: entry for entry in kept}.values():
            yield entry

    async def _downloaded(self, entry: ReceivedDocument) -> ReceivedDocument:
        """Il documento di una voce: ciò che il file non dice resta quello dell'elenco."""
        try:
            document = entry if entry.content is not None else await self.fetch_received(entry.provider_id)
        except (CredentialsRejected, RateLimited, ProviderUnreachable):
            raise
        except ProviderError as exc:
            return replace(entry, problem=str(exc))
        known = {name: getattr(entry, name) for name in (
            "filename", "received_at", "sdi_id", "sender", "number", "issued_on", "confirmed")
            if getattr(document, name) in (None, "")}
        return replace(document, **known, raw={**entry.raw, **document.raw})

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """Il documento che una notifica annuncia, senza il file: si scarica con
        :meth:`fetch_received`. ``None`` se la notifica parla d'altro.

        Come :meth:`parse_notification`, si legge dopo aver verificato chi la manda.
        """
        return None

    # ── prove e risposte ───────────────────────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Le prove di un documento inviato, da conservare insieme a lui: le ricevute
        dell'autorità, l'originale col suo sigillo, la consegna sulla rete. Vuoto se
        non ce ne sono ancora.

        :raises NotSupported: da qui non si scaricano.
        """
        raise self._not_supported("evidence")

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a una fattura. Chi l'ha ricevuta la accetta, la rifiuta o dice di
        averla pagata; chi l'ha inviata dice di averla incassata, dove la legge lo vuole
        (in Francia, ``collected``).

        :param response: una chiave di :data:`~einvoice.transport.inbound.RESPONSES`.
        :param reason: il codice del motivo, nel vocabolario del fornitore.
        :param note: il motivo a parole.
        :raises ValueError: risposta sconosciuta.
        :raises NotSupported: questo fornitore non manda risposte, o non questa.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        raise self._not_supported("respond")

    def parse_notification(self, payload: dict) -> Notification | None:
        """Normalize a provider webhook/notification payload. Default: none.

        Il contenuto si legge dopo aver verificato chi lo manda
        (:func:`einvoice.transport.webhooks.verify_webhook`).
        """
        return None
