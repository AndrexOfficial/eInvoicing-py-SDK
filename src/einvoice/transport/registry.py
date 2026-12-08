"""Transport registry — resolve a channel by name."""
from __future__ import annotations

from ..errors import ProviderConfigError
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
    # Same vendor, but uploads a pre-rendered FatturaPA instead of
    # letting FIC build one — for hosts that already persisted the XML.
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
    # Each needs at least ``base_url`` + a credential.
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


def available_transports() -> list[str]:
    return sorted(set(_REGISTRY) | set(_LAZY))


def register_transport(name: str, cls: type[Transport]) -> None:
    _REGISTRY[name.lower()] = cls


def get_transport(name: str, config: TransportConfig | None = None) -> Transport:
    key = (name or "").lower()
    cls = _resolve(key)
    if cls is None:
        raise ProviderConfigError(
            f"Transport sconosciuto: {name!r}. Disponibili: {', '.join(available_transports())}"
        )
    # The hub reads its own identity from the config, so a registry alias like
    # "infocert" keeps its name in results and error messages instead of "hub".
    return cls(config or TransportConfig(name=key))
