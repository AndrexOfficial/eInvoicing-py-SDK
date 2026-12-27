"""Gli scenari: come si scrivono, quanto durano, a quale invio toccano."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sim_tools import START, run, send, simulated

from einvoice import get_renderer
from einvoice.errors import (
    CredentialsRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.lifecycle import InvoiceState, Lifecycle
from einvoice.mock import SCENARIOS as MOCK_SCENARIOS
from einvoice.mock import MockClock
from einvoice.simulator import FAULTS, MODIFIERS, OUTCOMES, SCENARIOS, simulated_wire, simulator_of
from einvoice.simulator.scenarios import pace, parse_scenario
from einvoice.transport import transport_for_provider
from test_mock_environment import _it

HUB = "invoicetronic"


# ── la scrittura ───────────────────────────────────────────────────────────


def test_a_scenario_is_made_of_a_failure_an_outcome_and_a_modifier():
    plan = parse_scenario("rate_limited:3*2@status + rejected:00404,00422 + repeated:4+out_of_order")
    fault, = plan.faults
    assert (fault.name, fault.number, fault.operation, fault.remaining) == ("rate_limited", 3, "status", 2)
    assert (plan.outcome, plan.repeat, plan.out_of_order) == ("rejected:00404,00422", 4, True)


def test_without_details_a_failure_has_its_own():
    assert [(f.name, f.argument, f.operation, f.remaining) for text in (
        "server_error", "outage", "bad_credentials", "timeout_after", "server_error*always@auth")
        for f in parse_scenario(text).faults] == [
            ("server_error", "503", "send", 1), ("outage", "503", "any", None),
            ("bad_credentials", "", "any", None), ("timeout_after", "", "send", 1),
            ("server_error", "503", "auth", None)]


def test_the_names_of_the_mock_transport_still_work():
    assert parse_scenario("timeout").faults[0].name == "timeout_before"
    assert parse_scenario("error").faults[0].name == "server_error"
    assert set(OUTCOMES) == set(MOCK_SCENARIOS) - {"error", "timeout"}
    assert set(SCENARIOS) == set(OUTCOMES) | set(FAULTS) | set(MODIFIERS)


@pytest.mark.parametrize(("text", "why"), [
    ("reject", "nome sconosciuto 'reject'"), ("Rejected", "non si legge"),
    ("rejected+delivered", "due esiti"), ("rejected*2", "non è un guasto"),
    ("delivered@status", "non è un guasto"), ("server_error:404", "da 500 a 599"),
    ("server_error:abc", "è un numero"), ("timeout_after:3", "non ha argomenti"),
    ("server_error*0", "almeno una volta"), ("server_error@close", "operazione 'close' sconosciuta"),
    ("repeated:0", "da 1 in su"), ("late_acceptance:x", "da 1 in su"), ("+", "non si legge"),
    ("rejected 00404", "non si legge"),
])
def test_a_misspelled_scenario_is_an_error_and_not_a_test_that_proves_nothing(text, why):
    with pytest.raises(ProviderConfigError, match=why):
        simulated_wire(HUB, scenario=text)
    wire = simulated_wire(HUB)
    with pytest.raises(ProviderConfigError, match=why):
        wire.next_scenario(text)


def test_an_operation_belongs_to_the_provider_that_has_it():
    assert simulated_wire("ksef", scenario="server_error@close")
    assert simulated_wire("fattureincloud", scenario="server_error@confirm")
    with pytest.raises(ProviderConfigError, match="any, auth, send"):
        simulated_wire("aruba", scenario="server_error@confirm")


def test_the_pace_of_the_network():
    assert pace(None) == pace("") == pace(0) == timedelta(0)
    assert pace(90) == pace("90") == pace(timedelta(minutes=1.5)) == timedelta(seconds=90)
    assert pace("nominal") is pace("real") is None
    for wrong in (-1, "presto"):
        with pytest.raises(ProviderConfigError, match="Passo dei tempi"):
            simulated_wire(HUB, step=wrong)


# ── a quale invio tocca ────────────────────────────────────────────────────


def _outcomes(transport, key: str, times: int) -> list[str]:
    seen = []
    for number in range(times):
        try:
            seen.append(send(transport, key, number=f"{number}/A").status)
        except Exception as exc:
            seen.append(type(exc).__name__)
    return seen


def test_one_name_is_for_every_send_and_a_failure_happens_as_often_as_written():
    transport, wire = simulated(HUB, "server_error*2+rejected:00404")
    assert _outcomes(transport, HUB, 4) == ["ProviderUnreachable"] * 2 + ["submitted"] * 2
    assert [d.submission.blocking[0].code for d in wire.documents] == ["00404", "00404"]


def test_a_list_gives_one_scenario_to_each_send_and_then_all_is_well():
    transport, wire = simulated(HUB, ["server_error", "rejected", "timeout_after", "auto"])
    assert _outcomes(transport, HUB, 6) == [
        "ProviderUnreachable", "submitted", "OutcomeUnknown", "submitted", "submitted", "submitted"]
    assert [d.rejected for d in wire.documents] == [True, False, False, False, False]


def test_a_failure_with_a_count_keeps_its_place_in_the_list():
    transport, wire = simulated(HUB, ["server_error*2", "rejected"])
    assert _outcomes(transport, HUB, 4) == ["ProviderUnreachable"] * 2 + ["submitted"] * 2
    assert [d.rejected for d in wire.documents] == [True, False]


def test_a_refused_sign_in_closes_that_send():
    """L'accesso rifiutato è già l'esito del primo invio: il secondo ha il suo."""
    transport, wire = simulated("aruba", ["server_error@auth", "rejected", "auto"])
    assert _outcomes(transport, "aruba", 3) == ["ProviderUnreachable", "submitted", "submitted"]
    assert [d.rejected for d in wire.documents] == [True, False]


def test_the_next_sends_can_be_decided_later():
    transport, wire = simulated(HUB)
    assert _outcomes(transport, HUB, 1) == ["submitted"]
    wire.next_scenario("rate_limited:5", "rejected")
    wire.next_scenario("unreadable")
    assert wire.provider.script.waiting == ["rate_limited:5", "rejected", "unreadable"]
    assert _outcomes(transport, HUB, 4) == ["RateLimited", "submitted", "OutcomeUnknown", "submitted"]


def test_an_outage_stops_everything_until_it_is_over():
    transport, wire = simulated(HUB, "outage")
    assert _outcomes(transport, HUB, 3) == ["ProviderUnreachable"] * 3
    assert {e.status for e in wire.log} == {503} and wire.documents == []


def test_a_document_can_carry_its_own_scenario():
    """Il segno dell'ambiente di mock, scritto nella causale, vale anche qui."""
    transport, wire = simulated(HUB)
    invoice = _it(causale="Cena del 30/11 [mock:rejected:00422]")
    result = run(transport.transmit(get_renderer("fatturapa").render(invoice), invoice))
    assert run(transport.fetch_status(result.provider_id)).status == "rejected"
    assert wire.documents[0].submission.blocking[0].code == "00422"
    invoice = _it(causale="[mock:timeout]")
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(get_renderer("fatturapa").render(invoice), invoice))
    assert len(wire.documents) == 1


# ── i tempi ────────────────────────────────────────────────────────────────


def test_time_passes_only_when_asked():
    clock = MockClock(START)
    transport, wire = simulated(HUB, clock=clock, step="nominal")
    result = send(transport, HUB)
    assert run(transport.fetch_status(result.provider_id)).status == "pending"
    assert wire.advance(hours=1) == clock() == START + timedelta(hours=1)
    assert run(transport.fetch_status(result.provider_id)).status == "delivered"


def test_the_outcome_can_be_late():
    transport, wire = simulated(HUB, "late_acceptance:3+rejected")
    result = send(transport, HUB)
    seen = [run(transport.fetch_status(result.provider_id)).status for _ in range(5)]
    assert seen == ["pending"] * 3 + ["rejected"] * 2
    assert [hook.kind for hook in wire.webhooks()] == ["NS"], "la notifica non aspetta chi legge"


def test_notifications_can_be_repeated_and_out_of_order():
    """Una rete vera ne manda due uguali, e la seconda prima della prima."""
    transport, wire = simulated(HUB, "deadline_passed+repeated+out_of_order")
    send(transport, HUB, public=True)
    assert [hook.kind for hook in wire.webhooks()] == ["DT", "DT", "RC", "RC"]
    read = [transport.parse_notification(hook.payload) for hook in wire.webhooks()]
    lifecycle = Lifecycle(InvoiceState.SENT)
    for notification in read:
        lifecycle.apply(notification)
    assert lifecycle.state is InvoiceState.ACCEPTED


def test_the_real_clock_cannot_be_moved():
    with pytest.raises(ProviderConfigError, match="MockClock"):
        simulated_wire(HUB).advance(days=1)


# ── dalla parte di chi usa il pacchetto ────────────────────────────────────


@pytest.mark.parametrize(("scenario", "error"), [
    ("rate_limited:4", RateLimited), ("bad_credentials", CredentialsRejected),
    ("server_error", ProviderUnreachable), ("timeout_after", OutcomeUnknown)])
def test_the_scenario_is_an_argument_of_the_transport(scenario, error):
    transport = transport_for_provider(HUB, environment="simulator", scenario=scenario)
    with pytest.raises(error):
        send(transport, HUB)
    assert len(simulator_of(transport).documents) == (scenario == "timeout_after")


def test_only_a_simulated_transport_has_a_simulator():
    with pytest.raises(ProviderConfigError, match="environment='simulator'"):
        simulator_of(transport_for_provider(HUB, api_key="ik_test_prova", environment="sandbox"))
