"""Ciò che arriva a un fornitore simulato: l'elenco, il file, la conferma, le prove, le
risposte, con l'adattatore di produzione davanti.

Le forme qui sotto sono inventate per coprire i modi in cui un fornitore può farlo; quelle
vere sono nei preset, e la prova in fondo le passa tutte."""
from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sim_tools import PROVIDERS, REASONS, adapter, run, sale_for, simulated

from einvoice.errors import NotSupported, ProviderConfigError, ProviderError, ProviderUnreachable
from einvoice.mock import MockClock
from einvoice.parsing import parse_invoice
from einvoice.simulator import SimulatedWire, is_simulated_id, simulated_wire, simulator_of
from einvoice.transport import transport_for_provider
from einvoice.transport.base import Transport, TransportConfig
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.inbound import ReceivedDocument
from einvoice.transport.presets import PROVIDER_PRESETS

#: Un lunedì mattina, dopo l'arrivo delle 8:30.
MONDAY = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
#: Le fatture d'esempio dei sette giorni prima, e di oggi.
DAYS = ["20261130", "20261201", "20261202", "20261203", "20261204", "20261207"]
KEYS = [f"SIM-IN-{day}" for day in DAYS]

_FIELDS = {"id_field": "uid", "filename_field": "file.name", "at_field": "file.receivedAt",
           "sender_field": "seller", "number_field": "number", "date_field": "issued", "sdi_id_field": "sdi"}
#: Un modo per ogni conto che si può fare con un elenco, un file e una conferma.
SHAPES: dict[str, dict[str, Any]] = {
    "pagine numerate": {
        "path": "/received?page={page}&size={limit}", "file_path": "/received/{id}/xml", "page_size": 4,
        **_FIELDS, "confirmed_field": "read", "confirm_path": "/received/{id}/ack"},
    "posizione, file in un campo": {
        "path": "/documents?direction=in&skip={offset}&top={limit}&from={since}", "items": "result.docs",
        "file_path": "/documents/{id}?payload=true", "file_field": "payload", "page_size": 4, **_FIELDS,
        "confirm_path": "/documents", "confirm_method": "PUT", "confirm_body": {"ids": ["{id}"], "read": True}},
    "segno, coda, conferma nel corpo": {
        "path": "/inbox?cursor={cursor}", "items": "messages", "next_field": "paging.next",
        "file_path": "/inbox/{id}", "page_size": 4, "queue": True, **_FIELDS,
        "confirm_path": "/inbox/ack", "confirm_body": {"message": "{id}"}},
    "indirizzo intero, altre pagine dette": {
        "path": "/received", "items": "value", "next_field": "nextLink", "more_field": "hasMore",
        "file_path": "/received/{id}/download", "file_accept": "application/xml", "page_size": 4, **_FIELDS,
        "marks_on_read": True, "confirmed_field": "seen"},
    "giorni, archivio firmato, ora locale": {
        "path": "/listaMesaje?zile={days}&cif={company_id}", "items": "mesaje", "only": {"tip": "PRIMITA"},
        "file_path": "/descarcare?id={id}", "zipped": True, "default_days": 10, "max_days": 60,
        "empty_when": {"eroare": "Nu exista mesaje"}, **_FIELDS, "at_format": "%Y%m%d%H%M", "utc_offset": 2},
}


def _hub(wire: SimulatedWire, **extra: Any) -> GenericHubTransport:
    return GenericHubTransport(TransportConfig(
        name="prova", api_key="chiave", company_id="IT12345678903", wire=wire, extra=extra))


def _pair(shape: dict[str, Any] | None = None, *, clock: MockClock | None = None, scenario: Any = "auto",
          **more: Any) -> tuple[GenericHubTransport, SimulatedWire]:
    extra = {**({"inbox": shape} if shape else {}), **more}
    wire = simulated_wire("hub", extra=extra, clock=clock or MockClock(MONDAY), scenario=scenario)
    return _hub(wire, **extra), wire


async def _all(documents: Any) -> list[ReceivedDocument]:
    return [document async for document in documents]


# ── le fatture d'esempio ───────────────────────────────────────────────────


@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES)
def test_a_week_of_invoices_from_suppliers(shape):
    hub, wire = _pair(shape)
    found = run(_all(hub.received()))
    assert [d.provider_id for d in found] == KEYS and not [d.problem for d in found if d.problem]
    for document, arrival in zip(found, wire.arrivals, strict=True):
        assert is_simulated_id(document.provider_id) and document.environment == "simulator"
        assert document.received_at == arrival.at
        invoice, = document.invoices()
        assert (document.number, document.sender, document.issued_on) == (
            invoice.number, invoice.seller.vat_number, invoice.date)
        assert document.xml == arrival.content
        assert document.sdi_id == arrival.sdi_id and is_simulated_id(document.sdi_id)


def test_the_samples_are_for_who_is_trying():
    transport = transport_for_provider("invoicetronic", environment="simulator", company_id="IT12345678903",
                                       extra={"inbox": SHAPES["pagine numerate"]})
    arrival = simulator_of(transport).arrivals[-1]
    assert arrival.invoice is not None and arrival.invoice.buyer.vat_number == "12345678903"
    seller = arrival.invoice.seller
    assert seller.vat_number and seller.vat_number != "12345678903"
    assert arrival.invoice.payments[0].account is not None


def test_a_sample_is_the_same_in_another_process():
    shape = SHAPES["pagine numerate"]
    one, _ = _pair(shape)
    other, wire = _pair(shape, clock=MockClock(MONDAY + timedelta(days=40)))
    assert run(one.fetch_received(KEYS[0])).content == run(other.fetch_received(KEYS[0])).content
    assert wire.provider.service.arrivals is not None
    for key in ("SIM-IN-20261205", "SIM-IN-20261399", "SIM-IN-20270401", "SIM-IN-X", "altro"):  # sabato, mai, futuro
        with pytest.raises(ProviderError, match="404"):
            run(other.fetch_received(key))


def test_samples_go_on_arriving():
    clock = MockClock(MONDAY)
    hub, _ = _pair(SHAPES["pagine numerate"], clock=clock)
    assert len(run(_all(hub.received()))) == 6
    clock.advance(days=1)
    assert [d.provider_id for d in run(_all(hub.received()))][-1] == "SIM-IN-20261208"
    before = MockClock(datetime(2026, 12, 7, 7, 0, tzinfo=UTC))  # le 8: la posta del mattino non c'è ancora
    assert [d.provider_id for d in run(_all(_pair(SHAPES["pagine numerate"], clock=before)[0].received()))] == (
        KEYS[:-1])


def test_only_what_is_made_to_arrive():
    wire = simulated_wire("hub", samples=False, extra={"inbox": SHAPES["pagine numerate"]}, clock=MockClock(MONDAY))
    hub = _hub(wire, inbox=SHAPES["pagine numerate"])
    assert run(_all(hub.received())) == []
    content = sale_for("aruba")[0].content
    first = wire.arrive(content, filename="IT01234567897_00009.xml")
    second = wire.arrive(b"<rotto>", at=MONDAY - timedelta(hours=1))
    found = run(_all(hub.received()))
    assert [d.provider_id for d in found] == [second.key, first.key]
    assert (found[1].content, found[1].filename) == (content, "IT01234567897_00009.xml")
    assert found[0].number is None and found[0].content == b"<rotto>" and second.invoice is None


# ── l'elenco ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES)
def test_since_when(shape):
    hub, _ = _pair(shape)
    found = run(_all(hub.received(since=datetime(2026, 12, 3, 12, 0, tzinfo=UTC))))
    assert [d.provider_id for d in found][-2:] == KEYS[-2:] and KEYS[0] not in [d.provider_id for d in found]


def test_nothing_in_the_period():
    hub, _ = _pair(SHAPES["giorni, archivio firmato, ora locale"], clock=MockClock(datetime(2026, 12, 6, tzinfo=UTC)))
    page = run(hub.list_received(since=datetime(2026, 12, 5, tzinfo=UTC)))
    assert len(page) == 0 and page.next is None


def test_a_provider_that_goes_back_only_so_far():
    hub, _ = _pair(SHAPES["giorni, archivio firmato, ora locale"])
    page = run(hub.list_received(since=date(2026, 1, 1)))
    assert "60 giorni" in page.message and len(page) == 6


def test_the_list_carries_also_what_was_sent():
    """Dove l'elenco ha di tutto, una fattura inviata non finisce fra quelle ricevute."""
    hub, wire = _pair(SHAPES["giorni, archivio firmato, ora locale"])
    run(hub.transmit(*sale_for("aruba")))
    run(_all(hub.received()))
    listed = next(e for e in wire.log.exchanges if e.operation == "inbox")
    assert "SIM-OTHER" in json.dumps(listed.to_dict())
    assert [d.provider_id for d in run(_all(hub.received()))] == KEYS


# ── la conferma ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", [s for s in SHAPES.values() if "confirm_path" in s or "marks_on_read" in s],
                         ids=[name for name, s in SHAPES.items() if "confirm_path" in s or "marks_on_read" in s])
def test_what_is_taken_does_not_come_back(shape):
    hub, wire = _pair(shape)

    async def first_two() -> list[str]:
        seen = []
        async for document in hub.received(confirm=True):
            seen.append(document.provider_id)
            if len(seen) == 3:
                break
        return seen

    assert run(first_two()) == KEYS[:3]
    done = [arrival.key for arrival in wire.arrivals if arrival.confirmed]
    assert done == (KEYS[:3] if shape.get("marks_on_read") else KEYS[:2])
    if shape.get("queue") or shape.get("confirmed_field"):  # il fornitore dice che cosa è già preso
        assert [d.provider_id for d in run(_all(hub.received(confirm=True)))] == KEYS[len(done):]
        assert all(arrival.confirmed for arrival in wire.arrivals)


def test_a_confirmation_that_is_not_the_declared_one_is_refused():
    shape = SHAPES["posizione, file in un campo"]
    wire = simulated_wire("hub", extra={"inbox": shape}, clock=MockClock(MONDAY))
    wrong = _hub(wire, inbox={**shape, "confirm_body": {"ids": ["{id}"], "read": False}})
    with pytest.raises(ProviderError, match="400"):
        run(wrong.confirm_received(KEYS[0]))
    right = _hub(wire, inbox=shape)
    with pytest.raises(ProviderError, match="404"):
        run(right.confirm_received("SIM-IN-NIENTE"))


# ── i guasti ───────────────────────────────────────────────────────────────


def test_faults_on_what_arrives():
    shape = SHAPES["pagine numerate"]
    hub, _ = _pair(shape, scenario="server_error*1@confirm")
    document = run(hub.fetch_received(KEYS[0]))
    with pytest.raises(ProviderUnreachable):
        run(hub.confirm_received(document.provider_id))
    run(hub.confirm_received(document.provider_id))
    hub, _ = _pair(shape, scenario="unreadable*1@file")
    found = run(_all(hub.received()))
    assert found[0].problem and found[0].number and not found[1].problem


# ── le notifiche ───────────────────────────────────────────────────────────


def test_an_arrival_is_announced():
    shape = {**SHAPES["pagine numerate"], "notification_match": {"event": "document.received"},
             "notification_id_field": "data.id"}
    hub, wire = _pair(shape)
    hooks = wire.arrival_webhooks()
    announced = [hub.parse_received(hook.payload) for hook in hooks]
    assert [d.provider_id for d in announced if d] == KEYS and json.loads(hooks[0].body) == hooks[0].payload
    assert run(hub.fetch_received(announced[0].provider_id)).invoices()
    assert _pair(SHAPES["pagine numerate"])[1].arrival_webhooks() == []


# ── le prove ───────────────────────────────────────────────────────────────


def _proofs(evidence: dict[str, Any], key: str = "aruba", scenario: str = "auto", **extra: Any) -> tuple[Any, ...]:
    hub, wire = _pair(evidence=evidence, status_path="/sent/{id}", scenario=scenario, **extra)
    sent = run(hub.transmit(*sale_for(key)))
    return hub, wire, sent.provider_id, run(hub.fetch_evidence(sent.provider_id))


def test_the_receipts_of_sdi():
    _, wire, key, found = _proofs({"path": "/sent/{id}/receipts", "items": "receipts", "file_field": "xml",
                                   "filename_field": "name", "at_field": "at", "utc_offset": 1})
    assert [proof.content for proof in found] == [receipt.content for receipt in wire.receipts(key)]
    assert found[-1].sdi_receipt().kind == "RC" and found[-1].filename.endswith(".xml")
    assert found[-1].at is not None and found[-1].environment == "simulator" and not found[-1].real


def test_the_last_receipt_alone():
    *_, found = _proofs({"path": "/sent/{id}/receipt"}, scenario="rejected:00404")
    assert len(found) == 1 and found[0].sdi_receipt().errors[0].code == "00404"


def test_the_original_with_its_seal():
    hub, _, key, found = _proofs({"path": "/descarcare?id={id}", "via": "id_descarcare", "kind": "original",
                                  "zipped": True}, answer_format="xml")
    proof, = found
    with zipfile.ZipFile(io.BytesIO(proof.content)) as archive:
        names = archive.namelist()
        assert archive.read(names[0]) == sale_for("aruba")[0].content and names[1].startswith("semnatura_")
        assert b"non \xc3\xa8 una firma" in archive.read(names[1])
    with pytest.raises(ProviderError, match="404"):  # l'identificativo della prova non è quello del documento
        run(hub._call("GET", f"/descarcare?id={key}", read=lambda resp: {}))


def test_no_proof_before_the_authority_speaks():
    shape = {"path": "/sent/{id}/receipt", "not_yet": (404,)}
    assert _proofs(shape, scenario="stuck")[-1] == []
    via = {"path": "/descarcare?id={id}", "via": "id_descarcare"}
    assert _proofs(via, scenario="stuck")[-1] == []


def test_a_proof_of_a_network_that_has_no_receipts_in_xml():
    *_, found = _proofs({"path": "/sent/{id}/proof", "kind": "delivery"}, key="storecove")
    assert found[0].content.startswith(b"<?xml") and b"urn:einvoice:simulator" in found[0].content


# ── le risposte ────────────────────────────────────────────────────────────

_WORDS = {"path": "/received/{id}/response", "method": "PATCH", "reason_for": ["refused"],
          "words": {"accepted": "AP", "refused": "RE", "paid": "PD", "collected": "MP"},
          "body": {"status": "{word}", "reason": {"code": "{reason}", "text": "{note}"}, "amount": "{amount}"}}


def test_a_response_reaches_the_provider():
    hub, wire = _pair(SHAPES["pagine numerate"], responses=_WORDS)
    run(hub.send_response(KEYS[0], "accepted"))
    run(hub.send_response(KEYS[0], "paid", amount=Decimal("12.50")))
    run(hub.send_response(KEYS[1], "refused", reason="REF", note="Mai ordinata"))
    first, second, *_ = wire.arrivals
    assert first.responses == [{"word": "AP"}, {"word": "PD", "amount": "12.50"}]
    assert second.responses == [{"word": "RE", "reason": "REF", "note": "Mai ordinata"}]
    with pytest.raises(ProviderError, match="404"):
        run(hub.send_response("SIM-IN-NIENTE", "accepted"))


def test_a_seller_says_the_money_arrived():
    hub, wire = _pair(SHAPES["pagine numerate"], responses=_WORDS)
    sent = run(hub.transmit(*sale_for("aruba")))
    run(hub.send_response(sent.provider_id, "collected", amount=Decimal("122.00")))
    assert wire.document(sent.provider_id).notes["responses"] == [{"word": "MP", "amount": "122.00"}]


def test_the_provider_refuses_what_it_did_not_declare():
    wire = simulated_wire("hub", extra={"responses": _WORDS, "inbox": SHAPES["pagine numerate"]},
                          clock=MockClock(MONDAY))
    for said, why in (({"words": {"accepted": "BOH"}}, "BOH"), ({"body": {"stato": "{word}"}}, "sconosciuta"),
                      ({"reason_for": ()}, "motivo")):
        hub = _hub(wire, responses={**_WORDS, **said})
        with pytest.raises(ProviderError, match=why):
            run(hub.send_response(KEYS[0], "refused" if why == "motivo" else "accepted"))


def test_confirming_and_answering_at_the_same_address():
    """Lo stesso ``PATCH``: a dire quale dei due è il corpo."""
    shape = {**SHAPES["pagine numerate"], "confirm_path": "/received/{id}", "confirm_method": "PATCH",
             "confirm_body": {"read": True}}
    hub, wire = _pair(shape, responses={**_WORDS, "path": "/received/{id}"})
    run(hub.confirm_received(KEYS[0]))
    run(hub.send_response(KEYS[1], "accepted"))
    first, second, *_ = wire.arrivals
    assert (first.confirmed, first.responses, second.confirmed, second.responses) == (True, [], False, [{"word": "AP"}])


# ── gli indirizzi che si somigliano ────────────────────────────────────────


def test_sent_and_received_at_the_same_address():
    """Un solo ``GET /documents/{id}`` per ciò che è partito e per ciò che è arrivato."""
    shape = {**SHAPES["pagine numerate"], "path": "/documents?page={page}", "file_path": "/documents/{id}"}
    hub, _ = _pair(shape, status_path="/documents/{id}", upload_path="/documents")
    sent = run(hub.transmit(*sale_for("aruba")))
    assert run(hub.fetch_status(sent.provider_id)).status == "delivered"
    assert run(hub.fetch_received(KEYS[0])).content


# ── la PEC e SdICoop ───────────────────────────────────────────────────────


def test_invoices_received_by_pec():
    clock = MockClock(MONDAY)
    wire = simulated_wire("sdi_pec", clock=clock)
    pec = adapter("sdi_pec", wire=wire)
    assert run(_all(pec.received())) == []  # una casella comincia vuota
    signed = sale_for("aruba", number="7/B")[0]
    first = wire.arrive(sale_for("aruba")[0].content, filename="IT01234567897_00001.xml", at=MONDAY - timedelta(days=3))
    second = wire.arrive(signed.content, filename="IT01234567897_00002.xml")
    page = run(pec.list_received())
    assert [d.provider_id for d in page] == [first.key, second.key] and page.next is None
    assert "ultimi 30 giorni" in page.message
    found = page.documents[0]
    assert (found.content, found.filename, found.received_at) == (first.content, first.filename, first.at)
    assert found.sdi_id == first.sdi_id and found.environment == "simulator" and found.confirmed is None
    assert run(pec.fetch_received(first.key)).content == first.content
    assert [d.provider_id for d in run(_all(pec.received(since=date(2026, 12, 6))))] == [second.key]
    assert "receive" in pec.operations and "confirm" not in pec.operations


def test_a_mailbox_is_read_a_piece_at_a_time():
    wire = simulated_wire("sdi_pec", clock=MockClock(MONDAY))
    pec = adapter("sdi_pec", wire=wire)
    arrived = [wire.arrive(sale_for("aruba")[0].content, filename=f"IT01234567897_0000{n}.xml") for n in range(1, 6)]
    first = run(pec.list_received(limit=2))
    assert [d.provider_id for d in first] == [a.key for a in arrived[:2]] and first.next == "2"
    second = run(pec.list_received(after=first.next, limit=2))
    assert [d.provider_id for d in second] == [a.key for a in arrived[2:4]]
    last = run(pec.list_received(after=second.next, limit=2))
    assert [d.provider_id for d in last] == [arrived[4].key] and last.next is None
    for key in ("99/IT01234567897_00001.xml", "1/altro.xml", "x", "0/a"):
        with pytest.raises(ProviderError, match="non c'è più"):
            run(pec.fetch_received(key))
    with pytest.raises(ValueError, match="UID"):
        run(pec.list_received(after="domani"))


def test_a_signed_invoice_by_pec_keeps_its_envelope():
    from einvoice.signer import sign_cades
    from test_signer import PASSPHRASE, _make_p12

    content = sale_for("aruba")[0].content
    signed = sign_cades(content, _make_p12()[0], PASSPHRASE)
    wire = simulated_wire("sdi_pec", clock=MockClock(MONDAY))
    wire.arrive(signed, filename="IT01234567897_00001.xml.p7m")
    found, = run(_all(adapter("sdi_pec", wire=wire).received()))
    assert found.content == signed and found.signed and found.xml == content
    assert found.filename == "IT01234567897_00001.xml.p7m"


def test_an_invoice_delivered_by_sdi_on_the_endpoint():
    wire = simulated_wire("sdicoop", clock=MockClock(MONDAY))
    coop = adapter("sdicoop", wire=wire, base_url="https://sdi.example/ricevi_file")
    hooks = wire.arrival_webhooks()
    assert len(hooks) == 6
    for hook, arrival in zip(hooks, wire.arrivals, strict=True):
        found = coop.parse_received(hook.payload)
        assert found is not None and (found.content, found.filename, found.sdi_id) == (
            arrival.content, arrival.filename, arrival.sdi_id)
        assert found.received_at == MONDAY and found.environment == "simulator"  # la consegna è la chiamata
        assert coop.parse_notification(hook.payload) is None
    assert coop.parse_received({}) is None
    assert "receive" not in coop.operations and "status" not in coop.operations


# ── chi non riceve ─────────────────────────────────────────────────────────


def test_a_provider_that_does_not_receive():
    wire = simulated_wire("verifactu")
    assert wire.arrivals == [] and wire.arrival_webhooks() == []
    with pytest.raises(ProviderConfigError, match="non si ricevono documenti"):
        wire.arrive(b"<a/>")


# ── ogni fornitore con le sue forme ────────────────────────────────────────


def _with(operation: str) -> list[str]:
    return [key for key in PROVIDERS if operation in PROVIDER_PRESETS[key].operations]


def _trial(key: str, **options: Any) -> tuple[Transport, SimulatedWire]:
    wire = simulated_wire(key, clock=MockClock(MONDAY), **options)
    return adapter(key, wire=wire, **options), wire


@pytest.mark.parametrize("key", _with("receive"))
def test_every_provider_that_receives(key):
    transport, wire = _trial(key)
    expected = {arrival.key: arrival for arrival in wire.arrivals}
    if not expected:  # una casella comincia vuota
        arrival = wire.arrive(sale_for(key)[0].content, filename="IT01234567897_00001.xml")
        expected = {arrival.key: arrival}
    found = run(_all(transport.received()))
    assert {d.provider_id for d in found} == set(expected) and not [d.problem for d in found if d.problem]
    for document in found:
        arrival = expected[document.provider_id]
        assert parse_invoice(document.xml).number == arrival.invoice.number
        assert document.received_at is None or abs(document.received_at - arrival.at) < timedelta(minutes=1)
        assert document.filename and document.environment == "simulator"


@pytest.mark.parametrize("key", _with("confirm"))
def test_every_provider_that_keeps_the_mark(key):
    transport, wire = _trial(key)
    assert len(run(_all(transport.received(confirm=True)))) == len(wire.arrivals)
    assert all(arrival.confirmed for arrival in wire.arrivals)


@pytest.mark.parametrize("key", _with("evidence"))
def test_every_provider_that_gives_evidence(key):
    transport, _wire = simulated(key)
    sent = run(transport.transmit(*sale_for(key)))
    found = run(transport.fetch_evidence(sent.provider_id))
    assert found and all(proof.content and proof.filename and proof.provider_id == sent.provider_id for proof in found)


@pytest.mark.parametrize("key", _with("respond"))
def test_every_provider_that_answers(key):
    # Sovos descrive le risposte solo per la Francia.
    transport, wire = _trial(key, **({"extra": {"country": "FR"}} if key == "sovos" else {}))
    shape = PROVIDER_PRESETS[key].responses
    arrival = wire.arrivals[0]
    reason = REASONS.get(key, "REF")
    for response in shape.words if shape else ("accepted", "refused"):
        if response != "collected":
            run(transport.send_response(arrival.key, response, reason=reason, note="Prova", amount=Decimal("10")))
    assert arrival.responses


@pytest.mark.parametrize("key", PROVIDERS)
def test_what_a_provider_does_not_do_is_said_before_calling(key):
    transport, wire = _trial(key)
    calls = {"receive": lambda: transport.list_received(), "confirm": lambda: transport.confirm_received("1"),
             "evidence": lambda: transport.fetch_evidence("1"),
             "respond": lambda: transport.send_response("1", "accepted")}
    before = len(wire.log.exchanges)
    for operation, call in calls.items():
        if operation not in transport.operations:
            with pytest.raises(NotSupported):
                run(call())
    assert len(wire.log.exchanges) == before
