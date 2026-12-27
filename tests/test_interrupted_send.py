"""Un invio interrotto a metà: il browser che si chiude, ``asyncio.wait_for`` che
scade, il processo che si ferma.

Chi interrompe riceve la sua eccezione, quindi il resto lo dicono il log e il
ciclo di vita: o il documento era già partito, ed è scritto, o non parte più. Il
giro completo, canale per canale, è in ``tests/simulator/test_sim_interrupted.py``.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

import httpx
import pytest

from einvoice import EInvoiceEngine, InvoiceState, Lifecycle
from einvoice.transport import SubmissionResult, Transport, TransportConfig
from mail_tools import MailWire, SmtpTalk, _Smtp, mailbox_transport
from wire_tools import ScriptedWire, ok, sale

TEST = "https://prova.fornitore.example/v1"


class Ready:
    """Un renderer che ha già il file."""

    standard = "fatturapa"

    def __init__(self, rendered: Any):
        self.rendered = rendered

    def render(self, invoice: Any) -> Any:
        return self.rendered


async def interrupted(transport: Any, reached: Any, go_on: Any = None, *, lifecycle: Lifecycle | None = None) -> None:
    """Un invio dal motore, interrotto quando ``reached`` finisce di aspettare."""
    rendered, invoice = sale()
    task = asyncio.create_task(EInvoiceEngine(Ready(rendered), transport).process(invoice, lifecycle=lifecycle))
    await reached
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    if go_on is not None:
        go_on()


# ── una richiesta HTTP ─────────────────────────────────────────────────────


class SilentWire(ScriptedWire):
    """Prende le richieste. A quella per ``silent`` non risponde mai."""

    def __init__(self, silent: str):
        super().__init__(routes={"POST /login": ok({"token": "t"}), "POST /invoices": ok({"id": "7"})})
        self.silent, self.reached = silent, asyncio.Event()

    def http(self, *, timeout: float = 30.0, verify: Any = True) -> httpx.AsyncClient:
        async def reply(request: httpx.Request) -> httpx.Response:
            answer = self._reply(request)
            if request.url.path.endswith(self.silent):
                self.reached.set()
                await asyncio.Event().wait()
            return answer
        return httpx.AsyncClient(transport=httpx.MockTransport(reply), timeout=timeout)


class Channel(Transport):
    """Entra, poi manda."""

    name = "canale"

    async def transmit(self, rendered: Any, invoice: Any) -> SubmissionResult:
        base = self.route(None, test=TEST)
        await self.request_json("POST", f"{base}/login", json={}, access=True)
        sent = await self.request_json("POST", f"{base}/invoices", json={})
        return SubmissionResult(transport=self.name, status="submitted", provider_id=sent["id"])

    async def fetch_status(self, provider_id: str) -> Any:
        raise NotImplementedError


def _http(silent: str) -> tuple[Lifecycle, SilentWire]:
    lifecycle = Lifecycle()

    async def scene() -> SilentWire:
        wire = SilentWire(silent)
        transport = Channel(TransportConfig(name="canale", environment="sandbox", sandbox_base_url=TEST, wire=wire))
        await interrupted(transport, wire.reached.wait(), lifecycle=lifecycle)
        return wire
    return lifecycle, asyncio.run(scene())


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "einvoice.transport" and r.levelno == logging.WARNING]


def test_a_document_already_left_is_written_down(caplog):
    lifecycle, wire = _http("/invoices")
    assert wire.calls == ["POST /v1/login", "POST /v1/invoices"]
    assert lifecycle.state is InvoiceState.SENT and "esito sconosciuto" in str(lifecycle.events[-1].detail)
    assert len(_warnings(caplog)) == 1 and "canale" in _warnings(caplog)[0] and "recover" in _warnings(caplog)[0]


def test_an_interruption_before_the_document_leaves_it_in_the_queue(caplog):
    lifecycle, wire = _http("/login")
    assert wire.calls == ["POST /v1/login"]
    assert lifecycle.state is InvoiceState.QUEUED and _warnings(caplog) == []


def test_a_deadline_says_why_in_its_cause():
    """``wait_for`` e ``timeout`` sollevano ``TimeoutError``: la nota è nella causa,
    e si legge nel log. La scadenza arriva appena il documento è partito."""
    async def scene() -> None:
        wire = SilentWire("/invoices")
        transport = Channel(TransportConfig(name="canale", environment="sandbox", sandbox_base_url=TEST, wire=wire))
        async with asyncio.timeout(None) as deadline:
            async def expire() -> None:
                await wire.reached.wait()
                deadline.reschedule(asyncio.get_running_loop().time())
            expiring = asyncio.create_task(expire())
            await transport.transmit(*sale())
            await expiring

    with pytest.raises(TimeoutError) as caught:
        asyncio.run(scene())
    assert any("recover" in note for note in getattr(caught.value.__cause__, "__notes__", ()))


def test_a_channel_with_its_own_connections_may_have_sent_it():
    """Le sue richieste non si vedono: non si può dire che niente sia partito."""
    class Foreign(Channel):
        async def transmit(self, rendered: Any, invoice: Any) -> SubmissionResult:
            reached.set()
            await asyncio.Event().wait()
            raise AssertionError

    lifecycle = Lifecycle()
    reached = asyncio.Event()

    async def scene() -> None:
        await interrupted(Foreign(TransportConfig(name="canale", environment="production", sandbox=False)),
                          reached.wait(), lifecycle=lifecycle)
    asyncio.run(scene())
    assert lifecycle.state is InvoiceState.SENT


# ── la PEC, che spedisce da un thread ──────────────────────────────────────


class SlowServer(SmtpTalk):
    """Si ferma al comando ``stuck`` finché non gli si dice di andare avanti."""

    def __init__(self, stuck: str):
        super().__init__({})
        self.stuck, self.reached, self.go = stuck, threading.Event(), threading.Event()

    def answer(self, line: str) -> None:
        if line.split(" ", 1)[0].upper() == self.stuck:
            self.reached.set()
            assert self.go.wait(10)
        super().answer(line)


def _pec(stuck: str) -> tuple[Lifecycle, SlowServer]:
    server, lifecycle = SlowServer(stuck), Lifecycle()

    class Wire(MailWire):
        def smtp(self, host: str, port: int, **_: Any) -> Any:
            return _Smtp(server)

    async def scene() -> None:
        await interrupted(mailbox_transport(Wire()), asyncio.to_thread(server.reached.wait, 10), server.go.set,
                          lifecycle=lifecycle)
    asyncio.run(scene())  # alla fine aspetta il thread che spedisce
    return lifecycle, server


@pytest.mark.parametrize("stuck", ["EHLO", "AUTH", "MAIL", "RCPT"])
def test_a_message_interrupted_before_its_content_never_leaves(stuck, caplog):
    """Il thread va avanti da solo: senza un controllo la fattura partiva dopo che
    chi la mandava l'aveva data per fallita."""
    lifecycle, server = _pec(stuck)
    assert server.messages == [] and not any(line.upper().startswith("DATA") for line in server.lines)
    assert server.lines[-1].upper().startswith("QUIT")
    assert lifecycle.state is InvoiceState.QUEUED and _warnings(caplog) == []


def test_a_message_interrupted_during_its_content_may_have_arrived(caplog):
    lifecycle, server = _pec("DATA")
    assert len(server.messages) == 1
    assert lifecycle.state is InvoiceState.SENT and len(_warnings(caplog)) == 1
