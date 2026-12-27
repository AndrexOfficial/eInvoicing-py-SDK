"""Le regole che valgono per tutti gli intermediari italiani, uno per uno.

* La data di ricezione è quella di SdI o del fornitore. Decide il mese in cui si detrae l'IVA: se
  manca resta vuota, e non diventa mai quella della lettura.
* Una fattura firmata arriva coi suoi byte.
* Un errore non dice di quale azienda, di quale utente o di quale file si parlava.

Le forme di ognuno sono nelle sue prove (``test_adapter_*``, ``test_inbox_aruba.py``,
``test_inbox_fattureincloud.py``).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from einvoice.errors import ProviderError
from einvoice.mock import MockClock
from einvoice.signer import sign_cades
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok, sale

MONDAY = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
MINE, USER = "09876543217", "utente-di-mario"
FILE = "IT01234567890_00001.xml.p7m"

#: Che cosa sa fare ognuno, oltre a mandare e a leggere lo stato.
KNOWN = {
    "aruba": {"receive", "evidence", "respond"},
    "fattureincloud": {"receive"},
    "fattura_elettronica_api": {"receive", "evidence"},
    "openapi_it": {"receive", "evidence"},
    "infocert": {"receive", "evidence", "respond"},
    "invoicetronic": {"receive", "confirm", "evidence"},
}
ACCOUNTS: dict[str, dict[str, str]] = {
    "aruba": {"username": USER, "password": "segreta"},
    "fattureincloud": {"api_key": "gettone"},
    "fattura_elettronica_api": {"username": USER, "password": "segreta"},
    "openapi_it": {"api_key": "gettone"}, "infocert": {"api_key": "chiave"}, "invoicetronic": {"api_key": "ik_live_1"},
}
SIGNED_IN = ok({"access_token": "a", "token_type": "bearer", "expires_in": 1800, "refresh_token": "r"})


def _run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


@pytest.mark.parametrize("key", KNOWN)
def test_what_each_one_does_is_declared(key):
    transport = transport_for_provider(key, environment="simulator")
    told = {"receive", "confirm", "evidence", "respond"} & transport.operations
    assert told == KNOWN[key] and "send" in transport.operations


@pytest.mark.parametrize("key", KNOWN)
def test_a_signed_invoice_comes_with_its_bytes_and_its_date(key):
    """Arrivata alle 23:30 del 30 novembre a Roma, letta tre settimane dopo."""
    arrived = datetime(2026, 11, 30, 22, 30, tzinfo=UTC)
    wire = simulated_wire(key, clock=MockClock(MONDAY))
    signed = sign_cades(sale("FIRMATA/1", on=date(2026, 11, 28))[0].content, _make_p12()[0], PASSPHRASE)
    wire.arrive(signed, filename=FILE, at=arrived)
    transport = transport_for_provider(key, environment="simulator", wire=wire)
    [found] = [one for one in _run(_all(transport.received(since=date(2026, 11, 30)))) if one.content == signed]
    assert found.received_at is not None and found.received_at.utcoffset() is not None
    assert found.problem == "" and [invoice.number for invoice in found.invoices()] == ["FIRMATA/1"]
    if key != "fattureincloud":  # dà il giorno, e non l'ora
        assert found.received_at == arrived
    assert found.received_at.astimezone(UTC).date() <= date(2026, 12, 1), "mai la data della lettura"


@pytest.mark.parametrize("key", KNOWN)
def test_what_arrived_before_is_left_out(key):
    wire = simulated_wire(key, clock=MockClock(MONDAY))
    transport = transport_for_provider(key, environment="simulator", wire=wire)
    since = date(2026, 12, 17)
    found = _run(_all(transport.received(since=since)))
    assert found and all(one.received_at.astimezone(UTC).date() >= since - timedelta(days=1) for one in found)
    assert len(found) < len(_run(_all(transport.received())))


#: Una voce senza la data, nella forma di ognuno.
UNDATED: dict[str, Any] = {
    "aruba": {"content": [{"filename": FILE, "idSdi": "1", "invoices": []}], "last": True},
    "fattura_elettronica_api": [{"ricezione": 1, "id": 7}],
    "openapi_it": {"data": [{"uuid": "7"}], "hasMore": False, "success": True},
    "infocert": {"data": [{"datiProcesso": {"invoiceId": 7}}], "pagination": {"pagesCount": 1}},
    "invoicetronic": [{"id": 7}],
}


@pytest.mark.parametrize("key", UNDATED)
def test_a_date_that_is_missing_stays_missing(key):
    replies = [SIGNED_IN] if key == "aruba" else []
    transport = transport_for_provider(key, environment="production", wire=ScriptedWire(*replies, ok(UNDATED[key])),
                                       **ACCOUNTS[key])
    [found] = _run(transport.list_received())
    assert found.received_at is None


CALLS: dict[str, Callable[[Any], Any]] = {
    "list": lambda t: t.list_received(since=date(2026, 12, 1)), "file": lambda t: t.fetch_received(FILE),
    "evidence": lambda t: t.fetch_evidence(FILE), "status": lambda t: t.fetch_status(FILE),
    "recover": lambda t: t.recover(*sale()),
}


@pytest.mark.parametrize("reply", [ok({"message": "no"}, 400), ok({"message": "no"}, 500), lost()],
                         ids=["refused", "broken", "lost"])
@pytest.mark.parametrize("key", [key for key in KNOWN if key != "fattureincloud"])
def test_an_error_does_not_say_whose_it_was(key, reply):
    """La partita IVA, l'utente e il nome del file viaggiano fra i parametri, e un errore mostra
    l'indirizzo. Dove il fornitore vuole un identificativo nel percorso, è il suo."""
    for name, call in CALLS.items():
        if name == "evidence" and "evidence" not in KNOWN[key]:
            continue
        in_path = key != "aruba" and name in ("file", "status", "evidence")
        replies = [SIGNED_IN, *[reply] * 4] if key == "aruba" else [reply] * 4
        transport = transport_for_provider(key, environment="production", company_id=f"IT{MINE}",
                                           wire=ScriptedWire(*replies), **ACCOUNTS[key])
        try:
            _run(call(transport))
        except ProviderError as exc:
            told = f"{exc} {exc.raw}"
            assert MINE not in told and USER not in told and "01234567897" not in told, name
            assert in_path or FILE not in told, name


@pytest.mark.parametrize("key", ["fattura_elettronica_api", "openapi_it", "infocert", "invoicetronic"])
def test_a_parameter_written_twice_is_sent_twice(key):
    """Può esserci in un elenco descritto da chi chiama (``extra["inbox"]``)."""
    wire = ScriptedWire(ok({"righe": [{"codice": "A1"}]}))
    transport = transport_for_provider(key, environment="production", wire=wire, **ACCOUNTS[key], extra={"inbox": {
        "path": "/ricevute?stato=nuova&stato=letta&vuoto=", "file_path": "/ricevute/{id}", "items": "righe",
        "id_field": "codice"}})
    [found] = _run(transport.list_received())
    assert found.provider_id == "A1"
    assert wire.seen[0].url.params.multi_items() == [("stato", "nuova"), ("stato", "letta"), ("vuoto", "")]


@pytest.mark.parametrize("key", ["fattura_elettronica_api", "openapi_it", "infocert", "invoicetronic"])
def test_a_company_that_cannot_be_one_stops_before_the_call(key):
    """Il fornitore darebbe un elenco vuoto, che si legge «non è arrivato niente»."""
    wire = ScriptedWire()
    transport = transport_for_provider(key, environment="production", company_id="Rossi Srl", wire=wire,
                                       **ACCOUNTS[key])
    with pytest.raises(ProviderError, match="company_id") as failed:
        _run(transport.list_received())
    assert not wire.seen and "Rossi" not in str(failed.value)
