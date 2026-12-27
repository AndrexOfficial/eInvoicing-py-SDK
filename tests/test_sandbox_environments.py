"""Test environments: what each platform documents, and what the guide says.

The products embedding this package show an «ambiente di prova» switch. These
tests hold the facts behind it: a sandbox is declared only with its source and
the day it was read, the guide says what the switch needs where it is not
enough, and no guide tells an operator to «issue one document in sandbox» on a
platform that has none.
"""
import asyncio
import re
from datetime import date

import httpx
import pytest

from einvoice.errors import ProviderConfigError
from einvoice.i18n import LOCALES, translate
from einvoice.onboarding import sandbox_fields, sandbox_steps, setup_caveats, setup_guide, setup_steps
from einvoice.transport import PROVIDER_PRESETS, SANDBOX_STATUSES, TransportConfig, _http, get_transport, preset_for
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.presets.model import ProviderPreset, SandboxCredential, _sandbox
from einvoice.transport.providers import transport_for_provider


@pytest.mark.parametrize("key", sorted(PROVIDER_PRESETS))
def test_a_declared_sandbox_cites_where_and_when_it_was_read(key):
    preset = PROVIDER_PRESETS[key]
    assert preset.sandbox_status in SANDBOX_STATUSES, key
    if preset.sandbox_status == "unknown":
        return
    assert preset.sandbox_source.startswith("https://"), key
    assert date.fromisoformat(preset.sandbox_verified_on or "") <= date(2026, 12, 31), key
    if preset.sandbox_status == "public":
        assert preset.sandbox_url and preset.sandbox_url.startswith("https://"), key


def test_the_helper_refuses_a_sandbox_that_would_lie():
    with pytest.raises(ValueError):
        _sandbox("public", source="https://x")                       # public without its address
    with pytest.raises(ValueError):
        _sandbox("none", url="https://test.example", source="https://x")   # an address for "none"
    with pytest.raises(ValueError):
        _sandbox("credentials", source="")                           # no source
    with pytest.raises(ValueError):
        _sandbox("maybe", source="https://x")


@pytest.mark.parametrize(("key", "status", "switches"), [
    ("aruba", "public", True),
    ("openapi_it", "public", True),
    ("billit", "public", True),
    ("fattura_elettronica_api", "public", True),
    ("invoicetronic", "credentials", False),
    ("fattureincloud", "credentials", False),
    ("fattura24", "none", False),
    ("sdipec", "none", False),
    ("sdi_pec", "none", False),
    ("agenzia_entrate", "none", False),
    ("fiscozen", "unknown", False),
])
def test_what_was_read_on_each_vendor_page(key, status, switches):
    preset = preset_for(key)
    assert preset.sandbox_status == status
    assert preset.sandbox_switches_host is switches


def test_openapi_points_at_the_hosts_its_published_contract_declares():
    """ws.fatturazione.openapi.it no longer resolves; the OAS names these two."""
    preset = preset_for("openapi_it")
    assert preset.base_url == "https://sdi.openapi.it"
    assert preset.sandbox_url == "https://test.sdi.openapi.it"


def test_aruba_in_sandbox_signs_in_on_the_demo_auth_host():
    config = preset_for("aruba").config(sandbox=True, username="u", password="p")
    assert config.base_url == "https://demows.fatturazioneelettronica.aruba.it"
    assert config.extra["auth_url"] == "https://demoauth.fatturazioneelettronica.aruba.it"
    live = preset_for("aruba").config(sandbox=False, username="u", password="p")
    assert "auth_url" not in live.extra


# ── the guide ───────────────────────────────────────────────────────────────


def _keys(preset_key, **how):
    return [s.key for s in setup_steps(preset_for(preset_key), **how)]


def _caveats(preset_key, **how):
    return {c.key for c in setup_caveats(preset_for(preset_key), **how)}


#: Chi costruisce i trasporti con ``environment=`` e chi ha il solo interruttore.
NAMED = {"named_environment": True}


@pytest.mark.parametrize("how", [{}, NAMED])
def test_no_sandbox_means_no_sandbox_step_and_a_warning_about_the_switch(how):
    steps = _keys("fattura24", **how)
    assert "step.sandbox_none" in steps
    assert "step.test_before_live" not in steps, "there is no sandbox to issue the document in"
    assert "step.sandbox_missing" not in steps, "it told the operator to look for a test mode"
    said = {"step.sandbox_switch_inert", "step.sandbox_switch_stops"} & _caveats("fattura24", **how)
    assert said == {"step.sandbox_switch_stops" if how else "step.sandbox_switch_inert"}


@pytest.mark.parametrize("how", [{}, NAMED])
def test_a_public_sandbox_gives_its_address_how_to_get_in_and_the_test_step(how):
    steps = _keys("aruba", **how)
    assert steps.index("step.sandbox_url") < steps.index("step.sandbox_on_request") \
        < steps.index("step.test_before_live")
    assert setup_caveats(preset_for("aruba"), **how) == []


def test_a_sandbox_chosen_by_the_key_says_so():
    steps = _keys("invoicetronic")
    assert {"step.sandbox_credentials", "step.sandbox_signup", "step.test_before_live"} <= set(steps)


def test_a_private_address_goes_where_the_product_has_a_field_for_it():
    """Con il solo interruttore l'indirizzo di prova si scrive come Base URL, come nella 0.12."""
    private = next(p.key for p in PROVIDER_PRESETS.values() if p.sandbox_status == "private"
                   and p.transport != "file")
    assert "step.sandbox_private" in _keys(private)
    assert "step.sandbox_private_field" in _keys(private, **NAMED)
    assert {"step.sandbox_switch_inert"} <= _caveats(private)
    assert {"step.sandbox_switch_stops"} <= _caveats(private, **NAMED)


@pytest.mark.parametrize("key", ["fattureincloud", "pagero"])
def test_a_test_marked_by_the_package_exists_only_for_who_names_it(key):
    """Il segno (``dry_run``) parte con ``environment="sandbox"``: senza, il documento è vero."""
    assert "step.sandbox_none" in _keys(key) and "step.test_before_live" not in _keys(key)
    assert "step.sandbox_switch_inert" in _caveats(key)
    assert "step.sandbox_parameter" in _keys(key, **NAMED)
    assert "step.sandbox_switch_inert" not in _caveats(key, **NAMED)


@pytest.mark.parametrize("key", ["chorus_pro", "efactura_anaf"])
def test_an_address_found_later_does_not_move_the_old_switch(key):
    """Fino alla 0.12 l'indirizzo di prova non c'era: chi usa il solo interruttore emette ancora."""
    assert "step.sandbox_switch_inert" in _caveats(key)
    assert not {"step.sandbox_switch_inert", "step.sandbox_switch_stops"} & _caveats(key, **NAMED)


def test_the_guide_of_the_reference_module_takes_the_same_choice():
    from einvoice.reference import all_provider_references, provider_reference

    for how in ({}, NAMED):
        guide = provider_reference("fattura24", "it", **how)
        assert guide == setup_guide("fattura24", "it", **how)
        assert guide in all_provider_references("it", country="IT", **how)
    assert provider_reference("fattura24", "it") != provider_reference("fattura24", "it", **NAMED)


def test_an_undocumented_sandbox_is_not_a_missing_one():
    steps = _keys("fiscozen")
    assert "step.sandbox_unknown" in steps and "step.sandbox_none" not in steps


def test_a_manual_channel_says_every_upload_is_real():
    assert "step.sandbox_none" in _keys("sdipec")
    assert "step.sandbox_none" in _keys("agenzia_entrate")
    assert "step.sandbox_none" not in _keys("assoinvoice"), "nothing documented there"


@pytest.mark.parametrize("key", sorted(PROVIDER_PRESETS))
def test_every_sandbox_sentence_exists_in_every_language(key):
    preset = PROVIDER_PRESETS[key]
    for step in [step for how in ({}, NAMED) for step in (*sandbox_steps(preset, **how),
                                                          *setup_caveats(preset, **how))]:
        for locale in LOCALES:
            text = step.text(locale)
            assert text != step.key and not re.search(r"\{\w+\}", text), (key, step.key, locale)


def test_the_guide_carries_the_sandbox_block_for_the_settings_page():
    block = setup_guide("aruba", "de")["sandbox"]
    assert block == {
        "status": "public",
        "status_label": translate("sandbox_status.public", "de"),
        "url": "https://demows.fatturazioneelettronica.aruba.it",
        "auth_url": "https://demoauth.fatturazioneelettronica.aruba.it",
        "access": "request",
        "signup_url": preset_for("aruba").sandbox_signup_url or None,
        "switches_host": True,
        "needs": None,
        "fields": [],
        "source": "https://fatturazioneelettronica.aruba.it/apidoc/docs.html",
        "verified_on": preset_for("aruba").sandbox_verified_on,
        "notes": preset_for("aruba").sandbox_notes,
        "notes_language": "it",
    }
    assert setup_guide("fattureincloud", "it")["sandbox"]["switches_host"] is False


_SOURCE = "https://docs.example/sandbox"
_MARK = {"source": _SOURCE, "verified_on": "2026-12-26"}


@pytest.mark.parametrize("facts, needs, field", [
    (_sandbox("public", url="https://test.example", source=_SOURCE), None, None),
    (_sandbox("credentials", source=_SOURCE, credential=SandboxCredential(prefix="test_", **_MARK)),
     "test_credential", None),
    (_sandbox("credentials", source=_SOURCE,
              credential=SandboxCredential(parameter="mode", value="test", **_MARK)), None, None),
    (_sandbox("credentials", source=_SOURCE), "confirmation", "confirm_test_credentials"),
    (_sandbox("private", source=_SOURCE), "address", "sandbox_base_url"),
    ({}, "address", "sandbox_base_url"),                                    # unknown
    (_sandbox("none", source=_SOURCE), "simulator", None),
])
def test_the_guide_says_what_the_switch_needs(facts, needs, field):
    """An operator reads it next to the switch, not in the error of a send."""
    preset = ProviderPreset(key="prova", name="Prova", countries=("IT",), transport="hub",
                            base_url="https://api.example", **facts)

    assert preset.sandbox_needs == needs
    assert [f["key"] for f in sandbox_fields(preset, "it")] == ([field] if field else [])
    stops = "step.sandbox_switch_stops" in {c.key for c in setup_caveats(preset, **NAMED)}
    assert stops is (needs is not None)
    inert = "step.sandbox_switch_inert" in {c.key for c in setup_caveats(preset)}
    assert inert is (not preset.sandbox_url)


def _by_parameter(**more):
    return _sandbox("credentials", source=_SOURCE, credential=SandboxCredential(
        parameter="mode", value="test", **more, **_MARK))


@pytest.mark.parametrize("facts, steps, label", [
    (_sandbox("credentials", source=_SOURCE), ["step.sandbox_credentials"], "Queste sono credenziali di prova"),
    (_by_parameter(), ["step.sandbox_parameter"], None),
    (_by_parameter(confirm=True), ["step.sandbox_parameter", "step.sandbox_test_account"],
     "Questa è un'azienda di prova"),
], ids=["chiave", "parametro", "parametro e azienda"])
def test_the_guide_asks_only_for_what_the_operator_has(facts, steps, label):
    """Dove il segno lo mette il pacchetto, «usa la chiave di prova» manda a
    cercarne una che non esiste (Pagero, Fatture in Cloud)."""
    preset = ProviderPreset(key="prova", name="Prova", countries=("IT",), transport="hub",
                            base_url="https://api.example", **facts)

    assert [s.key for s in sandbox_steps(preset, **NAMED)] == [*steps, "step.test_before_live"]
    assert [f["label"] for f in sandbox_fields(preset, "it")] == ([label] if label else [])
    assert all(f["key"] == "confirm_test_credentials" for f in sandbox_fields(preset, "it"))


def test_the_fields_of_a_test_are_arguments_of_the_transport():
    import inspect

    accepted = set(inspect.signature(transport_for_provider).parameters)
    for preset in PROVIDER_PRESETS.values():
        for field in sandbox_fields(preset, "de"):
            assert field["key"] in accepted
            assert field["label"] and field["hint"] and field["type"] in ("url", "checkbox")


def test_a_channel_that_sends_nothing_needs_nothing():
    assert preset_for("agenzia_entrate").sandbox_needs is None
    assert setup_guide("agenzia_entrate", "it")["sandbox"]["fields"] == []


# ── the hub follows the switch ──────────────────────────────────────────────


@pytest.fixture
def wire(monkeypatch):
    """Every httpx client the transports build goes to this handler."""
    seen: list[httpx.Request] = []
    replies: list[httpx.Response] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return replies.pop(0) if replies else httpx.Response(200, json={})

    class _Httpx:
        def __getattr__(self, name):
            return getattr(httpx, name)

        def AsyncClient(self, **kw):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(_http, "_import_httpx", lambda: _Httpx())

    async def _no_pause(_):
        return None

    monkeypatch.setattr(_http, "_sleep", _no_pause)
    return seen, replies


class _NoInvoice:
    def validate(self):
        return None


def test_a_hub_built_under_a_preset_name_uses_its_hosts_and_the_switch(wire):
    """As the products build it: get_transport + the vendor's name, no base_url
    typed. It used to fail with «base_url richiesto» and ignore the switch."""
    test = get_transport("hub", TransportConfig(name="openapi_it", api_key="k", sandbox=True))
    live = get_transport("hub", TransportConfig(name="openapi_it", api_key="k", sandbox=False))

    assert isinstance(test, GenericHubTransport)
    assert test.base == "https://test.sdi.openapi.it" and test.environment == "sandbox"
    assert live.base == "https://sdi.openapi.it" and live.environment == "production"


def test_a_host_typed_by_the_operator_keeps_the_plain_hub(wire):
    own = get_transport("hub", TransportConfig(name="openapi_it", api_key="k", base_url="https://gw.example",
                                               environment="production"))
    assert own.base == "https://gw.example" and own.environment == "production"
    assert "body_format" not in own.config.extra


def test_openapi_receives_the_file_itself_and_reports_the_marking(wire):
    from einvoice.formats.base import RenderedDocument

    seen, replies = wire
    replies.extend([
        httpx.Response(200, json={"data": {"uuid": "abc-123"}, "success": True}),
        httpx.Response(200, json={"data": {"uuid": "abc-123", "marking": "delivered-pa"}}),
    ])
    transport = transport_for_provider("openapi_it", api_key="k", sandbox=True)
    xml = b"<?xml version='1.0'?><p:FatturaElettronica xmlns:p='x'/>"
    rendered = RenderedDocument(standard="fatturapa", content=xml, mime="application/xml",
                                filename="IT01234567897_00001.xml")

    result = asyncio.run(transport.transmit(rendered, _NoInvoice()))
    status = asyncio.run(transport.fetch_status(result.provider_id))

    post, get = seen
    assert str(post.url) == "https://test.sdi.openapi.it/invoices"
    assert post.headers["content-type"] == "application/xml" and post.content == xml
    assert result.provider_id == "abc-123"
    assert str(get.url) == "https://test.sdi.openapi.it/invoices/abc-123"
    assert status.status == "delivered" and status.sdi_status == "delivered-pa"


def test_a_missing_credential_is_still_named_before_any_call():
    with pytest.raises(ProviderConfigError):
        transport_for_provider("openapi_it", sandbox=True)
