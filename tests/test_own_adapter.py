"""Un adattatore scritto fuori dal pacchetto: la ricetta di ``docs/TRANSPORT.md``,
eseguita com'è nella pagina."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
import pytest

from einvoice.errors import CredentialsRejected, OutcomeUnknown, ProviderUnreachable, SandboxUnavailable
from einvoice.transport import TransportConfig, get_transport, registry
from wire_tools import ScriptedWire, lost, ok, sale

PAGE = Path(__file__).resolve().parent.parent / "docs" / "TRANSPORT.md"
KEY = "chiave-molto-segreta"
TEST, LIVE = "https://prova.intermediario.example/v1", "https://api.intermediario.example/v1"


@pytest.fixture(autouse=True)
def recipe(monkeypatch):
    """Il blocco della pagina, che si registra da sé."""
    monkeypatch.setattr(registry, "_REGISTRY", dict(registry._REGISTRY))
    section = PAGE.read_text(encoding="utf-8").partition("## Aggiungere un canale")[2]
    exec(compile(re.findall(r"^```python\n(.*?)^```", section, re.M | re.S)[0], str(PAGE), "exec"), {})


def _own(wire, environment="sandbox", **config):
    return get_transport("intermediario", TransportConfig(
        name="intermediario", environment=environment, api_key=KEY, wire=wire, **config))


def _send(transport):
    return asyncio.run(transport.transmit(*sale()))


@pytest.mark.parametrize("environment, base", [("sandbox", TEST), ("production", LIVE)])
def test_it_goes_where_the_environment_says(environment, base):
    wire = ScriptedWire(ok({"id": 7}), ok({"stato": "consegnata"}))
    own = _own(wire, environment)
    sent = _send(own)
    status = asyncio.run(own.fetch_status("7/x"))

    assert [str(r.url) for r in wire.seen] == [f"{base}/invoices", f"{base}/invoices/7%2Fx"]
    assert (sent.provider_id, sent.environment) == ("7", environment)
    assert (status.status, status.sdi_status, status.environment) == ("delivered", "consegnata", environment)


def test_a_test_never_reaches_the_live_address():
    wire = ScriptedWire()
    own = _own(wire)
    own.base = LIVE
    with pytest.raises(SandboxUnavailable, match="non è partita"):
        _send(own)
    assert wire.seen == []


@pytest.mark.parametrize("reply", [lost(), ok(status=504), httpx.Response(200, html="<h1>Manutenzione</h1>")])
def test_an_unclear_answer_is_an_unknown_outcome_and_nothing_is_repeated(reply):
    wire = ScriptedWire(reply)
    with pytest.raises(OutcomeUnknown):
        _send(_own(wire))
    assert len(wire.seen) == 1


def test_an_error_never_repeats_the_credential():
    with pytest.raises(CredentialsRejected) as caught:
        _send(_own(ScriptedWire(ok({"error": f"chiave {KEY} non valida"}, status=401))))
    assert KEY not in f"{caught.value} {caught.value.raw}"


def test_a_lost_login_means_that_nothing_left():
    own = _own(ScriptedWire(lost()))
    with pytest.raises(ProviderUnreachable, match="nessun documento è partito"):
        asyncio.run(own.request_json("POST", f"{own.base}/login", json={"user": "u"}, access=True))


def test_every_request_leaves_an_event_without_its_data():
    seen = []
    asyncio.run(_own(ScriptedWire(ok({"stato": "in coda"})), on_request=seen.append).fetch_status("INV-2026-7"))
    [event] = seen
    assert (event.transport, event.environment, event.method, event.path, event.status) == (
        "intermediario", "sandbox", "GET", "/v1/invoices/{…}", 200)


def test_the_time_limit_is_the_one_of_the_configuration():
    limits = []

    class Timed(ScriptedWire):
        def http(self, *, timeout=30.0, verify=True):
            limits.append(timeout)
            return super().http(timeout=timeout)

    _send(_own(Timed(ok({"id": 7})), timeout=4.5))
    assert limits == [4.5]
