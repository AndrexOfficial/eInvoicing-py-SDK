"""Chi manda una fattura, o le risponde, sa se è arrivata.

Un 200 non basta: lo dà anche la pagina di manutenzione di un sito, e un rifiuto mai partito sembrerebbe dato.
Ogni fornitore pubblica che cosa torna; dove non lo dice si riconosce almeno la pagina.
"""
from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_docaposte import _maileva
from test_adapter_docaposte_inbox import CREATED, LIFECYCLE, MESSAGE, _incoming
from test_adapter_esker import UBL, _esker, run
from test_adapter_esker_after import _arrived, file
from test_adapter_iopole import _iopole
from test_adapter_pennylane import _pennylane
from test_adapter_saphety import _saphety
from test_adapter_sovos import _sovos
from test_inbox_compliance import _avalara

from einvoice.errors import OutcomeUnknown, ProviderError
from einvoice.transport import TransportConfig, get_transport
from wire_tools import ScriptedWire, ok, sale

#: Il fornitore, e che cosa legge prima di mandare la risposta.
WHO_PROMISES: dict[str, tuple[Callable[..., tuple[Any, Any]], list[httpx.Response]]] = {
    # «flowId: Unique identifier of the flow in Esker PA»
    "esker": (_esker, [ok(_arrived("in-1")), file(UBL)]),
    # v1InvoiceInvoiceIdStatus.post.json: «Status accepted — id returned for all statuses»
    "iopole": (_iopole, []),
    # putsupplierinvoiceeinvoicestatus: «The updated supplier invoice»
    "pennylane": (_pennylane, []),
    # set-inbound-document-status: «"IsValid": true, /* false in case of erros */»
    "saphety": (_saphety, []),
}


def _page() -> httpx.Response:
    return httpx.Response(200, content=b"<!doctype html><html><body>Maintenance en cours</body></html>",
                          headers={"Content-Type": "text/html"})


@pytest.mark.parametrize("key", WHO_PROMISES)
@pytest.mark.parametrize("told", [_page, lambda: httpx.Response(200), lambda: ok({})], ids=["page", "nothing", "empty"])
def test_a_yes_has_the_shape_of_their_page(key, told):
    build, before = WHO_PROMISES[key]
    transport, wire = build(*before, told())
    with pytest.raises(ProviderError, match="non si sa se la risposta è arrivata") as unsure:
        run(transport.send_response("in-1", "accepted"))
    assert not isinstance(unsure.value, OutcomeUnknown), "in dubbio è la risposta, non la fattura"
    assert wire.seen[-1].method in ("POST", "PUT", "PATCH")


@pytest.mark.parametrize("build", [_avalara, _iopole, _pennylane, _saphety])
@pytest.mark.parametrize("told", [_page, lambda: httpx.Response(200), lambda: ok({})], ids=["page", "nothing", "empty"])
def test_an_invoice_without_its_identifier_may_have_left(build, told):
    """L'identificativo è nella risposta che ognuno dei quattro pubblica."""
    transport, wire = build(told())
    with pytest.raises(OutcomeUnknown, match="prima di ritrasmettere"):
        run(transport.transmit(*sale(renderer="ubl")))
    assert wire.seen[-1].method == "POST"


@pytest.mark.parametrize("key", ["iopole", "pennylane", "saphety"])
def test_the_form_of_0_12_says_what_it_said(key):
    transport = get_transport("hub", TransportConfig(
        name=key, sandbox=False, api_key="gettone", company_id="PT510000000", wire=ScriptedWire(ok({}))))
    result = run(transport.transmit(*sale(renderer="ubl")))
    assert (result.status, result.provider_id) == ("submitted", None)


def test_a_page_is_not_a_message_that_left():
    """Maileva non dice che cosa torna da ``/submit``: «200: Successful operation»."""
    transport, wire = _maileva(CREATED, _page())
    with pytest.raises(ProviderError, match="pagina web"):
        run(transport.send_response("in-1", "accepted"))
    assert wire.calls[-1] == f"POST {LIFECYCLE}/{MESSAGE}/submit"


@pytest.mark.parametrize("told", [_page, lambda: ok({}), lambda: ok({**_incoming(), "invoice": None})])
def test_an_amount_needs_the_invoice_it_is_about(told):
    """Senza la fattura la valuta sarebbe indovinata."""
    transport, wire = _maileva(told())
    with pytest.raises(ProviderError, match="valuta"):
        run(transport.send_response("in-1", "paid", amount=Decimal(10)))
    assert len(wire.seen) == 2, "nessun messaggio creato"


def test_a_page_does_not_say_what_the_flow_is():
    """Altrimenti chi risponde leggerebbe che la fattura non è una fattura."""
    transport, wire = _esker(_page())
    with pytest.raises(ProviderError, match="pagina web"):
        run(transport.send_response("in-1", "accepted"))
    assert wire.seen[-1].method == "GET"


@pytest.mark.parametrize("build", [_esker, _saphety])
def test_a_page_is_not_the_lack_of_evidence(build):
    """Un elenco vuoto vuol dire «non ancora»."""
    transport, _wire = build(_page())
    with pytest.raises(ProviderError):
        run(transport.fetch_evidence("n-1"))


def test_a_page_is_not_a_notification_marked_as_read():
    transport, _wire = _sovos(_page(), country="IT")
    with pytest.raises(ProviderError, match="pagina web"):
        run(transport.confirm_received("n-1"))
