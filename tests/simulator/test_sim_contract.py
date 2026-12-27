"""Il contratto di ogni fornitore: l'adattatore che andrà in produzione, davanti
a chi accetta, rifiuta, rallenta, tace.

Ogni prova gira su tutti i preset che aprono connessioni. Le regole sono quelle
che un prodotto dà per scontate: un errore dice con la sua classe che cosa è
successo, e nessuna strada porta a due fatture per la stessa vendita.
"""
from __future__ import annotations

from contextlib import nullcontext, suppress
from dataclasses import replace

import pytest
from sim_tools import BY_HAND, PROVIDERS, adapter, reads_status, run, sale_for, send, shape_of, simulated

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.lifecycle import InvoiceState
from einvoice.simulator import is_simulated_id, simulated_providers, simulator_of
from einvoice.transport.presets import PROVIDER_PRESETS
from einvoice.verifactu import VerifactuFault

#: Chi risponde con uno stato HTTP e ``Retry-After``.
OVER_HTTP = [key for key in PROVIDERS if shape_of(key) != "pec"]
#: Chi permette di rileggere lo stato con una chiamata sua.
WITH_STATUS = [key for key in OVER_HTTP if reads_status(key)]
#: Le piattaforme che dicono com'è andata nella risposta all'invio: un rifiuto è un errore.
AT_ONCE = {key for key in PROVIDERS
           if shape_of(key) == "hub" and PROVIDER_PRESETS[key].notifications == "answer"}


#: Fattura per tutti vuole le credenziali nel percorso, e di una fattura inviata si chiede con la data
#: e il numero: senza intestazioni la richiesta dice ancora chi è, e l'identificativo non porta il segno
#: del simulatore (``tests/adapters/test_adapter_fattura_per_tutti_simulator.py``).
BY_NUMBER = {"fattura_per_tutti"}
#: Basware lascia scegliere l'identificativo a chi manda. È un UUID come in produzione, e lo stato di una fattura lo sa
#: solo il simulatore che l'ha ricevuta (``tests/adapters/test_adapter_basware_simulated.py``).
OWN_IDENTIFIER = {"basware"}
#: Chi non manda notifiche: lo stato si va a chiedere, o arriva con la risposta.
SILENT = {key for key in PROVIDERS if PROVIDER_PRESETS[key].notifications in ("polling", "answer", "none")}


def _says(key: str, *outcomes: str) -> str:
    """Il primo di questi stati che il fornitore sa raccontare. Chi elenca le sue parole
    spesso ne ha una per più esiti: «FAILED» è lo scarto e anche la mancata consegna."""
    known = set((PROVIDER_PRESETS[key].extra.get("status_map") or {}).values())
    return next((status for status in outcomes if status in known), "unknown") if known else outcomes[0]


def _arrived(key: str, status) -> bool:
    """La fattura è arrivata, per quanto questo fornitore sa dire. Fatture in Cloud si
    ferma a «inviata», Saphety a «elaborata», Pagero segnala solo ciò che non va."""
    if status.transport == "fattureincloud":
        return status.sdi_status == "sent"
    return status.status in ("accepted", "delivered") or (
        status.status == _says(key, "delivered", "accepted", "submitted"))

every_provider = pytest.mark.parametrize("key", PROVIDERS)


def _taken(wire) -> int:
    """Quante fatture risultano emesse: un doppione che la rete scarta non conta."""
    return len([document for document in wire.documents if not document.rejected])


def _sends(wire) -> int:
    return len([e for e in wire.log.of("send") if e.outcome != "not_sent"])


def test_every_preset_has_a_simulator():
    manual = {key for key, preset in PROVIDER_PRESETS.items() if preset.transport == "file"}
    assert set(PROVIDER_PRESETS) <= set(simulated_providers())
    assert set(PROVIDERS) == set(PROVIDER_PRESETS) - manual and set(BY_HAND) == manual
    assert len(PROVIDERS) >= 70
    assert set(simulated_providers().values()) == {
        "aruba", "fattureincloud", "file", "hub", "ksef", "pec", "peppol", "sdicoop", "verifactu", "zucchetti"}


# ── tutto bene ─────────────────────────────────────────────────────────────


@every_provider
def test_an_invoice_is_sent_and_its_status_read(key):
    transport = adapter(key, environment="simulator")
    wire = simulator_of(transport)
    result = send(transport, key)
    assert result.environment == "simulator" and result.status in ("submitted", "accepted")
    document, = wire.documents
    assert document.submission.blocking == [] and not document.rejected
    # Il numero di e-Factura sono dieci cifre, come uno vero: vedi ids.py.
    assert is_simulated_id(document.network_id) or document.submission.workflow.key == "efactura"

    calls = len(wire.log)
    status = run(transport.fetch_status(result.provider_id))
    assert status.environment == "simulator"
    if not reads_status(key):
        assert status.status == "unknown" and status.message
        assert len(wire.log) == calls, "nessuna chiamata a un indirizzo che non è documentato"
        return
    assert _arrived(key, status)
    if document.is_sdi:
        assert status.sdi_id in (document.network_id, None)
    if shape_of(key) != "pec" and key not in BY_NUMBER | OWN_IDENTIFIER:  # lo stato della PEC è nella casella
        assert is_simulated_id(result.provider_id)
        # Un altro processo, che non ha visto l'invio, legge lo stesso stato.
        later = adapter(key, environment="simulator")
        assert run(later.fetch_status(result.provider_id)).status == status.status


@every_provider
def test_a_refusal_by_the_network_reaches_who_sent_it(key):
    transport, wire = simulated(key, "rejected")
    if key in AT_ONCE:
        with pytest.raises(DocumentRejected) as caught:
            send(transport, key)
        assert wire.documents[0].submission.events()[-1].message in str(caught.value)
        return
    result = send(transport, key)
    document, = wire.documents
    if shape_of(key) == "verifactu":
        assert result.status == "rejected" and result.message
        return
    if key in SILENT and not reads_status(key):  # da qui l'esito non si può sapere, e l'SDK lo dice
        status = run(transport.fetch_status(result.provider_id))
        assert document.rejected and status.status == "unknown" and status.message
        return
    seen = [n for hook in wire.webhooks() if (n := transport.parse_notification(hook.payload))]
    told = _says(key, "rejected", "error", "not_delivered")
    if reads_status(key):
        assert run(transport.fetch_status(result.provider_id)).status == told
    else:
        assert seen, "senza uno stato da chiedere, la notifica è l'unica strada"
    assert document.rejected
    for notification in seen:
        assert notification.target_state() is InvoiceState(told)
        assert notification.sdi_id in (document.network_id, None)


@every_provider
def test_an_invoice_is_not_caught_in_the_refusal_of_another(key):
    """Due fatture sono due fatture, e quella scartata si corregge e riparte col suo numero."""
    transport, wire = simulated(key, ["auto", "rejected", "auto"])
    for sale in ({"number": "107/A"}, {"number": "108/A"}, {"number": "108/A", "attempt": 2}):
        with suppress(DocumentRejected) if key in AT_ONCE else nullcontext():
            send(transport, key, **sale)
    assert [document.rejected for document in wire.documents] == [False, True, False]


@every_provider
def test_what_the_provider_notifies_is_understood(key):
    transport, wire = simulated(key)
    result = send(transport, key)
    hooks = wire.webhooks()
    assert {hook.provider_id for hook in hooks} <= {result.provider_id}
    if key in SILENT:
        assert hooks == [], "il preset dice che questo fornitore non avvisa"
        return
    read = [transport.parse_notification(hook.payload) for hook in hooks]
    if shape_of(key) in ("hub", "sdicoop", "pec"):
        # Chi non ha una parola per la consegna non avvisa, o avvisa di un passo che non è un esito.
        assert (read and None not in read) or _says(key, "delivered", "accepted") == "unknown"
    assert all(n.positive for n in read if n is not None)
    assert {n.provider_id for n in read if n is not None} <= {result.provider_id}, "di quale fattura parla"


# ── le credenziali ─────────────────────────────────────────────────────────


#: Dove la credenziale è un certificato la risposta è un'altra: a SdI il TLS non
#: si chiude, l'AEAT risponde col ``Fault`` 4112.
REFUSED_AS = {"sdicoop": ProviderUnreachable, "verifactu": VerifactuFault}


@every_provider
def test_wrong_credentials_stop_before_the_invoice(key):
    transport, wire = simulated(key, "bad_credentials")
    expected = REFUSED_AS.get(shape_of(key), CredentialsRejected)
    with pytest.raises(expected) as caught:
        send(transport, key)
    assert not isinstance(caught.value, OutcomeUnknown)
    assert wire.documents == []
    assert caught.value.retryable is (expected is ProviderUnreachable)


@pytest.mark.parametrize("key", [key for key in WITH_STATUS if key not in BY_NUMBER])
def test_a_request_without_credentials_gets_nothing(key):
    """Le stesse richieste dell'adattatore, senza ciò che dice chi è."""
    transport, wire = simulated(key)
    seen, handle = [], wire.provider.handle
    wire.provider.handle = lambda request: seen.append(request) or handle(request)
    run(transport.fetch_status(send(transport, key).provider_id))
    taken = len(wire.documents)
    # KSeF dà le chiavi del ministero e una sfida a chiunque; l'accesso non ha ancora un token.
    after = [r for r, e in zip(seen, list(wire.log), strict=True) if e.operation in ("send", "status", "xml")]
    assert after
    for request in after:
        bare = replace(request, headers={"content-type": request.header("Content-Type")})
        assert handle(bare).status in (400, 401), request.path
    assert len(wire.documents) == taken


@every_provider
def test_a_missing_permission_is_not_a_network_problem(key):
    transport, wire = simulated(key, "forbidden")
    with pytest.raises(ProviderError) as caught:
        send(transport, key)
    assert not isinstance(caught.value, OutcomeUnknown) and not caught.value.retryable
    assert wire.documents == []


@every_provider
def test_the_access_can_be_tried_and_nothing_is_sent(key):
    transport, wire = simulated(key)
    report = run(transport.check())
    assert report.ready and report.sending == "simulated" and wire.documents == []
    refused, wire = simulated(key, "bad_credentials")
    # Dove una chiamata di prova non è documentata, nessuno finge di averla fatta.
    expected = {"accepted": "refused", "not_documented": "not_documented"}[report.access]
    assert run(refused.check()).access == expected and wire.documents == []


# ── il servizio che rallenta o cade ────────────────────────────────────────


@pytest.mark.parametrize("key", OVER_HTTP)
def test_too_many_requests_say_how_long_to_wait(key, no_waiting):
    transport, wire = simulated(key, "rate_limited:7")
    with pytest.raises(RateLimited) as caught:
        send(transport, key)
    assert caught.value.retry_after == 7 and caught.value.retryable
    assert wire.documents == [] and no_waiting == [], "nessuno aspetta di nascosto"
    send(transport, key)
    assert _taken(wire) == 1


@every_provider
def test_a_passing_failure_takes_nothing_and_can_be_retried(key):
    for scenario in ("server_error", "unreachable@send"):
        transport, wire = simulated(key, scenario)
        with pytest.raises(ProviderUnreachable) as caught:
            send(transport, key)
        assert caught.value.retryable and wire.documents == [], scenario
        send(transport, key)
        assert _taken(wire) == 1, scenario


# ── nessuno sa com'è andata ────────────────────────────────────────────────


def _follow(transport, key, wire):
    """Ciò che la documentazione dice di fare dopo un esito sconosciuto."""
    with pytest.raises(OutcomeUnknown) as caught:
        send(transport, key)
    assert not caught.value.retryable
    rendered, invoice = sale_for(key)
    found = run(transport.recover(rendered, invoice, raw=caught.value.raw))
    if found.result is None and found.safe_to_resend:
        rule = PROVIDER_PRESETS[key].idempotency
        # Chi rifiuta una chiave già vista (Storecove) sta dicendo che il primo invio era arrivato.
        refused = bool(wire.documents) and rule is not None and rule.repeated == "refused"
        with pytest.raises(DocumentRejected) if refused else nullcontext():
            run(transport.transmit(rendered, invoice))
    return found


@every_provider
@pytest.mark.parametrize("scenario", ["timeout_after", "gateway_timeout", "unreadable"])
def test_a_lost_answer_never_makes_a_second_invoice(key, scenario):
    transport, wire = simulated(key, scenario)
    found = _follow(transport, key, wire)
    assert _taken(wire) == 1, "la fattura è una sola"
    assert found.state != "not_received", "il fornitore ce l'ha"
    if found.result is not None:
        assert found.result.provider_id in {document.key for document in wire.documents}
        assert _sends(wire) == 1
    elif not found.safe_to_resend:
        assert _sends(wire) == 1 and found.message


@every_provider
def test_a_request_never_processed_is_not_reported_as_sent(key):
    transport, wire = simulated(key, "timeout_before")
    found = _follow(transport, key, wire)
    assert found.result is None
    assert _taken(wire) == (1 if found.safe_to_resend else 0)


@pytest.mark.parametrize("key", WITH_STATUS)
def test_reading_the_status_survives_a_bad_moment(key, no_waiting):
    """Una lettura si può ripetere: l'adattatore lo fa da solo, e se non basta lo dice."""
    transport, _wire = simulated(key, "server_error*2@status")
    result = send(transport, key)
    assert _arrived(key, run(transport.fetch_status(result.provider_id)))
    assert no_waiting == [0.5, 1.5]

    transport, _wire = simulated(key, "server_error*always@status")
    result = send(transport, key)
    with pytest.raises(ProviderError) as caught:
        run(transport.fetch_status(result.provider_id))
    assert not isinstance(caught.value, OutcomeUnknown | DocumentRejected)
