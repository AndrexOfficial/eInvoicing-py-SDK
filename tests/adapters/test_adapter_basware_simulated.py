"""Basware col suo simulatore: il giro intero di una fattura, e ciò che la rete respinge.

Le regole che il simulatore fa valere, lette il 2026-12-26, sono quelle di
https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/ («Error codes», «API for Invoices
v3», «API for Files v2», «API for Notifications v2»). Le ultime prove parlano con lui senza l'adattatore.
"""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_basware import FILE_ID, basware, sale
from test_adapter_basware_document import CUSTOMER, IBAN
from test_adapter_cxml_document import CREDIT, bill

from einvoice import Attachment, BankAccount, Payment, get_renderer
from einvoice.errors import CredentialsRejected, DocumentRejected, OutcomeUnknown, ValidationError
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport.adapters.basware import BaswareTransport

START = datetime(2026, 12, 26, 9, 30, tzinfo=UTC)
PDF = Attachment("ore.pdf", b"%PDF-1.7", "application/pdf")
BUM_ID, REQUEST_ID = "7de91997-70de-51b8-84e1-41cc473eeee7", "1204edd0-ff8d-11e4-a322-1697f925ec7b"


def run(work: Any) -> Any:
    return asyncio.run(work)


def trial(scenario: str = "accepted", **options: Any) -> tuple[BaswareTransport, Any, MockClock]:
    clock = MockClock(START)
    wire = simulated_wire("basware", scenario=scenario, clock=clock, **options)
    return basware(wire, environment="simulator"), wire, clock


async def everything(transport: BaswareTransport, *, confirm: bool = True) -> list[Any]:
    return [document async for document in transport.received(confirm=confirm)]


# ── il giro di una fattura ─────────────────────────────────────────────────


@pytest.mark.parametrize("scenario, status, word", [
    ("accepted", "accepted", "DocumentAccepted"), ("paid", "accepted", "Paid"),
    ("refused", "rejected", "DocumentRejected"), ("delivered", "delivered", "Delivered"),
    ("late_delivery", "delivered", "Delivered"), ("not_delivered", "not_delivered", "Undelivered"),
    ("unknown_recipient", "not_delivered", "Undelivered"), ("rejected", "rejected", "InvalidContent"),
    ("stuck", "submitted", "ReceivedForProcessing")])
def test_a_sent_invoice_from_start_to_end(scenario, status, word):
    transport, _wire, clock = trial(scenario)
    key = run(transport.transmit(*sale(attachments=[PDF]))).provider_id
    clock.advance(days=20)
    found = run(transport.fetch_status(key))
    assert (found.status, found.sdi_status, found.environment) == (status, word, "simulator")
    delivered = status == "delivered" or word in ("DocumentAccepted", "DocumentRejected", "Paid")
    assert [proof.kind for proof in run(transport.fetch_evidence(key))] == ["delivery"] * delivered
    explained = run(transport.fetch_validation(key))
    assert [file.mime for file in explained] == ["application/xml"] * (delivered or word == "InvalidContent")


@pytest.mark.parametrize("scenario", ["accepted", "accepted+out_of_order", "accepted+repeated:3"])
def test_the_outcomes_are_recorded_and_leave_the_queue(scenario):
    transport, _wire, clock = trial(scenario, samples=False)
    key = run(transport.transmit(*sale())).provider_id
    clock.advance(days=20)
    assert run(transport.fetch_status(key)).status == "accepted"
    recorded = []
    for notice in run(transport.pending_notices()):
        event = transport.parse_notification(notice.payload)
        assert event is not None and event.provider_id == key and transport.parse_received(notice.payload) is None
        recorded.append(notice.payload["actionCode"])
        run(transport.confirm_received(notice.provider_id))
    assert dict.fromkeys(recorded) == dict.fromkeys(["ReceivedForProcessing", "Delivered", "DocumentAccepted"])
    assert len(recorded) == (9 if "repeated" in scenario else 3)
    assert run(transport.pending_notices()) == []
    late = run(transport.fetch_status(key))
    assert late.status == "submitted" and "Quelli già confermati non si rileggono" in str(late.message)


def test_the_same_invoice_is_never_two():
    transport, wire, _clock = trial()
    document = sale(attachments=[PDF])
    first = run(transport.transmit(*document))
    again = run(transport.transmit(*document))
    assert again.provider_id == first.provider_id and len(wire.documents) == 1
    other = basware(wire, environment="simulator", extra={"attempt": "2"})
    assert run(other.transmit(*document)).provider_id != first.provider_id and len(wire.documents) == 2


@pytest.mark.parametrize("fault, state", [
    ("timeout_after", "received"), ("gateway_timeout", "received"), ("timeout_before", "unknown")])
def test_an_answer_lost_while_sending_is_found_again(fault, state):
    transport, wire, _clock = trial(f"delivered+{fault}@send")
    document = sale()
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*document))
    found = run(transport.recover(*document))
    assert found.state == state and (found.safe_to_resend or found.result is not None)
    assert len(wire.documents) == (state == "received")


def test_a_wrong_password_is_said_by_every_call():
    clock = MockClock(START)
    wire = simulated_wire("basware", clock=clock, credentials={"username": "utente-di-sistema", "password": "giusta"})
    transport = basware(wire, environment="simulator")
    for work in (transport.transmit(*sale()), transport.pending_notices(), transport.fetch_received("SIM-IN-1/x"),
                 transport.confirm_received("SIM-IN-1/x"), transport.send_response("SIM-IN-1", "accepted")):
        with pytest.raises(CredentialsRejected):
            run(work)
    assert run(transport.check()).access == "refused"
    right = basware(wire, environment="simulator", password="giusta")
    assert run(right.check()).access == "accepted" and run(right.transmit(*sale())).status == "submitted"


# ── ciò che arriva ─────────────────────────────────────────────────────────


def test_the_received_ones_are_taken_once_and_answered():
    transport, wire, _clock = trial()
    documents = run(everything(transport))
    assert documents and all(document.content and document.number and document.received_at for document in documents)
    assert all(document.invoices()[0].number == document.number for document in documents)
    assert run(transport.list_received()).documents == [] and all(one.confirmed for one in wire.arrivals)
    run(transport.send_response(documents[0].provider_id, "accepted"))
    run(transport.send_response(documents[1].provider_id, "refused", reason="REF", amount=Decimal(10)))
    answers = {one.key: one.responses for one in wire.arrivals if one.responses}
    assert answers == {documents[0].provider_id: [{"word": "DocumentAccepted"}],
                       documents[1].provider_id: [{"word": "DocumentRejected", "note": "REF; Amount: 10"}]}


def test_a_credit_note_and_its_files():
    transport, wire, _clock = trial(samples=False)
    note = bill(**CREDIT, attachments=[PDF], buyer_reference="REP-1")
    arrival = wire.arrive(get_renderer("ubl").render(note).content)
    listed, = run(transport.list_received())
    assert listed.provider_id == arrival.key and listed.raw["resourceType"] == "CreditNode"
    received = run(transport.fetch_received(listed.provider_id))
    back, = received.invoices()
    assert (back.number, back.document_type, back.total_payable()) == (
        note.number, note.document_type, note.total_payable())
    file, = run(transport.fetch_attachments(listed.provider_id))
    assert (file.content, file.mime, file.description) == (PDF.content, "application/pdf", "attachmentFile")
    run(transport.send_response(listed.provider_id, "refused", note="Manca il reso"))
    assert arrival.responses == [{"word": "DocumentRejected", "note": "Manca il reso"}]


def test_a_file_that_cannot_be_read_does_not_hide_the_others():
    transport, wire, _clock = trial(samples=False)
    wire.arrive(b"non una fattura")
    wire.arrive(get_renderer("ubl").render(bill()).content)
    empty, good = run(everything(transport, confirm=False))
    assert good.invoices()[0].number == "FT-1"
    with pytest.raises(ValidationError):
        empty.invoices()


# ── ciò che la rete respinge ───────────────────────────────────────────────


def ask(wire: Any, method: str, path: str, *, body: bytes | None = None, kind: str = "application/json",
        **headers: str) -> httpx.Response:
    """Una richiesta scritta a mano, con le credenziali e l'identificativo che servono."""
    async def call() -> httpx.Response:
        async with wire.http() as client:
            return await client.request(
                method, f"https://api.basware.com.simulator.invalid{path}", content=body, auth=("utente", "parola"),
                headers={"X-BW-REQUEST-ID": REQUEST_ID, **({"Content-Type": kind} if body is not None else {}),
                         **headers})
    return run(call())


def code(reply: httpx.Response) -> tuple[int, str | None]:
    return reply.status_code, reply.json()["error"].get("code")


def good() -> dict[str, Any]:
    """Un documento che la rete prende."""
    account = Payment(account=BankAccount(IBAN))
    transport = basware(simulated_wire("basware"), environment="simulator")
    file, invoice = sale(buyer=CUSTOMER, payments=[account])
    told: dict[str, Any] = json.loads(transport.preview(file, invoice))
    return {"clientToken": REQUEST_ID, **told}


def _changed(path: str, value: Any = None) -> bytes:
    """Il documento con un campo cambiato, o tolto se ``value`` manca."""
    told = good()
    *parents, last = path.split(".")
    place: Any = told
    for name in parents:
        place = place[int(name) if name.isdigit() else name]
    if value is None:
        del place[last]
    else:
        place[last] = value
    return json.dumps(told).encode()


@pytest.mark.parametrize("body, expected", [
    (lambda: _changed("clientToken"), "Error.004.0002"), (lambda: _changed("documentType"), "Error.004.0002"),
    (lambda: _changed("documentType", "Order"), "Error.004.0002"),
    (lambda: _changed("processingPreference.sendTo"), "Error.004.0002"),
    (lambda: _changed("processingPreference.printingPreference", "Always"), "Error.004.0002"),
    (lambda: _changed("data.issueDate", "26/12/2026"), "Error.004.0002"),
    (lambda: _changed("data.issueDate", "2026-02-30"), "Error.004.0002"),
    (lambda: _changed("data.externalDocumentIdentifier"), "Error.004.0002"),
    (lambda: _changed("data.accountingSupplierParty.partyName"), "Error.004.0002"),
    (lambda: _changed("data.legalMonetaryTotal.payableAmount.amount", "122.00"), "Error.004.0002"),
    (lambda: _changed("data.legalMonetaryTotal.payableAmount.amount", 1), "Error.004.0002"),
    (lambda: _changed("data.taxTotal.amount", 1), "Error.004.0002"),
    (lambda: _changed("data.documentLines.0.lineExtension.amount", 1), "Error.004.0002"),
    (lambda: _changed("data.documentLines.0.lineExtension.currencyId", "USD"), "Error.004.0002"),
    (lambda: _changed("data.documentLines.0.vat", 22), "Error.004.0002"),
    (lambda: _changed("data.note", " "), "Error.004.0002"),
    (lambda: _changed("fileRefs", [{"refId": FILE_ID}]), "Error.004.0002"),
    (lambda: _changed("processingPreference.sendTo.id", "0088"), "Error.004.0013"),
    (lambda: _changed("data.accountingSupplierParty.partyIdentifications.0.id", "01234567897"), "Error.004.0013"),
    (lambda: _changed("data.accountingSupplierParty.partyIdentifications"), "Error.004.0013"),
    (lambda: _changed("data.accountingCustomerParty.endpoint", {"id": "x", "schemeId": "GLN"}), "Error.004.0013"),
    (lambda: _changed("data.accountingCustomerParty.endpoint", {"id": "1234567-8", "schemeId": "FI:ORGNR"}),
     "Error.004.0013"),
    (lambda: _changed("data.paymentMeans.financialAccounts.0.ids.0.id", IBAN[:-1] + "7"), "Error.004.0014"),
    (lambda: b"<Invoice/>", "Error.004.0004"), (lambda: b'{"a": NaN}', "Error.004.0004"),
    (lambda: b"\xff", "Error.004.0004"), (lambda: b"[]", "Error.004.0002")])
def test_an_invoice_is_refused_with_its_code(body, expected):
    wire = simulated_wire("basware")
    assert code(ask(wire, "POST", f"/v3/invoices/{BUM_ID}", body=body())) == (400, expected)
    assert not wire.documents


def test_the_good_one_is_taken_and_given_back():
    wire, told = simulated_wire("basware"), good()
    reply = ask(wire, "POST", f"/v3/invoices/{BUM_ID}?action=startDelivery", body=json.dumps(told).encode())
    assert (reply.status_code, reply.content) == (201, b"")
    back = ask(wire, "GET", f"/v3/invoices/{BUM_ID}").json()
    assert (back["bumId"], back["documentType"], back["data"]) == (BUM_ID, "Invoice", told["data"])
    # Lo stesso gettone è lo stesso invio; con un altro, l'identificativo è già usato.
    assert ask(wire, "POST", f"/v3/invoices/{BUM_ID}", body=json.dumps(told).encode()).status_code == 201
    other = {**told, "clientToken": BUM_ID}
    assert code(ask(wire, "POST", f"/v3/invoices/{BUM_ID}", body=json.dumps(other).encode())) == (409, "Error.003.0038")
    assert len(wire.documents) == 1


def test_an_identifier_has_its_form():
    wire = simulated_wire("basware")
    for wrong in ("FT-1", BUM_ID.upper(), BUM_ID.replace("-51b8", "-61b8")):
        assert code(ask(wire, "POST", f"/v3/invoices/{wrong}", body=json.dumps(good()).encode())) == (
            400, "Error.004.0003")
    for header in ("", "FT-1"):
        assert code(ask(wire, "GET", "/v2/notifications?page=1&pageSize=10", **{"X-BW-REQUEST-ID": header})) == (
            400, "Error.004.0004")
    assert code(ask(wire, "GET", f"/v3/invoices/{BUM_ID}")) == (404, "Error.003.0001")
    # Le note di credito della versione 2 hanno un indirizzo loro, che la 3 non ha più.
    assert ask(wire, "GET", f"/v2/invoices/{BUM_ID}").status_code == 404


@pytest.mark.parametrize("query", ["", "?page=1", "?pageSize=10", "?page=0&pageSize=10", "?page=1&pageSize=5001",
                                   "?page=1&pageSize=0", "?page=x&pageSize=10"])
def test_the_queue_wants_both_its_numbers(query):
    assert code(ask(simulated_wire("basware"), "GET", f"/v2/notifications{query}")) == (400, "Error.004.0002")


def test_the_queue_goes_by_pages_and_kind():
    wire = simulated_wire("basware", samples=False)
    for number in range(3):
        wire.arrive(get_renderer("ubl").render(bill(number=f"FT-{number}")).content)
    wire.arrive(get_renderer("ubl").render(bill(**CREDIT)).content)

    def page(number: int, **more: str) -> dict[str, Any]:
        rest = "".join(f"&{name}={value}" for name, value in more.items())
        told: dict[str, Any] = ask(wire, "GET", f"/v2/notifications?page={number}&pageSize=2{rest}").json()
        return told

    first, second = page(1), page(2)
    assert (first["hasMoreItems"], second["hasMoreItems"]) == (True, False)
    assert len({one["acknowledgementId"] for one in first["notifications"] + second["notifications"]}) == 4
    assert [one["resourceType"] for one in page(1, documentType="CreditNode")["notifications"]] == ["CreditNode"]


def _upload(request: dict[str, Any] | None, name: str = "ore.pdf", *, kind: str = "multipart/mixed") -> dict[str, Any]:
    told = "" if request is None else (
        f'--b\r\nContent-Disposition: attachment; name="request"\r\nContent-Type: application/json\r\n\r\n'
        f"{json.dumps(request)}\r\n")
    body = (f'{told}--b\r\nContent-Disposition: attachment; name="file"; filename="{name}"\r\n'
            "Content-Type: application/pdf\r\n\r\n%PDF-1.7\r\n--b--\r\n")
    return {"body": body.encode(), "kind": f"{kind}; boundary=b"}


_FILE = {"bumId": BUM_ID, "fileType": "imageFile"}


@pytest.mark.parametrize("upload, expected", [
    (_upload(None), (400, "Error.004.0004")), (_upload(_FILE, kind="multipart/form-data"), (415, "Error.004.0004")),
    (_upload({"bumId": BUM_ID}), (400, "Error.004.0002")),
    (_upload({**_FILE, "bumId": "FT-1"}), (400, "Error.004.0003")),
    (_upload({**_FILE, "fileType": "pdf"}), (400, "Error.003.0020")),
    (_upload(_FILE, "ore.p7m"), (400, "Error.004.0005")), (_upload(_FILE, "attività.pdf"), (400, "Error.004.0004"))])
def test_a_file_is_refused_with_its_code(upload, expected):
    assert code(ask(simulated_wire("basware"), "POST", "/v2/files", **upload)) == expected


def test_a_file_belongs_to_its_document():
    wire, told = simulated_wire("basware"), good()
    key = ask(wire, "POST", "/v2/files", **_upload(_FILE)).json()["fileId"]
    back = ask(wire, "GET", f"/v2/files/{key}")
    assert (back.content, back.headers["x-bw-bum-id"], back.headers["x-bw-file-type"]) == (
        b"%PDF-1.7", BUM_ID, "imageFile")
    told["fileRefs"] = [{"refId": key}]
    other = BUM_ID.replace("7de9", "8de9")
    assert code(ask(wire, "POST", f"/v3/invoices/{other}", body=json.dumps(told).encode())) == (400, "Error.004.0002")
    assert ask(wire, "POST", f"/v3/invoices/{BUM_ID}", body=json.dumps(told).encode()).status_code == 201
    assert ask(wire, "GET", f"/v3/invoices/{BUM_ID}").json()["fileRefs"] == [{"refId": key, "fileType": "imageFile"}]


def test_who_receives_can_only_approve_or_refuse():
    wire = simulated_wire("basware")
    bum_id = wire.arrivals[0].key.partition("/")[0]
    answer = {"resourceId": bum_id, "notificationType": "BusinessDocument", "resourceType": "Invoice",
              "responseType": "BCN:responsecode-v1", "responseCode": "BusinessAccept", "actionType": "BCN:actioncode-v1",
              "actionCode": "DocumentAccepted", "notificationCreated": "1334578485000", "description": "Ok"}
    assert ask(wire, "POST", "/v2/notifications", body=json.dumps(answer).encode()).status_code == 201
    for wrong, expected in (({"actionCode": "Paid"}, "Error.004.0002"), ({"notificationCreated": "2026"},
                            "Error.004.0002"), ({"resourceType": "CreditNode"}, "Error.004.0002"),
                            ({"description": ""}, "Error.004.0002")):
        assert code(ask(wire, "POST", "/v2/notifications", body=json.dumps({**answer, **wrong}).encode())) == (
            400, expected)
    unknown = deepcopy(answer) | {"resourceId": BUM_ID}
    assert code(ask(wire, "POST", "/v2/notifications", body=json.dumps(unknown).encode())) == (404, "Error.003.0001")


def test_what_the_simulator_refuses_reaches_who_sends():
    """L'adattatore dice il codice della rete: qui un IBAN che ha la forma giusta e il controllo sbagliato."""
    transport, _wire, _clock = trial()
    with pytest.raises(DocumentRejected, match=r"Error\.004\.0014") as error:
        run(transport.transmit(*sale(payments=[Payment(account=BankAccount(IBAN[:-1] + "7"))])))
    assert IBAN[:-1] not in str(error.value)
