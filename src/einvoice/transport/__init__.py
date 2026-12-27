"""Transport adapters (channels)."""
from ..errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProductionBlocked,
    ProviderUnreachable,
    RateLimited,
    SandboxUnavailable,
    WebhookRejected,
)
from .account import ProviderAccount
from .aruba import ArubaTransport
from .base import (
    ArchiveStore,
    FileArchive,
    InvoiceStatus,
    ProviderConfig,
    Recovery,
    Signer,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
    idempotency_key,
)
from .diagnosis import Diagnosis, check_provider
from .environment import TEST, Environment, resolve_environment
from .events import RequestEvent
from .fattureincloud import FattureInCloudTransport, FattureInCloudXmlTransport
from .file_export import FileExportTransport
from .generic_hub import GenericHubTransport
from .inbound import (
    EVIDENCE_KINDS,
    OPERATIONS,
    RESPONSES,
    Evidence,
    ReceivedDocument,
    ReceivedPage,
    invoices_in,
)
from .pec import PecCertification, PecInvoice, PecMailboxRead, PecReceipt, PecTransport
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
    renderer_for_provider,
    transport_for_provider,
)
from .registry import available_transports, get_transport, register_transport
from .rehearsal import Rehearsal, RehearsalStep, rehearse, specimen_invoice, specimen_tax_id
from .sdicoop import SdiCoopFault, SdiCoopMessage, SdiCoopTransport, parse_sdicoop_request, sdicoop_response
from .trial import TRIAL_REASONS, Trial, trial_for
from .webhooks import VerifiedWebhook, verify_webhook
from .wire import NetworkWire, Wire
from .zucchetti import ZucchettiTransport

__all__ = [
    "Transport", "TransportConfig", "ProviderConfig",
    "SubmissionResult", "TransportStatus", "InvoiceStatus", "Recovery", "idempotency_key",
    "Signer", "ArchiveStore", "FileArchive",
    "FileExportTransport", "FattureInCloudTransport", "FattureInCloudXmlTransport",
    "ArubaTransport",
    "ZucchettiTransport", "PeppolTransport", "GenericHubTransport",
    "PecTransport", "PecMailboxRead", "PecReceipt", "PecInvoice", "PecCertification",
    "SdiCoopTransport", "SdiCoopMessage", "SdiCoopFault", "parse_sdicoop_request", "sdicoop_response",
    "Environment", "resolve_environment", "RequestEvent", "Wire", "NetworkWire",
    "SandboxUnavailable", "ProductionBlocked", "Diagnosis", "check_provider",
    "TEST", "TRIAL_REASONS", "Trial", "trial_for", "ProviderAccount",
    "Rehearsal", "RehearsalStep", "rehearse", "specimen_invoice", "specimen_tax_id",
    "OPERATIONS", "ReceivedDocument", "ReceivedPage", "invoices_in", "Evidence", "EVIDENCE_KINDS", "RESPONSES",
    "CredentialsRejected", "RateLimited", "ProviderUnreachable", "DocumentRejected", "OutcomeUnknown",
    "NotSupported",
    "verify_webhook", "VerifiedWebhook", "WebhookRejected",
    "get_transport", "register_transport", "available_transports",
    "ProviderPreset", "PROVIDER_PRESETS", "PROVIDER_KINDS", "SANDBOX_STATUSES", "SANDBOX_ACCESS",
    "available_providers", "preset_for",
    "providers_for_country", "providers_of_kind", "transport_for_provider", "renderer_for_provider",
]
