"""Un argomento scritto male non si ignora: potrebbe essere quello che dice dove
vanno i documenti. ``TransportConfig`` lo rifiuta già, come ogni dataclass; qui si
prova chi prende argomenti liberi."""
import asyncio

import pytest

from einvoice.errors import EInvoiceWarning, ProviderConfigError
from einvoice.transport import PROVIDER_PRESETS, check_provider, transport_for_provider
from wire_tools import ScriptedWire, ok

EVERY = sorted(PROVIDER_PRESETS)


#: Di queste gli adattatori controllano la forma.
SHAPED = {"username": "negozio@pec.example", "company_id": "5265877635"}


def _credentials(key):
    preset = PROVIDER_PRESETS[key]
    address = {"base_url": "https://api.cliente.example"} if preset.needs_base_url else {}
    return {name: SHAPED.get(name, "x") for name in preset.credentials} | address


@pytest.mark.parametrize("key", EVERY)
@pytest.mark.parametrize("asked", [{"sandbox": False, "enviroment": "simulator"},
                                   {"environment": "production", "sanbox": True}, {"env": "production"}])
def test_a_misspelt_environment_never_builds_a_transport(key, asked):
    """La prima riga, ignorando il refuso, manderebbe un documento vero."""
    wrong = {"enviroment", "sanbox", "env"} & set(asked)
    with pytest.raises(ProviderConfigError, match=f"argomento sconosciuto: {wrong.pop()}.*environment"):
        transport_for_provider(key, wire=ScriptedWire(routes={"POST ": ok()}), **_credentials(key), **asked)


@pytest.mark.parametrize("key", EVERY)
def test_every_credential_of_a_preset_is_known(key):
    transport = transport_for_provider(key, environment="simulator", timeout=5, extra={}, **_credentials(key))
    assert transport.config.timeout == 5
    for name in PROVIDER_PRESETS[key].credentials:
        held = getattr(transport.config, name, None) or transport.config.extra.get(name)
        assert held == _credentials(key)[name]


def test_the_credentials_of_another_provider_are_left_out():
    """La pagina delle impostazioni di un prodotto passa ogni campo che ha."""
    transport = transport_for_provider("aruba", environment="simulator", imap_host="imaps.example", client_id="7")
    assert not {"imap_host", "client_id"} & set(transport.config.extra)


def test_a_value_nobody_filled_in_is_like_no_value():
    transport = transport_for_provider("aruba", environment="simulator", notifica_url=None)
    assert transport.environment == "simulator"


def test_an_option_of_the_adapter_goes_in_extra():
    with pytest.raises(ProviderConfigError, match=r"smtp_port.*extra"):
        transport_for_provider("sdi_pec", environment="simulator", smtp_port=587)
    transport = transport_for_provider("sdi_pec", environment="simulator", extra={"smtp_port": 587})
    assert transport.config.extra["smtp_port"] == 587


def test_the_secret_typed_under_a_wrong_name_is_not_repeated():
    with pytest.raises(ProviderConfigError) as caught:
        transport_for_provider("aruba", environment="simulator", username="u", pasword="segreta-123")
    assert "pasword" in str(caught.value) and "segreta-123" not in str(caught.value)

    # Senza ``environment=`` un nome in più si diceva di niente: ora è un avviso.
    with pytest.warns(EInvoiceWarning, match="pasword") as told, pytest.raises(ProviderConfigError) as caught:
        transport_for_provider("aruba", username="u", pasword="segreta-123")
    assert not [said for said in (*map(str, (w.message for w in told)), str(caught.value)) if "segreta" in said]


def test_a_field_nobody_reads_is_a_warning_where_it_was_ignored():
    """Un prodotto passa ogni colonna della sua tabella: con la 0.12 si poteva."""
    with pytest.warns(EInvoiceWarning, match="notifica_url"):
        transport = transport_for_provider("aruba", username="u", password="p", notifica_url="https://x.example")
    assert transport.config.username == "u"


def test_the_diagnosis_refuses_it_too_and_knows_every_real_argument():
    with pytest.raises(ProviderConfigError, match="enviroment"):
        asyncio.run(check_provider("aruba", enviroment="production", access=False))
    report = asyncio.run(check_provider(
        "aruba", environment="simulator", scenario="auto", sandbox_base_url=None, confirm_test_credentials=False,
        wire=None, on_request=None, extra={}))
    assert report.ready
