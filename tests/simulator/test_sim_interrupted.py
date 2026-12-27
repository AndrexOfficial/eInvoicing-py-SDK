"""Un invio interrotto a ogni sua richiesta, canale per canale.

Il fornitore simulato prende la richiesta e la risposta non arriva: chi aspettava
smette. Se la fattura è di là il ciclo di vita dice «inviata», e il log lo dice
una volta sola. Le regole, una per una, sono in ``tests/test_interrupted_send.py``.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sim_tools import adapter, run, sale_for
from test_sim_odd_answers import CHANNELS, BentWire, _call, _Client

from einvoice import EInvoiceEngine, InvoiceState, Lifecycle
from test_interrupted_send import Ready, _warnings


class _SilentClient(_Client):
    async def request(self, method: str, url: str, **sent: Any) -> Any:
        answer = await self._inner.request(method, url, **sent)
        if self._wire.reached():
            self._wire.waiting.set()  # type: ignore[attr-defined]
            await asyncio.Event().wait()
        return answer


class SilentWire(BentWire):
    """Il fornitore simulato, che alla richiesta numero ``at`` non risponde."""

    def __init__(self, key: str, at: int = -1):
        super().__init__(key, at)
        self.waiting = asyncio.Event()

    def http(self, **options: Any) -> _Client:
        return _SilentClient(self._inner.http(**options), self)

    @property
    def arrived(self) -> bool:
        return bool(self._inner.documents)


async def _interrupted(key: str, at: int) -> tuple[SilentWire, Lifecycle]:
    wire, lifecycle, (rendered, invoice) = SilentWire(key, at), Lifecycle(), sale_for(key)
    engine = EInvoiceEngine(Ready(rendered), adapter(key, wire=wire))
    wire.start()
    task = asyncio.create_task(engine.process(invoice, lifecycle=lifecycle))
    await wire.waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return wire, lifecycle


@pytest.mark.parametrize("key", CHANNELS)
def test_an_interrupted_send_says_if_the_invoice_may_have_arrived(key, caplog):
    whole = SilentWire(key)
    run(_call(key, "transmit", whole))
    states = []
    for at in range(whole.count):
        caplog.clear()
        wire, lifecycle = run(_interrupted(key, at))
        sent = lifecycle.state is InvoiceState.SENT
        assert sent or not wire.arrived, f"richiesta {at}: arrivata, e non lo dice"
        assert len(_warnings(caplog)) == sent
        states.append(lifecycle.state)
    assert InvoiceState.SENT in states and set(states) <= {InvoiceState.SENT, InvoiceState.QUEUED}
