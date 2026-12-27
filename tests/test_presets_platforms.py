"""Gestionali, ERP e suite di compliance: ciò che dicono i preset è scritto nelle loro pagine.

I fatti si confrontano con le tabelle qui sotto. Dove il contratto è pubblico e
l'hub sa parlarlo la richiesta è ricostruita com'è scritta lì, con la pagina
accanto. Pennylane, Avalara, Saphety, Docaposte e Visma sono seguiti per intero
(``endpoints_verified``); a Vertex e Iopole manca un pezzo, e il preset dice
quale. Tutte le pagine sono state lette il 26/12/2026.
"""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import pytest

from contract_tools import Part, form, parts, stamped
from einvoice.enums import DocumentType, NotificationType
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    SandboxUnavailable,
)
from einvoice.transport import PROVIDER_PRESETS, transport_for_provider
from einvoice.transport._tokens import forget_tokens
from einvoice.transport.presets import compliance, platforms
from einvoice.transport.webhooks import WebhookRejected, verify_webhook
from official_pages import cited, facts, is_official
from wire_tools import ScriptedWire, lost, ok, sale

READ = "2026-12-26"
PRESETS = {**platforms.PRESETS, **compliance.PRESETS}

#: I siti di ogni fornitore, compresi quelli del gruppo e quelli dove pubblica le specifiche.
SITES: dict[str, tuple[str, ...]] = {
    "abacus": ("abacus.ch",),
    "avalara": ("avalara.com",),
    "bexio": ("bexio.com",),
    "cegid": ("cegid.com",),
    "comarch": ("comarch.com",),
    "coupa": ("coupa.com",),
    "datev": ("datev.de",),
    "docaposte": ("maileva.com", "docaposte.com"),
    "edicom": ("edicomgroup.com",),
    "esker": ("esker.com",),
    "exact": ("exactonline.nl", "exact.com"),
    "fonoa": ("fonoa.com",),
    "generix": ("generixgroup.com",),
    "iopole": ("iopole.com", "iopole.fr", "iopole.io"),
    "pennylane": ("pennylane.readme.io", "pennylane.com"),
    "sage": ("sage.com",),
    "sap_business_network": ("sap.com",),
    "saphety": ("saphety.com",),
    "seeburger": ("seeburger.com",),
    "seres": ("groupseres.com", "docaposte.com"),
    "smartbill": ("smartbill.ro",),
    "sni": ("snitechnology.net",),
    "sovos": ("sovos.com",),
    "tungsten": ("tungstenautomation.com",),
    "vertex": ("vertexinc.com", "connect.ecosio.com"),
    "visma": ("maventa.com", "visma.com", "gitlab.com/maventa"),
    "voxel": ("voxelgroup.net",),
}

#: Il fornitore non dice se ha un ambiente di prova: si chiede, con l'indirizzo.
UNPUBLISHED = (None, None, "unknown", None, "address")
#: Ce l'ha, e l'indirizzo lo consegna lui.
HANDED_OVER = (None, None, "private", "request", "address")

#: Produzione, indirizzo di prova, stato, come si ottiene, che cosa serve oltre
#: all'interruttore.
ENVIRONMENTS: dict[str, tuple[str | None, str | None, str, str | None, str | None]] = {
    "avalara": ("https://api.avalara.com/einvoicing", "https://api.sbx.avalara.com/einvoicing", "public", "request",
                None),
    "docaposte": ("https://api.maileva.com", "https://api.sandbox.maileva.net", "public", "request", None),
    "fonoa": ("https://api.fonoa.com", "https://sandbox.fonoa.com", "public", "request", None),
    "iopole": ("https://api.iopole.com", "https://api.ppd.iopole.fr", "public", "signup", None),
    "sage": ("https://api.e-invoicing.sage.com", "https://api-sbx.e-invoicing.sage.com", "public", "request", None),
    "saphety": ("https://dcn-solution.saphety.com/Dcn.Business.WebApi",
                "https://dcn-solution.saphety.com/Dcn.Sandbox.WebApi", "public", "signup", None),
    "sovos": ("https://api.sovos.com", "https://api-test.sovos.com", "public", "request", None),
    "vertex": ("https://e-invoicing-message.vertexcloud.com/api/v1",
               "https://e-invoicing-message-test.vertexcloud.com/api/v1", "public", "request", None),
    "visma": ("https://ax.maventa.com", "https://ax-stage.maventa.com", "public", "request", None),
    "bexio": ("https://api.bexio.com", None, "credentials", "signup", "confirmation"),
    "exact": ("https://start.exactonline.nl", None, "credentials", "request", "confirmation"),
    "pennylane": ("https://app.pennylane.com/api/external/v2", None, "credentials", "signup", "confirmation"),
    "sap_business_network": ("https://service-2.ariba.com", None, "credentials", "request", "confirmation"),
    "datev": ("https://traffiqx-invoice.api.datev.de/platform/v1",
              "https://traffiqx-invoice.api.datev.de/platform-sandbox/v1", "public", "signup", None),
    "smartbill": ("https://ws.smartbill.ro/SBORO/api", None, "private", "request", "address"),
    "esker": ("https://fr8.pdp-esker.fr", None, "credentials", "request", "confirmation"),
    **dict.fromkeys(("cegid", "coupa", "edicom", "seres", "tungsten"), HANDED_OVER),
    **dict.fromkeys(("abacus", "comarch", "generix", "seeburger", "sni", "voxel"), UNPUBLISHED),
}

APP = {"client_id": "app", "client_secret": "segreto"}
CREDENTIALS: dict[str, dict[str, Any]] = {
    "avalara": {**APP, "country_code": "GB", "country_mandate": "GB-B2B-PEPPOL"},
    "bexio": {"api_key": "gettone"},
    "datev": {"api_key": "gettone", "company_id": "0042000711688", "client_id": "app",
              "extra": {"app_name": "MyAccountingSoftware"}},
    "exact": {"api_key": "gettone", "company_id": "123456"},
    "iopole": {**APP, "company_id": "0b7c1d4e-2f3a-4b5c-8d6e-7f8091a2b3c4"},
    "pennylane": {"api_key": "gettone"},
    "sage": {**APP, "company_id": "1f1f72ad-c3a1-68e1-98ec-1e0b2bd35d51"},
    "saphety": {"username": "utente", "password": "parola", "company_id": "PT999999990"},
    "vertex": APP,
    "visma": {"client_id": "6ba7b810-9dad-11d1-80b4-00c04fd430c8", "client_secret": "chiave-utente",
              "vendor_api_key": "chiave-software"},
}
#: Dove l'ambiente lo sceglie la credenziale, e la credenziale non si riconosce.
DECLARED: dict[str, dict[str, Any]] = {
    "bexio": {"confirm_test_credentials": True}, "exact": {"confirm_test_credentials": True},
    "pennylane": {"confirm_test_credentials": True}}
#: Ciò che in produzione si chiede al fornitore, perché non lo pubblica.
ASKED: dict[str, dict[str, Any]] = {"iopole": {"extra": {"auth_url": "https://accesso.fornitore.example"}}}
TOKEN = {"access_token": "gettone", "token_type": "Bearer", "expires_in": 3600}
#: L'accesso di Saphety risponde con la sua busta, e il token sta in ``Data``.
SIGNED_IN: dict[str, Any] = {"saphety": {"IsValid": True, "Errors": [], "Data": "gettone"}}
WHEN = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_tokens_from_another_test():
    forget_tokens()


def _transport(key: str, wire: ScriptedWire, environment: str = "sandbox", **given: Any) -> Any:
    own = (DECLARED if environment == "sandbox" else ASKED).get(key, {})
    return transport_for_provider(key, wire=wire, environment=environment, **{**CREDENTIALS[key], **own, **given})


def _wire(key: str, *replies: Any) -> ScriptedWire:
    """Il filo, con la risposta all'accesso davanti per chi lo chiede."""
    signs_in = PRESETS[key].extra.get("auth_scheme") == "oauth2"
    return ScriptedWire(*([ok(SIGNED_IN.get(key, TOKEN))] if signs_in else []), *replies)


def _send(transport: Any, document: Any = None) -> Any:
    return asyncio.run(transport.transmit(*(document or sale(renderer="ubl"))))


def _status(transport: Any, provider_id: str) -> Any:
    return asyncio.run(transport.fetch_status(provider_id))


# ── i fatti, uno per uno ───────────────────────────────────────────────────


def test_every_provider_is_in_the_tables():
    assert not platforms.PRESETS.keys() & compliance.PRESETS.keys()
    assert set(SITES) == set(ENVIRONMENTS) == set(PRESETS)
    assert all(PROVIDER_PRESETS[key] is preset for key, preset in PRESETS.items())


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_every_page_belongs_to_the_provider(key):
    pages = list(cited(PRESETS[key]))
    assert {"docs_url", "sandbox_source"} <= {field for field, _ in pages}
    assert [f"{field}: {url}" for field, url in pages if not is_official(url, SITES[key])] == []


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_every_fact_has_the_day_it_was_read(key):
    preset = PRESETS[key]
    days = {"docs": preset.docs_verified_on, "sandbox": preset.sandbox_verified_on,
            **{f"{field} {fact.source}": fact.verified_on for field, fact in facts(preset)}}
    assert {name: day for name, day in days.items() if day != READ} == {}


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_the_environments_are_the_published_ones(key):
    preset = PRESETS[key]
    assert (preset.base_url, preset.sandbox_url, preset.sandbox_status, preset.sandbox_access,
            preset.sandbox_needs) == ENVIRONMENTS[key]


#: Un solo host per la prova e per la produzione, con un percorso diverso.
ONE_HOST = {"datev", "saphety"}
#: Un solo indirizzo di accesso: lo dicono le loro guide, e la prova la scelgono le credenziali.
ONE_LOGIN = {"sage": "https://id.sage.com", "vertex": "https://auth.vertexcloud.com"}


@pytest.mark.parametrize("key", sorted(key for key, preset in PRESETS.items() if preset.sandbox_url))
def test_the_test_address_is_never_the_real_one(key):
    preset = PRESETS[key]
    live, test = str(preset.base_url), str(preset.sandbox_url)
    assert urlsplit(live).scheme == urlsplit(test).scheme == "https"
    assert not f"{live}/".startswith(f"{test}/") and not f"{test}/".startswith(f"{live}/")
    assert (urlsplit(live).hostname == urlsplit(test).hostname) is (key in ONE_HOST)
    if key in ONE_LOGIN:
        assert preset.auth_url == preset.sandbox_auth_url == ONE_LOGIN[key]
    elif preset.sandbox_auth_url:
        assert preset.sandbox_auth_url.startswith("https://") and preset.sandbox_auth_url != preset.auth_url


def test_where_only_the_path_changes_a_test_refuses_the_real_one():
    """https://dcn-solution.saphety.com/Dcn.Sandbox.Client/assets/api-docs/markdowns/api-configurations.html."""
    wire = ScriptedWire()
    with pytest.raises(SandboxUnavailable):
        _transport("saphety", wire, base_url=PRESETS["saphety"].base_url)
    assert wire.seen == []


# ── chi non si può ancora servire si ferma prima ───────────────────────────

#: Ciò che manca, con una parola che lo riconosce nell'errore.
CANNOT = {
    "comarch": "SOAP", "fonoa": "campo per campo",
}
KEYS = {**APP, "api_key": "chiave", "username": "utente", "password": "parola"}
#: L'indirizzo che il fornitore consegna: averlo non basta.
GIVEN = {"sandbox": {"sandbox_base_url": "https://prova.fornitore.example"},
         "production": {"base_url": "https://api.fornitore.example"}}


@pytest.mark.parametrize("environment", ["sandbox", "production"])
@pytest.mark.parametrize("key", sorted(CANNOT))
def test_what_the_hub_cannot_say_stops_before_the_first_document(key, environment):
    wire = ScriptedWire()
    with pytest.raises(ProviderConfigError, match=CANNOT[key]) as refused:
        transport_for_provider(key, wire=wire, environment=environment, **{**KEYS, **GIVEN[environment]})
    assert PRESETS[key].docs_url in str(refused.value) and wire.seen == []


def test_only_those_are_stopped():
    assert {key for key, preset in PRESETS.items()
            if preset.missing_adapter or preset.incompatible_national_format} == set(CANNOT)


@pytest.mark.parametrize("key", sorted(key for key, found in ENVIRONMENTS.items()
                                       if found[-1] == "address" and key not in CANNOT))
def test_without_the_address_of_the_provider_a_test_does_not_start(key):
    with pytest.raises(SandboxUnavailable, match="sandbox_base_url") as refused:
        transport_for_provider(key, wire=ScriptedWire(), environment="sandbox", **KEYS)
    assert refused.value.source == PRESETS[key].sandbox_source


def test_a_test_account_of_pennylane_has_to_be_declared():
    """Stesso indirizzo, e il token della prova non ha un segno:
    https://help.pennylane.com/fr/articles/18773-creer-un-environnement-de-test."""
    with pytest.raises(SandboxUnavailable, match="confirm_test_credentials"):
        _transport("pennylane", ScriptedWire(), confirm_test_credentials=False)


# ── le richieste, com'è scritto nei contratti ──────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_pennylane_takes_the_file_as_a_part(environment):
    """https://pennylane.readme.io/reference/createcustomerinvoiceeinvoiceimport."""
    document = sale(renderer="cii")
    wire = _wire("pennylane", ok({"id": 42, "url": "https://app.pennylane.com/42", "warnings": []}, 201))
    result = _send(_transport("pennylane", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == (
        "POST", "https://app.pennylane.com/api/external/v2/customer_invoices/e_invoices/imports")
    assert request.headers["authorization"] == "Bearer gettone"
    assert parts(request) == {"file": Part(document[0].filename, "application/xml", document[0].content),
                              "send_to_pa": Part(None, "text/plain", b"true")}
    assert (result.status, result.provider_id) == ("submitted", "42")


@pytest.mark.parametrize("environment, login, host", [
    ("sandbox", "https://ai-sbx.avlr.sh", "https://api.sbx.avalara.com"),
    ("production", "https://identity.avalara.com", "https://api.avalara.com")])
@pytest.mark.parametrize("kind, word", [
    (DocumentType.INVOICE, "ubl-invoice"), (DocumentType.CREDIT_NOTE, "ubl-creditnote")])
def test_avalara_takes_the_file_beside_its_metadata(environment, login, host, kind, word):
    """https://developer.avalara.com/products/e-invoicing/api/, ``POST /documents``. La chiave di
    idempotenza vuole la forma di un UUID versione 4."""
    document = sale(renderer="ubl", kind=kind)
    wire = _wire("avalara", ok({"id": "52f60401-44d0-4667-ad47-4afe519abb53"}, 201))
    result = _send(_transport("avalara", wire, environment), document)
    access, request = wire.seen
    assert (access.method, str(access.url)) == ("POST", f"{login}/connect/token")
    assert form(access) == {"grant_type": "client_credentials", **APP}
    assert (request.method, str(request.url)) == ("POST", f"{host}/einvoicing/documents")
    assert request.headers["authorization"] == "Bearer gettone" and request.headers["avalara-version"] == "1.6"
    assert UUID(request.headers["idempotency-key"]).version == 4
    found = parts(request)
    metadata = found.pop("metadata")
    assert metadata.kind == "application/json" and json.loads(metadata.content) == {
        "workflowId": "partner-einvoicing", "dataFormat": word, "dataFormatVersion": "2.1", "countryCode": "GB",
        "countryMandate": "GB-B2B-PEPPOL"}
    assert found == {"data": Part(document[0].filename, "application/xml", document[0].content)}
    assert (result.status, result.provider_id) == ("submitted", "52f60401-44d0-4667-ad47-4afe519abb53")


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://ax-stage.maventa.com"), ("production", "https://ax.maventa.com")])
def test_visma_speaks_the_contract_of_maventa(environment, host):
    """https://swagger.maventa.com/, «AutoInvoice API documentation»: gli stessi due indirizzi."""
    document = sale(renderer="ubl")
    wire = _wire("visma", ok({"id": "a1b2c3d4-5678-90ab-cdef-1234567890ab", "status": "PENDING"}, 201))
    result = _send(_transport("visma", wire, environment), document)
    access, request = wire.seen
    assert (access.method, str(access.url)) == ("POST", f"{host}/oauth2/token")
    assert form(access) == {
        "grant_type": "client_credentials", "client_id": "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
        "client_secret": "chiave-utente", "vendor_api_key": "chiave-software",
        "scope": "global invoice:send invoice:receive"}
    assert (request.method, str(request.url)) == ("POST", f"{host}/v1/invoices")
    found = parts(request)
    assert UUID(found.pop("uuid").content.decode())
    assert found == {"file": Part(document[0].filename, "application/xml", document[0].content)}
    assert (result.status, result.provider_id) == ("submitted", "a1b2c3d4-5678-90ab-cdef-1234567890ab")


@pytest.mark.parametrize("environment, application", [
    ("sandbox", "Dcn.Sandbox.WebApi"), ("production", "Dcn.Business.WebApi")])
@pytest.mark.parametrize("kind, word", [(DocumentType.INVOICE, "INVOICE"), (DocumentType.CREDIT_NOTE, "CREDIT_NOTE")])
def test_saphety_takes_the_file_at_the_address_of_its_kind(environment, application, kind, word):
    """https://dcn-solution.saphety.com/Dcn.Sandbox.Client/assets/api-docs/notebooks/, ``get-token.html``
    e ``country-format-async-request.html``."""
    document = sale(renderer="ubl", kind=kind)
    wire = _wire("saphety", ok({"IsValid": True, "Errors": [], "Data": "c5a88c1a-219b-4218-a157-edd5c5e62b06"}))
    result = _send(_transport("saphety", wire, environment), document)
    access, request = wire.seen
    assert (access.method, str(access.url)) == (
        "POST", f"https://dcn-solution.saphety.com/{application}/api/Account/getToken")
    assert wire.body(0) == {"Username": "utente", "Password": "parola"}
    assert (request.method, str(request.url)) == (
        "POST", f"https://dcn-solution.saphety.com/{application}/api/CountryFormatAsyncRequest/processDocument/"
                f"PT999999990/{word}/PT")
    assert request.headers["authorization"] == "Bearer gettone"
    assert request.headers["content-type"] == "application/xml" and request.content == document[0].content
    assert (result.status, result.provider_id) == ("submitted", "c5a88c1a-219b-4218-a157-edd5c5e62b06")


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://e-invoicing-message-test.vertexcloud.com"),
    ("production", "https://e-invoicing-message.vertexcloud.com")])
def test_vertex_takes_the_file_in_one_field(environment, host):
    """https://developer.vertexinc.com/einvoicing/docs/access-token e
    https://connect.ecosio.com/reference/vertex-messaging-api."""
    document = sale(renderer="ubl")
    wire = _wire("vertex", ok({"messageId": "70d4ec9d-33f9-46c1-94fc-93548dad7612"}))
    result = _send(_transport("vertex", wire, environment), document)
    access, request = wire.seen
    assert (access.method, str(access.url)) == ("POST", "https://auth.vertexcloud.com/oauth/token")
    assert wire.body(0) == {**APP, "audience": "verx://migration-api", "grant_type": "client_credentials"}
    assert (request.method, str(request.url)) == ("POST", f"{host}/api/v1/messages")
    assert request.headers["authorization"] == "Bearer gettone"
    assert wire.body(1) == {"message": base64.b64encode(document[0].content).decode()}
    assert (result.status, result.provider_id) == ("submitted", "70d4ec9d-33f9-46c1-94fc-93548dad7612")


@pytest.mark.parametrize("environment, login, host", [
    ("sandbox", "https://auth.preprod.iopole.fr", "https://api.ppd.iopole.fr"),
    ("production", "https://accesso.fornitore.example", "https://api.iopole.com")])
def test_iopole_takes_the_file_as_a_part(environment, login, host):
    """https://docs.iopole.com/docs/iopole-api/reference e la specifica che nomina,
    https://api.ppd.iopole.fr/v1/api/operator/invoicing."""
    document = sale(renderer="cii")
    wire = _wire("iopole", ok({"type": "INVOICE", "id": "f47ac10b-58cc-4372-a567-0e02b2c3d479"}, 201))
    result = _send(_transport("iopole", wire, environment), document)
    access, request = wire.seen
    assert (access.method, str(access.url)) == ("POST", f"{login}/realms/iopole/protocol/openid-connect/token")
    assert form(access) == {"grant_type": "client_credentials", **APP}
    assert (request.method, str(request.url)) == ("POST", f"{host}/v1/invoice")
    assert request.headers["customer-id"] == "0b7c1d4e-2f3a-4b5c-8d6e-7f8091a2b3c4"
    assert parts(request) == {"file": Part(document[0].filename, "application/xml", document[0].content)}
    assert (result.status, result.provider_id) == ("submitted", "f47ac10b-58cc-4372-a567-0e02b2c3d479")


def test_iopole_does_not_publish_where_production_signs_in():
    """Le credenziali vere non partono verso l'accesso di prova: l'indirizzo si chiede."""
    with pytest.raises(ProviderConfigError, match=r"extra\['auth_url'\]"):
        _transport("iopole", ScriptedWire(), "production", extra={})


# ── gli stati ──────────────────────────────────────────────────────────────

#: Ogni parola documentata, per ciò che vuol dire a chi ha mandato la fattura.
STATES: dict[str, dict[str, tuple[str, ...]]] = {
    "pennylane": {  # https://pennylane.readme.io/reference/customer_invoicee_invoicing_status_updated
        "pending": ("submitted", "sent"), "delivered": ("approved", "in_dispute"),
        "accepted": ("accepted", "partially_collected", "collected"), "rejected": ("rejected", "refused")},
    "avalara": {  # https://developer.avalara.com/products/e-invoicing/integration-guides/elr/enf3558404166902/
        "pending": ("Pending",), "delivered": ("Complete", "Taken Charge"), "rejected": ("Error",),
        "accepted": ("Approved", "Fully Paid")},
    "visma": {"pending": ("PENDING",), "delivered": ("DELIVERED",), "not_delivered": ("FAILED",)},
    "saphety": {"pending": ("Queued", "Running"), "submitted": ("Finished",), "rejected": ("Error",)},
    "vertex": {  # https://connect.ecosio.com/reference/messaging-api-states-and-statuses-overview
        "pending": ("PROCESSING", "TRANSIENT_ERROR"), "delivered": ("TRANSMITTED",), "error": ("ERROR",),
        "unknown": ("HANDLED", "RETAINED")},
    "iopole": {  # https://api.ppd.iopole.fr/v1/api/operator/invoicing
        "pending": ("SUBMITTED", "ISSUED", "RECEIVED"),
        "delivered": ("MADE_AVAILABLE", "IN_HAND", "DISPUTED", "SUSPENDED", "COMPLETED"),
        "accepted": ("APPROVED", "PARTIALLY_APPROVED", "PAYMENT_SENT", "PAYMENT_RECEIVED"),
        "rejected": ("REFUSED", "REJECTED", "UNACCEPTABLE"), "unknown": ("CANCELLED",)},
    "bexio": {  # https://docs.bexio.com/, «Fetch an invoice»: 19 è «Canceled»
        "pending": ("7",), "submitted": ("8", "31"), "accepted": ("9", "16"), "unknown": ("19",)},
    "datev": {  # …/traffiqx-invoice/1.0.0/reference, «State». «sent» vuole una lettura in più: sta nelle sue prove.
        "pending": ("inProcess", "userAction"), "rejected": ("error",), "unknown": ("deleted",)},
    "exact": {  # https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx?name=SalesInvoiceSalesInvoices
        "pending": ("10", "20"), "submitted": ("50",)},
    "sage": {  # https://developer.sage.com/e-invoicing/docs/v1.15.0/guides/invoice-lifecycle/invoice-statuses
        "pending": ("New", "File Uploaded", "Submitted", "Issued by platform", "Received by platform"),
        "delivered": ("Made Available", "In Hand", "Disputed", "Suspended", "Completed"),
        "accepted": ("Approved", "Partially Approved", "Payment Sent", "Payment Received"),
        "rejected": ("Refused", "Rejected")},
}
STATUS_URLS = {
    "pennylane": "https://app.pennylane.com/api/external/v2/customer_invoices/D1",
    "avalara": "https://api.sbx.avalara.com/einvoicing/documents/D1/status?$include=availableMediaTypes,errorAnalysis",
    "visma": "https://ax-stage.maventa.com/v1/invoices/D1",
    "saphety": "https://dcn-solution.saphety.com/Dcn.Sandbox.WebApi/api/CountryFormatAsyncRequest/D1",
    "vertex": "https://e-invoicing-message-test.vertexcloud.com/api/v1/messages/D1?view=status",
    "iopole": "https://api.ppd.iopole.fr/v1/invoice/D1/status-history",
    "bexio": "https://api.bexio.com/2.0/kb_invoice/D1",
    "datev": "https://traffiqx-invoice.api.datev.de/platform-sandbox/v1/traffiqx-clients/0042000711688/"
             "outbox-documents/D1/status",
    "exact": "https://start.exactonline.nl/api/v1/123456/salesinvoice/SalesInvoices?$select=InvoiceID,InvoiceNumber,"
             "InvoiceDate,Status,InvoiceStatusInformation,Type,Journal,Currency,AmountFC,AmountFCExclVat,VATAmountFC,"
             "DueDate,Description,YourRef,InvoiceTo&$filter=InvoiceID%20eq%20guid%27D1%27",
    "sage": "https://api-sbx.e-invoicing.sage.com/datasets/1f1f72ad-c3a1-68e1-98ec-1e0b2bd35d51/e-invoices/D1",
}


def _answer(key: str, word: str) -> Any:
    """La risposta di ognuno alla domanda «a che punto è?»."""
    return {
        "pennylane": {"id": 42, "e_invoicing": {"status": word, "reason": None}},
        "avalara": {"id": "D1", "status": word, "events": []},
        "visma": {"id": "D1", "status": word},
        "saphety": {"IsValid": True, "Errors": [], "Data": {"AsyncStatus": word, "ErrorList": []}},
        "vertex": {"messageId": "D1", "status": word, "receivedAt": "2026-12-26T10:00Z",
                   "lastChanged": "2026-12-26T10:01Z"},
        # L'ordine della cronologia non è promesso: vale la data.
        "iopole": [{"date": "2026-12-26T09:40:00.000Z", "status": {"code": "ISSUED"}},
                   {"date": "2026-12-26T09:47:57.294Z", "status": {"code": word}},
                   {"date": "2026-12-26T09:39:12.001Z", "status": {"code": "SUBMITTED"}}],
        "bexio": {"id": 4, "document_nr": "RE-00001", "kb_item_status_id": int(word) if word.isdigit() else None},
        "datev": {"status": word, "downloaded": False},
        "exact": {"d": {"results": [{"InvoiceID": "D1", "Status": int(word) if word.isdigit() else None}]}},
        "sage": {"data": {"type": "e-Invoice", "id": "D1", "attributes": {"currentStatus": {"status": word}}}},
    }[key]


@pytest.mark.parametrize("key, status, word", [
    (key, status, word) for key, found in STATES.items() for status, words in found.items() for word in words])
def test_every_documented_state_is_read(key, status, word):
    wire = _wire(key, ok(_answer(key, word)))
    found = _status(_transport(key, wire), "D1")
    assert (wire.seen[-1].method, str(wire.seen[-1].url)) == ("GET", STATUS_URLS[key])
    assert (found.status, found.sdi_status) == (status, word)


@pytest.mark.parametrize("key, answer, status, reason", [
    ("pennylane", {"e_invoicing": {"status": "refused", "reason": "Montant erroné"}}, "rejected", "Montant erroné"),
    ("avalara", {"status": "Error", "events": [{"message": "Sent to SDI"}, {"message": "Rejected: 00311"}]},
     "rejected", "Sent to SDI; Rejected: 00311"),
    ("vertex", {"status": "ERROR", "error": {"code": "400", "message": "cbc:ID is missing"}}, "error",
     "cbc:ID is missing"),
    ("iopole", [{"date": "2026-12-26T09:47:57.294Z", "status": {"code": "REJECTED", "networkCode": "213"},
                 "json": {"responses": [{"rejectionDetail": {"reason": "ROUTING_FAILURE",
                                                             "message": "Unknown recipient"}}]}}],
     "rejected", "Unknown recipient"),
    # La guida dice dove stanno gli errori e non che forma hanno.
    ("saphety", {"Data": {"AsyncStatus": "Error", "ErrorList": ["CIUS-PT: NIF"]}}, "rejected", "CIUS-PT: NIF"),
])
def test_a_refusal_brings_its_reason(key, answer, status, reason):
    found = _status(_transport(key, _wire(key, ok(answer))), "D1")
    assert (found.status, found.message) == (status, reason)


def test_saphety_can_refuse_inside_a_success():
    """La busta è la stessa: «IsValid» falso e i motivi in «Errors», senza un identificativo."""
    wire = _wire("saphety", ok({"IsValid": False, "Errors": ["Documento non valido"], "Data": None}))
    with pytest.raises(DocumentRejected, match="Documento non valido"):
        _send(_transport("saphety", wire))


# ── dopo una risposta persa ────────────────────────────────────────────────


def test_after_a_lost_answer_avalara_takes_the_same_document_with_the_same_key():
    document = sale(renderer="ubl")
    wire = _wire("avalara", lost(), ok({"@nextLink": "", "value": []}),
                 ok({"id": "52f60401-44d0-4667-ad47-4afe519abb53"}, 201))
    transport = _transport("avalara", wire)
    with pytest.raises(OutcomeUnknown):
        _send(transport, document)
    assert asyncio.run(transport.recover(*document)).safe_to_resend
    _send(transport, document)
    assert wire.seen[1].headers["idempotency-key"] == wire.seen[3].headers["idempotency-key"]


@pytest.mark.parametrize(("day", "state"), [("2026-12-26", "received"), ("2025-12-26", "unknown")])
def test_avalara_finds_a_document_by_its_number(day, state):
    """``GET /documents``: ``documentNumber`` si filtra con ``eq``, ``flow=out`` sono quelli inviati."""
    entry = {"id": "52f60401-44d0-4667-ad47-4afe519abb53", "status": "Pending", "documentNumber": "2026/0007",
             "documentDate": day, "flow": "out"}
    wire = _wire("avalara", ok({"@recordsetCount": "1", "@nextLink": "", "value": [entry]}))
    found = asyncio.run(_transport("avalara", wire).recover(*sale(renderer="ubl")))
    asked = wire.seen[1]
    assert (asked.method, asked.url.path) == ("GET", "/einvoicing/documents")
    assert dict(asked.url.params) == {"flow": "out", "$filter": "documentNumber eq '2026/0007'"}
    assert found.state == state and not found.safe_to_resend
    assert (found.result.provider_id if found.result else None) == (entry["id"] if state == "received" else None)


@pytest.mark.parametrize("key", ["saphety", "vertex"])
def test_where_the_contract_has_no_way_back_a_person_decides(key):
    """Rimandare un file può crearne un secondo: nessuno di loro promette il contrario."""
    recovery = asyncio.run(_transport(key, ScriptedWire()).recover(*sale(renderer="ubl")))
    assert recovery.state == "unknown" and not recovery.safe_to_resend


# ── provare l'accesso senza mandare niente ─────────────────────────────────


@pytest.mark.parametrize("key, url", [
    ("pennylane", "https://app.pennylane.com/api/external/v2/me"),
    ("datev", "https://traffiqx-invoice.api.datev.de/platform-sandbox/v1/traffiqx-clients/0042000711688/"
              "outbox-documents?status=inProcess"),
    ("avalara", "https://api.sbx.avalara.com/einvoicing/mandates"),
    ("visma", "https://ax-stage.maventa.com/oauth2/current"),
    # Basta il ruolo «user», che è quello di chi manda.
    ("iopole", "https://api.ppd.iopole.fr/v1.1/invoice/search?limit=1"),
    # Qui il contratto non ha una lettura innocua: basta l'accesso.
    ("saphety", "https://dcn-solution.saphety.com/Dcn.Sandbox.WebApi/api/Account/getToken"),
    ("vertex", "https://auth.vertexcloud.com/oauth/token"),
])
def test_the_access_is_checked_without_sending_anything(key, url):
    wire = _wire(key, ok({}))
    assert asyncio.run(_transport(key, wire).check_access())
    assert str(wire.seen[-1].url) == url
    forget_tokens()
    with pytest.raises(CredentialsRejected):
        asyncio.run(_transport(key, ScriptedWire(*[ok({}, 401)] * 3)).check_access())


# ── le notifiche ───────────────────────────────────────────────────────────


def test_a_notification_of_pennylane_is_verified():
    """https://pennylane.readme.io/docs/authorization: ``X-Pennylane-Signature: t=…,v1=…``."""
    body = json.dumps({"id": 987654, "event": "customer_invoice.e_invoicing_status_updated", "data": {
        "object": {"id": 555001, "e_invoicing": {"status": "accepted"}}}}).encode()
    headers = {"X-Pennylane-Signature": stamped(body, "segreto", WHEN)}
    assert verify_webhook("pennylane", body=body, headers=headers, secret="segreto", now=WHEN).signed_at == WHEN
    with pytest.raises(WebhookRejected):
        verify_webhook("pennylane", body=body.replace(b"accepted", b"rejected"), headers=headers, secret="segreto",
                       now=WHEN)


@pytest.mark.parametrize("word, kind, positive", [
    ("accepted", NotificationType.OUTCOME, True), ("approved", NotificationType.DELIVERED, True),
    ("refused", NotificationType.REJECTED, False), ("sent", None, None)])
def test_a_notification_of_pennylane_is_read(word, kind, positive):
    """https://pennylane.readme.io/reference/customer_invoicee_invoicing_status_updated."""
    payload = {"id": 987654, "event": "customer_invoice.e_invoicing_status_updated", "retry_count": 0, "data": {
        "context": {"company_id": 12345}, "object": {"id": 555001, "e_invoicing": {"status": word}},
        "previous_attributes": {"e_invoicing": {"status": "submitted"}}}}
    transport = _transport("pennylane", ScriptedWire())
    found = transport.parse_notification(payload)
    assert (found and (found.type, found.positive, found.provider_id)) == (kind and (kind, positive, "555001"))
    assert transport.parse_notification({**payload, "event": "dms_file.created"}) is None


@pytest.mark.parametrize("key", ["avalara", "fonoa", "iopole", "sovos", "vertex"])
def test_a_signature_this_package_cannot_check_is_not_taken_for_good(key):
    """Una notifica così vale come avviso, e lo stato si rilegge."""
    assert PRESETS[key].notifications == "both"
    with pytest.raises(ProviderConfigError, match="firma"):
        verify_webhook(key, body=b"{}", headers={}, secret="segreto")
