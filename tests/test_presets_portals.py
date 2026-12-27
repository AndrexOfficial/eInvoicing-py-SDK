"""I portali nazionali: ciò che dicono i preset è scritto dall'autorità o dal gestore.

Per e-Factura l'hub segue il contratto intero, e le richieste sono ricostruite
qui. KSeF e VERI*FACTU hanno un adattatore loro: si controlla che gli indirizzi
del preset, dell'adattatore e del documento ufficiale siano gli stessi. Tutte le
pagine sono state lette il 26/12/2026.
"""
from __future__ import annotations

import asyncio
import base64
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from einvoice.enums import DocumentType
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    SandboxUnavailable,
)
from einvoice.formats.ksef import KSEF_QR_HOSTS
from einvoice.onboarding import setup_guide
from einvoice.transport import PROVIDER_PRESETS, transport_for_provider
from einvoice.transport._tokens import forget_tokens
from einvoice.transport.ksef import KSEF_API_URLS
from einvoice.transport.presets.portals import PRESETS
from einvoice.verifactu.qr import QR_BASE_URLS
from einvoice.verifactu.submission import ENDPOINTS
from official_pages import cited, facts, is_official
from wire_tools import ScriptedWire, lost, ok, sale

READ = "2026-12-26"

#: I siti dell'autorità, o di chi gestisce il canale. CIRFMF è il centro
#: informatico del Ministero delle Finanze polacco.
SITES: dict[str, tuple[str, ...]] = {
    "chorus_pro": ("chorus-pro.gouv.fr",),
    "ksef": ("github.com/CIRFMF",),
    "efactura_anaf": ("mfinante.gov.ro", "anaf.ro"),
    "sabis": ("nbfc.lt",),
    "erechnung_at": ("erechnung.gv.at",),
    "isds": ("datovka.gov.cz",),
    "face": ("administracionelectronica.gob.es", "redsara.es"),
    "face_webservice": ("administracionelectronica.gob.es", "redsara.es"),
    "verifactu": ("agenciatributaria.es", "agenciatributaria.gob.es", "aeat.es"),
    "digipoort": ("logius.nl", "procesinfrastructuur.nl"),
    "nemhandel": ("nemhandel.dk",),
    "ebill_ch": ("ebill.ch",),
    "swisscom_conextrade": ("swisscom.ch",),
}

_AEAT = "wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP"
#: Paese, categoria, produzione, prova, stato, come si ottiene, che cosa serve.
CHANNELS: dict[str, tuple[str, str, str | None, str | None, str, str | None, str | None]] = {
    "chorus_pro": ("FR", "national_portal", "https://api.piste.gouv.fr", "https://sandbox-api.piste.gouv.fr",
                   "public", "signup", None),
    "ksef": ("PL", "national_portal", "https://api.ksef.mf.gov.pl/v2", "https://api-test.ksef.mf.gov.pl/v2",
             "public", "open", None),
    "efactura_anaf": ("RO", "national_portal", "https://api.anaf.ro/prod/FCTEL/rest",
                      "https://api.anaf.ro/test/FCTEL/rest", "public", "signup", None),
    "sabis": ("LT", "national_portal", "https://api.sabis.nbfc.lt/api", "https://api.sabis-mok.nbfc.lt/api",
              "public", "signup", None),
    "erechnung_at": ("AT", "national_portal", "https://txm.portal.at/at.gv.bmf.erb/V2",
                     "https://txm.portal.at/at.gv.bmf.erb.test/V2", "public", "request", None),
    "isds": ("CZ", "national_portal", "https://ws1.datovka.gov.cz", "https://ws1.datovka-test.gov.cz", "public",
             "request", None),
    "face": ("ES", "national_portal", None, "https://se-integradores-face.redsara.es/inicio", "public", "signup",
             None),
    "face_webservice": ("ES", "national_portal", "https://webservice.face.gob.es/facturasspp2",
                        "https://se-face-webservice.redsara.es/facturasspp2", "public", "signup", None),
    "verifactu": ("ES", "national_portal", f"https://www1.agenciatributaria.gob.es/{_AEAT}",
                  f"https://prewww1.aeat.es/{_AEAT}", "public", "open", None),
    "digipoort": ("NL", "national_portal", None, None, "private", "request", "address"),
    "nemhandel": ("DK", "national_portal", None, "https://edel-demo.nemhandel.dk/as4", "public", None, None),
    "ebill_ch": ("CH", "access_point", "https://api.six-group.com/api/pns/networkpartner/v6",
                 "https://api-preprod.np.six-group.com/api/pns/xp/networkpartner/v6", "public", "request", None),
    "swisscom_conextrade": ("CH", "access_point", None, None, "unknown", None, "address"),
}

ANAF = {"api_key": "gettone", "company_id": "8000000000"}


@pytest.fixture(autouse=True)
def _no_tokens_from_another_test():
    forget_tokens()


def _send(transport: Any, document: Any = None) -> Any:
    return asyncio.run(transport.transmit(*(document or sale(renderer="ubl"))))


# ── i fatti, uno per uno ───────────────────────────────────────────────────


def test_every_portal_is_in_the_tables():
    assert set(SITES) == set(CHANNELS) == set(PRESETS)
    assert all(PROVIDER_PRESETS[key] is preset for key, preset in PRESETS.items())


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_every_page_belongs_to_the_authority(key):
    pages = list(cited(PRESETS[key]))
    assert {"docs_url", "sandbox_source"} <= {field for field, _ in pages}
    strangers = [f"{field}: {url}" for field, url in pages if not is_official(url, SITES[key])]
    assert not strangers


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_every_fact_has_the_day_it_was_read(key):
    preset = PRESETS[key]
    days = {"docs": preset.docs_verified_on, "sandbox": preset.sandbox_verified_on,
            **{f"{field} {fact.source}": fact.verified_on for field, fact in facts(preset)}}
    assert {day: when for day, when in days.items() if when != READ} == {}


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_the_channels_are_the_published_ones(key):
    preset = PRESETS[key]
    assert (preset.country, preset.kind, preset.base_url, preset.sandbox_url, preset.sandbox_status,
            preset.sandbox_access, preset.sandbox_needs) == CHANNELS[key]


@pytest.mark.parametrize("key", sorted(k for k, preset in PRESETS.items() if preset.sandbox_url))
def test_the_test_address_is_never_inside_the_real_one(key):
    """L'ANAF tiene i due ambienti sullo stesso host: li separa il percorso."""
    preset = PRESETS[key]
    for live, test in ((preset.base_url, preset.sandbox_url), (preset.auth_url, preset.sandbox_auth_url)):
        assert all(url.startswith("https://") for url in (live, test) if url)
        if live and test:
            assert not live.startswith(test) and not test.startswith(live)
    assert bool(preset.auth_url) == bool(preset.sandbox_auth_url)


@pytest.mark.parametrize("key", ["ksef", "verifactu"])
def test_an_open_environment_asks_for_no_account(key):
    """KSeF ammette un certificato autofirmato, l'AEAT chiede solo un certificato («de forma totalmente libre»)."""
    steps = {step["key"] for step in setup_guide(key)["steps"]}
    assert "step.sandbox_url" in steps
    assert not steps & {"step.sandbox_signup", "step.sandbox_on_request"}


# ── gli adattatori dedicati e il documento ufficiale ───────────────────────


def test_ksef_has_the_addresses_of_the_ministry():
    """https://github.com/CIRFMF/ksef-docs/blob/main/srodowiska.md e ``kody-qr.md``."""
    assert KSEF_API_URLS == {"test": "https://api-test.ksef.mf.gov.pl/v2", "demo": "https://api-demo.ksef.mf.gov.pl/v2",
                             "prod": "https://api.ksef.mf.gov.pl/v2"}
    assert KSEF_QR_HOSTS == {"test": "https://qr-test.ksef.mf.gov.pl", "demo": "https://qr-demo.ksef.mf.gov.pl",
                             "prod": "https://qr.ksef.mf.gov.pl"}
    assert (PRESETS["ksef"].base_url, PRESETS["ksef"].sandbox_url) == (KSEF_API_URLS["prod"], KSEF_API_URLS["test"])


def test_verifactu_has_the_addresses_of_the_wsdl():
    """Le porte ``SistemaVerifactu…`` di ``SistemaFacturacion.wsdl`` e il §5 della specifica del QR (0.5.0)."""
    assert {name: url.removesuffix(f"/{_AEAT}") for name, url in ENDPOINTS.items()} == {
        "production": "https://www1.agenciatributaria.gob.es", "production_seal": "https://www10.agenciatributaria.gob.es",
        "test": "https://prewww1.aeat.es", "test_seal": "https://prewww10.aeat.es"}
    assert QR_BASE_URLS == {"production": "https://www2.agenciatributaria.gob.es/wlpl/TIKE-CONT/ValidarQR",
                            "test": "https://prewww2.aeat.es/wlpl/TIKE-CONT/ValidarQR"}
    preset = PRESETS["verifactu"]
    assert (preset.base_url, preset.sandbox_url) == (ENDPOINTS["production"], ENDPOINTS["test"])


def test_face_is_delivered_by_hand_or_by_an_integrator():
    """«Manual SOAP Retrocompatible facturasspp», tabelle 2 e 51. Il file da caricare a mano resta com'era: chi non ha
    un certificato d'integratore non deve dare niente."""
    by_hand, service = PRESETS["face"], PRESETS["face_webservice"]
    assert (by_hand.transport, by_hand.credentials, by_hand.supports) == ("file", (), ("send",))
    assert (service.transport, service.credentials, service.supports) == ("hub", ("password",), ("send", "status"))
    assert by_hand.renderer == service.renderer == "facturae"
    assert service.extra["status_map"] == {
        "1200": "submitted", "1300": "delivered", "2400": "accepted", "2500": "accepted", "2600": "rejected",
        "3100": "rejected"}


def test_the_limits_of_ksef_are_those_of_production():
    """https://github.com/CIRFMF/ksef-docs/blob/main/limity/limity-api.md: per contesto e indirizzo IP."""
    assert [(limit.requests, limit.per) for limit in PRESETS["ksef"].rate_limits] == [
        (30, "minute"), (120, "hour"), (30, "minute"), (180, "hour"),
        (16, "minute"), (20, "hour"), (16, "minute"), (64, "hour"),
        (16, "minute"), (20, "hour"), (60, "minute"), (600, "hour")]


def test_ksef_says_that_it_receives_and_it_does():
    preset = PRESETS["ksef"]
    assert "receive" in preset.supports and "receive" in preset.operations


# ── e-Factura (ANAF) ───────────────────────────────────────────────────────


def _header(namespace: str, inside: str) -> httpx.Response:
    """La forma di ogni risposta: una ``header`` con gli attributi."""
    return httpx.Response(200, headers={"Content-Type": "application/xml"}, content=(
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<header xmlns="{namespace}" {inside}').encode())


def _uploaded(inside: str) -> httpx.Response:
    return _header("mfp:anaf:dgti:spv:respUploadFisier:v1", f'dateResponse="202108051140" {inside}')


def _state(inside: str) -> httpx.Response:
    return _header("mfp:anaf:dgti:efactura:stareMesajFactura:v1", inside)


@pytest.mark.parametrize("environment, place", [("sandbox", "test"), ("production", "prod")])
@pytest.mark.parametrize("kind, standard", [(DocumentType.INVOICE, "UBL"), (DocumentType.CREDIT_NOTE, "CN")])
def test_anaf_takes_the_file_with_its_standard(environment, place, kind, standard):
    """https://mfinante.gov.ro/static/10/eFactura/prezentare%20api%20efactura.pdf, §1, e l'esempio di
    https://mfinante.gov.ro/static/10/eFactura/upload.html. Chi compra qui è italiano: ``extern=DA``."""
    document = sale(renderer="ubl", kind=kind)
    wire = ScriptedWire(_uploaded('ExecutionStatus="0" index_incarcare="3828"/>'))
    result = _send(transport_for_provider("efactura_anaf", wire=wire, environment=environment, **ANAF), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == (
        "POST", f"https://api.anaf.ro/{place}/FCTEL/rest/upload?standard={standard}&cif=8000000000&extern=DA")
    assert request.headers["authorization"] == "Bearer gettone"
    assert request.headers["accept"] == "application/xml"
    assert request.content == document[0].content
    assert (result.status, result.provider_id) == ("submitted", "3828")


@pytest.mark.parametrize("why, kind", [
    ("Fisierul transmis nu este valid.", DocumentRejected), ("Marime fisier transmis mai mare de 10 MB.", DocumentRejected),
    ("Nu aveti drept in SPV pentru CIF=1234", CredentialsRejected)])
def test_anaf_refuses_inside_a_success(why, kind):
    """Un rifiuto arriva con un 200: lo dice ``ExecutionStatus="1"``, col motivo in ``Errors``."""
    wire = ScriptedWire(_uploaded(f'ExecutionStatus="1"><Errors errorMessage="{why}"/></header>'))
    with pytest.raises(kind) as refused:
        _send(transport_for_provider("efactura_anaf", wire=wire, environment="sandbox", **ANAF))
    assert why in str(refused.value)


@pytest.mark.parametrize("inside, status, word", [
    ('stare="in prelucrare"/>', "pending", "in prelucrare"),
    ('stare="ok" id_descarcare="1234"/>', "delivered", "ok"),
    ('stare="nok" id_descarcare="123"/>', "rejected", "nok"),
    ('stare="XML cu erori nepreluat de sistem"/>', "rejected", "XML cu erori nepreluat de sistem"),
])
def test_anaf_tells_the_state_of_a_message(inside, status, word):
    """https://mfinante.gov.ro/static/10/eFactura/staremesaj.html. «ok»: validata e disponibile al cliente."""
    wire = ScriptedWire(_state(inside))
    transport = transport_for_provider("efactura_anaf", wire=wire, environment="sandbox", **ANAF)
    found = asyncio.run(transport.fetch_status("3828"))
    assert str(wire.seen[0].url) == "https://api.anaf.ro/test/FCTEL/rest/stareMesaj?id_incarcare=3828"
    assert (found.status, found.sdi_status) == (status, word)
    assert ("id_descarcare" in inside) == ("id_descarcare" in found.raw)


def test_a_question_anaf_does_not_answer_says_why():
    wire = ScriptedWire(_state('><Errors errorMessage="Nu exista factura cu id_incarcare= 15000"/></header>'))
    found = asyncio.run(transport_for_provider(
        "efactura_anaf", wire=wire, environment="sandbox", **ANAF).fetch_status("15000"))
    assert (found.status, found.message) == ("unknown", "Nu exista factura cu id_incarcare= 15000")


def test_the_foreign_customer_is_declared_in_the_address():
    """«extern=DA» solo per chi compra dall'estero: lo mette l'adattatore, o chi scrive il percorso da sé."""
    preset = PRESETS["efactura_anaf"]
    assert "&extern=DA" in preset.notes
    wire = ScriptedWire(_uploaded('ExecutionStatus="0" index_incarcare="3828"/>'))
    _send(transport_for_provider("efactura_anaf", wire=wire, environment="sandbox", **ANAF, extra={
        "upload_path": preset.extra["upload_path"] + "&extern=DA"}))
    assert parse_qs(wire.seen[0].url.query.decode()) == {"standard": ["UBL"], "cif": ["8000000000"], "extern": ["DA"]}


def test_an_expired_token_and_a_lost_answer_are_two_things():
    refused = transport_for_provider("efactura_anaf", wire=ScriptedWire(ok({}, 401)), environment="sandbox", **ANAF)
    with pytest.raises(CredentialsRejected):
        _send(refused)
    nothing = ok({"eroare": "Nu exista mesaje in intervalul selectat", "titlu": "Lista Mesaje"})
    silent = transport_for_provider("efactura_anaf", wire=ScriptedWire(lost(), nothing), environment="sandbox", **ANAF)
    with pytest.raises(OutcomeUnknown):
        _send(silent)
    found = asyncio.run(silent.recover(*sale(renderer="ubl")))
    assert not found.safe_to_resend, "ANAF non ha una chiave di idempotenza: decide una persona"


# ── SABIS ──────────────────────────────────────────────────────────────────


def test_sabis_takes_the_states_and_the_pauses_of_the_specification():
    """SABIS_TS_ISA-P17 v7.00: gli stati e la pausa di getInvoicesChanges (§2.2.2.2), la pausa di
    getInvoiceStatesChanges (§2.2.2.4). Le richieste sono in ``adapters/test_adapter_sabis.py``."""
    preset = PRESETS["sabis"]
    assert preset.extra["status_map"] == {
        "PROVIDED": "delivered", "CHECKED": "delivered", "RETURNED_TO_BUYER": "delivered", "APPROVED": "accepted",
        "ACCEPTED": "accepted", "PAYDED": "accepted", "REJECTED": "rejected", "RETURNED_TO_SUPPLIER": "rejected"}
    assert [(limit.requests, limit.every, limit.per) for limit in preset.rate_limits] == [
        (1, 10, "minute"), (1, 5, "minute")]
    assert preset.credentials == ("username", "password") and "Peppol" in preset.notes


# ── e-Rechnung.gv.at ───────────────────────────────────────────────────────


def test_e_rechnung_takes_the_invoice_and_tells_the_outcome_elsewhere():
    """«Webservice» e «Test Webservice» di www.erechnung.gv.at: due indirizzi per lo stesso servizio, che non finiscono
    con una barra. Uno stato da chiedere non c'è. Le richieste sono in ``adapters/test_adapter_erechnung_at.py``."""
    preset = PRESETS["erechnung_at"]
    assert (preset.credentials, preset.supports, preset.notifications) == (("username", "password"), ("send",), "webhook")
    assert not preset.base_url.endswith("/") and not preset.sandbox_url.endswith("/")
    assert "status_map" not in preset.extra and "callback_url" in preset.notes


# ── ISDS ───────────────────────────────────────────────────────────────────


def test_isds_says_where_a_message_is():
    """«WS pro manipulaci s datovými zprávami», §1.5 e §2.9.2: gli stati da 1 a 8. Il 9 (cancellato) e il 10 (nel
    «datový trezor») non dicono com'era finito il messaggio: lo leggono dagli eventi l'adattatore e
    ``adapters/test_adapter_isds_after.py``."""
    preset = PRESETS["isds"]
    assert (preset.credentials, preset.supports, preset.notifications) == (
        ("username", "password"), ("send", "status"), "polling")
    assert preset.extra["status_map"] == {
        "1": "submitted", "2": "submitted", "3": "not_delivered", "4": "delivered", "5": "delivered", "6": "delivered",
        "7": "delivered", "8": "not_delivered"}
    assert "extra['boxes']" in preset.notes and "extra['paid_messages']" in preset.notes


# ── Chorus Pro ─────────────────────────────────────────────────────────────

CHORUS = {"client_id": "app", "client_secret": "segreto", "username": "TECH_1@cpro.fr", "password": "parola"}


@pytest.mark.parametrize("environment, login, api", [
    ("sandbox", "https://sandbox-oauth.piste.gouv.fr", "https://sandbox-api.piste.gouv.fr"),
    ("production", "https://oauth.piste.gouv.fr", "https://api.piste.gouv.fr"),
])
def test_chorus_pro_wants_two_accesses_and_the_fields_of_the_annex(environment, login, api):
    """Allegato V5.01, §2.1.1.1 ``deposerFluxFacture``. Chi scrive un percorso suo tiene l'hub configurabile;
    quello della scheda è provato in ``adapters/test_adapter_chorus_pro.py``."""
    document = sale(renderer="cii")
    wire = ScriptedWire(ok({"access_token": "gettone", "expires_in": 3600}),
                        ok({"codeRetour": 0, "libelle": "OK", "numeroFluxDepot": "CPP123", "dateDepot": "2026-12-26"}))
    transport = transport_for_provider("chorus_pro", wire=wire, environment=environment, **CHORUS,
                                       extra={"upload_path": "/letto/su/piste"})
    result = _send(transport, document)
    access, request = wire.seen
    assert str(access.url) == f"{login}/api/oauth/token"
    assert parse_qs(access.content.decode()) == {
        "grant_type": ["client_credentials"], "client_id": ["app"], "client_secret": ["segreto"], "scope": ["openid"]}
    assert str(request.url) == f"{api}/letto/su/piste"
    assert request.headers["authorization"] == "Bearer gettone"
    assert base64.b64decode(request.headers["cpro-account"]) == b"TECH_1@cpro.fr:parola"
    assert wire.body() == {"fichierFlux": base64.b64encode(document[0].content).decode(), "avecSignature": False,
                           "nomFichier": document[0].filename, "syntaxeFlux": "IN_DP_E1_CII_16B"}
    assert result.provider_id == "CPP123"


# ── chi non si può ancora servire si ferma prima ───────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
@pytest.mark.parametrize("key, why", [
    ("digipoort", "PKIoverheid"), ("nemhandel", "AS4"), ("ebill_ch", "PDF/A-3")])
def test_what_the_package_cannot_say_stops_before_the_first_document(key, why, environment):
    wire = ScriptedWire()
    # Anche con l'indirizzo di preproduzione che Logius dà dopo la registrazione.
    test = {"sandbox_base_url": "https://prova.digipoort.example"} if key == "digipoort" else {}
    with pytest.raises(ProviderConfigError, match=why) as refused:
        transport_for_provider(key, wire=wire, environment=environment,
                               **{name: CHORUS[name] for name in PRESETS[key].credentials},
                               **(test if environment == "sandbox" else {}))
    assert PRESETS[key].docs_url in str(refused.value) and wire.seen == []


def test_a_channel_entered_with_a_certificate_asks_for_no_key():
    for key in ("digipoort", "nemhandel", "ebill_ch"):
        assert PRESETS[key].credentials == () and "certificate" in PRESETS[key].setup_flags


def test_conextrade_did_not_publish_and_says_whom_to_ask():
    preset = PRESETS["swisscom_conextrade"]
    assert "customercare.conextrade@swisscom.com" in preset.notes and preset.needs_base_url
    with pytest.raises(SandboxUnavailable) as refused:
        transport_for_provider("swisscom_conextrade", wire=ScriptedWire(), environment="sandbox", api_key="chiave")
    assert refused.value.source == preset.sandbox_source
