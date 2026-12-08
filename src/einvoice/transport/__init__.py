"""Transport adapters (channels)."""
from .aruba import ArubaTransport
from .base import (
    ArchiveStore,
    FileArchive,
    InvoiceStatus,
    ProviderConfig,
    Signer,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)
from .fattureincloud import FattureInCloudTransport, FattureInCloudXmlTransport
from .file_export import FileExportTransport
from .generic_hub import GenericHubTransport
from .pec import PecInvoice, PecMailboxRead, PecReceipt, PecTransport
from .peppol import PeppolTransport
from .providers import (
    PROVIDER_KINDS,
    PROVIDER_PRESETS,
    SANDBOX_ACCESS,
    SANDBOX_STATUSES,
    ProviderPreset,
    available_providers,
    preset_for,
    providers_for_country,
    providers_of_kind,
    transport_for_provider,
)
from .registry import available_transports, get_transport, register_transport
from .sdicoop import SdiCoopFault, SdiCoopMessage, SdiCoopTransport, parse_sdicoop_request, sdicoop_response
from .zucchetti import ZucchettiTransport

__all__ = [
    "Transport", "TransportConfig", "ProviderConfig",
    "SubmissionResult", "TransportStatus", "InvoiceStatus",
    "Signer", "ArchiveStore", "FileArchive",
    "FileExportTransport", "FattureInCloudTransport", "FattureInCloudXmlTransport",
    "ArubaTransport",
    "ZucchettiTransport", "PeppolTransport", "GenericHubTransport",
    "PecTransport", "PecMailboxRead", "PecReceipt", "PecInvoice",
    "SdiCoopTransport", "SdiCoopMessage", "SdiCoopFault", "parse_sdicoop_request", "sdicoop_response",
    "get_transport", "register_transport", "available_transports",
    "ProviderPreset", "PROVIDER_PRESETS", "PROVIDER_KINDS", "SANDBOX_STATUSES", "SANDBOX_ACCESS",
    "available_providers", "preset_for",
    "providers_for_country", "providers_of_kind", "transport_for_provider",
]
