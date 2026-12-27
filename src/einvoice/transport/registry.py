"""Transport registry — resolve a channel by name."""
from __future__ import annotations

from ..errors import ProviderConfigError
from ._legacy import calls_a_gateway
from .adapters import adapter_class
from .aruba import ArubaTransport
from .base import Transport, TransportConfig
from .fattureincloud import FattureInCloudTransport, FattureInCloudXmlTransport
from .file_export import FileExportTransport
from .generic_hub import GenericHubTransport
from .ksef import KsefTransport
from .pec import PecTransport
from .peppol import PeppolTransport
from .sdicoop import SdiCoopTransport
from .zucchetti import ZucchettiTransport

_REGISTRY: dict[str, type[Transport]] = {
    "file": FileExportTransport,
    "file_export": FileExportTransport,
    "xml_export": FileExportTransport,
    "fattureincloud": FattureInCloudTransport,
    # Same vendor, for hosts that already rendered and persisted the XML.
    "fattureincloud_xml": FattureInCloudXmlTransport,
    "aruba": ArubaTransport,
    "zucchetti": ZucchettiTransport,
    "peppol": PeppolTransport,
    # Polonia: KSeF 2.0, sessione interattiva con token KSeF (FA(3) cifrata).
    "ksef": KsefTransport,
    "sdi": FattureInCloudTransport,  # default SdI channel = via provider; override as needed
    # Direct to SdI, no intermediary: PEC from the customer's own mailbox
    # (free, no accreditation) and SdICoop (SOAP on mutual TLS, accredited
    # channels only). See docs/SDI.md.
    "pec": PecTransport,
    "sdi_pec": PecTransport,
    "sdicoop": SdiCoopTransport,
    # Intermediaries with no bespoke adapter. They share one REST shape, so they
    # run on the configurable hub rather than on vendor modules written against
    # contracts we cannot test — see ``generic_hub`` for the ``extra`` knobs.
    # Each needs at least ``base_url`` + a credential. Those whose published contract
    # has another shape have a module in ``adapters``, found by the preset's name.
    "hub": GenericHubTransport,
    "infocert": GenericHubTransport,
    "notartel": GenericHubTransport,
    "wolters_kluwer": GenericHubTransport,
}


#: Channels resolved on first use rather than imported here.
#:
#: The mock environment depends on most of the package (renderers, parsers,
#: country profiles), and this registry is imported by all of it: importing it
#: eagerly would be a cycle. It also keeps a test double out of the import
#: path of a production process that never asks for it.
_LAZY: dict[str, str] = {
    "mock": "einvoice.mock.transport:MockTransport",
    "sandbox": "einvoice.mock.transport:MockTransport",
    # Spagna: registri VERI*FACTU all'AEAT (SOAP su TLS con certificato).
    "verifactu": "einvoice.transport.verifactu:VerifactuTransport",
}


def _resolve(key: str) -> type[Transport] | None:
    cls = _REGISTRY.get(key)
    if cls is None and key in _LAZY:
        from importlib import import_module

        module, _, name = _LAZY[key].partition(":")
        cls = getattr(import_module(module), name)
        _REGISTRY[key] = cls
    return cls


def transport_class(name: str) -> type[Transport]:
    """The adapter registered under ``name``.

    :raises ProviderConfigError: nothing is.
    """
    cls = _resolve((name or "").lower())
    if cls is None:
        raise ProviderConfigError(
            f"Transport sconosciuto: {name!r}. Disponibili: {', '.join(available_transports())}"
        )
    return cls


def class_for(name: str, config: TransportConfig) -> type[Transport]:
    """The adapter that serves ``config``: the one registered under ``name``, unless the
    provider named in the configuration has its own (:mod:`.adapters`).

    :raises ProviderConfigError: nothing is registered under ``name``.
    """
    cls = transport_class(name)
    if cls is FileExportTransport and calls_a_gateway(config):
        return GenericHubTransport
    return (adapter_class(config) or cls) if cls is GenericHubTransport else cls


def available_transports() -> list[str]:
    """I nomi che :func:`get_transport` accetta."""
    return sorted(set(_REGISTRY) | set(_LAZY))


def register_transport(name: str, cls: type[Transport]) -> None:
    """Registra un adattatore scritto fuori dal pacchetto."""
    _REGISTRY[name.lower()] = cls


def get_transport(name: str, config: TransportConfig | None = None) -> Transport:
    """Costruisce l'adattatore registrato come ``name``.

    :raises ProviderConfigError: il nome non c'è, o la configurazione non basta.
    """
    key = (name or "").lower()
    config = config or TransportConfig(name=key)
    # The hub reads its own identity from the config, so a registry alias like
    # "infocert" keeps its name in results and error messages instead of "hub".
    return class_for(key, config)(config)
