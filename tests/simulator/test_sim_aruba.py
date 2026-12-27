"""Aruba simulata: ciò che la sua documentazione dice, visto dall'adattatore vero."""
from __future__ import annotations

import base64
import json
import re

import pytest
from sim_tools import START, adapter, run, sale_for, send, simulated

from einvoice import get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.mock import MockClock
from einvoice.simulator import is_simulated_id
from einvoice.simulator.model import SimRequest
from einvoice.simulator.services.aruba import ARUBA_TRANSMITTER
from einvoice.transport._tokens import forget_tokens
from einvoice.transport.aruba import ArubaTransport

ARUBA = "aruba"
HOST = "https://ws.fatturazioneelettronica.aruba.it"


def _calls(wire):
    return [e.operation for e in wire.log]


def _post(wire, path, body, token):
    """Una richiesta scritta a mano: ciò che l'adattatore non manderebbe mai."""
    return wire.provider.handle(SimRequest.build(
        "POST", HOST + path, {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json.dumps(body).encode()))


def _token(wire):
    answer = wire.provider.handle(SimRequest.build(
        "POST", "https://auth.fatturazioneelettronica.aruba.it/auth/signin",
        {"Content-Type": "application/x-www-form-urlencoded"}, b"grant_type=password&username=u&password=p"))
    return answer.json()["access_token"]


# ── l'accesso ──────────────────────────────────────────────────────────────


def test_a_token_lasts_half_an_hour_and_is_renewed():
    transport, wire = simulated(ARUBA, clock=MockClock(START))
    send(transport, ARUBA, number="1")
    wire.advance(minutes=29)
    send(transport, ARUBA, number="2")
    wire.advance(minutes=2)
    send(transport, ARUBA, number="3")
    assert _calls(wire) == ["auth", "send", "send", "send", "refresh", "send"], "il 401 non è un invio perso"
    assert [e.status for e in wire.log] == [200, 200, 200, 401, 200, 200] and len(wire.documents) == 3
    wire.advance(minutes=61)
    send(transport, ARUBA, number="4")
    assert _calls(wire)[6:] == ["send", "refresh", "auth", "send"], "dopo un'ora serve un accesso intero"


def test_a_token_that_a_scenario_expired_stays_expired():
    _transport, wire = simulated(ARUBA, "expired_token")
    token = _token(wire)
    assert [_post(wire, "/services/invoice/upload", {}, token).status for _ in range(2)] == [401, 401]
    assert _post(wire, "/services/invoice/upload", {}, _token(wire)).status == 200


def test_two_transports_share_one_sign_in():
    """Aruba ne ammette uno al minuto per indirizzo IP (§3)."""
    _transport, wire = simulated(ARUBA, provider_limits=True, clock=MockClock(START))
    for number in "123":
        send(adapter(ARUBA, wire=wire), ARUBA, number=number)
    assert _calls(wire).count("auth") == 1
    forget_tokens()
    with pytest.raises(RateLimited) as caught:
        send(adapter(ARUBA, wire=wire), ARUBA, number="4")
    assert caught.value.retry_after == 60, "Aruba non lo dice nella risposta: lo sa l'adattatore"


def test_the_documented_quota_of_uploads():
    transport, wire = simulated(ARUBA, provider_limits=True, clock=MockClock(START))
    for number in range(30):
        send(transport, ARUBA, number=str(number + 1))
    with pytest.raises(RateLimited):
        send(transport, ARUBA, number="31")
    wire.advance(minutes=1)
    assert send(transport, ARUBA, number="31").status == "submitted"


def test_an_expired_account_signs_in_and_cannot_send():
    transport, wire = simulated(ARUBA, "forbidden@access")
    report = run(transport.check())
    assert report.access == "refused" and "scaduta" in report.access_error and _calls(wire) == ["auth", "access"]


# ── i controlli sincroni ───────────────────────────────────────────────────


@pytest.mark.parametrize(("code", "error"), [
    ("0001", ProviderError), ("0012", CredentialsRejected), ("0092", DocumentRejected),
    ("0093", CredentialsRejected), ("0095", ProviderUnreachable), ("0097", ProviderError)])
def test_a_code_of_four_figures_is_of_aruba_and_comes_at_once(code, error):
    transport, wire = simulated(ARUBA, f"rejected:{code}")
    with pytest.raises(error, match=code) as caught:
        send(transport, ARUBA)
    assert type(caught.value) is error and wire.documents == []


def test_a_code_of_five_figures_is_of_sdi_and_comes_with_the_status():
    transport, wire = simulated(ARUBA, "rejected:00404")
    result = send(transport, ARUBA)
    status = run(transport.fetch_status(result.provider_id))
    assert (result.status, status.status, status.sdi_status) == ("submitted", "rejected", "Scartata")
    assert wire.documents[0].submission.blocking[0].code == "00404"


def test_the_same_file_twice_is_the_same_invoice():
    transport, wire = simulated(ARUBA)
    first, second = send(transport, ARUBA), send(transport, ARUBA)
    assert first.provider_id == second.provider_id and len(wire.documents) == 1
    answers = [json.loads(e.response_body)["errorCode"] for e in wire.log.of("send")]
    assert answers == ["0000", "0034"], "la seconda volta Aruba l'aveva già"


def test_the_scenario_duplicate_has_a_first_invoice_to_find():
    transport, wire = simulated(ARUBA, "duplicate")
    result = send(transport, ARUBA)
    assert result.provider_id == wire.documents[0].key and result.status == "submitted"


def test_what_the_adapter_would_never_send_is_refused_too():
    """Il server locale lo usa anche chi non ha questo adattatore."""
    _transport, wire = simulated(ARUBA)
    token, invoice = _token(wire), sale_for(ARUBA)[1]
    ours = get_renderer("fatturapa").render(invoice).content  # il trasmittente è il cedente
    good = sale_for(ARUBA)[0].content

    def code(content):
        return _post(wire, "/services/invoice/upload", {"dataFile": content}, token).json()["errorCode"]

    assert code(base64.b64encode(ours).decode()) == "0094"
    assert code("non è base64!") == code(None) == "0098"
    assert code(base64.b64encode(good + b" " * 5_000_000).decode()) == "0033"
    assert wire.documents == []
    assert code(base64.b64encode(good).decode()) == "0000"
    assert _post(wire, "/services/invoice/upload", {}, "inventato").status == 401
    assert ArubaTransport.transmitter[1] == ARUBA_TRANSMITTER


# ── lo stato, la ricerca, le notifiche ─────────────────────────────────────


@pytest.mark.parametrize(("scenario", "public", "word", "status", "kinds"), [
    ("auto", False, "Consegnata", "delivered", ["T0", "RC"]),
    ("not_delivered", False, "Non consegnata", "not_delivered", ["T0", "MC"]),
    ("accepted", True, "Accettata", "accepted", ["T0", "RC", "NE+"]),
    ("refused", True, "Rifiutata", "rejected", ["T0", "RC", "NE-"]),
    ("deadline_passed", True, "Decorrenza termini", "accepted", ["T0", "RC", "DT"]),
    ("stuck", False, "Presa in carico", "pending", ["T0"]),
])
def test_every_state_has_the_words_of_aruba(scenario, public, word, status, kinds):
    transport, wire = simulated(ARUBA, scenario)
    result = send(transport, ARUBA, public=public)
    read = run(transport.fetch_status(result.provider_id))
    assert (read.sdi_status, read.status) == (word, status)
    hooks = wire.webhooks()
    assert [hook.kind for hook in hooks][:len(kinds)] == kinds
    told = [transport.parse_notification(hook.payload) for hook in hooks]
    assert told[0] is None, "«Inviata» non è un esito"
    if len(kinds) > 1:
        assert told[-1].sdi_id == wire.documents[0].network_id
        assert told[-1].target_state().value == {"pending": "sent"}.get(status, status)


def test_a_lost_upload_is_found_on_the_second_page():
    """La ricerca è a pagine: la fattura da ritrovare non è sempre nella prima."""
    transport, wire = simulated(ARUBA)
    for number in range(104):
        send(transport, ARUBA, number=str(number + 1))
    found = run(transport.recover(*sale_for(ARUBA, number="103")))
    assert found.result.provider_id == wire.documents[102].key
    assert _calls(wire)[-2:] == ["lookup", "lookup"]


def test_the_notification_simulator_of_the_demo():
    """§14.2: si chiede una notifica su un file già caricato."""
    transport, wire = simulated(ARUBA)
    result = send(transport, ARUBA)
    answer = run(transport.simulate_sdi_notification(result.provider_id, "NS"))
    assert answer["notificationType"] == "NS"
    assert run(transport.fetch_status(result.provider_id)).status == "rejected"
    assert [hook.kind for hook in wire.webhooks()] == ["T0", "NS"]


def test_the_name_given_by_aruba_is_recognisable_and_hides_the_vat_number():
    transport, wire = simulated(ARUBA)
    result = send(transport, ARUBA)
    vat = sale_for(ARUBA)[1].seller.normalized_vat()
    assert is_simulated_id(result.provider_id) and vat not in result.provider_id
    assert re.fullmatch(r"IT0{11}_SIM[0-9A-Z]{25}\.xml\.p7m", result.provider_id)
    receipt = wire.webhooks()[-1].payload
    assert result.provider_id.encode() in base64.b64decode(receipt["notifyXmlBase64"]), "la ricevuta cita il file"
