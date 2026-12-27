"""L'identificativo di mock: lo stato scritto in una riga, e riconoscibile."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from einvoice.errors import ProviderConfigError
from einvoice.mock.token import (
    SCENARIO_ORDER,
    TOKEN_MAX,
    WORKFLOW_ORDER,
    MockToken,
    base36,
    is_mock_id,
    network_id,
)
from einvoice.mock.workflows import SCENARIOS, WORKFLOWS

START = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


def _token(**fields) -> MockToken:
    base = {"workflow": "sdi.b2b", "scenario": "delivered", "submitted_at": START, "step": timedelta(0),
            "seed": "3k9v", "recipient": "ABCDEFG", "codes": (), "filename": "IT07643520567_00001.xml"}
    return MockToken(**{**base, **fields})


@pytest.mark.parametrize("fields", [
    {}, {"step": None}, {"step": timedelta(seconds=5)}, {"codes": ("00404", "00422"), "scenario": "rejected"},
    {"workflow": "ksef", "extra": "5265877635"}, {"recipient": "0088:1234567890128"}, {"filename": ""},
])
def test_what_is_written_is_read_back(fields):
    token = _token(**fields)
    assert MockToken.decode(token.encode()) == token
    assert is_mock_id(token.encode()) and len(token.encode()) <= TOKEN_MAX


def test_what_does_not_fit_is_shortened_and_the_state_stays():
    token = _token(codes=tuple(f"{n:05d}" for n in range(400, 440)), scenario="rejected",
                   filename="IT07643520567_00001_con_un_nome_lunghissimo_ma_valido.xml", recipient="X" * 20)
    text = token.encode()
    read = MockToken.decode(text)
    assert len(text) <= TOKEN_MAX
    assert (read.workflow, read.scenario, read.submitted_at, read.seed) == (
        token.workflow, token.scenario, token.submitted_at, token.seed)
    # Restano i primi codici: il nome del file serve di più.
    assert read.filename == token.filename
    assert 0 < len(read.codes) < 40 and read.codes == token.codes[:len(read.codes)]


def test_a_shorter_limit_drops_the_names_too():
    token = _token(codes=("00400", "00401"), scenario="rejected")
    read = MockToken.decode(token.encode(limit=40))
    assert (read.filename, read.recipient, read.codes) == ("", "", ())
    assert (read.workflow, read.scenario, read.submitted_at) == ("sdi.b2b", "rejected", START)


@pytest.mark.parametrize("damage", [
    lambda t: t[:-1], lambda t: t.replace("~3k9v~", "~3k9w~"), lambda t: "mk2" + t[3:], lambda t: "", lambda t: "ciao"])
def test_an_altered_identifier_is_refused(damage):
    with pytest.raises(ProviderConfigError):
        MockToken.decode(damage(_token().encode()))


def test_the_order_inside_the_identifier_only_grows():
    """Un identificativo scritto ieri si deve leggere domani: si aggiunge in coda."""
    assert WORKFLOW_ORDER == ("sdi.b2b", "sdi.pa", "peppol", "ksef", "chorus", "fr.pdp", "face", "efactura",
                              "mydata", "rtir")
    assert set(WORKFLOW_ORDER) == set(WORKFLOWS)
    assert tuple(SCENARIOS) == SCENARIO_ORDER
    assert _token().encode() == "mk1~0~1~tpijo0~0~3k9v~~ABCDEFG~~IT07643520567_00001.xml~a7b2"


@pytest.mark.parametrize("workflow", WORKFLOW_ORDER)
def test_every_network_number_is_repeatable_and_long_enough(workflow):
    first, again, other = (network_id(workflow, seed, START, "5265877635") for seed in ("3k9v", "3k9v", "3k9w"))
    assert first == again != other
    assert len(first) >= 10


def test_base36_has_no_gaps():
    assert [base36(n) for n in (0, 9, 10, 35, 36, 36 ** 5)] == ["0", "9", "a", "z", "10", "100000"]
    assert all(int(base36(n), 36) == n for n in range(5000))
