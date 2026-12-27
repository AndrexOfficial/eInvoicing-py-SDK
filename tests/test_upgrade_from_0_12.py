"""Chi passa dalla 0.12 alla 0.13 senza toccare il suo codice ritrova ciò che aveva.

La regola del pacchetto è aggiungere e migliorare, mai togliere. Qui la si misura: i file
``tests/data/*_0.12.1.*`` sono stati presi dalla 0.12.1 (:mod:`upgrade_tools` dice come) e il
codice di adesso deve contenerli. In fondo ci sono le forme con cui due gestionali veri usano
il pacchetto. I documenti salvati in JSON hanno la loro prova in ``test_saved_json.py``.
"""
from __future__ import annotations

import asyncio
import dataclasses
import importlib
import importlib.util
import json
import warnings
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import upgrade_tools as measure
from einvoice import DocumentReference, DocumentType, Invoice, LineItem, get_renderer, parse_invoice, setup_guide
from einvoice.conservation import build_conservation_package
from einvoice.errors import EInvoiceError, EInvoiceWarning, ProviderError, SandboxNotApplied
from einvoice.mock import MockEnvironment
from einvoice.transport import PROVIDER_PRESETS, TransportConfig, get_transport


def _measured(what: str) -> Any:
    return json.loads((measure.DATA / f"{what}_0.12.1.json").read_text(encoding="utf-8"))


# ── nomi, firme, parole, dati di riferimento ────────────────────────────────


def test_nothing_of_the_public_api_is_gone():
    script = Path(__file__).resolve().parent.parent / "scripts" / "public_api.py"
    spec = importlib.util.spec_from_file_location("public_api_script", script)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    before = (measure.DATA / "public_api_0.12.1.txt").read_text(encoding="utf-8")
    assert tool.breaking(before, tool.snapshot()) == []


@pytest.mark.parametrize("module", sorted(_measured("names")))
def test_every_name_is_still_where_it_was(module):
    """Anche quelli che un modulo prendeva da un altro: qualcuno li importava da lì."""
    found = importlib.import_module(module)
    assert [name for name in _measured("names")[module].split() if not hasattr(found, name)] == []


@pytest.mark.parametrize("words", ["transports", "renderers", "presets", "languages", "countries", "texts"])
def test_what_could_be_asked_for_by_name_still_can(words):
    assert set(_measured("vocabulary")[words]) <= set(measure.vocabulary()[words])


def test_the_reference_data_keeps_its_fields_and_their_types():
    """Un'interfaccia le legge per nome: un campo sparito, o vuoto dove non lo era, la ferma."""
    now = measure.references()
    for answer, fields in _measured("references").items():
        for path, kinds in fields.items():
            assert path in now[answer], f"{answer}{path}: sparito"
            assert set(now[answer][path]) <= set(kinds), f"{answer}{path}: era {kinds}, ora {now[answer][path]}"


# ── le chiamate di ogni canale ──────────────────────────────────────────────

_CALLS = measure.apart(_measured("calls"))

#: Fornitori che la 0.12.1 chiamava a indirizzi, o con campi, che la loro API non ha: rispondevano
#: con un errore. Adesso ricevono la richiesta documentata, o un ``ProviderError`` che dice perché
#: non parte. Vale solo all'indirizzo del fornitore: a un servizio di chi chiama arriva quella di prima.
_CORRECTED = {
    "b2brouter": "https://developer.b2brouter.net/", "bexio": "https://docs.bexio.com/",
    "billit": "https://docs.billit.be/", "chorus_pro": "https://aife.economie.gouv.fr/",
    "efactura_anaf": "https://mfinante.gov.ro/", "fattura_elettronica_api": "https://fattura-elettronica-api.it/",
    "invoicetronic": "https://invoicetronic.com/en/docs/", "storecove": "https://www.storecove.com/docs/",
}
#: Fatture in Cloud scrive lui il file: la richiesta porta gli identificativi delle sue aliquote, il file
#: si rilegge prima di mandarlo a SdI, e lo stato si chiede con tutti i campi.
_FATTURE_IN_CLOUD = {"fattureincloud", "fattureincloud_xml", "sdi"}
_REFUSALS = {"ProviderError", "ProviderConfigError", "CredentialsRejected"}


@pytest.fixture(scope="module")
def calls_now():
    """Le stesse chiamate, rifatte dal codice di adesso."""
    with pytest.MonkeyPatch.context() as patch:
        provider = measure.Provider(patch)
        return {channel: measure.calls(channel, provider) for channel in _CALLS}


@pytest.mark.parametrize("channel", sorted(_CALLS))
def test_a_channel_calls_what_it_called(channel, calls_now):
    now = calls_now[channel]
    for case, before in _CALLS[channel].items():
        for call, was in before.items():
            found = now[case][call]
            if was["outcome"] in _REFUSALS:
                continue                              # allora non partiva: adesso può
            if channel in _FATTURE_IN_CLOUD or (channel in _CORRECTED and " theirs " in case):
                assert found["outcome"] == was["outcome"] or found["outcome"] in {*_REFUSALS, "unknown"}, case
                assert _hosts(found) <= _hosts(was) | _documented_hosts(channel), case
            else:
                assert found == was, f"{case}: {call}"


def _hosts(found: dict[str, Any]) -> set[str]:
    return {line.split(" | ")[1].split("/")[2] for line in found["asked"]}


def _documented_hosts(channel: str) -> set[str]:
    preset = PROVIDER_PRESETS.get(channel)
    known = (preset.base_url, preset.sandbox_url, preset.auth_url, preset.sandbox_auth_url) if preset else ()
    return {url.split("/")[2] for url in known if url}


def test_only_the_named_providers_changed(calls_now):
    """L'elenco qui sopra è esatto: un nome in più nasconderebbe una differenza."""
    changed = {channel for channel, cases in _CALLS.items() for case, before in cases.items()
               for call, was in before.items()
               if was["outcome"] not in _REFUSALS and calls_now[channel][case][call] != was}
    assert changed == {*_CORRECTED, *_FATTURE_IN_CLOUD}


# ── le forme con cui lo usano i gestionali ──────────────────────────────────


_DOCUMENT = get_renderer("fatturapa").render(measure.sample())


class _OnlyTheFile:
    """Al posto della fattura: il prodotto ha già il file, e dell'oggetto si usava solo questo."""

    def validate(self) -> None:
        return None


@pytest.mark.filterwarnings("ignore::einvoice.errors.EInvoiceWarning")
@pytest.mark.parametrize("name", ["openapi_it", "infocert", "zucchetti", "aruba", "hub"])
def test_a_product_that_only_has_the_file_can_still_send_it(name, monkeypatch):
    provider = measure.Provider(monkeypatch)
    config = TransportConfig(name=name, sandbox=False, base_url=measure.OWN, **measure.CREDENTIALS["all"])
    result = asyncio.run(get_transport(name if name != "openapi_it" else "hub", config).transmit(
        provider.document, _OnlyTheFile()))
    assert result.status == "submitted"


def test_building_a_channel_never_stops_a_page_that_only_shows_it():
    """Un impianto lasciato a metà si costruiva; il motivo arriva dalla chiamata, come
    ``ProviderError``, che è ciò che un prodotto si aspetta."""
    transport = get_transport("hub", TransportConfig(name="billit", api_key="key", sandbox=True))
    with pytest.raises(ProviderError, match="company_id"):
        asyncio.run(transport.transmit(_DOCUMENT, _OnlyTheFile()))


def test_a_switch_that_does_nothing_is_a_warning_and_not_an_error():
    with warnings.catch_warnings(record=True) as told:
        warnings.simplefilter("always")
        get_transport("fattureincloud_xml", TransportConfig(
            name="fattureincloud", api_key="key", company_id="7", sandbox=True))
    assert [w.category for w in told] == [SandboxNotApplied]
    assert issubclass(SandboxNotApplied, UserWarning) and not issubclass(SandboxNotApplied, EInvoiceError)


def test_a_file_that_a_person_delivers_is_not_called_a_test():
    """``sandbox=True`` è il valore predefinito: su un export non vuol dire niente."""
    def where(**switch: object) -> str:
        return str(get_transport("file", TransportConfig(name="agenzia_entrate", **switch)).environment)

    assert (where(), where(sandbox=False)) == ("unknown", "production")
    assert (where(environment="sandbox"), where(environment="production")) == ("sandbox", "production")


def test_a_file_already_exported_is_written_again(tmp_path):
    transport = get_transport("file", TransportConfig(name="file", extra={"output_dir": str(tmp_path)}))
    asyncio.run(transport.transmit(_DOCUMENT, measure.sample()))
    changed = dataclasses.replace(_DOCUMENT, content=_DOCUMENT.content + b"\n")
    with pytest.warns(EInvoiceWarning):
        result = asyncio.run(transport.transmit(changed, measure.sample()))
    assert result.status == "exported"
    assert (tmp_path / _DOCUMENT.filename).read_bytes() == changed.content


def test_the_conservation_package_of_a_year_is_built_again_under_its_name(tmp_path):
    """I gestionali lo rifanno a ogni richiesta, con lo stesso nome."""
    def build(*names: str) -> Path:
        records = [{"filename": name, "content": _DOCUMENT.content, "invoice_number": "107/FPA",
                    "invoice_date": "2026-12-26", "counterpart_vat": "09876543217"} for name in names]
        return build_conservation_package(records, tmp_path, package_name="conservazione_2026_a1b2c3d4")

    first = build("IT01234567897_00001.xml").read_bytes()
    with pytest.warns(EInvoiceWarning):
        again = build("IT01234567897_00001.xml", "IT01234567897_00002.xml")
    assert again.read_bytes() != first and len(list(tmp_path.glob("*.zip"))) == 1


@pytest.mark.parametrize("changes", [
    {}, {"currency": "eur"}, {"causale": "Cena del 24 dicembre"},
    {"lines": [LineItem("Vino", Decimal("1.5"), Decimal("8.00"), Decimal(22), unit_of_measure="lt")]},
    {"document_type": DocumentType.CREDIT_NOTE,
     "references": [DocumentReference("invoice", "99", date(2026, 12, 1))]},
])
def test_the_file_kept_in_the_database_gives_the_same_file(changes):
    """Il prodotto conserva il file e da lì rifà la fattura, per rimandarla o per stornarla."""
    invoice = dataclasses.replace(measure.sample(), **changes)
    written = get_renderer("fatturapa").render(invoice)
    read = parse_invoice(written.content)
    assert isinstance(read, Invoice) and read.currency == "EUR"
    assert get_renderer("fatturapa").render(read).content == written.content


def test_the_throwaway_mock_answers_like_a_channel():
    """Un prodotto costruisce un ambiente finto a ogni chiamata, e tiene la notifica in JSON."""
    network = MockEnvironment(remember=1, clock=None)
    sent = network.result(network.submit(_DOCUMENT, scenario="auto", step=0))
    later = MockEnvironment(remember=0, clock=None).status(sent.provider_id)
    assert (sent.status, later.status) == ("delivered", "delivered")
    assert {"final", "events", "findings", "workflow", "scenario"} <= json.loads(json.dumps(later.raw)).keys()


def test_the_guide_speaks_to_who_only_has_the_switch():
    """Senza ``named_environment`` non nomina campi che il prodotto non ha in pagina."""
    guide = json.dumps(setup_guide("openapi_it", "it"), ensure_ascii=False)
    assert "sandbox_base_url" not in guide and "environment=" not in guide
