"""Ciò che nessuna pagina descrive: un corpo rotto, un campo di un altro tipo, un
messaggio che non si legge. L'errore resta uno del pacchetto e dice la verità
sull'invio.

Il giro completo, canale per canale, è in ``tests/simulator/test_sim_odd_answers.py``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import smtplib
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import httpx
import pytest

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    WebhookRejected,
)
from einvoice.transport import SubmissionResult, Transport, TransportConfig, _pec_session, get_transport
from einvoice.transport._fields import identifier
from einvoice.transport._http import request_json
from einvoice.transport.webhooks import VerifiedWebhook, verify_webhook
from mail_tools import MailWire, mailbox_transport, sdi_message
from test_ksef_schema import invoice as polish_invoice
from test_ksef_transport import FakeKsef, _transport
from test_ksef_transport import _rendered as polish_file
from test_sdi_pec import _receipt
from wire_tools import ScriptedWire, ok, sale

KEY = "chiave-molto-segreta"
DEEP = b"[" * 100_000
TEST, LIVE = "https://prova.fornitore.example/v1", "https://api.fornitore.example/v1"


# ── il corpo ───────────────────────────────────────────────────────────────


def test_a_body_nested_beyond_measure_is_text_like_any_other():
    answer = asyncio.run(request_json("GET", f"{TEST}/x", wire=ScriptedWire(httpx.Response(200, content=DEEP))))
    assert list(answer) == ["_raw_text"]


@pytest.mark.parametrize("before", [290, 590, 990])
def test_a_secret_cut_in_half_does_not_stay_in_the_error(before):
    """Il corpo si accorcia: di una chiave a cavallo del taglio restava l'inizio."""
    wire = ScriptedWire(httpx.Response(422, text="x" * before + KEY + "x" * 2000))
    with pytest.raises(DocumentRejected) as caught:
        asyncio.run(request_json("POST", f"{TEST}/x", headers={"X-Api-Key": KEY}, json={}, wire=wire))
    assert KEY[:6] not in f"{caught.value} {caught.value.raw}"


def test_a_secret_cut_in_half_does_not_stay_in_a_redirect():
    where = f"{LIVE}/" + "x" * (195 - len(LIVE)) + KEY
    with pytest.raises(ProviderError) as caught:
        asyncio.run(request_json("GET", f"{TEST}/x", headers={"X-Api-Key": KEY},
                                 wire=ScriptedWire(httpx.Response(302, headers={"Location": where}))))
    assert KEY[:3] not in f"{caught.value} {caught.value.raw}"


@pytest.mark.parametrize("body", [{"error": 5}, {"error": {}}, {"error": [1]}, {"error": {"message": None}}, [1]])
def test_an_error_in_another_shape_keeps_its_kind_and_its_text(body):
    transport = get_transport("fattureincloud", TransportConfig(
        name="fattureincloud", api_key=KEY, company_id="7", environment="production",
        wire=ScriptedWire(ok(body, status=401))))
    with pytest.raises(CredentialsRejected) as caught:
        asyncio.run(transport.fetch_status("42"))
    assert str(caught.value).endswith(json.dumps(body, separators=(",", ":")))


@pytest.mark.parametrize("value, found", [
    ("a", "a"), (7, "7"), (0, "0"), ("", None), (None, None), (True, None), ({}, None), ([1], None), (1.5, None)])
def test_what_can_be_an_identifier(value, found):
    assert identifier(value) == found


# ── un adattatore che inciampa ─────────────────────────────────────────────


class OwnRefusal(ValueError):
    """Un'eccezione scritta da chi ha fatto l'adattatore."""


class Clumsy(Transport):
    """Legge le risposte senza guardare che cosa sono."""

    name = "goffo"

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        self.base = self.route(self.config.base_url, live=LIVE, test=TEST)

    async def transmit(self, rendered, invoice):
        answer = await self.request_json("POST", f"{self.base}/invoices", json={"n": len(rendered.content)})
        if answer.get("refused"):
            raise OwnRefusal("no")
        number = int(answer["document"]["id"])
        return SubmissionResult(transport=self.name, status="submitted", provider_id=str(number))

    async def fetch_status(self, provider_id):
        return (await self.request_json("GET", f"{self.base}/invoices/{provider_id}"))["document"]["status"]

    async def sign_in(self):
        return (await self.request_json("POST", f"{self.base}/login", json={}, access=True))["token"]

    def label(self):
        return "sincrono"


def _clumsy(*replies: httpx.Response) -> Clumsy:
    return Clumsy(TransportConfig(name="goffo", environment="sandbox", wire=ScriptedWire(*replies)))


@pytest.mark.parametrize("body", [{}, {"document": None}, {"document": 5}, [1]])
def test_a_stumble_after_the_document_left_is_an_unknown_outcome(body):
    with pytest.raises(OutcomeUnknown, match="recover") as caught:
        asyncio.run(_clumsy(ok(body)).transmit(*sale()))
    assert isinstance(caught.value.__cause__, KeyError | TypeError)


def test_a_stumble_after_an_inner_call_counts_what_that_one_sent():
    class Outer(Clumsy):
        async def transmit(self, rendered, invoice):
            sent = await super().transmit(rendered, invoice)
            return sent.raw["receipt"]

    own = Outer(TransportConfig(name="goffo", environment="sandbox",
                                wire=ScriptedWire(ok({"document": {"id": "7"}}))))
    with pytest.raises(OutcomeUnknown):
        asyncio.run(own.transmit(*sale()))


def test_a_stumble_while_reading_is_a_provider_error():
    for call in (_clumsy(ok({})).fetch_status("7"), _clumsy(ok({})).sign_in()):
        with pytest.raises(ProviderError) as caught:
            asyncio.run(call)
        assert not isinstance(caught.value, OutcomeUnknown)


def test_the_error_does_not_repeat_what_the_provider_wrote():
    with pytest.raises(OutcomeUnknown) as caught:
        asyncio.run(_clumsy(ok({"document": {"id": "Mario Rossi"}})).transmit(*sale()))
    assert "Mario" in str(caught.value.__cause__) and "Mario" not in str(caught.value)


def test_a_mistake_of_the_caller_stays_what_it_is():
    with pytest.raises(AttributeError):
        asyncio.run(_clumsy().transmit(None, None))


def test_an_exception_of_the_adapter_passes_as_it_is():
    with pytest.raises(OwnRefusal):
        asyncio.run(_clumsy(ok({"refused": True})).transmit(*sale()))


def test_a_result_that_cannot_be_rewritten_is_returned_as_it_is():
    class Frozen(NamedTuple):
        provider_id: str
        environment: str | None = None

    class Own(Clumsy):
        async def transmit(self, rendered, invoice):
            await super().transmit(rendered, invoice)
            return Frozen("7")

    own = Own(TransportConfig(name="goffo", environment="sandbox", wire=ScriptedWire(ok({"document": {"id": "7"}}))))
    assert asyncio.run(own.transmit(*sale())) == Frozen("7")


def test_a_method_that_does_not_wait_stays_so():
    assert _clumsy().label() == "sincrono"


def test_two_calls_at_the_same_time_are_not_mixed_up():
    """L'errore di chi chiama non diventa un esito sconosciuto perché intanto
    un'altra fattura è partita."""
    async def both() -> list:
        left = asyncio.Event()

        class Together(Clumsy):
            async def transmit(self, rendered, invoice):
                if rendered is None:
                    await left.wait()
                    raise TypeError("manca il documento")
                sent = await super().transmit(rendered, invoice)
                left.set()
                return sent

        own = Together(TransportConfig(name="goffo", environment="sandbox",
                                       wire=ScriptedWire(ok({"document": {"id": "7"}}))))
        return await asyncio.gather(own.transmit(None, None), own.transmit(*sale()), return_exceptions=True)

    mistake, sent = asyncio.run(both())
    assert type(mistake) is TypeError and sent.provider_id == "7"


# ── le ricerche ────────────────────────────────────────────────────────────


def _aruba(*pages: dict) -> Transport:
    wire = ScriptedWire(*map(ok, pages), routes={"POST /auth/signin": ok({"access_token": "t", "expires_in": 1800})})
    return get_transport("aruba", TransportConfig(name="aruba", username="u", password="p", environment="sandbox",
                                                  wire=wire))


def test_a_search_that_does_not_reach_the_end_does_not_say_that_the_invoice_is_missing():
    page = {"content": [{"filename": "IT_1.xml", "invoices": [{"number": "altra"}]}], "last": False}
    found = asyncio.run(_aruba(*[page] * 10).recover(*sale()))
    assert (found.state, found.safe_to_resend) == ("unknown", True) and "1000" in found.message


def test_an_empty_page_says_that_the_invoice_is_missing():
    assert asyncio.run(_aruba({"content": [], "last": True}).recover(*sale())).state == "not_received"


@pytest.mark.parametrize("answer", [{}, {"content": None}, {"content": "x"}, {"content": [1]}, {"content": [{}]}])
def test_an_answer_without_the_list_says_nothing(answer):
    with pytest.raises(ProviderError, match="Riprovare prima di ritrasmettere"):
        asyncio.run(_aruba(answer).recover(*sale()))


# ── le notifiche ───────────────────────────────────────────────────────────


def test_a_notification_nested_beyond_measure_is_refused():
    with pytest.raises(WebhookRejected):
        VerifiedWebhook(DEEP).json()
    head = base64.urlsafe_b64encode(DEEP).decode().rstrip("=")
    with pytest.raises(WebhookRejected, match="non si legge"):
        verify_webhook("fattureincloud", body=b"{}", headers={"Authorization": f"Bearer {head}.{head}.AAAA"},
                       audience="https://io.example/webhook")


@pytest.mark.parametrize("provider, header", [("b2brouter", "X-B2Brouter-Signature"), ("billit", "Billit-Signature")])
def test_a_signature_that_is_not_even_text_is_a_wrong_signature(provider, header):
    now = int(datetime.now(UTC).timestamp())
    with pytest.raises(WebhookRejected):
        verify_webhook(provider, body=b"{}", headers={header: f"t={now},s=\udcff,v1=\udcff"}, secret="x")


# ── la casella PEC ─────────────────────────────────────────────────────────

BROKEN = {
    "una parola codificata vuota": b"From: =?utf-8?q??=\r\n\r\nx",
    "un a capo dentro l'indirizzo": b"From: =?utf-8?q?=0A?=\r\n\r\nx",
    "un dominio a metà": b"From: a@[\r\n\r\nx",
    "parentesi senza fine": b"From: " + b"(" * 3000 + b"\r\n\r\nx",
    "parti una dentro l'altra": b"".join(
        b"Content-Type: multipart/mixed; boundary=B%d\r\n\r\n--B%d\r\n" % (n, n) for n in range(1500)),
    "una codifica che non è di un testo": (
        b"From: sdi07@pec.fatturapa.it\r\nContent-Type: application/xml\r\n"
        b"Content-Disposition: attachment; filename*=punycode''IT01234567890_00001_RC_001.xml\r\n\r\nx"),
}


@pytest.mark.parametrize("message", BROKEN.values(), ids=BROKEN)
def test_a_message_that_cannot_be_read_does_not_hide_the_others(message):
    """Chiunque può scrivere a una casella: le ricevute di SdI si leggono lo stesso."""
    receipt = _receipt("RC")
    wire = MailWire(mailbox={1: message, 2: sdi_message([(receipt.name, receipt.content)])})
    read = asyncio.run(mailbox_transport(wire).read_mailbox())
    assert [r.uid for r in read.receipts] == [2] and read.last_uid == 2


def test_a_message_that_cannot_be_read_is_told(monkeypatch):
    collect = _pec_session.collect

    def stumbling(message, uid, out, at):
        if uid == 1:
            raise IndexError("list index out of range")
        collect(message, uid, out, at)

    monkeypatch.setattr(_pec_session, "collect", stumbling)
    read = asyncio.run(mailbox_transport(MailWire(mailbox={1: b"x", 2: b"x"})).read_mailbox())
    assert read.problems == ["UID 1: messaggio non leggibile (IndexError): ignorato"]


@pytest.mark.parametrize("verb, unknown", [("mail", False), ("quit", True)])
def test_a_stumble_of_the_mail_library_knows_whether_the_message_left(verb, unknown, monkeypatch):
    def broken(self, *args):
        raise AttributeError(verb)

    monkeypatch.setattr(smtplib.SMTP, verb, broken)
    with pytest.raises(ProviderError) as caught:
        asyncio.run(mailbox_transport(MailWire()).transmit(*sale()))
    assert isinstance(caught.value, OutcomeUnknown) is unknown


# ── i certificati di KSeF ──────────────────────────────────────────────────


def _ksef(server) -> tuple[Transport, tuple]:
    return _transport(server), (polish_file(), polish_invoice())


class RotatingKsef(FakeKsef):
    """Aggiunge all'elenco voci che non si leggono e, la prima volta, dà quelle
    buone già scadute."""

    def __init__(self):
        super().__init__()
        self.expired = True

    def __call__(self, request):
        answer = super().__call__(request)
        if not request.url.path.endswith("/public-key-certificates"):
            return answer
        listed = answer.json()
        if self.expired:
            for entry in listed:
                entry["validTo"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        self.expired = False
        newer = {"validFrom": datetime.now(UTC).isoformat(), "usage": ["KsefTokenEncryption", "SymmetricKeyEncryption"]}
        return httpx.Response(200, json=[1, None, {}, {**newer, "certificate": "AAAA"}, {**newer}, *listed])


def test_the_certificates_of_the_ministry_are_asked_again_when_none_is_in_force():
    transport, sending = _ksef(RotatingKsef())
    with pytest.raises(ProviderError, match="nessun certificato"):
        asyncio.run(transport.transmit(*sending))
    assert asyncio.run(transport.transmit(*sending)).status == "submitted"


def test_recover_starts_from_a_result_as_well_as_from_an_error():
    """In un risultato la sessione è la risposta di KSeF, in un errore il suo
    riferimento."""
    server, seen = FakeKsef(), []

    def answering(request):
        if request.method == "GET" and request.url.path.endswith("/invoices"):
            seen.append(request.url.path)
            return httpx.Response(200, json={"invoices": []})
        return server(request)

    transport, (rendered, invoice) = _ksef(answering)
    sent = asyncio.run(transport.transmit(rendered, invoice))
    reference = sent.raw["session"]["referenceNumber"]
    for raw in (sent.raw, {"session": reference}):
        assert asyncio.run(transport.recover(rendered, invoice, raw=raw)).state == "not_received"
    assert seen == [f"/v2/sessions/{reference}/invoices"] * 2
