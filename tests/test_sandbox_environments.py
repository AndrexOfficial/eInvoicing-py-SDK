"""Test environments: what each platform documents, and what the guide says.

The products embedding this package show an «ambiente di prova» switch. These
tests hold the facts behind it: a sandbox is declared only with its source and
the day it was read, the switch is said to be inert where it is, and no guide
tells an operator to «issue one document in sandbox» on a platform that has
none.
"""
import asyncio
import re
from datetime import date

import httpx
import pytest

from einvoice.errors import ProviderConfigError
from einvoice.i18n import LOCALES, translate
from einvoice.onboarding import sandbox_steps, setup_caveats, setup_guide, setup_steps
from einvoice.transport import PROVIDER_PRESETS, SANDBOX_STATUSES, TransportConfig, _http, get_transport, preset_for
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.providers import _sandbox, transport_for_provider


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
    ("fattureincloud", "none", False),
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


def _keys(preset_key):
    return [s.key for s in setup_steps(preset_for(preset_key))]


def test_no_sandbox_means_no_sandbox_step_and_a_warning_about_the_switch():
    steps = _keys("fattureincloud")
    assert "step.sandbox_none" in steps
    assert "step.test_before_live" not in steps, "there is no sandbox to issue the document in"
    assert "step.sandbox_missing" not in steps, "it told the operator to look for a test mode"
    assert "step.sandbox_switch_inert" in {c.key for c in setup_caveats(preset_for("fattureincloud"))}


def test_a_public_sandbox_gives_its_address_how_to_get_in_and_the_test_step():
    steps = _keys("aruba")
    assert steps.index("step.sandbox_url") < steps.index("step.sandbox_on_request") \
        < steps.index("step.test_before_live")
    assert setup_caveats(preset_for("aruba")) == []


def test_a_sandbox_chosen_by_the_key_says_so():
    steps = _keys("invoicetronic")
    assert {"step.sandbox_credentials", "step.sandbox_signup", "step.test_before_live"} <= set(steps)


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
    for step in [*sandbox_steps(preset), *setup_caveats(preset)]:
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
        "switches_host": True,
        "source": "https://fatturazioneelettronica.aruba.it/apidoc/docs.html",
        "verified_on": "2026-12-08",
        "notes": preset_for("aruba").sandbox_notes,
        "notes_language": "it",
    }
    assert setup_guide("fattureincloud", "it")["sandbox"]["switches_host"] is False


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
    own = get_transport("hub", TransportConfig(name="openapi_it", api_key="k", base_url="https://gw.example"))
    assert own.environment == "unknown"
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
