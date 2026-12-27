"""Exception hierarchy for the e-invoice module.

Kept tiny and dependency-free so hosting platforms can catch a single base
(:class:`EInvoiceError`) or the specific subclasses.
"""
from __future__ import annotations

from typing import Any


class EInvoiceError(Exception):
    """Base class for every error raised by this module."""


class EInvoiceWarning(UserWarning):
    """La base degli avvisi del pacchetto: ciò che funziona e merita uno
    sguardo. Si governano come ogni avviso di Python (:mod:`warnings`)."""


class SandboxNotApplied(EInvoiceWarning):
    """``sandbox=True`` non ha spostato niente: il documento è vero.

    Succede con chi non pubblica un ambiente di prova, o lo sceglie con la
    credenziale. Dire l'ambiente per nome (``environment=``) toglie il dubbio:
    ``"sandbox"`` si ferma se la prova non si può garantire, ``"simulator"`` non
    esce dalla macchina, ``"production"`` è un documento vero.
    """


class ValidationError(EInvoiceError):
    """The invoice / party data is incomplete or inconsistent (raised before
    we ever hit the network or build XML)."""


class ProviderConfigError(EInvoiceError):
    """A provider was asked to do network I/O without the credentials /
    configuration it needs."""


class SandboxUnavailable(ProviderConfigError):
    """È stata chiesta una prova dove non la si può garantire.

    Il fornitore non ha un ambiente di prova, oppure ne ha uno che da qui non
    si riconosce: spedire vorrebbe dire rischiare un documento vero. Il
    messaggio dice perché e quali strade restano.
    """

    def __init__(self, message: str, *, provider: str | None = None,
                 sandbox_status: str | None = None, source: str | None = None):
        super().__init__(message)
        #: La chiave del preset (``fattura24``…), quando si conosce.
        self.provider = provider
        #: Una di :data:`~einvoice.transport.providers.SANDBOX_STATUSES`.
        self.sandbox_status = sandbox_status
        #: La pagina del fornitore dove è scritto.
        self.source = source


class ProductionBlocked(ProviderConfigError):
    """La produzione è stata chiesta in un processo che non può usarla
    (``EINVOICE_ENVIRONMENT``, ``EINVOICE_BLOCK_PRODUCTION``)."""


class ProviderError(EInvoiceError):
    """A transport/provider returned an error (HTTP, SDI rejection, auth …).

    Carries the normalized ``status`` and the raw provider payload so callers
    can log / surface the detail without re-parsing.

    Le sottoclassi dicono che cosa è successo, e quindi che cosa fare:

    ============================  ========================  ============================
    classe                        ``reason``                cosa fare
    ============================  ========================  ============================
    :class:`CredentialsRejected`  ``credentials_rejected``  correggere le credenziali
    :class:`RateLimited`          ``rate_limited``          aspettare ``retry_after`` secondi
    :class:`ProviderUnreachable`  ``unreachable``           rimandare più tardi
    :class:`DocumentRejected`     ``document_rejected``     correggere il documento
    :class:`OutcomeUnknown`       ``outcome_unknown``       verificare prima di rimandare
    :class:`NotSupported`         ``not_supported``         usare un'altra strada: qui non c'è
    :class:`ProviderError`        ``provider_error``        leggere il messaggio
    ============================  ========================  ============================

    ``reason`` è uguale per tutti i canali; ``code`` è quello del fornitore.
    """

    #: Perché, con un codice che non cambia: si può salvare e confrontare.
    reason: str = "provider_error"
    #: Niente è stato preso in carico: rimandare lo stesso documento non ne
    #: crea un secondo.
    retryable: bool = False

    def __init__(self, message: str, *, status: str = "error", raw: dict | None = None,
                 retry_after: float | None = None, code: str | int | None = None):
        super().__init__(message)
        self.status = status
        self.raw = raw or {}
        #: Secondi da aspettare, quando il fornitore li dice (``Retry-After``).
        self.retry_after = retry_after
        #: Il codice d'errore del fornitore, com'è scritto nella sua
        #: documentazione: ``EI03`` di SdICoop, ``4112`` dell'AEAT, ``0012`` di
        #: Aruba, ``550`` del server di posta. ``None`` dove l'adattatore non ne
        #: legge uno: allora resta ciò che è arrivato, in ``raw``.
        self.code = code


class CredentialsRejected(ProviderError):
    """Credenziali rifiutate, scadute o non abilitate a questa chiamata.

    Rimandare con le stesse non serve, e per qualche fornitore blocca l'account.
    """

    reason = "credentials_rejected"


class RateLimited(ProviderError):
    """Troppe richieste. Il documento non è stato preso in carico.

    ``retry_after`` è l'attesa detta dal fornitore. Ripetere prima allunga il
    blocco: Aruba, per esempio, a ogni tentativo fa ripartire l'ora.
    """

    reason = "rate_limited"
    retryable = True


class ProviderUnreachable(ProviderError):
    """Il servizio non c'è: rete, manutenzione, nessuna risposta all'accesso.

    Il documento non è partito, o il fornitore ha detto di non averlo preso.
    """

    reason = "unreachable"
    retryable = True


class DocumentRejected(ProviderError):
    """Il fornitore ha letto il documento e lo ha respinto: va corretto.

    È la risposta all'invio. Lo scarto di SdI arriva dopo, con lo stato o con
    una notifica.
    """

    reason = "document_rejected"


class OutcomeUnknown(ProviderError):
    """L'invio è partito e non si sa com'è finito.

    Il documento può essere arrivato: rimandarlo alla cieca è il modo in cui
    una vendita diventa due fatture. Si riprende con
    :meth:`~einvoice.transport.base.Transport.recover`, passando ``raw``.
    """

    reason = "outcome_unknown"

    def __init__(self, message: str, *, status: str = "unknown", raw: dict | None = None,
                 retry_after: float | None = None, code: str | int | None = None):
        super().__init__(message, status=status, raw={"outcome": "unknown", **(raw or {})},
                         retry_after=retry_after, code=code)
        #: Quando l'invio passava da :class:`~einvoice.engine.EInvoiceEngine`:
        #: il suo ``EngineResult``, col documento partito e il ciclo di vita.
        self.attempt: Any = None


class NotSupported(ProviderError):
    """Il fornitore non offre questa funzione, o il pacchetto non sa ancora usarla.

    Nessuna richiesta è partita. Che cosa si può fare lo dice prima
    :attr:`~einvoice.transport.base.Transport.operations`.
    """

    reason = "not_supported"


class WebhookRejected(EInvoiceError):
    """Una notifica che non si può dire arrivata dal fornitore: firma assente,
    sbagliata o troppo vecchia. Si risponde 401 e non si legge il contenuto."""


# Backwards-friendly alias: the transport layer raises the same type.
TransportError = ProviderError


class SigningUnavailable(EInvoiceError, RuntimeError):
    """Signing was requested but the ``[signing]`` extra is not installed.

    Inherits :class:`RuntimeError` as well, because that is what this module
    raised before the class existed and callers already catch it.

    It exists so a platform can tell "we cannot check this certificate here"
    apart from "this certificate is bad" — collapsing the two into one bare
    ``except Exception`` is how a corrupt P12 gets stored as if it were fine.
    """


class RenderError(EInvoiceError):
    """A country/format renderer could not produce the document."""


class IllegalTransition(EInvoiceError):
    """An invoice lifecycle transition is not allowed from the current state."""
