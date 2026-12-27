"""Una risposta che non ha la forma documentata.

Il fornitore simulato risponde bene a tutto, tranne che a una richiesta: lì arriva
un corpo qualunque. Si prova con ogni richiesta di ogni chiamata, canale per
canale. Chi integra riceve sempre un errore del pacchetto, e una fattura che può
essere arrivata non risulta mai «non arrivata».
"""
from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any, NamedTuple

import httpx
import pytest
from sim_tools import PROVIDERS, REASONS, adapter, run, sale_for

from einvoice.errors import DocumentRejected, EInvoiceError, OutcomeUnknown, ProviderError
from einvoice.simulator import simulated_wire
from einvoice.transport import _guard
from einvoice.transport.adapters import ADAPTERS
from einvoice.transport.presets import PROVIDER_PRESETS

#: Un canale per ogni modo di parlare: gli altri hub fanno lo stesso giro.
CHANNELS = ("aruba", "fattureincloud", "ksef", "verifactu", "sdicoop", "zucchetti", "invoicetronic",
            "basware", "billit", "coupa", "pagero", "sap_business_network", "storecove",
            "b2brouter", "maventa", "tradeshift", "avalara", "apix", "ecosio", "galaxygw", "inexchange", "qvalia",
            "unifiedpost", "docaposte", "esker", "iopole", "pennylane", "saphety", "sovos")
#: Quelli che documentano una ricerca, una lettura dello stato, una prova dell'accesso.
SEARCHABLE = ("aruba", "fattureincloud", "ksef", "invoicetronic", "b2brouter", "maventa", "galaxygw", "inexchange",
              "basware", "pagero", "tradeshift", "unifiedpost", "docaposte", "esker", "iopole", "pennylane", "sovos")
READABLE = ("aruba", "fattureincloud", "ksef", "zucchetti", *(
    key for key in CHANNELS[6:] if key not in ("apix", "billit", "coupa", "sap_business_network", "storecove")))
SIGNED_IN = ("aruba", "fattureincloud", "ksef", *(key for key in CHANNELS[6:] if key not in ("coupa", "storecove")))
PAGE = b"<!doctype html><html><body>Manutenzione</body></html>"
ODD = (b"", b"null", b"[1]", b'{"data": 5}', b'{"data": [1]}', b'{"data": {"id": {}}}', b'{"status": 1}',
       b'{"status": {"code": "x", "details": 5}}', b'{"invoices": 5}', b'{"content": [{"invoices": 5}]}',
       b'{"error": {"message": null}}', PAGE, b"[" * 100_000)


class _Client:
    def __init__(self, inner: Any, wire: BentWire):
        self._inner, self._wire = inner, wire

    async def __aenter__(self) -> _Client:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._inner.__aexit__(*exc)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def request(self, method: str, url: str, **sent: Any) -> httpx.Response:
        answer = await self._inner.request(method, url, **sent)
        if not self._wire.reached():
            return answer
        kind = answer.headers.get("content-type", "application/json")
        return httpx.Response(answer.status_code, content=self._wire.body, headers={"content-type": kind},
                              request=httpx.Request(method, url))


class BentWire:
    """Il fornitore simulato, con un altro corpo nella risposta numero ``at``
    dopo :meth:`start`."""

    simulated = True

    def __init__(self, key: str, at: int = -1, body: bytes = b""):
        self._inner, self.at, self.body, self.count = simulated_wire(key), at, body, -1

    def start(self) -> None:
        self.count = 0

    def reached(self) -> bool:
        """È la risposta da cambiare."""
        if self.count < 0:
            return False
        self.count += 1
        return self.count - 1 == self.at

    def http(self, **options: Any) -> _Client:
        return _Client(self._inner.http(**options), self)

    def smtp(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("SMTP non previsto")

    imap = smtp


class Answer(NamedTuple):
    #: La richiesta che ha avuto la risposta storta portava il documento.
    document: bool
    body: bytes
    #: Ciò che la chiamata ha restituito, o l'eccezione.
    outcome: Any


async def _call(key: str, name: str, wire: BentWire) -> Any:
    transport, (rendered, invoice) = adapter(key, wire=wire), sale_for(key)
    if name in ("check", "transmit"):
        wire.start()
        return await (transport.check() if name == "check" else transport.transmit(rendered, invoice))
    sent = await transport.transmit(rendered, invoice)
    wire.start()
    if name == "fetch_status":
        return await transport.fetch_status(sent.provider_id)
    if name == "fetch_evidence":
        return await transport.fetch_evidence(sent.provider_id)
    return await transport.recover(rendered, invoice, raw=sent.raw)


def _answers(key: str, name: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Answer]:
    """Una chiamata per ogni sua richiesta e per ogni corpo."""
    carried: list[bool] = []
    leaving = _guard.leaving
    monkeypatch.setattr(_guard, "leaving",
                        lambda *, document: (carried.append(document), leaving(document=document))[1])
    whole = BentWire(key)
    run(_call(key, name, whole))
    for at in range(whole.count):
        for body in ODD:
            carried.clear()
            try:
                outcome = run(_call(key, name, BentWire(key, at, body)))
            except EInvoiceError as exc:
                outcome = exc
            yield Answer(name == "transmit" and carried[at], body, outcome)


@pytest.mark.parametrize("key", CHANNELS)
def test_after_a_sending_the_invoice_is_never_said_not_to_have_left(key, monkeypatch):
    answers = [a for a in _answers(key, "transmit", monkeypatch) if a.document]
    assert answers
    wrong = [a for a in answers if isinstance(a.outcome, Exception)
             and not isinstance(a.outcome, OutcomeUnknown | DocumentRejected)]
    assert wrong == []


@pytest.mark.parametrize("key", CHANNELS)
def test_an_identifier_is_a_text(key, monkeypatch):
    ids = {a.outcome.provider_id for a in _answers(key, "transmit", monkeypatch)
           if not isinstance(a.outcome, Exception)}
    assert all(i is None or (isinstance(i, str) and not set("{}[]") & set(i)) for i in ids), ids


@pytest.mark.parametrize("key", SEARCHABLE)
def test_a_document_is_missing_only_if_the_provider_shows_a_list_without_it(key, monkeypatch):
    states = [getattr(a.outcome, "state", "error") for a in _answers(key, "recover", monkeypatch)]
    assert states and "not_received" not in states


@pytest.mark.parametrize("key", READABLE)
def test_a_status_that_cannot_be_read_decides_nothing(key, monkeypatch):
    settled = {"accepted", "rejected", "delivered", "not_delivered"}
    known = run(_call(key, "fetch_status", BentWire(key))).status
    answers = list(_answers(key, "fetch_status", monkeypatch))
    said = {a.outcome.status for a in answers if not isinstance(a.outcome, Exception)}
    assert answers and not (said - {known}) & settled


@pytest.mark.parametrize("key", SIGNED_IN)
def test_a_web_page_is_not_an_accepted_access(key, monkeypatch):
    """Un sito risponde 200 a qualunque percorso: un indirizzo sbagliato
    sembrerebbe giusto."""
    pages = [a.outcome.access for a in _answers(key, "check", monkeypatch) if a.body == PAGE]
    assert pages and "accepted" not in pages


@pytest.mark.parametrize("key", CHANNELS)
def test_a_web_page_is_not_a_sending(key, monkeypatch):
    said = {a.outcome.status for a in _answers(key, "transmit", monkeypatch)
            if a.document and a.body == PAGE and not isinstance(a.outcome, Exception)}
    assert "submitted" not in said


@pytest.mark.parametrize("key", [key for key in PROVIDERS if key in ADAPTERS])
def test_a_yes_without_the_promised_identifier_leaves_the_sending_in_doubt(key, monkeypatch):
    """Il contratto pubblicato dà un identificativo a ogni documento preso. Chi lo sceglie da sé, prima di mandare,
    lo conosce comunque."""
    empty = [a.outcome for a in _answers(key, "transmit", monkeypatch)
             if a.document and a.body in (b"", b"null", b'{"status": 1}')]
    assert empty and all(isinstance(one, OutcomeUnknown) or one.provider_id for one in empty)


def _with(operation: str) -> list[str]:
    return [key for key in PROVIDERS if operation in PROVIDER_PRESETS[key].operations]


@pytest.mark.parametrize("key", _with("evidence"))
def test_a_web_page_is_not_a_proof(key, monkeypatch):
    """E nemmeno «non ce n'è ancora», che è un elenco vuoto."""
    found = [a.outcome for a in _answers(key, "fetch_evidence", monkeypatch) if a.body == PAGE]
    listed = [one for one in found if not isinstance(one, Exception)]
    assert found and all(one and PAGE not in [proof.content for proof in one] for one in listed)


@pytest.mark.parametrize("key", [key for key in _with("receive") if key != "sdi_pec"])  # una casella non ha pagine
def test_a_web_page_is_not_an_invoice_that_arrived(key):
    wire = simulated_wire(key, scenario="unreadable*always@file")
    with pytest.raises(ProviderError):
        run(adapter(key, wire=wire).fetch_received(wire.arrivals[0].key))


@pytest.mark.parametrize("key", _with("respond"))
def test_a_web_page_is_not_an_answer_that_was_given(key):
    """Di ciò che torna a chi risponde non serve niente: un rifiuto mai partito sembrerebbe dato."""
    options = {"extra": {"country": "FR"}} if key == "sovos" else {}
    wire, shape = simulated_wire(key, scenario="unreadable*always@respond", **options), PROVIDER_PRESETS[key].responses
    for word in shape.words if shape else ("accepted", "refused"):
        if word != "collected":
            with pytest.raises(ProviderError):
                run(adapter(key, wire=wire, **options).send_response(
                    wire.arrivals[0].key, word, reason=REASONS.get(key, "REF"), note="Prova", amount=Decimal("10")))


@pytest.mark.parametrize("key", [key for key in _with("confirm") if key not in (
    "datev", "invoicetronic", "saphety",  # lo segna lo scarico
    "pagero")])  # rilegge la fattura
def test_a_web_page_is_not_a_confirmation(key):
    wire = simulated_wire(key, scenario="unreadable*always@confirm")
    transport = adapter(key, wire=wire)
    run(transport.list_received())
    with pytest.raises(ProviderError):
        run(transport.confirm_received(wire.arrivals[-1].key))
