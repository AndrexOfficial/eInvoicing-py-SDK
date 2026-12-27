"""einvoice — multichannel electronic-invoicing engine (standalone, reusable).

Three layers, mix and match:

  * **Core domain** (zero deps): one country-neutral, EN 16931-aligned
    :class:`Invoice` model + a unified state machine (:class:`Lifecycle`).
  * **Format renderers** (zero deps): turn the model into a standard's bytes —
    ``fatturapa`` (Italy/SdI, full 1.2.3 code lists: TD01–TD29, N1–N7 dotted,
    MP01–MP23, cassa previdenziale, sconti di linea, art. 73 …, plus the
    simplified invoice FSM10 for TD07–TD09) and ``ubl``
    (Peppol BIS Billing 3.0 / EN 16931, Invoice + CreditNote roots, Peppol
    EAS endpoints, VAT categories S/Z/E/AE/K/G/O). Add more.
  * **Transport channels** (optional ``httpx``): deliver the document — SdI via
    provider (FattureInCloud / Aruba / Zucchetti), PEPPOL Access Point, or a
    plain file export — with normalized notifications, signing and archival hooks.

Glue them with the :class:`EInvoiceEngine`, or use any layer standalone.

Quick start (one-call XML)::

    from einvoice import Invoice, Party, Address, LineItem, build_fattura_xml
    xml = build_fattura_xml(invoice)        # FatturaPA bytes, ready to upload

Quick start (engine)::

    from einvoice import EInvoiceEngine
    from einvoice.formats import get_renderer
    from einvoice.transport import get_transport, TransportConfig
    engine = EInvoiceEngine(get_renderer("fatturapa"),
                            get_transport("file", TransportConfig(name="file")))
    result = await engine.process(invoice)
"""
from .business import (
    BusinessType,
    VatScheme,
    business_profile,
    business_schemes,
    business_supplies,
    business_types,
)
from .commerce import (
    NumberFormat,
    Takings,
    advance_invoice,
    balance_invoice,
    check_sequence,
    daily_takings,
    debit_note_for,
    invoice_from_receipt,
    refund,
    simplified_eligibility,
)
from .conservation import (
    ConservationProvider,
    WebhookConservationProvider,
    build_conservation_package,
)
from .countries import (
    CIUS_RO_CUSTOMIZATION,
    COUNTRY_PROFILES,
    EU_COUNTRIES,
    EU_OSS_THRESHOLD,
    MANDATES_VERIFIED_AS_OF,
    NLCIUS_CUSTOMIZATION,
    PEPPOL_CUSTOMIZATION,
    XRECHNUNG_CUSTOMIZATION,
    CountryProfile,
    EInvoicingRegime,
    FiscalRules,
    profile_for,
    renderer_for_country,
    supported_countries,
    validate_tax_id,
)
from .devices import (
    CONNECTIONS,
    DEVICE_CAPABILITIES,
    DEVICE_KINDS,
    FISCAL_DEVICE_MODELS,
    FISCAL_DEVICE_REGIMES,
    FISCAL_DEVICES_VERIFIED_AS_OF,
    INTEGRATION_CHANNELS,
    POS_TERMINALS,
    REPORTING_KINDS,
    REQUIREMENT_KINDS,
    TERMINAL_CAPABILITIES,
    FiscalDeviceModel,
    FiscalDeviceRegime,
    PosTerminal,
    by_channel,
    countries_requiring_a_device,
    device_regime,
    devices_for_country,
    devices_of_kind,
    drivable_devices,
    fiscal_device_model,
    pos_terminal,
    programmable_terminals,
    terminals_for_country,
)
from .documents import (
    DeliveryLine,
    DeliveryNote,
    ProForma,
    Quote,
    can_transition,
    credit_note_for,
    deferred_invoice,
    document_kind,
    initial_status,
    next_statuses,
    transition,
)
from .engine import EInvoiceEngine, EngineResult
from .enums import (
    REGIMI_FISCALI,
    REGIMI_FISCALI_1_2_3,
    TESTO_UNICO_IVA_FROM,
    DocumentKind,
    DocumentStatus,
    DocumentType,
    FatturaPASchema,
    Freight,
    InvoiceState,
    NotificationType,
    PaymentMeans,
    TransmissionFormat,
    TransportBy,
    TransportReason,
    VatExigibility,
    VatNature,
    WithholdingType,
)
from .errors import (
    CredentialsRejected,
    DocumentRejected,
    EInvoiceError,
    EInvoiceWarning,
    IllegalTransition,
    NotSupported,
    OutcomeUnknown,
    ProductionBlocked,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    RenderError,
    SandboxNotApplied,
    SandboxUnavailable,
    SigningUnavailable,
    TransportError,
    ValidationError,
    WebhookRejected,
)
from .formats import (
    FACTURX_PROFILES,
    CiiRenderer,
    FatturaPARenderer,
    InvoiceRenderer,
    RenderedDocument,
    UblRenderer,
    available_renderers,
    build_cii_xml,
    build_fattura_xml,
    build_simplified_fattura_xml,
    build_ubl_xml,
    get_renderer,
    register_renderer,
)
from .formats.fatturapa import fatturapa_schema_for

# Polonia: KSeF FA(3) — scrivere, rileggere, verificare.
from .formats.ksef import (
    KsefDetails,
    KsefRenderer,
    build_ksef_xml,
    ksef_number_is_valid,
    ksef_verification_url,
)
from .formats.ksef_read import parse_ksef_xml, read_ksef_details
from .i18n import (
    DEFAULT_LOCALE,
    LOCALES,
    LOCALES_BY_COUNTRY,
    available_locales,
    catalog_for,
    locale_for_country,
    normalize_locale,
    translate,
    translation_keys,
)
from .lifecycle import Lifecycle, LifecycleEvent, Notification
from .models import (
    PEPPOL_EAS_BY_COUNTRY,
    Address,
    Advisory,
    AllowanceCharge,
    Attachment,
    BankAccount,
    Carrier,
    DocumentReference,
    Invoice,
    LineItem,
    Party,
    Payment,
    SocialSecurityFund,
    TransportDetails,
    VatSummary,
    WithholdingTax,
)
from .naming import sdi_filename, to_base36
from .notifications import (
    SDI_RECEIPT_TYPES,
    SdiError,
    SdiReceipt,
    parse_sdi_receipt,
    receipt_kind_from_filename,
)
from .onboarding import (
    SETUP_FLAGS,
    SetupStep,
    all_setup_guides,
    credential_fields,
    environment_choices,
    sandbox_fields,
    sandbox_steps,
    setup_caveats,
    setup_guide,
    setup_steps,
    trial_credential_fields,
)
from .parsing import (
    compare_declared_totals,
    detect_standard,
    parse_cii_xml,
    parse_fattura_batch,
    parse_fattura_xml,
    parse_invoice,
    parse_invoices,
    parse_ubl_xml,
)
from .pdf import (
    PdfBranding,
    PdfFontUnavailable,
    PdfUnavailable,
    delivery_note_pdf,
    document_pdf,
    font_for_text,
    invoice_pdf,
    locales_without_font,
    needs_unicode_font,
    proforma_pdf,
    quote_pdf,
    receipt_pdf,
    system_unicode_font,
)
from .pos import (
    CASH_LIMITS,
    LOTTERY_CODE_PATTERN,
    PAYMENT_MEANS_BY_POS,
    DepartmentTable,
    PaymentMeansMapping,
    PosPaymentMethod,
    ReceiptReference,
    VatDepartment,
    cash_limit,
    check_pos_alignment,
    link_receipt,
    payment_means_for,
    validate_lottery_code,
)
from .rates import (
    ALWAYS_STANDARD_RATED,
    COMMONLY_EXEMPT,
    COUNTRY_RATES,
    NO_NATIONAL_VAT,
    RATES_VERIFIED_AS_OF,
    ProductCategory,
    RateKind,
    VatRate,
    categories_for,
    rate_for,
    rates_for,
    standard_rate,
)
from .receipt import (
    CommercialDocument,
    ReceiptKind,
    ReceiptPayment,
    check_receipt,
    print_receipt,
    receipt_lines,
    returned_quantities,
)
from .reference import (
    all_country_references,
    all_device_references,
    all_provider_references,
    all_renderer_references,
    country_reference,
    device_reference,
    fiscal_device_catalogue,
    integrable_devices,
    locale_reference,
    pos_payment_reference,
    pos_terminal_catalogue,
    product_categories,
    provider_kind_reference,
    provider_reference,
    reference_metadata,
    renderer_reference,
)
from .sdi_codes import (
    SDI_ERRORS,
    SDI_ERRORS_VERIFIED_AGAINST,
    SdiErrorInfo,
    describe_sdi_error,
)
from .serde import (
    document_from_dict,
    document_from_json,
    document_to_dict,
    document_to_json,
    invoice_from_dict,
    invoice_from_json,
    invoice_to_dict,
    invoice_to_json,
    receipt_from_dict,
    receipt_to_dict,
)
from .signer import (
    P12Signer,
    SigningCertificate,
    extract_p7m,
    inspect_p12,
    is_p7m,
    sign_cades,
    sign_filename,
    unwrap_signed_file,
)
from .taxid import (
    CHECKSUM_COUNTRIES,
    normalize_tax_id,
    validate_codice_fiscale,
    validation_level,
)
from .transport import (
    PROVIDER_KINDS,
    PROVIDER_PRESETS,
    SANDBOX_ACCESS,
    SANDBOX_STATUSES,
    ArchiveStore,
    Diagnosis,
    Environment,
    Evidence,
    FileArchive,
    GenericHubTransport,
    PecInvoice,
    PecMailboxRead,
    PecReceipt,
    PecTransport,
    ProviderAccount,
    ProviderConfig,
    ProviderPreset,
    ReceivedDocument,
    ReceivedPage,
    Recovery,
    Rehearsal,
    RequestEvent,
    Signer,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
    Trial,
    VerifiedWebhook,
    available_providers,
    available_transports,
    check_provider,
    get_transport,
    invoices_in,
    preset_for,
    providers_for_country,
    providers_of_kind,
    register_transport,
    rehearse,
    renderer_for_provider,
    resolve_environment,
    specimen_invoice,
    transport_for_provider,
    trial_for,
    verify_webhook,
)
from .transport.sdicoop import (
    SdiCoopFault,
    SdiCoopMessage,
    SdiCoopTransport,
    parse_sdicoop_request,
    sdicoop_fault,
    sdicoop_response,
)

__version__ = "0.13.0"

__all__ = [
    "business_types",
    "business_supplies",
    "business_schemes",
    "business_profile",
    "VatScheme",
    "BusinessType",
    # domain
    "Invoice", "Party", "Address", "LineItem", "Payment", "VatSummary", "Advisory",
    "AllowanceCharge", "WithholdingTax", "SocialSecurityFund",
    "DocumentReference", "Attachment", "BankAccount", "PEPPOL_EAS_BY_COUNTRY",
    "Carrier", "TransportDetails",
    # i documenti intorno alla fattura: preventivo, pro forma, DDT
    "Quote", "ProForma", "DeliveryNote", "DeliveryLine", "deferred_invoice",
    "credit_note_for", "initial_status", "can_transition", "next_statuses",
    "transition", "document_kind", "DocumentKind", "DocumentStatus",
    "TransportBy", "TransportReason", "Freight",
    "quote_pdf", "proforma_pdf", "delivery_note_pdf", "document_pdf",
    "document_to_dict", "document_from_dict", "document_to_json", "document_from_json",
    # countries
    "CountryProfile", "EInvoicingRegime", "FiscalRules", "EU_OSS_THRESHOLD",
    "COUNTRY_PROFILES", "EU_COUNTRIES",
    # VAT rates by product category
    "ProductCategory", "RateKind", "VatRate", "COUNTRY_RATES", "NO_NATIONAL_VAT",
    "COMMONLY_EXEMPT", "ALWAYS_STANDARD_RATED", "RATES_VERIFIED_AS_OF",
    "rates_for", "rate_for", "standard_rate", "categories_for",
    "profile_for", "renderer_for_country", "supported_countries",
    "validate_tax_id", "normalize_tax_id", "validation_level",
    "CHECKSUM_COUNTRIES", "MANDATES_VERIFIED_AS_OF",
    "XRECHNUNG_CUSTOMIZATION", "PEPPOL_CUSTOMIZATION", "NLCIUS_CUSTOMIZATION",
    "CIUS_RO_CUSTOMIZATION",
    # signing + conservation
    "P12Signer", "sign_cades", "sign_filename", "inspect_p12", "SigningCertificate",
    "extract_p7m", "is_p7m", "unwrap_signed_file",
    # reference views (JSON-safe, for a host's fiscal-setup UI)
    "country_reference", "all_country_references", "product_categories",
    "reference_metadata",
    "device_reference", "all_device_references", "pos_payment_reference",
    # punto cassa: RT, reparti IVA, documento commerciale
    "PosPaymentMethod", "PaymentMeansMapping", "PAYMENT_MEANS_BY_POS",
    "payment_means_for", "VatDepartment", "DepartmentTable", "ReceiptReference",
    "link_receipt", "check_pos_alignment", "validate_lottery_code",
    "CASH_LIMITS", "cash_limit",
    # il documento commerciale e la sua copia stampabile
    "CommercialDocument", "ReceiptPayment", "receipt_lines", "print_receipt",
    "ReceiptKind", "returned_quantities", "receipt_to_dict", "receipt_from_dict",
    # ciò che un'attività emette oltre alla fattura semplice (0.11.0)
    "advance_invoice", "balance_invoice", "debit_note_for", "invoice_from_receipt",
    "simplified_eligibility", "refund", "NumberFormat", "check_sequence",
    "Takings", "daily_takings", "build_simplified_fattura_xml",
    # i codici di scarto di SdI, con cosa farne
    "SdiErrorInfo", "SDI_ERRORS", "SDI_ERRORS_VERIFIED_AGAINST", "describe_sdi_error",
    "validate_codice_fiscale",
    "check_receipt", "invoice_pdf", "receipt_pdf", "PdfBranding", "PdfUnavailable",
    "PdfFontUnavailable", "needs_unicode_font", "locales_without_font", "system_unicode_font", "font_for_text",
    "LOTTERY_CODE_PATTERN", "REQUIREMENT_KINDS", "REPORTING_KINDS",
    "CONNECTIONS", "DEVICE_CAPABILITIES", "LOCALES_BY_COUNTRY", "catalog_for",
    "translation_keys", "SETUP_FLAGS", "setup_steps", "setup_caveats", "sandbox_steps",
    "FiscalDeviceRegime", "FISCAL_DEVICE_REGIMES", "FISCAL_DEVICES_VERIFIED_AS_OF",
    "device_regime", "countries_requiring_a_device",
    # catalogo del ferro: chi produce cosa, che protocollo parla
    "FiscalDeviceModel", "PosTerminal", "FISCAL_DEVICE_MODELS", "POS_TERMINALS",
    "fiscal_device_model", "pos_terminal", "devices_for_country",
    "terminals_for_country", "fiscal_device_catalogue", "pos_terminal_catalogue",
    "TERMINAL_CAPABILITIES", "INTEGRATION_CHANNELS", "DEVICE_KINDS",
    "programmable_terminals", "drivable_devices", "by_channel", "devices_of_kind",
    "integrable_devices",
    "provider_reference", "all_provider_references", "provider_kind_reference",
    "renderer_reference", "all_renderer_references", "locale_reference",
    # setup guides + localized labels
    "SetupStep", "setup_guide", "all_setup_guides", "credential_fields", "sandbox_fields",
    "environment_choices", "trial_credential_fields",
    "translate", "available_locales", "normalize_locale", "locale_for_country",
    "LOCALES", "DEFAULT_LOCALE",
    "ConservationProvider", "WebhookConservationProvider", "build_conservation_package",
    # enums
    "DocumentType", "TransmissionFormat", "VatNature", "VatExigibility",
    "PaymentMeans", "WithholdingType", "InvoiceState", "NotificationType",
    "REGIMI_FISCALI",
    # FatturaPA 1.2.3 / 1.2.4 e testi unici dal 2027
    "FatturaPASchema", "REGIMI_FISCALI_1_2_3", "TESTO_UNICO_IVA_FROM", "fatturapa_schema_for",
    # lifecycle
    "Lifecycle", "LifecycleEvent", "Notification",
    # formats
    "build_fattura_xml", "build_ubl_xml", "build_cii_xml",
    "get_renderer", "register_renderer",
    "available_renderers", "RenderedDocument", "InvoiceRenderer",
    "FatturaPARenderer", "UblRenderer", "CiiRenderer", "FACTURX_PROFILES",
    "KsefRenderer", "KsefDetails", "build_ksef_xml", "parse_ksef_xml", "read_ksef_details",
    "ksef_verification_url", "ksef_number_is_valid",
    # transport
    "get_transport", "register_transport", "available_transports",
    "TransportConfig", "ProviderConfig", "SubmissionResult", "TransportStatus",
    "Transport", "Signer", "ArchiveStore", "FileArchive", "GenericHubTransport",
    # SdI diretto: PEC (casella del cliente) e SdICoop (canali accreditati)
    "PecTransport", "PecMailboxRead", "PecReceipt", "PecInvoice",
    "SdiCoopTransport", "SdiCoopMessage", "SdiCoopFault",
    "parse_sdicoop_request", "sdicoop_response", "sdicoop_fault",
    "SANDBOX_STATUSES", "SANDBOX_ACCESS",
    "ProviderPreset", "PROVIDER_PRESETS", "PROVIDER_KINDS",
    "available_providers", "preset_for",
    "providers_for_country", "providers_of_kind", "transport_for_provider",
    # engine
    "EInvoiceEngine", "EngineResult",
    # parsing (inbound)
    "parse_invoice", "parse_invoices", "parse_fattura_batch",
    # ricevute SdI: leggere la risposta, non solo mandare la domanda
    "SdiReceipt", "SdiError", "SDI_RECEIPT_TYPES", "parse_sdi_receipt",
    "receipt_kind_from_filename", "detect_standard", "parse_ubl_xml", "parse_cii_xml",
    "parse_fattura_xml", "compare_declared_totals",
    # naming + serde + errors
    "sdi_filename", "to_base36",
    "invoice_to_dict", "invoice_from_dict", "invoice_to_json", "invoice_from_json",
    "EInvoiceError", "ValidationError", "ProviderConfigError", "ProviderError",
    "TransportError", "RenderError", "IllegalTransition", "SigningUnavailable",
    # environments and what a provider answers (0.13)
    "Environment", "resolve_environment", "SandboxUnavailable", "ProductionBlocked",
    "EInvoiceWarning", "SandboxNotApplied",
    "Diagnosis", "check_provider", "Recovery", "RequestEvent",
    # a trial with any provider, that cannot become a real document (0.13)
    "Trial", "trial_for", "ProviderAccount", "rehearse", "Rehearsal", "specimen_invoice",
    "renderer_for_provider",
    "CredentialsRejected", "RateLimited", "ProviderUnreachable", "DocumentRejected", "OutcomeUnknown",
    # what arrives, and the proofs of what was sent (0.13)
    "ReceivedDocument", "ReceivedPage", "invoices_in", "Evidence", "NotSupported",
    "verify_webhook", "VerifiedWebhook", "WebhookRejected",
    "__version__",
]

# ── la fiscalità italiana dentro il documento (0.12.0) ────────────────────
# AltriDatiGestionali, dichiarazione d'intento, imposta di bollo, note di
# variazione (art. 26) e integrazioni/autofatture del ciclo passivo. In un
# blocco a sé, in coda, perché più lavori paralleli toccano questo file.
from .integrations import (
    INTEGRATION_TYPES,
    INTEGRATIONS_VERIFIED_AS_OF,
    integration_deadline,
    integration_for,
    regularization_self_invoice,
    self_consumption_invoice,
)
from .intent import (
    INTENT_DATA_TYPE,
    INTENT_VERIFIED_AS_OF,
    IntentDeclaration,
    IntentUsage,
    attach_intent,
    intent_references,
    intent_usage,
)
from .models import BUYER_ISSUED_TYPES, ManagementData
from .stamp_duty import (
    STAMP_DUTY_AMOUNT,
    STAMP_DUTY_EXCLUDED_REGIMES,
    STAMP_DUTY_EXCLUDED_TYPES,
    STAMP_DUTY_NATURES,
    STAMP_DUTY_THRESHOLD,
    STAMP_DUTY_VERIFIED_AS_OF,
    StampDutyAssessment,
    StampDutyExemption,
    apply_stamp_duty,
    assess_stamp_duty,
)
from .variations import VARIATIONS_VERIFIED_AS_OF, VariationReason

__all__ += [
    "ManagementData", "BUYER_ISSUED_TYPES",
    "IntentDeclaration", "IntentUsage", "INTENT_DATA_TYPE", "INTENT_VERIFIED_AS_OF",
    "attach_intent", "intent_references", "intent_usage",
    "StampDutyAssessment", "StampDutyExemption", "assess_stamp_duty", "apply_stamp_duty",
    "STAMP_DUTY_AMOUNT", "STAMP_DUTY_THRESHOLD", "STAMP_DUTY_NATURES",
    "STAMP_DUTY_EXCLUDED_TYPES", "STAMP_DUTY_EXCLUDED_REGIMES", "STAMP_DUTY_VERIFIED_AS_OF",
    "VariationReason", "VARIATIONS_VERIFIED_AS_OF",
    "integration_for", "regularization_self_invoice", "self_consumption_invoice",
    "integration_deadline", "INTEGRATION_TYPES", "INTEGRATIONS_VERIFIED_AS_OF",
]

# ── registri IVA, liquidazione, scadenzario e interessi di mora (0.12.0) ──
# I conti che un'attività fa coi documenti emessi e ricevuti. Blocco a sé, in
# coda, per lo stesso motivo di quello sopra.
from .payments import (  # noqa: E402
    ECB_REFERENCE_RATES,
    LATE_PAYMENT_SPREAD,
    LEGAL_INTEREST_RATES,
    PAYMENTS_VERIFIED_AS_OF,
    RATE_SOURCES,
    RECOVERY_COSTS_FLAT,
    Allocation,
    Collection,
    InstallmentStatus,
    InterestBasis,
    InterestPeriod,
    InvoiceBalance,
    LateInterest,
    OpenItem,
    PaymentStatus,
    Reconciliation,
    amount_due,
    declared_documents,
    due_dates,
    installment_plan,
    interest_rates_reference,
    invoice_balance,
    late_interest,
    late_interest_note,
    late_payment_rate,
    open_items,
    rates_known_until,
    reconcile,
)
from .vat_ledger import (  # noqa: E402
    ADVANCE_MINIMUM,
    ADVANCE_PERCENT,
    LEDGER_VERIFIED_AS_OF,
    LIPE_ROWS,
    MINIMUM_PAYMENT,
    QUARTERLY_INTEREST,
    AdvanceMethod,
    Chargeability,
    Frequency,
    LedgerRow,
    Purchase,
    Register,
    RegisterEntry,
    RegisterLine,
    Sale,
    TakingsDay,
    VatAdvance,
    VatLedger,
    VatMovement,
    VatPeriod,
    VatSettlement,
    analytical_advance,
    build_ledger,
    december_advance,
    historical_advance_base,
    lipe_label,
    scorporo,
    settle,
    settle_year,
    takings_days,
)

__all__ += [
    # registri IVA e liquidazione periodica
    "VatLedger", "build_ledger", "Sale", "Purchase", "TakingsDay", "takings_days",
    "Register", "RegisterEntry", "RegisterLine", "VatMovement", "LedgerRow", "Chargeability",
    "VatPeriod", "Frequency", "VatSettlement", "settle", "settle_year", "scorporo",
    "lipe_label", "LIPE_ROWS", "MINIMUM_PAYMENT", "QUARTERLY_INTEREST",
    "VatAdvance", "AdvanceMethod", "december_advance", "historical_advance_base",
    "analytical_advance", "ADVANCE_PERCENT", "ADVANCE_MINIMUM", "LEDGER_VERIFIED_AS_OF",
    # scadenzario, incassi e interessi di mora
    "amount_due", "due_dates", "installment_plan", "Collection", "PaymentStatus",
    "InstallmentStatus", "InvoiceBalance", "invoice_balance", "OpenItem", "Allocation",
    "Reconciliation", "open_items", "declared_documents", "reconcile",
    "InterestBasis", "InterestPeriod", "LateInterest", "late_interest", "late_payment_rate",
    "rates_known_until",
    "late_interest_note", "interest_rates_reference", "ECB_REFERENCE_RATES",
    "LATE_PAYMENT_SPREAD", "LEGAL_INTEREST_RATES", "RATE_SOURCES", "RECOVERY_COSTS_FLAT",
    "PAYMENTS_VERIFIED_AS_OF",
]

# ── vendite e rimborsi (0.12.0) ───────────────────────────────────────────
# Residuo stornabile, rimborsi, caparre, buoni corrispettivo e buoni pasto,
# conto diviso, abbonamenti, corrispettivi giornalieri. Blocco a sé, in coda,
# come quello sopra: più lavori paralleli toccano questo file.
from .bills import BillShare, BillSplit, SplitPart, split_bill  # noqa: E402
from .commerce import (  # noqa: E402
    MEAL_VOUCHER_OPTION_RATE,
    Refund,
    RegisterRate,
    RegisterTotals,
    advance_receipt,
    balance_receipt,
    plan_refund,
)
from .deposits import (  # noqa: E402
    Deposit,
    DepositForfeit,
    DepositKind,
    DepositRefund,
    collect_deposit,
    deposit_lines,
    deposit_payment,
    forfeit_deposit,
    refund_deposit,
)
from .documents import CreditBalance, LineBalance, RateBalance, credit_balance  # noqa: E402
from .pos import RT_FIELD_BY_POS  # noqa: E402
from .serde import deposit_from_dict, deposit_to_dict, voucher_from_dict, voucher_to_dict  # noqa: E402
from .subscriptions import (  # noqa: E402
    DayCount,
    PlanChange,
    Suspension,
    add_months,
    billing_period,
    change_plan,
    period_fraction,
    prorate,
    prorated_credit_note,
    suspend,
    unused_entries_credit_note,
)
from .vouchers import (  # noqa: E402
    Voucher,
    VoucherKind,
    meal_voucher_invoice,
    redeem_voucher,
    sell_voucher,
    voucher_balance,
    voucher_invoice,
    voucher_kind,
    voucher_line,
)

__all__ += [
    "CreditBalance", "RateBalance", "LineBalance", "credit_balance",
    "Refund", "plan_refund", "advance_receipt", "balance_receipt",
    "RegisterRate", "RegisterTotals", "MEAL_VOUCHER_OPTION_RATE", "RT_FIELD_BY_POS",
    "Deposit", "DepositKind", "DepositRefund", "DepositForfeit", "collect_deposit",
    "deposit_payment", "refund_deposit", "forfeit_deposit", "deposit_lines",
    "deposit_to_dict", "deposit_from_dict",
    "Voucher", "VoucherKind", "voucher_kind", "voucher_line", "sell_voucher",
    "voucher_invoice", "redeem_voucher", "voucher_balance", "meal_voucher_invoice",
    "voucher_to_dict", "voucher_from_dict",
    "SplitPart", "BillShare", "BillSplit", "split_bill",
    "DayCount", "add_months", "billing_period", "period_fraction", "prorate",
    "prorated_credit_note", "unused_entries_credit_note", "PlanChange", "change_plan",
    "Suspension", "suspend",
]

# ── Spagna: Facturae, firma XAdES, VERI*FACTU (0.12.0) ─────────────────────
# Blocco a sé, in coda: più lavori paralleli toccano questo file.
from .formats.facturae import (  # noqa: E402
    AdministrativeCentre,
    FacturaeCorrection,
    FacturaeDetails,
    FacturaeRenderer,
    build_facturae_xml,
    facturae_totals,
)
from .formats.facturae_read import (  # noqa: E402
    FacturaeDocument,
    compare_facturae_totals,
    parse_facturae_batch,
    parse_facturae_xml,
    read_facturae,
)
from .transport.verifactu import VerifactuTransport  # noqa: E402
from .verifactu import (  # noqa: E402
    VerifactuRenderer,
    record_for_invoice,
)
from .xades import XadesVerification, sign_facturae, verify_xades  # noqa: E402

__all__ += [
    "FacturaeDetails", "FacturaeCorrection", "AdministrativeCentre", "FacturaeRenderer",
    "build_facturae_xml", "facturae_totals", "FacturaeDocument", "read_facturae",
    "parse_facturae_xml", "parse_facturae_batch", "compare_facturae_totals",
    "sign_facturae", "verify_xades", "XadesVerification",
    "VerifactuRenderer", "VerifactuTransport", "record_for_invoice",
]

# ── ricambi e distribuzione: codici, raggruppamento dei DDT, termini (0.13.0) ──
# Blocco a sé, in coda: più lavori paralleli toccano questo file.
from .deadlines import (  # noqa: E402
    deferred_invoice_deadline,
    immediate_invoice_deadline,
    takings_transmission_deadline,
    triangular_invoice_deadline,
)
from .documents import DeferredGroup, group_for_deferred  # noqa: E402
from .i18n import NUMBER_MARKS, number_marks  # noqa: E402
from .models import ArticleCode, percent_discounts  # noqa: E402

__all__ += [
    "ArticleCode", "percent_discounts", "DeferredGroup", "group_for_deferred",
    "deferred_invoice_deadline", "immediate_invoice_deadline", "triangular_invoice_deadline",
    "takings_transmission_deadline",
    "NUMBER_MARKS", "number_marks",
]
