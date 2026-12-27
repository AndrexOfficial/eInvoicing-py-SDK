"""Gli identificativi: si riconoscono, si ripetono, si leggono in un altro processo."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sim_tools import PROVIDERS, START, adapter, run, send, shape_of, simulated

from einvoice.mock import MockClock
from einvoice.mock.token import MockToken
from einvoice.simulator import IdSource, is_simulated_id, simulated_wire
from einvoice.simulator.ids import pack_number, pack_state, token_expiry, unpack_number, unpack_state

#: Uno per ogni modo di dare un identificativo: ``True`` se viene dal seme, ``False``
#: se è lo stato del documento, che dipende dal contenuto del file.
SAMPLES = {"aruba": True, "fattureincloud": False, "ksef": True, "sdicoop": False, "storecove": False}


@pytest.mark.parametrize("value", [
    "SIM-3K9V", "IT01879020517_SIM3K9VAB.xml.p7m", "912345678901", "912345678901234", "2100000000", "2147483647",
    "20261204-SO-FA15E12345-0123456789-AB", "5265877635-20261204-FA15E1234567-AB",
    "20261204-SO-FA15E12345-0123456789-AB/20261204-EE-FA15E12345-0123456789-AB", "A-SIM0123456789A",
    "5265877635-20261204-MOCK12345678-AB", "mock-0f8fad5b-d9cb-469f-a165-70867728950e", "MOCK-0123456789",
    "MOCK" + "0" * 26, "mk1~0~1~x", "pending/900000020261204"])
def test_a_simulated_identifier_is_recognised(value):
    assert is_simulated_id(value)


@pytest.mark.parametrize("value", [
    None, "", "1", "07643520567", "123456789012", "IT01879020517_aBcDe.xml.p7m", "2099999999", "2150000000",
    "5265877635-20261204-0123456789AB-CD", "0f8fad5b-d9cb-469f-a165-70867728950e", "A-ABCDEFGHIJKLMN",
    "20261204-SO-FA15E12345-0123456789-AB/20261204-EE-0123456789-0123456789-AB", "simulato", "9123456789",
    "pending/777", "pending/"])
def test_a_real_one_is_not(value):
    """L'ultimo è un numero di e-Factura: l'eccezione dichiarata nel modulo."""
    assert not is_simulated_id(value)


@pytest.mark.parametrize(("key", "from_the_seed"), SAMPLES.items())
def test_the_same_seed_and_clock_give_the_same_answers(key, from_the_seed):
    def run_once(ids: str) -> list[bytes]:
        wire = simulated_wire(key, clock=MockClock(START.replace(year=2090)), ids=ids)
        transport = adapter(key, wire=wire)
        result = send(transport, key)
        run(transport.fetch_status(result.provider_id))
        return [exchange.response_body for exchange in wire.log]

    assert run_once("uno") == run_once("uno")
    assert (run_once("uno") != run_once("due")) == from_the_seed


def test_a_random_source_never_repeats():
    assert IdSource.random().text() != IdSource.random().text()
    source = IdSource("x")
    drawn = [source.text() for _ in range(2000)]
    assert len(set(drawn)) == 2000 and all(is_simulated_id(value) for value in drawn)
    assert all(is_simulated_id(value) for _ in range(200) for value in (
        source.digits(), source.small_number(), source.csv()))


def test_an_access_token_says_when_it_ends():
    ends = START + timedelta(minutes=30)
    token = IdSource().token("ACCESS", ends)
    assert token_expiry(token, "ACCESS") == ends
    assert token_expiry(token, "REFRESH") is None and token_expiry("altro", "ACCESS") is None


@pytest.mark.parametrize("key", [
    *[k for k in PROVIDERS if shape_of(k) in ("hub", "peppol")][:12], "aruba", "fattureincloud", "zucchetti", "ksef"])
def test_the_same_document_twice_gets_two_identifiers(key):
    """Due trasmissioni sono due, anche dove la rete scarta la seconda."""
    transport, wire = simulated(key)
    first, second = send(transport, key), send(transport, key)
    if first.provider_id == second.provider_id:  # la chiave di idempotenza ha riconosciuto la prima
        assert len(wire.documents) == 1
        return
    numbers = {document.network_id for document in wire.documents}
    assert len(numbers) == len(wire.documents) == 2


# ── lo stato dentro un numero ──────────────────────────────────────────────


def _token(**fields) -> MockToken:
    base = {"workflow": "sdi.b2b", "scenario": "delivered", "submitted_at": START, "step": timedelta(0),
            "seed": "3k9v"}
    return MockToken(**{**base, **fields})


@pytest.mark.parametrize("fields", [
    {}, {"step": None}, {"step": timedelta(seconds=5)}, {"workflow": "ksef", "scenario": "rejected"},
    {"scenario": "rejected", "codes": ("00404",)}])
def test_a_state_packed_in_an_integer_reads_back(fields):
    token = _token(**fields)
    number = pack_state(token)
    assert number < 1 << 129 and unpack_state(number) == token
    # Un numero qualunque non è uno stato.
    assert unpack_state(number ^ 1 << 30) is None and unpack_state(1 << 130) is None


@pytest.mark.parametrize(("step", "kept"), [(0, 0), (5, 5), (7, 5), (50, 45), (100_000, 3600)])
def test_fifteen_digits_hold_the_state_of_an_sdi_invoice(step, kept):
    number = pack_number(_token(step=timedelta(seconds=step), workflow="sdi.pa", scenario="refused"))
    now = datetime(2027, 1, 1, tzinfo=UTC)
    read = unpack_number(number, now)
    assert len(str(number)) == 15 and is_simulated_id(number) and number < 1 << 53
    assert (read.workflow, read.scenario, read.step) == ("sdi.pa", "refused", timedelta(seconds=kept))
    assert read.submitted_at == (START if step else now)
    assert unpack_number(12345, now) is None


def test_the_nominal_step_survives_in_fifteen_digits():
    assert unpack_number(pack_number(_token(step=None)), START).step is None
