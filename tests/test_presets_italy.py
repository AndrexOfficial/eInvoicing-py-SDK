"""I fornitori italiani: ciò che dicono i preset è scritto nelle loro pagine.

I fatti si confrontano con le tabelle qui sotto. Dove il contratto è pubblico e
l'hub lo segue per intero (``endpoints_verified``) la richiesta è ricostruita com'è
scritta lì: indirizzo, accesso, corpo, risposta e stato, con la pagina accanto.
Tutte le pagine sono state lette il 26/12/2026. Aruba e Fatture in Cloud hanno un
adattatore proprio: le loro richieste si provano in ``test_transport_robustness.py``
e in ``test_fattureincloud.py``.
"""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import pytest

from contract_tools import basic, stamped
from einvoice.enums import NotificationType
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    SandboxUnavailable,
)
from einvoice.transport import PROVIDER_PRESETS, transport_for_provider
from einvoice.transport.presets.italy import PRESETS
from einvoice.transport.webhooks import WebhookRejected, verify_webhook
from official_pages import cited, facts, is_official
from wire_tools import ScriptedWire, lost, ok, sale

READ = "2026-12-26"

#: I siti di ogni fornitore, compresi quelli dove pubblica le specifiche.
SITES: dict[str, tuple[str, ...]] = {
    "agenzia_entrate": ("agenziaentrate.gov.it", "fatturapa.gov.it"),
    "agyo": ("teamsystem.com",),
    "aruba": ("aruba.it",),
    "assoinvoice": ("assosoftware.it",),
    "credemtel": ("credemtel.it",),
    "danea": ("danea.it",),
    "fattura24": ("fattura24.com",),
    "fattura_elettronica_api": ("fattura-elettronica-api.it",),
    "fattura_per_tutti": ("fatturapertutti.it",),
    "fatturaelettronica_app": ("fatturaelettronica-app.it",),
    "fattureincloud": ("fattureincloud.it", "github.com/fattureincloud"),
    "fiscozen": ("fiscozen.it",),
    "infocert": ("infocert.digital",),
    "invoicetronic": ("invoicetronic.com",),
    "libero_sifattura": ("libero.it",),
    "namirial": ("namirial.it", "namirial.com"),
    "notartel": ("notartel.it",),
    "openapi_it": ("openapi.com",),
    "passepartout": ("passepartout.net",),
    "register_it": ("register.it",),
    "sdi_pec": ("fatturapa.gov.it",),
    "sdicoop": ("fatturapa.gov.it",),
    "sdipec": ("fatturapa.gov.it",),
    "wolters_kluwer": ("wolterskluwer.com",),
    "zucchetti": ("zucchetti.it",),
}

#: Il fornitore non dice se ha un ambiente di prova: si chiede, con l'indirizzo.
UNPUBLISHED = (None, None, "unknown", None, "address")
#: Come sopra, per un canale a mano: qui un indirizzo non serve.
UNPUBLISHED_BY_HAND = (None, None, "unknown", None, None)

#: Produzione, indirizzo di prova, stato, come si ottiene, che cosa serve oltre
#: all'interruttore.
ENVIRONMENTS: dict[str, tuple[str | None, str | None, str, str | None, str | None]] = {
    "aruba": ("https://ws.fatturazioneelettronica.aruba.it", "https://demows.fatturazioneelettronica.aruba.it",
              "public", "request", None),
    "fattura_elettronica_api": ("https://fattura-elettronica-api.it/ws2.0/prod",
                                "https://fattura-elettronica-api.it/ws2.0/test", "public", "signup", None),
    "infocert": ("https://api.infocert.digital/einvoicing/sdigate/v1",
                 "https://apisit.infocert.digital/einvoicing/sdigate/v1", "public", "request", None),
    "openapi_it": ("https://sdi.openapi.it", "https://test.sdi.openapi.it", "public", "signup", None),
    "invoicetronic": ("https://api.invoicetronic.com/v1", None, "credentials", "signup", "test_credential"),
    "fattura_per_tutti": ("https://api.fatturapertutti.it", None, "private", "request", "address"),
    "namirial": (None, None, "private", "request", "address"),
    "zucchetti": (None, None, "private", "request", "address"),
    "sdicoop": (None, None, "private", "accreditation", "address"),
    "fattureincloud": ("https://api-v2.fattureincloud.it", None, "credentials", None, "confirmation"),
    "fattura24": (None, None, "none", None, "simulator"),
    "sdi_pec": (None, None, "none", None, "simulator"),
    "sdipec": (None, None, "none", None, None),
    "agenzia_entrate": (None, None, "none", None, None),
    **dict.fromkeys(("agyo", "credemtel", "fatturaelettronica_app", "fiscozen", "libero_sifattura", "notartel",
                     "passepartout", "wolters_kluwer"), UNPUBLISHED),
    **dict.fromkeys(("assoinvoice", "danea", "register_it"), UNPUBLISHED_BY_HAND),
}

CREDENTIALS: dict[str, dict[str, str]] = {
    "infocert": {"api_key": "chiave"},
    "openapi_it": {"api_key": "gettone"},
    "invoicetronic": {"api_key": "ik_test_1f0a"},
    "fattura_elettronica_api": {"username": "utente", "password": "segreto"},
}
LIVE_KEY = {"invoicetronic": {"api_key": "ik_live_9c3d"}}
WHEN = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


def _transport(key: str, wire: ScriptedWire, environment: str = "sandbox", **given: Any) -> Any:
    own = LIVE_KEY.get(key, {}) if environment == "production" else {}
    return transport_for_provider(key, wire=wire, environment=environment, **{**CREDENTIALS[key], **own, **given})


def _send(transport: Any, document: Any = None) -> Any:
    return asyncio.run(transport.transmit(*(document or sale())))


def _status(transport: Any, provider_id: str) -> Any:
    return asyncio.run(transport.fetch_status(provider_id))


# ── i fatti, uno per uno ───────────────────────────────────────────────────


def test_every_italian_provider_is_in_the_tables():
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


@pytest.mark.parametrize("key", sorted(key for key, preset in PRESETS.items() if preset.sandbox_url))
def test_the_test_address_is_never_the_real_one(key):
    preset = PRESETS[key]
    for live, test in ((preset.base_url, preset.sandbox_url), (preset.auth_url, preset.sandbox_auth_url)):
        if live or test:
            assert live and test and live.startswith("https://") and test.startswith("https://")
            assert not f"{live}/".startswith(f"{test}/") and not f"{test}/".startswith(f"{live}/")


def test_where_only_the_path_changes_a_test_refuses_the_real_one():
    """Fattura Elettronica API: stesso host, ``/ws2.0/test`` e ``/ws2.0/prod``."""
    live, test = ENVIRONMENTS["fattura_elettronica_api"][:2]
    assert urlsplit(live or "").hostname == urlsplit(test or "").hostname
    wire = ScriptedWire()
    with pytest.raises(SandboxUnavailable):
        _transport("fattura_elettronica_api", wire, base_url=live)
    assert wire.seen == []


# ── chi non si può servire lo dice prima del primo invio ───────────────────

#: Ciò che manca, con una parola che lo riconosce nell'errore.
CANNOT = {"namirial": "SOAP", "fattura24": "non lo trasmette a SdI"}
#: L'indirizzo che il fornitore consegna: averlo non basta.
GIVEN = {"sandbox": {"sandbox_base_url": "https://prova.fornitore.example"},
         "production": {"base_url": "https://api.fornitore.example"}}


@pytest.mark.parametrize("environment", ["sandbox", "production"])
@pytest.mark.parametrize("key", sorted(CANNOT))
def test_what_the_hub_cannot_do_stops_before_the_first_document(key, environment):
    wire = ScriptedWire()
    with pytest.raises(ProviderConfigError, match=CANNOT[key]) as refused:
        transport_for_provider(key, wire=wire, environment=environment, api_key="chiave", **GIVEN[environment])
    assert PRESETS[key].docs_url in str(refused.value) and wire.seen == []


def test_only_those_are_stopped():
    assert {key for key, preset in PRESETS.items()
            if preset.missing_adapter or preset.incompatible_national_format} == set(CANNOT)


@pytest.mark.parametrize("key", ["agenzia_entrate", "assoinvoice", "danea", "register_it", "sdipec"])
def test_a_channel_without_an_api_writes_the_file_and_asks_for_nothing(key):
    """Register.it: «non è possibile accedere al servizio tramite API»
    (https://www.register.it/fatturazione-elettronica/). Danea è un programma desktop,
    AssoInvoice un visualizzatore."""
    preset = PRESETS[key]
    assert (preset.transport, preset.renderer, preset.credentials) == ("file", "fatturapa", ())
    assert preset.is_manual and preset.supports == ("send",)


def test_an_unknown_test_environment_is_not_a_missing_one():
    """«Non pubblicato» si chiede al fornitore, «non esiste» no: l'errore dice quale dei due."""
    words = {"unknown": "non documenta pubblicamente un ambiente di prova", "none": "non ha un ambiente di prova"}
    stopped = {key: preset for key, preset in PRESETS.items()
               if preset.sandbox_status in words and preset.sandbox_needs and key not in CANNOT}
    assert len(stopped) == 9
    for key, preset in stopped.items():
        with pytest.raises(SandboxUnavailable, match=words[preset.sandbox_status]) as refused:
            transport_for_provider(key, environment="sandbox", wire=ScriptedWire(), api_key="chiave",
                                   username="utente", password="parola")
        assert refused.value.source == preset.sandbox_source


# ── le richieste, com'è scritto nei contratti ──────────────────────────────


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://apisit.infocert.digital"), ("production", "https://api.infocert.digital")])
def test_infocert_takes_the_file_inside_an_attachment(environment, host):
    """https://devportal.infocert.digital/linv/documentation/sdigate, ``POST /documents/invoices``."""
    document = sale()
    wire = ScriptedWire(ok({"requestId": "0123A"}))
    result = _send(_transport("infocert", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("POST", f"{host}/einvoicing/sdigate/v1/documents/invoices")
    assert request.headers["x-api-key"] == "chiave" and "authorization" not in request.headers
    assert wire.body() == {"attachment": {"attachment": base64.b64encode(document[0].content).decode(),
                                          "nome": document[0].filename}}
    assert (result.status, result.provider_id) == ("submitted", "0123A")


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://test.sdi.openapi.it"), ("production", "https://sdi.openapi.it")])
def test_openapi_takes_the_file_as_it_is(environment, host):
    """https://console.openapi.com/oas/en/sdi.openapi.json, ``POST /invoices``. Le fatture alla
    pubblica amministrazione le riconosce e le firma da sé."""
    document = sale()
    answer = {"data": {"uuid": "ffe8cdad-1a02-49fe-8cc6-f6b189eb6e5d"}, "message": "", "success": True, "error": None}
    wire = ScriptedWire(ok(answer))
    result = _send(_transport("openapi_it", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("POST", f"{host}/invoices")
    assert request.headers["authorization"] == "Bearer gettone"
    assert request.headers["content-type"] == "application/xml" and request.content == document[0].content
    assert (result.status, result.provider_id) == ("submitted", "ffe8cdad-1a02-49fe-8cc6-f6b189eb6e5d")


@pytest.mark.parametrize("environment, key", [("sandbox", "ik_test_1f0a"), ("production", "ik_live_9c3d")])
def test_invoicetronic_takes_the_file_in_base64_with_its_name(environment, key):
    """https://api.invoicetronic.com/v1/docs, ``POST /send``; la chiave è il nome utente e la password
    è vuota. La chiave di idempotenza sta entro 255 caratteri."""
    document = sale()
    wire = ScriptedWire(ok({"id": 789, "identifier": None, "file_name": document[0].filename, "format": "FPR12",
                            "encoding": "Base64", "latest_state": None}, 201))
    result = _send(_transport("invoicetronic", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("POST", "https://api.invoicetronic.com/v1/send")
    assert request.headers["authorization"] == basic(key)
    assert wire.body() == {"file_name": document[0].filename, "encoding": "Base64",
                           "payload": base64.b64encode(document[0].content).decode()}
    assert 0 < len(request.headers["idempotency-key"]) <= 255
    assert (result.status, result.provider_id) == ("submitted", "789")


@pytest.mark.parametrize("environment, path", [("sandbox", "/ws2.0/test"), ("production", "/ws2.0/prod")])
def test_fattura_elettronica_api_takes_the_file_as_it_is(environment, path):
    """https://www.fattura-elettronica-api.it/docs/fattura-elettronica-api.yaml, ``POST /fatture``."""
    document = sale()
    wire = ScriptedWire(ok({"id": 1234, "sdi_identificativo": None, "sdi_nome_file": "IT01234567897_0A1B2.xml",
                            "sdi_fattura": "<p:FatturaElettronica/>", "sdi_stato": "PREN", "sdi_messaggio": None}))
    result = _send(_transport("fattura_elettronica_api", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("POST", f"https://fattura-elettronica-api.it{path}/fatture")
    assert request.headers["authorization"] == basic("utente", "segreto")
    assert request.headers["content-type"] == "application/xml" and request.content == document[0].content
    assert (result.status, result.provider_id) == ("submitted", "1234")
    assert result.raw["sdi_fattura"], "il file trasmesso, da conservare, è quello riscritto dal servizio"


def test_an_error_inside_a_success_is_a_refusal_with_its_reason():
    """Fattura Elettronica API: 200 con ``sdi_stato`` «ERRO» e il motivo in ``sdi_messaggio``."""
    wire = ScriptedWire(ok({"id": 1234, "sdi_identificativo": None, "sdi_stato": "ERRO",
                            "sdi_messaggio": "00417 - Partita IVA del cedente non valida"}))
    result = _send(_transport("fattura_elettronica_api", wire))
    assert (result.status, result.provider_id) == ("rejected", "1234")
    assert result.message == "00417 - Partita IVA del cedente non valida"


@pytest.mark.parametrize("key, code, answer, reason", [
    ("infocert", 422, {"code": "InvalidInvoice", "message": "The provided object cannot be created."},
     "cannot be created"),
    ("openapi_it", 422, {"success": False, "message": "Parsing error: malformed XML", "error": "802", "data": None},
     "malformed XML"),
    ("invoicetronic", 409, {"title": "Conflict", "status": 409, "detail": "File name already used."}, "already used"),
    ("invoicetronic", 422, {"title": "Unprocessable Content", "status": 422, "detail": "Payload differs."}, "differs"),
    ("fattura_elettronica_api", 400, {"error": "XML non valido"}, "XML non valido"),
])
def test_a_refused_document_says_why(key, code, answer, reason):
    with pytest.raises(DocumentRejected, match=reason):
        _send(_transport(key, ScriptedWire(ok(answer, code))))


# ── gli stati ──────────────────────────────────────────────────────────────

#: Ogni parola documentata, per ciò che vuol dire a chi ha mandato la fattura.
#: Consegnata non è accettata: l'accettazione la dà il destinatario, o i quindici
#: giorni passati senza una risposta della pubblica amministrazione.
STATES: dict[str, dict[str, tuple[str | None, ...]]] = {
    "infocert": {  # https://devportal.infocert.digital/linv/summary/3/2/active-cycle-b2gov-invoice-status
        "pending": ("IMPORTATO", "IN_VALIDAZIONE", "VALIDATO", "FIRMATO", "DA INVIARE", "INVIATO",
                    "AVVENUTA_CONSEGNA"),
        "delivered": ("CONSEGNATO_DEST",),
        "not_delivered": ("MANCATA_CONSEGNA", "ATTESTAZIONE_TRASMISSONE_FATTURA"),
        "accepted": ("ACCETTATO_DEST", "SCADUTO"),
        "rejected": ("SCARTATO", "SCARTATO_SDI", "SCARTATO_DEST"),
        "error": ("ERR_FIRMA", "ERRORE_CONSEGNA")},
    "openapi_it": {  # https://console.openapi.com/oas/en/sdi.openapi.json, «marking»
        "pending": ("waiting", "quarantena"), "error": ("invoice-error",),
        "delivered": ("delivered", "delivered-pa"), "not_delivered": ("not-delivered",),
        "accepted": ("accepted-pa", "deadline-terms"), "rejected": ("rejected", "rejected-pa")},
    "invoicetronic": {  # https://api.invoicetronic.com/v1/docs, «latest_state»: vuoto finché SdI tace
        "pending": (None, "Inviato"), "delivered": ("Consegnato",),
        "not_delivered": ("NonConsegnato", "ImpossibilitaDiRecapito", "AttestazioneTrasmissioneFattura"),
        "accepted": ("AccettatoDalDestinatario", "DecorrenzaTermini"),
        "rejected": ("Scartato", "RifiutatoDalDestinatario")},
    "fattura_elettronica_api": {  # https://www.fattura-elettronica-api.it/documentazione/, «sdi_stato»
        "submitted": ("PREN",), "pending": ("INVI",), "delivered": ("CONS",), "not_delivered": ("NONC",),
        "accepted": ("ACCE", "DECO"), "rejected": ("ERRO", "RIFI")},
}


def _answer(key: str, word: str | None) -> dict[str, Any]:
    """La risposta di ognuno alla domanda «a che punto è?»."""
    return {
        "infocert": {"datiFattura": {}, "datiProcesso": {"stato": word, "identificativoSdi": "100"}},
        "openapi_it": {"data": {"uuid": "D1", "marking": word, "sdi_file_id": "100"}, "success": True,
                       "message": "", "error": None},
        "invoicetronic": {"id": 789, "identifier": "100", "latest_state": word},
        "fattura_elettronica_api": {"id": 1234, "ricezione": 0, "sdi_identificativo": 100, "sdi_stato": word},
    }[key]


STATUS_PATHS = {"infocert": "/einvoicing/sdigate/v1/documents/invoices/D1", "openapi_it": "/invoices/D1",
                "invoicetronic": "/v1/send/D1", "fattura_elettronica_api": "/ws2.0/test/fatture/D1"}


@pytest.mark.parametrize("key, status, word", [
    (key, status, word) for key, found in STATES.items() for status, words in found.items() for word in words])
def test_every_documented_state_is_read(key, status, word):
    wire = ScriptedWire(ok(_answer(key, word)))
    found = _status(_transport(key, wire), "D1")
    assert wire.calls == [f"GET {STATUS_PATHS[key]}"]
    assert (found.status, found.sdi_status, found.sdi_id) == (status, word, "100")


@pytest.mark.parametrize("key, answer, reason", [
    ("infocert", {"datiProcesso": {"stato": "SCARTATO_SDI", "erroreSdi": ["00102-File non integro"]}},
     "00102-File non integro"),
    ("fattura_elettronica_api", {"id": 1234, "sdi_stato": "ERRO", "sdi_messaggio": "00404 Fattura duplicata"},
     "00404 Fattura duplicata"),
])
def test_a_rejection_by_sdi_brings_its_reason(key, answer, reason):
    found = _status(_transport(key, ScriptedWire(ok(answer))), "D1")
    assert (found.status, found.message) == ("rejected", reason)


# ── dopo una risposta persa ────────────────────────────────────────────────


@pytest.mark.parametrize("found, state", [(True, "received"), (False, "not_received")])
def test_after_a_lost_answer_invoicetronic_is_asked_for_the_file_name(found, state):
    """``GET /send?file_name=``: il nome di un file si usa una volta sola, quindi basta quello."""
    document = sale()
    listed = [{"id": 789, "file_name": document[0].filename, "identifier": None}] if found else []
    wire = ScriptedWire(lost(), ok(listed))
    transport = _transport("invoicetronic", wire)
    with pytest.raises(OutcomeUnknown):
        _send(transport, document)
    recovery = asyncio.run(transport.recover(*document))
    assert (recovery.state, recovery.safe_to_resend) == (state, not found)
    assert str(wire.seen[1].url) == f"https://api.invoicetronic.com/v1/send?file_name={document[0].filename}"
    assert not found or recovery.result.provider_id == "789"


@pytest.mark.parametrize("key", ["infocert", "openapi_it", "fattura_elettronica_api"])
def test_where_the_contract_has_no_search_a_person_decides(key):
    """Una seconda copia sarebbe una seconda fattura: nessuno di questi contratti ha una chiave di
    idempotenza o una ricerca esatta che non cambi niente."""
    recovery = asyncio.run(_transport(key, ScriptedWire()).recover(*sale()))
    assert recovery.state == "unknown" and not recovery.safe_to_resend


# ── provare l'accesso senza mandare niente ─────────────────────────────────


@pytest.mark.parametrize("key, url", [
    ("infocert", "https://apisit.infocert.digital/einvoicing/sdigate/v1/companies"),
    ("openapi_it", "https://test.sdi.openapi.it/business_registry_configurations"),
    ("invoicetronic", "https://api.invoicetronic.com/v1/status"),
    ("fattura_elettronica_api", "https://fattura-elettronica-api.it/ws2.0/test/aziende?per_page=1"),
])
def test_the_access_is_checked_with_a_read_only_call(key, url):
    wire = ScriptedWire(ok({}))
    assert asyncio.run(_transport(key, wire).check_access())
    assert [(request.method, str(request.url)) for request in wire.seen] == [("GET", url)]
    with pytest.raises(CredentialsRejected):
        asyncio.run(_transport(key, ScriptedWire(ok({}, 401))).check_access())


@pytest.mark.parametrize("environment, key, refusal", [
    ("sandbox", "ik_live_9c3d", SandboxUnavailable), ("sandbox", "chiave", SandboxUnavailable),
    ("production", "ik_test_1f0a", ProviderConfigError)])
def test_the_key_of_invoicetronic_chooses_the_environment(environment, key, refusal):
    """https://invoicetronic.com/en/docs/apikeys/: stesso indirizzo, decide il prefisso."""
    wire = ScriptedWire()
    with pytest.raises(refusal, match="ik_test_"):
        _transport("invoicetronic", wire, environment, api_key=key)
    assert wire.seen == []


@pytest.mark.parametrize("environment, body", [
    ("sandbox", {"data": {}, "options": {"dry_run": True}}), ("production", {"data": {}})])
def test_fatture_in_cloud_is_tried_with_an_option_of_the_call(environment, body):
    """https://developers.fattureincloud.it/docs/guides/e-invoice-management/, «The Dry-Run Flag»:
    «all the e-invoice checks will be run but the actual dispatch»."""
    wire = ScriptedWire(ok({"data": {"name": "IT01234567890_00001.xml"}}))
    transport = transport_for_provider("fattureincloud", wire=wire, environment=environment, api_key="gettone",
                                       company_id="12345", confirm_test_credentials=environment == "sandbox")
    asyncio.run(transport.send_existing("56"))
    assert (wire.seen[0].method, str(wire.seen[0].url)) == (
        "POST", "https://api-v2.fattureincloud.it/c/12345/issued_documents/56/e_invoice/send")
    assert wire.body() == body


def test_fatture_in_cloud_wants_a_company_declared_as_a_test_one():
    """Il documento resta nell'account anche in prova: «Create a new fake company to use as a
    development playground» (https://developers.fattureincloud.it/docs/developer-account/)."""
    wire = ScriptedWire()
    with pytest.raises(SandboxUnavailable, match="confirm_test_credentials=True"):
        transport_for_provider("fattureincloud", wire=wire, environment="sandbox", api_key="gettone",
                               company_id="12345")
    assert wire.seen == []


# ── le notifiche ───────────────────────────────────────────────────────────


def _infocert(state: str, action: str = "INVOICE_STATUS_UPDATING") -> dict[str, Any]:
    """https://devportal.infocert.digital/linv/summary/3/4/webhook."""
    return {"path": "/documents/invoices/22644", "resourceId": "22644", "stato": state, "type": "INVOICE",
            "action": action, "customAttributes": {}}


def _openapi(kind: str, event: str = "customer-notification") -> dict[str, Any]:
    """https://console.openapi.com/oas/en/sdi.openapi.json, i «callback» di ``POST /api_configurations``."""
    return {"event": event, "data": {"notification": {"invoice_uuid": "ffe8cdad", "type": kind, "message": {
        "identificativo_sdi": "100"}}}}


def _fea(state: str, event: str = "fattura-aggiornamento") -> dict[str, Any]:
    """https://www.fattura-elettronica-api.it/documentazione/, il formato v2."""
    return {"event": event, "fattura": {"id": 1234, "ricezione": 0, "sdi_stato": state, "sdi_identificativo": "100",
                                        "sdi_messaggio": "dal SdI"}}


@pytest.mark.parametrize("key, payload, kind, positive, provider_id", [
    # ``resourceId`` non è il ``requestId`` dell'invio: a quale invio si riferisce lo dice ``fetch_status``.
    ("infocert", _infocert("CONSEGNATO_DEST"), NotificationType.DELIVERED, True, None),
    ("infocert", _infocert("MANCATA_CONSEGNA"), NotificationType.NOT_DELIVERED, True, None),
    ("infocert", _infocert("SCARTATO_SDI"), NotificationType.REJECTED, False, None),
    ("infocert", _infocert("ACCETTATO_DEST"), NotificationType.OUTCOME, True, None),
    ("openapi_it", _openapi("RC"), NotificationType.DELIVERED, True, "ffe8cdad"),
    ("openapi_it", _openapi("NS"), NotificationType.REJECTED, False, "ffe8cdad"),
    ("fattura_elettronica_api", _fea("CONS"), NotificationType.DELIVERED, True, "1234"),
    ("fattura_elettronica_api", _fea("NONC"), NotificationType.NOT_DELIVERED, True, "1234"),
    ("fattura_elettronica_api", _fea("ERRO"), NotificationType.REJECTED, False, "1234"),
    ("fattura_elettronica_api", _fea("ACCE"), NotificationType.OUTCOME, True, "1234"),
])
def test_a_notification_is_read_as_the_provider_documents(key, payload, kind, positive, provider_id):
    assert "notify" in PRESETS[key].supports
    found = _transport(key, ScriptedWire()).parse_notification(payload)
    assert (found.type, found.positive, found.provider_id) == (kind, positive, provider_id)
    assert found.sdi_id == (None if key == "infocert" else "100")
    assert found.message == ("dal SdI" if key == "fattura_elettronica_api" else None)


def test_a_rejection_notified_by_openapi_brings_the_code_of_sdi():
    """https://console.openapi.com/oas/en/sdi.openapi.json, l'esempio di ``customer-notification``."""
    payload = _openapi("NS")
    payload["data"]["notification"]["message"]["lista_errori"] = {
        "Errore": {"Codice": "00100", "Descrizione": "Expired signature certificate"}}
    found = _transport("openapi_it", ScriptedWire()).parse_notification(payload)
    assert (found.type, found.message) == (NotificationType.REJECTED, "[00100] Expired signature certificate")


@pytest.mark.parametrize("key, payload", [
    ("infocert", _infocert("FIRMATO")), ("fattura_elettronica_api", _fea("INVI")),
    # Una fattura ricevuta può avere la parola di un esito: di quelle inviate non dice niente.
    ("infocert", _infocert("CONSEGNATO_DEST", "NEW_PASSIVE_INVOICE")),
    ("openapi_it", _openapi("RC", "supplier-invoice")), ("fattura_elettronica_api", _fea("CONS", "fattura-ricezione")),
    # Invoicetronic dice solo quale risorsa è cambiata: lo stato si rilegge.
    ("invoicetronic", {"Method": "POST", "Endpoint": "update", "StatusCode": 201, "ResourceId": 789, "Success": True}),
])
def test_what_is_not_an_outcome_is_not_taken_for_one(key, payload):
    assert _transport(key, ScriptedWire()).parse_notification(payload) is None


def test_a_notification_of_invoicetronic_is_verified():
    """https://invoicetronic.com/en/docs/webhooks/: ``Invoicetronic-Signature: t=…,v1=…``. Il corpo
    dice quale risorsa è cambiata, e lo stato si rilegge."""
    body = json.dumps({"UserId": 100, "CompanyId": 42, "Method": "POST", "Endpoint": "update", "StatusCode": 201,
                       "DateTime": "2026-12-26T10:00:00Z", "ResourceId": 789, "Success": True, "Id": 12345}).encode()
    headers = {"Invoicetronic-Signature": stamped(body, "wh_sec_1f0a", WHEN)}
    assert verify_webhook("invoicetronic", body=body, headers=headers, secret="wh_sec_1f0a", now=WHEN).signed_at == WHEN
    with pytest.raises(WebhookRejected):
        verify_webhook("invoicetronic", body=body.replace(b"789", b"790"), headers=headers, secret="wh_sec_1f0a",
                       now=WHEN)


@pytest.mark.parametrize("key, header", [
    ("fattura_elettronica_api", "Bearer gettone-scelto"), ("aruba", "gettone-scelto")])
def test_who_sends_a_shared_token_is_recognised(key, header):
    """https://www.fattura-elettronica-api.it/documentazione/ e
    https://fatturazioneelettronica.aruba.it/apidoc/docs.html: il valore scelto nel gestionale."""
    assert verify_webhook(key, body=b"{}", headers={"Authorization": header}, secret="gettone-scelto").json() == {}
    with pytest.raises(WebhookRejected):
        verify_webhook(key, body=b"{}", headers={"Authorization": header + "!"}, secret="gettone-scelto")


def test_the_public_key_of_fatture_in_cloud_can_verify():
    """https://developers.fattureincloud.it/docs/webhooks/notifications/. ES256 vuole un punto della
    curva P-256: una cifra copiata male non lo è, e la chiave non si carica."""
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    signature = PRESETS["fattureincloud"].webhook_signature
    assert signature is not None and signature.issuer == "https://api-v2.fattureincloud.it"
    assert serialization.load_pem_public_key(signature.public_key.encode()).curve.name == "secp256r1"


@pytest.mark.parametrize("key", ["infocert", "openapi_it"])
def test_a_notification_without_a_signature_cannot_be_verified(key):
    with pytest.raises(ProviderConfigError, match="non documenta una firma"):
        verify_webhook(key, body=b"{}", headers={}, secret="segreto")
