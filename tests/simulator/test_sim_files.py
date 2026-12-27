"""Dove il file lo consegna una persona, nella prova lo consegna il simulatore."""
from __future__ import annotations

from dataclasses import replace

import pytest
from sim_tools import BY_HAND, PROVIDERS, run, sale_for, simulated

from einvoice import Address, Party, get_renderer, parse_sdi_receipt, renderer_for_provider, specimen_invoice
from einvoice.errors import ProviderConfigError
from einvoice.simulator import FAULTS, MODIFIERS, OUTCOMES, is_simulated_id, simulated_scenarios, simulated_wire
from einvoice.transport import (
    PROVIDER_PRESETS,
    TransportConfig,
    get_transport,
    specimen_tax_id,
    transport_for_provider,
)
from einvoice.transport.base import STATUS_EXPORTED


def _sent(transport, key="agenzia_entrate", **sale):
    if PROVIDER_PRESETS[key].renderer == "fatturapa":
        return run(transport.transmit(*sale_for("agenzia_entrate", **sale)))
    seller = Party(name="Bar Ejemplo SL", vat_number=specimen_tax_id("ES"), country_code="ES",
                   address=Address("Calle Mayor 1", "28001", "Madrid", "Madrid", country="ES"))
    invoice = specimen_invoice(seller)
    return run(transport.transmit(renderer_for_provider(key, invoice).render(invoice), invoice))


@pytest.mark.parametrize("key", BY_HAND)
def test_the_file_is_delivered_and_followed_without_being_written(tmp_path, key):
    """Una fattura di prova nella cartella di quelle vere prima o poi parte."""
    transport = transport_for_provider(key, environment="test", extra={"output_dir": str(tmp_path / "xml")})
    sent = _sent(transport, key)
    assert (sent.status, sent.environment, is_simulated_id(sent.provider_id)) == (STATUS_EXPORTED, "simulator", True)
    assert "non è stato scritto" in sent.message and list(tmp_path.iterdir()) == []
    status = run(transport.fetch_status(sent.provider_id))
    assert status.status in ("delivered", "accepted") and status.raw["final"] is True


@pytest.mark.parametrize("key", BY_HAND)
def test_in_production_the_file_is_written_and_nobody_follows_it(tmp_path, key):
    transport = transport_for_provider(key, environment="production", extra={"output_dir": str(tmp_path)})
    sent = _sent(transport, key)
    assert sent.provider_id is None and [path.name for path in tmp_path.iterdir()] == [sent.filename]
    assert run(transport.fetch_status("qualunque")).status == "unknown"


@pytest.mark.parametrize(("scenario", "status", "receipt"), [
    ("delivered", "delivered", "RC"), ("rejected:00404", "rejected", "NS"), ("not_delivered", "not_delivered", "MC")])
def test_every_outcome_comes_with_its_receipt(scenario, status, receipt):
    transport, wire = simulated("agenzia_entrate", scenario)
    sent = _sent(transport)
    told = run(transport.fetch_status(sent.provider_id))
    assert (told.status, told.sdi_status) == (status, receipt)
    assert [parse_sdi_receipt(artifact.content).kind for artifact in wire.receipts(sent.provider_id)] == [receipt]


def test_the_public_administration_answers_after_the_delivery():
    transport, wire = simulated("agenzia_entrate", "refused")
    sent = _sent(transport, public=True)
    assert run(transport.fetch_status(sent.provider_id)).status == "rejected"
    assert [event["key"] for event in wire.report(sent.provider_id)["events"]][1:] == ["RC", "NE-"]
    assert [parse_sdi_receipt(artifact.content).kind for artifact in wire.receipts(sent.provider_id)] == ["RC", "NE"]


def test_a_wrong_file_is_discarded_with_the_rules_of_the_network():
    """La consegna la fa il simulatore, e il file lo legge davvero."""
    transport, wire = simulated("agenzia_entrate")
    rendered, invoice = sale_for("agenzia_entrate")
    seller = f"<IdCodice>{invoice.seller.vat_number}</IdCodice>".encode()
    buyer = f"<IdCodice>{invoice.buyer.vat_number}</IdCodice>".encode()
    assert buyer in rendered.content and seller in rendered.content
    same = replace(rendered, content=rendered.content.replace(buyer, seller))
    sent = run(transport.transmit(same, invoice))
    assert run(transport.fetch_status(sent.provider_id)).status == "rejected"
    assert [found["code"] for found in wire.report(sent.provider_id)["findings"]] == ["00471"]


def test_the_state_travels_in_the_identifier():
    """Un altro processo, domani: il file non c'è più, l'esito sì."""
    sent = _sent(simulated("agenzia_entrate", "not_delivered")[0])
    another, _wire = simulated("agenzia_entrate")
    assert run(another.fetch_status(sent.provider_id)).status == "not_delivered"


def test_without_a_channel_there_is_no_fault_to_play():
    """Un 503 a chi scarica un file non esiste: chiederlo è un errore, subito."""
    known = simulated_scenarios("agenzia_entrate")
    assert set(known) == set(OUTCOMES)
    assert set(simulated_scenarios("aruba")) == {*OUTCOMES, *FAULTS, *MODIFIERS}
    for wanted in ("server_error", "timeout_after", "late_acceptance:2"):
        with pytest.raises(ProviderConfigError, match="Scenario"):
            transport_for_provider("agenzia_entrate", environment="simulator", scenario=wanted)


@pytest.mark.parametrize("key", ["aruba", "sdi_pec", "ksef"])
def test_only_a_file_channel_is_delivered_by_hand(key):
    assert key in PROVIDERS
    with pytest.raises(ProviderConfigError, match="transmit"):
        simulated_wire(key).deliver(b"<x/>", filename="a.xml")


def test_the_plain_file_transport_can_be_tried_too(tmp_path):
    """Senza un preset: ``get_transport("file")`` di chi porta il file a un altro programma."""
    config = TransportConfig(name="file", environment="test", extra={"output_dir": str(tmp_path)})
    transport = get_transport("file", config)
    invoice = sale_for("agenzia_entrate")[1]
    for name in ("fatturapa", "ubl"):
        sent = run(transport.transmit(get_renderer(name).render(invoice), invoice))
        assert run(transport.fetch_status(sent.provider_id)).status in ("delivered", "rejected")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("sandbox", [True, False])
def test_the_old_switch_still_writes_the_file(tmp_path, sandbox):
    """Con ``sandbox=`` da solo il canale fa quello che faceva nella 0.12: un file."""
    transport = get_transport("file", TransportConfig(name="file", sandbox=sandbox,
                                                      extra={"output_dir": str(tmp_path)}))
    sent = _sent(transport)
    assert (sent.provider_id, [path.name for path in tmp_path.iterdir()]) == (None, [sent.filename])
