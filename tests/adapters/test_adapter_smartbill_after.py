"""SmartBill quando qualcosa non va, e dopo l'emissione: contro https://api.smartbill.ro/, letta il 2026-12-26.

Gli errori, le risposte perse, l'annullamento, il PDF, gli ambienti e il simulatore. La richiesta che emette la
fattura è in ``test_adapter_smartbill.py``.
"""
from __future__ import annotations

import base64
from typing import Any

import httpx
import pytest
from test_adapter_smartbill import (
    _EMPTY,
    CIF,
    ISSUE,
    KEYS,
    LIVE,
    NO_INVOICE,
    PDF,
    READ,
    WRITTEN,
    _error,
    _issued,
    _series,
    _smartbill,
    _total,
    dated,
    run,
    sent,
    storno,
)

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from einvoice.simulator import simulator_of
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from wire_tools import ScriptedWire, lost, ok

# ── gli errori ─────────────────────────────────────────────────────────────


def test_an_error_text_is_a_refusal_even_with_a_200():
    """«errorText» scritto vuol dire che la fattura non c'è, qualunque sia il codice HTTP."""
    text = "Seria nu a fost gasita! Folositi o serie creata in contul de cloud."
    for status in (200, 400):
        transport, _ = _smartbill(_series(), _error(text, status))
        with pytest.raises(DocumentRejected, match="Seria nu a fost gasita"):
            run(transport.transmit(*dated()))


def test_an_error_text_in_html_is_read_up_to_the_markup():
    transport, _ = _smartbill(_series(), _error("Stoc insuficient!<br><table><tr><td>Produs 1</td></tr></table>"))
    with pytest.raises(DocumentRejected, match="Stoc insuficient!") as refused:
        run(transport.transmit(*dated()))
    assert "<" not in str(refused.value)


def test_a_field_it_does_not_know_is_told():
    answer = ok({"status": 400, "type": "invalid_request_error", "instance": "/SBORO/api/invoice/v2", "errors": [{
        "code": "json_mapping_error", "message": "Unrecognized property: zzz.", "param": "zzz",
        "docUrl": "https://api.smartbill.ro/#v3-error-invalid_request_error"}]}, 400)
    transport, _ = _smartbill(_series(), answer, extra={"extra_fields": {"zzz": 1}})
    with pytest.raises(DocumentRejected, match="Unrecognized property: zzz"):
        run(transport.transmit(*dated()))


def test_a_wrong_login_is_told_and_no_secret_is():
    answer = ok({"key": "!.oresp@&", "successfully": False,
                 "errorText": "Autentificare esuata. Va rugam verificati datele si incercati din nou.",
                 "errorCode": "0", "message": "", "operationExecuted": False, "cooldown": 0, "needsConsent": False}, 401)
    transport, _ = _smartbill(answer)
    with pytest.raises(CredentialsRejected, match="Autentificare esuata") as refused:
        run(transport.check_access())
    told = f"{refused.value} {refused.value.raw}"
    assert not any(secret in told for secret in ("001|gettone", base64.b64encode(b"nume@example.com:001|gettone").decode()))


def test_the_block_of_ten_minutes_is_told_and_nobody_insists(no_waiting):
    """«La depasire, accesul este blocat timp de 10 minute»."""
    transport, wire = _smartbill(httpx.Response(429))
    with pytest.raises(RateLimited) as slowed:
        run(transport.transmit(*dated()))
    assert slowed.value.retry_after == 600 and len(wire.seen) == 1


def test_an_account_without_series_is_not_ready():
    for replies, ready in (([_series()], True), ([ok({**_EMPTY, "list": []})], False)):
        transport, wire = _smartbill(*replies)
        if ready:
            assert run(transport.check_access()) is True
        else:
            with pytest.raises(ProviderError, match="non ha una serie"):
                run(transport.check_access())
        assert sent(wire) == [READ]


# ── una risposta persa ─────────────────────────────────────────────────────


@pytest.mark.parametrize("answer", [
    lost(), httpx.Response(504), httpx.Response(200, text="<html>"), ok(dict(_EMPTY)), _error("Internal Server Error!", 500)])
def test_a_lost_answer_says_which_number_to_look_for(answer):
    transport, wire = _smartbill(_series(), answer)
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*dated()))
    assert (unknown.value.raw["series"], unknown.value.raw["number"]) == ("FCT", "0107")
    assert sent(wire) == [READ, ISSUE]


@pytest.mark.parametrize("answer", [lost(), httpx.Response(503), httpx.Response(504)])
def test_an_answer_lost_before_the_invoice_leaves_nothing_behind(answer, no_waiting):
    transport, wire = _smartbill(*[answer] * 3)
    with pytest.raises(ProviderUnreachable):
        run(transport.transmit(*dated()))
    assert set(sent(wire)) == {READ}


@pytest.mark.parametrize("raw", [{"series": "FCT", "number": "0107"}, None])
def test_recover_reads_the_series_and_the_total(raw):
    for replies, state in (
            ([_series(FCT=107)], "not_received"), ([_series(FCT=108), _total()], "received"),
            ([_series(FCT=108), _total(10)], "unknown"), ([_series(FCT=108), NO_INVOICE], "unknown")):
        transport, wire = _smartbill(*replies)
        found = run(transport.recover(*dated(), raw=raw))
        assert found.state == state and ISSUE not in sent(wire)
        if state == "received":
            assert (found.result.provider_id, found.result.transmitted) == ("FCT/0107", PDF.content)


def test_recover_does_not_guess_a_series():
    transport, _ = _smartbill(_series(ALTA=3))
    found = run(transport.recover(*dated()))
    assert found.state == "unknown" and not found.safe_to_resend


def test_resend_does_not_issue_a_second_invoice():
    """La serie è andata oltre: la fattura c'è, e il suo numero non è più il prossimo."""
    transport, wire = _smartbill(_series(FCT=108), _total())
    result = run(transport.resend(*dated(), raw={"series": "FCT", "number": "0107"}))
    assert result.provider_id == "FCT/0107" and ISSUE not in sent(wire)


# ── una fattura emessa ─────────────────────────────────────────────────────


@pytest.mark.parametrize("answer", [lost(), httpx.Response(502), httpx.Response(429), ok({"errorText": "x"})])
def test_a_pdf_that_does_not_arrive_does_not_undo_the_invoice(answer):
    """La fattura è emessa: rimandarla ne creerebbe un'altra."""
    transport, wire = _smartbill(_series(), _issued(), _total(), pdf=answer)
    result = run(transport.transmit(*dated()))
    assert (result.status, result.provider_id, result.transmitted) == ("submitted", "FCT/0107", None)
    assert "prenderlo con written_pdf" in result.message and result.raw["pdf_error"]
    assert sent(wire).count(WRITTEN) == 1


def test_an_invoice_is_cancelled():
    done = ok({**_EMPTY, "message": "Factura cu seria si numarul fac3744 a fost anulata cu succes."})
    transport, wire = _smartbill(done)
    run(transport.cancel("fac/3744"))
    assert (wire.seen[0].method, str(wire.seen[0].url)) == (
        "PUT", f"{LIVE}/invoice/cancel?cif=RO11111111&seriesname=fac&number=3744")


@pytest.mark.parametrize(("answer", "why"), [
    (_error("Factura cu seria si numarul fac9 nu a fost gasita!"), "nu a fost gasita"),
    (httpx.Response(200, text="<html><body>Mentenanta</body></html>"), "non conferma"), (ok({}), "non conferma")])
def test_a_cancel_that_does_not_happen_is_an_error(answer, why):
    transport, _ = _smartbill(answer)
    with pytest.raises(ProviderError, match=why):
        run(transport.cancel("fac/9"))


def test_the_pdf_is_read():
    transport, wire = _smartbill()
    assert run(transport.written_pdf("FCT/0107")) == PDF.content
    assert str(wire.seen[0].url) == f"{LIVE}/invoice/pdf?cif=RO11111111&seriesname=FCT&number=0107"
    assert wire.seen[0].headers["accept"] == "application/octet-stream"


@pytest.mark.parametrize("answer", [httpx.Response(502, text="<html>502 Bad Gateway</html>"), ok({"errorText": "x"})])
def test_a_pdf_that_is_not_there_is_told_once(answer):
    """Per una fattura che non c'è la pagina dà un 502: insistere non serve."""
    transport, wire = _smartbill(pdf=answer)
    with pytest.raises(ProviderError, match="PDF"):
        run(transport.written_pdf("FCT/9999"))
    assert len(wire.seen) == 1


def test_an_identifier_of_something_else_is_refused():
    transport, wire = _smartbill()
    with pytest.raises(ProviderError, match="la serie e il numero"):
        run(transport.cancel("20363"))
    assert wire.seen == []


# ── gli ambienti ───────────────────────────────────────────────────────────


def test_without_the_company_it_does_not_start():
    with pytest.raises(ProviderConfigError, match="company_id"):
        transport_for_provider("smartbill", environment="production", username="a", password="b", wire=ScriptedWire())


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_0_12_says_what_is_missing_at_the_first_call():
    wire = ScriptedWire()
    before = get_transport("hub", TransportConfig(name="smartbill", username="a", password="b", wire=wire))
    with pytest.raises(ProviderError, match="company_id"):
        run(before.transmit(*dated()))
    assert wire.seen == []


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_0_12_issues_too():
    wire = ScriptedWire(_series(), _issued(), _total(), PDF)
    transport = get_transport("hub", TransportConfig(name="smartbill", wire=wire, **KEYS))
    assert run(transport.transmit(*dated())).provider_id == "FCT/0107"


def test_the_outcome_of_anaf_is_not_invented():
    """L'API non lo dà: chiedere lo stato non fa nessuna chiamata."""
    transport, wire = _smartbill()
    told = run(transport.fetch_status("FCT/0107"))
    assert told.status == "unknown" and told.message and wire.seen == []


# ── nel simulatore ─────────────────────────────────────────────────────────


def _simulated(**extra: Any) -> Any:
    return transport_for_provider("smartbill", environment="simulator", company_id=CIF, extra=extra)


def test_a_simulated_account_numbers_like_the_real_one():
    transport = _simulated(simulated_series={"FCT": "0107"})
    first = run(transport.transmit(*dated()))
    assert (first.status, first.provider_id) == ("submitted", "FCT/0107")
    with pytest.raises(ValidationError, match="next_numbers"):
        run(transport.transmit(*dated()))
    second = run(transport.transmit(*storno()))
    assert second.provider_id == "FCT/0108" and run(transport.next_numbers()) == {"FCT": 109}
    assert [bool(document.submission.blocking) for document in simulator_of(transport).documents] == [False, False]
    with pytest.raises(DocumentRejected, match="deja stornata"):
        run(transport.transmit(*storno("FCT0109")))


def test_a_simulated_account_without_options_takes_any_number_and_says_so():
    transport = transport_for_provider("smartbill", environment="simulator")
    result = run(transport.transmit(*dated("2026/7")))
    assert result.provider_id.startswith("SIM-") and "in produzione deve essere il prossimo" in result.message
    assert run(transport.written_pdf(result.provider_id)).startswith(b"%PDF")
    run(transport.cancel(result.provider_id))


def test_the_simulator_says_when_the_company_is_another():
    transport = transport_for_provider("smartbill", environment="simulator", company_id="RO33333333")
    assert "in produzione questa fattura non parte" in run(transport.transmit(*dated())).message


@pytest.mark.parametrize(("extra", "why"), [
    ({"extra_fields": {"lingua": "EN"}}, "Unrecognized property: lingua"),
    ({"extra_fields": {"language": 7}}, "Could not map property: language"),
    ({"tax_names": {"21": "Standard"}}, "Cota tva a produsului"),
])
def test_the_simulator_refuses_what_the_page_refuses(extra, why):
    transport = _simulated(simulated_series={"FCT": 107}, **extra)
    with pytest.raises(DocumentRejected, match=why):
        run(transport.transmit(*dated()))
    assert run(transport.next_numbers()) == {"FCT": 107}


def test_the_refusal_of_anaf_does_not_reach_the_api():
    """La fattura è emessa: lo scarto si legge in SmartBill."""
    transport = transport_for_provider("smartbill", environment="simulator", scenario="rejected")
    result = run(transport.transmit(*dated()))
    (document,) = simulator_of(transport).documents
    assert result.status == "submitted" and document.rejected
