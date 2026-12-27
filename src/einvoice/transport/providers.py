"""Named presets for e-invoicing platforms — Fiscozen, Storecove, Chorus Pro, …

A :class:`~einvoice.transport.base.Transport` needs a base URL, an auth scheme
and a set of field names. Working those out for each vendor is the tedious part
of an integration, and getting one wrong fails at the worst moment. A preset
records that knowledge once:

    from einvoice.transport import transport_for_provider

    t = transport_for_provider("fiscozen", api_key="…",
                               base_url="https://…")   # per-account host
    await t.transmit(rendered, invoice)

Each preset states which **renderer** to pair with it, which **credentials** it
needs, and — the field that matters most — whether its endpoints are
:attr:`~ProviderPreset.endpoints_verified`.

**Why that flag exists.** Most of these vendors publish their API contract only
to account holders, and several change paths between plan tiers. Shipping a
confident-looking URL for an endpoint nobody here has called would produce a
library that looks integrated and fails on first use, which is worse than one
that says "supply your base_url and check these two field names". So:

``endpoints_verified=True``
    The flow is implemented against a published contract and exercised by the
    package's own tests.
``endpoints_verified=False``
    The *shape* is right — this is the transport and these are the credentials
    — but confirm the paths against your account's documentation before going
    live. ``base_url`` is usually required from you for exactly this reason.

Adding a platform is a dict entry, not a module, whenever it follows the common
"POST base64 XML, poll a document endpoint" REST shape. Write a dedicated
:class:`Transport` only when the flow genuinely differs.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..errors import ProviderConfigError
from ._legacy import is_legacy
from ._refusals import sandbox_refusal
from .base import Transport, TransportConfig
from .environment import Environment, is_test, resolve_environment
from .events import RequestListener
from .presets import PROVIDER_PRESETS
from .presets.model import (
    PROVIDER_KINDS,
    SANDBOX_ACCESS,
    SANDBOX_CHECKED_ON,
    SANDBOX_STATUSES,
    ProviderPreset,
    _sandbox,  # noqa: F401 — importabile da qui fino alla 0.12
)
from .registry import class_for, get_transport
from .trial import settle
from .wire import Wire

if TYPE_CHECKING:
    from ..formats.base import InvoiceRenderer
    from ..models import Invoice

__all__ = [
    "ProviderPreset",
    "PROVIDER_PRESETS",
    "PROVIDER_KINDS",
    "available_providers",
    "preset_for",
    "transport_for_provider",
    "renderer_for_provider",
    "providers_for_country",
    "providers_of_kind",
    "SANDBOX_STATUSES",
    "SANDBOX_ACCESS",
    "SANDBOX_CHECKED_ON",
]


def available_providers() -> list[str]:
    """Le chiavi dei fornitori conosciuti, in ordine alfabetico."""
    return sorted(PROVIDER_PRESETS)


def providers_for_country(country_code: str, *, kind: str | None = None) -> list[ProviderPreset]:
    """Presets serving a country, the ones that name it first.

    A platform that lists the country explicitly is almost always the better
    starting point than a global aggregator, so ordering carries information
    here rather than being cosmetic.
    """
    code = (country_code or "").upper()
    chosen = [p for p in PROVIDER_PRESETS.values()
              if p.serves(code) and (kind is None or p.kind == kind)]
    national = sorted((p for p in chosen if code in p.countries), key=lambda p: p.key)
    wide = sorted((p for p in chosen if code not in p.countries), key=lambda p: p.key)
    return national + wide


def providers_of_kind(kind: str) -> list[ProviderPreset]:
    """Presets of one :data:`PROVIDER_KINDS` category."""
    if kind not in PROVIDER_KINDS:
        raise ProviderConfigError(
            f"Categoria sconosciuta: {kind!r}. Disponibili: {', '.join(sorted(PROVIDER_KINDS))}"
        )
    return sorted((p for p in PROVIDER_PRESETS.values() if p.kind == kind),
                  key=lambda p: p.key)


def preset_for(key: str) -> ProviderPreset:
    """La scheda di un fornitore.

    :raises ProviderConfigError: la chiave non c'è; l'errore elenca le altre.
    """
    preset = PROVIDER_PRESETS.get((key or "").lower())
    if preset is None:
        raise ProviderConfigError(
            f"Piattaforma sconosciuta: {key!r}. "
            f"Disponibili: {', '.join(available_providers())}"
        )
    return preset


def transport_for_provider(key: str, *, sandbox: bool = True,
                           environment: Environment | str | None = None,
                           sandbox_base_url: str | None = None,
                           confirm_test_credentials: bool = False,
                           scenario: str | None = None, wire: Wire | None = None,
                           on_request: RequestListener | None = None,
                           **credentials: Any) -> Transport:
    """Ready-to-use transport for a named platform.

    ``credentials`` takes the preset's required keys plus an optional
    ``base_url`` (your account's host), ``timeout`` and ``extra`` (the adapter's
    options, merged over the preset's own).

    ``environment`` dice dove finiscono i documenti, ed è il modo consigliato:

    * ``"production"``: sono veri;
    * ``"test"``: è una prova, con qualunque fornitore. Va nel suo ambiente di prova
      quando ciò che è stato passato basta a garantirlo, altrimenti nel simulatore;
      ``transport.trial`` dice quale e perché (:mod:`einvoice.transport.trial`);
    * ``"sandbox"``: l'ambiente di prova del fornitore, o un rifiuto che dice
      perché non si può garantire. Dove l'indirizzo non è pubblico si passa
      ``sandbox_base_url``; dove prova e produzione hanno lo stesso indirizzo e
      la documentazione non distingue le credenziali, o ``sandbox_base_url`` sta
      sull'host della produzione, ``confirm_test_credentials=True``;
    * ``"simulator"``: il simulatore di questo pacchetto. Non servono
      credenziali e niente esce dalla macchina. ``scenario`` decide l'esito.

    **Senza ``environment``** vale ``sandbox``, come fino alla 0.12: porta
    all'indirizzo di prova dove il fornitore ne pubblica uno, e altrove i
    documenti sono veri. Lì un avviso (:class:`~einvoice.errors.SandboxNotApplied`)
    lo dice.

    :raises SandboxUnavailable: la prova chiesta per nome non si può garantire.
    :raises ProductionBlocked: ``EINVOICE_ENVIRONMENT`` o
        ``EINVOICE_BLOCK_PRODUCTION`` fermano la produzione.
    :raises ProviderConfigError: manca una credenziale o, con ``environment``,
        c'è un argomento che nessuno legge.
    """
    preset = preset_for(key)
    if scenario is not None:
        credentials["extra"] = {**(credentials.get("extra") or {}), "scenario": scenario}
    asked, trial = preset._asked(
        credentials, sandbox=sandbox, wire=wire, environment=environment, sandbox_base_url=sandbox_base_url,
        confirm_test_credentials=confirm_test_credentials), None
    cls = class_for(preset.transport, asked)
    if is_test(environment):
        preset.refuse_unknown(credentials)
        asked, trial = settle(cls, preset, asked)
        environment, wire, credentials["base_url"] = asked.environment, asked.wire, asked.base_url
    if not is_legacy(asked):
        preset.refuse_unknown(credentials)
        _refuse_early(cls, preset, asked)
    config = preset.config(sandbox=sandbox, environment=environment, wire=wire,
                           sandbox_base_url=sandbox_base_url, on_request=on_request,
                           confirm_test_credentials=confirm_test_credentials, **credentials)
    transport = get_transport(preset.transport, config)
    transport._gate.trial = trial
    return transport


def renderer_for_provider(key: str, invoice: Invoice, *, b2g: bool | None = None,
                          **options: Any) -> InvoiceRenderer:
    """Il renderer di un documento per questo fornitore: la sintassi che accetta
    (:attr:`ProviderPreset.renderer`) con la specifica del paese di chi emette.

    ``get_renderer(preset.renderer)`` dà il formato e basta: a e-Factura serve la CIUS-RO, a
    un ente olandese la NLCIUS, a SdI via Aruba il trasmittente giusto, e senza il
    documento è scartato. Fra due paesi diversi vale la sintassi di Peppol.

    :param b2g: il cliente è un ente pubblico. Di norma lo dicono il formato di trasmissione
        della fattura e il fornitore, quando è un portale nazionale.
    :param options: gli argomenti del renderer (VERI*FACTU vuole ``software`` e ``previous``).
    :raises ProviderConfigError: fornitore sconosciuto.
    """
    from ..countries import renderer_for_country
    from ..enums import TransmissionFormat
    from ..formats import get_renderer

    preset = preset_for(key)
    if preset.renderer not in ("ubl", "cii"):
        transmitter = class_for(preset.transport, TransportConfig(name=preset.key)).transmitter
        if transmitter is not None and preset.renderer == "fatturapa":
            options.setdefault("transmitter", transmitter)
        return get_renderer(preset.renderer, **options)
    portal = preset.kind == "national_portal"
    public = b2g if b2g is not None else portal or invoice.transmission_format is TransmissionFormat.PA
    seller, buyer = invoice.seller.country_code, invoice.buyer.country_code
    if not portal and not public and (seller or "").upper() != (buyer or "").upper():
        return get_renderer(preset.renderer, **options)
    return renderer_for_country(seller, b2g=public, standard=preset.renderer, **options)


def _refuse_early(cls: type[Transport], preset: ProviderPreset, asked: TransportConfig) -> None:
    """Una prova che non c'è si dice prima delle credenziali: chiedere una chiave
    per poi rifiutare fa perdere un giro."""
    if (asked.wire is not None and asked.wire.simulated) or not cls.opens_connections:
        return
    named = asked.environment is not None
    if resolve_environment(asked.environment, None if named and asked.sandbox else asked.sandbox) is (
            Environment.SANDBOX):
        refusal = sandbox_refusal(preset.name, preset, reachable=cls.can_reach_sandbox, extra=asked.extra,
                                  declared=cls.declared_sandbox_url(asked))
        if refusal is not None:
            raise refusal
