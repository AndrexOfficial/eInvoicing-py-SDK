"""La prova generale: un documento d'esempio, dal file all'esito, con ogni fornitore."""
import asyncio
import json
from datetime import date
from decimal import Decimal

import pytest

from einvoice import Address, Invoice, LineItem, Party, TransmissionFormat, renderer_for_provider
from einvoice.countries import CIUS_RO_CUSTOMIZATION, NLCIUS_CUSTOMIZATION, supported_countries, validate_tax_id
from einvoice.errors import OutcomeUnknown, ProviderConfigError, ProviderUnreachable
from einvoice.simulator import simulated_wire
from einvoice.transport import (
    PROVIDER_PRESETS,
    ProviderAccount,
    TransportConfig,
    get_transport,
    rehearse,
    specimen_invoice,
    specimen_tax_id,
    transport_for_provider,
)
from einvoice.transport.rehearsal import RECIPIENTS
from test_environment_presets import KEYS, network  # noqa: F401 - network è una fixture
from wire_tools import ScriptedWire, ok

#: Dove l'indirizzo vuole anche la provincia, e chi vuole un numero in più.
_PLACES = {"IT": Address("Via Roma 1", "20100", "Milano", "MI"),
           "ES": Address("Calle Mayor 1", "28001", "Madrid", "Madrid", country="ES"),
           "RO": Address("Strada Lungă 1", "400001", "Cluj-Napoca", "RO-CJ", country="RO")}


def seller(country="IT", **more):
    if country == "NL":
        more.setdefault("registration_number", "12345678")  # BR-NL-1
    return Party(name="Chi vende", vat_number="01234567897" if country == "IT" else specimen_tax_id(country),
                 country_code=country,
                 address=_PLACES.get(country, Address("Main Street 1", "10115", "Town", country=country)), **more)


def _home(key):
    """Un paese che il fornitore serve."""
    known = [code for code in PROVIDER_PRESETS[key].countries if code in supported_countries()]
    return known[0] if known else "DE"


def _run(work):
    return asyncio.run(work)


# ── con ogni fornitore, senza un account ────────────────────────────────────


@pytest.mark.parametrize("key", KEYS)
def test_every_provider_can_be_rehearsed_from_the_first_minute(network, key):  # noqa: F811
    """Il pulsante «Prova adesso», prima ancora di avere le credenziali."""
    rehearsal = _run(rehearse(ProviderAccount(key).transport(), specimen_invoice(seller(_home(key)))))
    assert rehearsal.ok, (rehearsal.problem, rehearsal.findings)
    assert (rehearsal.environment, rehearsal.final, network.hosts) == ("simulator", True, set())
    assert [step.key for step in rehearsal.steps[:2]] == ["written", "sent"] and rehearsal.document
    assert rehearsal.name == PROVIDER_PRESETS[key].name
    assert not [found for found in rehearsal.findings if found["severity"] == "error"]


@pytest.mark.parametrize(("recipient", "keys", "status"), [
    ("company", ["T0", "RC"], "delivered"), ("consumer", ["T0", "MC"], "not_delivered"),
    ("public_administration", ["T0", "RC", "DT"], "accepted")])
def test_each_recipient_has_its_own_road(recipient, keys, status):
    """Una fattura a un privato non si consegna: su SdI è la norma, non un guasto."""
    rehearsal = _run(rehearse(transport_for_provider("aruba", environment="test"),
                              specimen_invoice(seller(), recipient=recipient)))
    assert [step.key for step in rehearsal.steps[2:]] == keys
    assert (rehearsal.status, rehearsal.ok) == (status, True)


def test_a_rejection_is_told_with_its_rule():
    transport = transport_for_provider("aruba", environment="test", scenario="rejected:00404")
    rehearsal = _run(rehearse(transport, specimen_invoice(seller())))
    assert (rehearsal.status, rehearsal.ok, rehearsal.final) == ("rejected", False, True)
    assert [found["code"] for found in rehearsal.findings] == ["00404"]


def test_a_fault_of_the_provider_is_the_problem_not_an_exception():
    for scenario, words in (("timeout_after", "esito"), ("bad_credentials", "Aruba")):
        transport = transport_for_provider("aruba", environment="test", scenario=scenario)
        rehearsal = _run(rehearse(transport, specimen_invoice(seller())))
        assert not rehearsal.ok and words.lower() in rehearsal.problem.lower()
        assert (rehearsal.status, rehearsal.filename is not None) == (None, True)


def test_a_document_that_cannot_be_written_is_the_problem_too():
    """Chi vende non ha ancora scritto il CAP: lo dice la prova, prima di una fattura vera."""
    broken = Party(name="Chi vende", vat_number="01234567897", address=Address("Via Roma 1", "", "Milano", "MI"))
    rehearsal = _run(rehearse(transport_for_provider("aruba", environment="test"), specimen_invoice(broken)))
    assert not rehearsal.ok and "CAP" in rehearsal.problem and rehearsal.steps == ()


# ── con un fornitore vero ───────────────────────────────────────────────────


def _storecove(*replies):
    wire = ScriptedWire(ok({"guid": "D1"}), *replies)
    transport = transport_for_provider("storecove", environment="sandbox", api_key="x", company_id="1",
                                       confirm_test_credentials=True, wire=wire)
    return transport, wire


def test_a_real_test_environment_is_asked_until_it_answers():
    states = iter(["submitted", "submitted", "submitted", "delivered"])

    class Slow:
        async def __call__(self, _provider_id):
            from einvoice.transport import TransportStatus

            return TransportStatus(transport="hub", provider_id="D1", status=next(states))

    transport, _wire = _storecove()
    transport.fetch_status = Slow()
    rehearsal = _run(rehearse(transport, specimen_invoice(seller("DE")), polls=9, pause=0))
    assert (rehearsal.environment, rehearsal.status, rehearsal.ok) == ("sandbox", "delivered", True)
    assert [step.key for step in rehearsal.steps] == ["written", "sent", "delivered"] and next(states, "x") == "x"


class _Behind:
    """L'ambiente di prova di un fornitore, coi suoi indirizzi: dietro risponde il simulatore, e il
    trasporto non lo sa."""

    simulated = False

    def __init__(self, key, scenario):
        self.vendor = simulated_wire(key, scenario=scenario)

    def http(self, *, timeout, verify=True):
        return self.vendor.http(timeout=timeout)


@pytest.mark.parametrize("silent", [False, True])
def test_a_rejection_by_a_real_test_environment_is_told_with_its_rule(monkeypatch, silent):
    """Lo stato di Aruba è una parola sola, «Scartata»: il codice sta nella ricevuta di SdI."""
    transport = transport_for_provider("aruba", environment="sandbox", username="u", password="p",
                                       wire=_Behind("aruba", "rejected:00404"))
    if silent:
        async def lost(_provider_id):
            raise ProviderUnreachable("nessuna risposta")

        monkeypatch.setattr(transport, "fetch_evidence", lost)
    rehearsal = _run(rehearse(transport, specimen_invoice(seller()), pause=0))
    assert (rehearsal.environment, rehearsal.status, rehearsal.ok, rehearsal.final) == (
        "sandbox", "rejected", False, True)
    if silent:
        assert rehearsal.findings == () and rehearsal.problem == "", "la prova è finita: manca solo il motivo"
        return
    [found] = rehearsal.findings
    assert (found["code"], found["severity"]) == ("00404", "error") and found["message"]


def test_who_does_not_answer_in_time_is_still_on_its_way():
    transport, wire = _storecove()
    rehearsal = _run(rehearse(transport, specimen_invoice(seller("DE")), polls=0))
    assert rehearsal.ok and not rehearsal.final and len(wire.seen) == 1


# ── mai dove il documento sarebbe vero ──────────────────────────────────────


@pytest.mark.parametrize("build", [
    lambda: transport_for_provider("aruba", environment="production", username="u", password="p"),
    lambda: transport_for_provider("agenzia_entrate", environment="production"),
    lambda: get_transport("file", TransportConfig(name="file", sandbox=True)),
    lambda: get_transport("hub", TransportConfig(name="hub", base_url="https://gestionale.example", api_key="x"))])
def test_it_does_not_start_in_production_or_where_nobody_knows(build):
    with pytest.raises(ProviderConfigError, match="prova generale"):
        _run(rehearse(build(), specimen_invoice(seller())))


def test_an_unexpected_error_is_not_hidden():
    """Un difetto del programma non è «la prova non è andata»."""
    transport = transport_for_provider("aruba", environment="test")

    async def broken(*_):
        raise KeyError("un difetto")

    transport.transmit = broken
    with pytest.raises(KeyError):
        _run(rehearse(transport, specimen_invoice(seller())))


def test_it_goes_in_json_without_the_file():
    rehearsal = _run(rehearse(transport_for_provider("aruba", environment="test"), specimen_invoice(seller())))
    said = json.loads(json.dumps(rehearsal.to_dict()))
    assert (said["ok"], said["steps"][0]["key"], "document" in said) == (True, "written", False)


# ── il documento d'esempio ──────────────────────────────────────────────────


@pytest.mark.parametrize("country", sorted(supported_countries()))
def test_the_specimen_is_right_in_every_country(country):
    invoice = specimen_invoice(seller(country), on=date(2026, 12, 26))
    invoice.validate()
    assert invoice.buyer.vat_number == specimen_tax_id(country) and validate_tax_id(country, invoice.buyer.vat_number)
    assert renderer_for_provider("storecove", invoice).render(invoice).content


def test_the_specimen_says_who_receives_it():
    kinds = {name: specimen_invoice(seller(), recipient=name) for name in RECIPIENTS}
    assert kinds["public_administration"].transmission_format is TransmissionFormat.PA
    assert kinds["consumer"].buyer.vat_number is None and kinds["consumer"].buyer.tax_code
    assert kinds["company"].buyer.sdi_code == "ABCDEFG"
    with pytest.raises(ValueError, match="recipient"):
        specimen_invoice(seller(), recipient="parente")
    with pytest.raises(ValueError, match="indicare buyer"):
        specimen_invoice(seller("DE"), recipient="public_administration")


def test_a_flat_rate_seller_has_no_vat_on_the_specimen():
    for regime, rate in (("RF01", Decimal("22")), ("RF19", Decimal("0")), ("RF02", Decimal("0"))):
        invoice = specimen_invoice(seller(tax_regime=regime))
        assert invoice.lines[0].vat_rate == rate
        rehearsal = _run(rehearse(transport_for_provider("openapi_it", environment="test"), invoice))
        assert rehearsal.ok, rehearsal.findings


def test_a_country_without_a_profile_says_so():
    with pytest.raises(ValueError, match="'JP'"):
        specimen_tax_id("JP")


# ── la sintassi giusta per il fornitore ─────────────────────────────────────


def _sale(country, to, **more):
    return Invoice(number="1/PROVA", date=date(2026, 12, 26), seller=seller(country), buyer=seller(to),
                   lines=[LineItem("Prova", 1, Decimal("10"), 20)], **more)


@pytest.mark.parametrize(("key", "country", "to", "customization"), [
    ("efactura_anaf", "RO", "RO", CIUS_RO_CUSTOMIZATION), ("efactura_anaf", "RO", "DE", CIUS_RO_CUSTOMIZATION),
    ("storecove", "NL", "DE", "peppol.eu"), ("storecove", "DE", "DE", "peppol.eu")])
def test_the_syntax_of_the_provider_with_the_rules_of_the_country(key, country, to, customization):
    invoice = _sale(country, to)
    text = renderer_for_provider(key, invoice).render(invoice).text()
    assert customization in text


def test_a_public_body_is_said_by_the_invoice_or_by_the_caller():
    invoice = _sale("NL", "NL")
    assert NLCIUS_CUSTOMIZATION in renderer_for_provider("storecove", invoice, b2g=True).render(invoice).text()
    invoice = _sale("NL", "NL", transmission_format=TransmissionFormat.PA)
    assert NLCIUS_CUSTOMIZATION in renderer_for_provider("storecove", invoice).render(invoice).text()


def test_the_transmitter_is_the_one_the_provider_imposes():
    invoice = specimen_invoice(seller())
    text = renderer_for_provider("aruba", invoice).render(invoice).text()
    assert "<IdCodice>01879020517</IdCodice>" in text.split("</IdTrasmittente>")[0]
    own = renderer_for_provider("aruba", invoice, transmitter=("IT", "01234567897")).render(invoice).text()
    assert "<IdCodice>01234567897</IdCodice>" in own.split("</IdTrasmittente>")[0]
    assert renderer_for_provider("ksef", invoice).standard == "ksef"


def test_a_lost_answer_keeps_its_name():
    """Chi vuole riprendere l'invio ha l'errore vero, non il testo soltanto."""
    transport = transport_for_provider("aruba", environment="test", scenario="timeout_after")
    invoice = specimen_invoice(seller())
    with pytest.raises(OutcomeUnknown):
        _run(transport.transmit(renderer_for_provider("aruba", invoice).render(invoice), invoice))
