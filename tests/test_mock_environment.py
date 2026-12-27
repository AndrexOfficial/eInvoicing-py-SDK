"""L'ambiente di mock: percorsi, scenari, regole, tempo — per ogni paese.

Le prove guardano ciò che un'applicazione vede: lo stato che legge, le
notifiche che applica, le ricevute che scarica. Come sia fatto dentro non è
affar loro.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from xml.etree import ElementTree as ET

import pytest

from einvoice import (
    Address,
    EInvoiceEngine,
    Invoice,
    InvoiceState,
    Lifecycle,
    LineItem,
    NotificationType,
    Party,
    Payment,
    ProviderConfigError,
    ProviderError,
    TransmissionFormat,
    TransportConfig,
    available_transports,
    get_renderer,
    get_transport,
    parse_sdi_receipt,
    renderer_for_country,
)
from einvoice.countries import COUNTRY_PROFILES, XRECHNUNG_CUSTOMIZATION
from einvoice.mock import (
    SCENARIOS,
    WORKFLOWS,
    MockClock,
    MockEnvironment,
    MockTransport,
    default_environment,
    is_mock_id,
    workflow_for,
    workflows_by_country,
)
from einvoice.mock.environment import TOKEN_MAX
from test_all_countries import _domestic_invoice

START = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


def _it(**overrides) -> Invoice:
    fields = {
        "number": "12/2026", "date": date(2026, 12, 1),
        "seller": Party(name="Trattoria Da Mario Srl", vat_number="07643520567",
                        address=Address("Via Roma 1", "20100", "Milano", "MI")),
        "buyer": Party(name="Cliente Spa", vat_number="09876543217", sdi_code="ABCDEFG",
                       address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        "lines": [LineItem("Cena aziendale", Decimal("2"), Decimal("50"), Decimal("10"))],
    }
    fields.update(overrides)
    return Invoice(**fields)


def _pa(**overrides) -> Invoice:
    return _it(transmission_format=TransmissionFormat.PA,
               buyer=Party(name="Comune di Esempio", tax_code="09876543217", sdi_code="UFABCD",
                           address=Address("Piazza 1", "00100", "Roma", "RM")), **overrides)


def _env(**kwargs) -> MockEnvironment:
    kwargs.setdefault("clock", MockClock(START))
    kwargs.setdefault("step", None)
    return MockEnvironment(**kwargs)


def _eu(code: str = "DE") -> Invoice:
    invoice = _domestic_invoice(code)
    invoice.date = date(2026, 12, 1)
    invoice.payments = [Payment(due_date=date(2026, 12, 31))]
    invoice.buyer_reference = "04011000-12345-06"
    for party in (invoice.seller, invoice.buyer):
        party.email = "info@example.com"
        party.phone = "+49 30 1234567"
        party.contact_name = "Buchhaltung"
    return invoice


def _keys(run) -> list[str]:
    return [event.key for event in run.events]


# ── SdI ───────────────────────────────────────────────────────────────────


def test_an_invoice_between_businesses_is_delivered():
    run = _env().simulate(_it())
    assert run.state is InvoiceState.DELIVERED
    assert _keys(run) == ["T0", "RC"]
    assert run.findings == []
    assert run.events[-1].final and not run.events[0].final
    # T1 viene dopo T0, coi tempi nominali della rete.
    assert run.events[1].at - run.events[0].at == timedelta(minutes=30)
    receipt = parse_sdi_receipt(run.receipts[0].content)
    assert receipt.kind == "RC" and receipt.sdi_id == run.submission.network_id
    assert receipt.at == run.events[1].at and receipt.received_at == run.events[0].at


def test_a_consumer_without_a_channel_gets_the_invoice_in_the_reserved_area():
    """Nessun codice destinatario e nessuna PEC: SdI accetta, non recapita, e
    lo dice con una ricevuta di impossibilità di recapito. La fattura è emessa."""
    consumer = _it(buyer=Party(name="Mario Rossi", tax_code="RSSMRA80A01H501U",
                               address=Address("Via Verdi 9", "00100", "Roma", "RM")))
    run = _env().simulate(consumer)
    assert run.state is InvoiceState.NOT_DELIVERED
    assert _keys(run) == ["T0", "MC"]
    assert parse_sdi_receipt(run.receipts[0].content).type is NotificationType.NOT_DELIVERED


def test_a_foreign_buyer_has_no_delivery_either():
    abroad = _it(buyer=Party(name="Kunde GmbH", vat_number="DE136695976", country_code="DE",
                             address=Address("Hauptstr. 1", "10115", "Berlin", country="DE")))
    run = _env().simulate(abroad)
    assert run.findings == []
    assert run.state is InvoiceState.NOT_DELIVERED


@pytest.mark.parametrize(("scenario", "keys", "state"), [
    ("auto", ["T0", "RC", "DT"], InvoiceState.ACCEPTED),
    ("accepted", ["T0", "RC", "NE+"], InvoiceState.ACCEPTED),
    ("refused", ["T0", "RC", "NE-"], InvoiceState.REJECTED),
    ("deadline_passed", ["T0", "RC", "DT"], InvoiceState.ACCEPTED),
    ("not_delivered", ["T0", "MC", "AT"], InvoiceState.NOT_DELIVERED),
    ("late_delivery", ["T0", "MC", "RC2", "DT"], InvoiceState.ACCEPTED),
    ("delivered", ["T0", "RC"], InvoiceState.DELIVERED),
])
def test_the_public_administration_flow(scenario, keys, state):
    run = _env().simulate(_pa(), scenario=scenario)
    assert run.submission.workflow.key == "sdi.pa"
    assert _keys(run) == keys
    assert run.state is state
    # Ogni passo con una ricevuta ne ha una che il lettore sa leggere.
    for event in run.events:
        if event.artifact is not None:
            assert parse_sdi_receipt(event.artifact.content).kind == event.artifact.kind


def test_the_fifteen_days_of_the_public_administration_pass_on_a_simulated_clock():
    env = _env()
    rendered = renderer_for_country("IT").render(_pa())
    submission = env.submit(rendered)
    token = submission.provider_id
    assert env.status(token).status == "submitted"
    env.advance(hours=2)
    assert env.status(token).sdi_status == "RC"
    assert env.status(token).status == "delivered"
    env.advance(days=14)
    assert env.status(token).sdi_status == "RC"          # non ancora
    env.advance(days=1, hours=1)
    status = env.status(token)
    assert status.sdi_status == "DT" and status.status == "accepted"
    assert status.raw["final"] is True
    assert [n.type for n in env.notifications(token)] == [
        NotificationType.DELIVERED, NotificationType.DEADLINE_PASSED]


def test_a_broken_file_is_discarded_with_the_code_the_network_would_use():
    env = _env()
    rendered = renderer_for_country("IT").render(_it())
    broken = rendered.content.replace(b"<PrezzoTotale>100.00</PrezzoTotale>",
                                      b"<PrezzoTotale>90.00</PrezzoTotale>")
    assert broken != rendered.content
    rendered.content = broken
    submission = env.submit(rendered)
    assert submission.scenario == "rejected"
    # Una riga sbagliata si porta dietro il suo riepilogo, come davanti a SdI.
    assert [f.code for f in submission.blocking][0] == "00423"
    events = env.run(submission.provider_id)
    assert [e.key for e in events] == ["T0", "NS"]
    receipt = parse_sdi_receipt(events[-1].artifact.content)
    assert receipt.type is NotificationType.REJECTED
    assert "00423" in [e.code for e in receipt.errors]
    assert events[-1].notification.raw["errors"][0]["code"] == "00423"


def test_the_same_invoice_twice_is_a_duplicate_and_a_rejected_one_is_not_remembered():
    env = _env()
    assert env.simulate(_it()).state is InvoiceState.DELIVERED
    again = env.simulate(_it())
    assert again.state is InvoiceState.REJECTED
    assert {f.code for f in again.findings} == {"00002", "00404"}
    # Un numero nuovo passa (con un nome file nuovo).
    other = env.simulate(_it(number="13/2026"), progressivo_invio="00002")
    assert other.state is InvoiceState.DELIVERED
    env.reset()
    assert env.simulate(_it()).state is InvoiceState.DELIVERED


def test_a_discarded_file_is_sent_again_with_another_name():
    env = _env()
    assert env.simulate(_it(), scenario="rejected:00422").state is InvoiceState.REJECTED
    same_name = env.simulate(_it())
    assert [f.code for f in same_name.findings] == ["00002"]
    assert env.simulate(_it(), progressivo_invio="00002").state is InvoiceState.DELIVERED


def test_an_invoice_the_administration_refused_can_keep_its_number():
    """Specifiche SdI 1.8.5, 5.1.1: non è un duplicato la fattura «per la quale» è arrivata
    «una notifica di rifiuto da parte del destinatario». Prima del rifiuto lo è."""
    env = _env()
    renderer = renderer_for_country("IT")
    first = env.submit(renderer.render(_pa()), scenario="refused")

    def codes(progressive: str) -> list[str]:
        document = renderer_for_country("IT", progressivo_invio=progressive).render(_pa())
        return [finding.code for finding in env.check(document)]

    assert codes("00002") == ["00404"]
    env.advance(days=4)
    assert env.events(first.provider_id)[-1].key == "NE-"
    assert codes("00001") == ["00002"]
    assert codes("00002") == []


def test_checking_leaves_no_trace():
    env = _env()
    rendered = renderer_for_country("IT").render(_it())
    assert env.check(rendered) == []
    assert env.check(rendered) == []
    assert env.simulate(_it()).state is InvoiceState.DELIVERED


@pytest.mark.parametrize(("scenario", "codes"), [
    ("rejected:00404", ["00404"]),
    ("rejected:00311,00305", ["00311", "00305"]),
    ("rejected", ["00200"]),
    ("duplicate", ["00404"]),
    ("unknown_recipient", ["00311"]),
])
def test_a_rejection_can_be_asked_for_by_code(scenario, codes):
    run = _env().simulate(_it(), scenario=scenario)
    assert run.state is InvoiceState.REJECTED
    assert [f.code for f in run.findings] == codes
    assert [e.code for e in parse_sdi_receipt(run.receipts[0].content).errors] == codes


def test_the_scenario_can_ride_in_the_document_itself():
    """Un marcatore nella causale: l'unico modo di scegliere lo scenario per chi
    trasmette un file già reso e non controlla la configurazione del canale."""
    run = _env().simulate(_it(causale="Cena del 30/11 [mock:not_delivered]"))
    assert run.submission.requested == "not_delivered"
    assert run.state is InvoiceState.NOT_DELIVERED


def test_scenarios_queued_for_the_next_submissions():
    env = _env()
    env.next_scenario("not_delivered", "rejected:00404")
    assert env.simulate(_it()).state is InvoiceState.NOT_DELIVERED
    assert env.simulate(_it(number="13/2026"), progressivo_invio="00002").state \
        is InvoiceState.REJECTED
    assert env.simulate(_it(number="14/2026"), progressivo_invio="00003").state \
        is InvoiceState.DELIVERED


def test_rules_win_over_the_scenario_unless_told_otherwise():
    broken = _it(buyer=Party(name="Cliente Spa", vat_number="09876543218", sdi_code="ABCDEFG",
                             address=Address("Via Verdi 9", "00100", "Roma", "RM")))
    assert _env().simulate(broken, scenario="delivered").state is InvoiceState.REJECTED
    lenient = _env(enforce_rules=False).simulate(broken, scenario="delivered")
    assert lenient.state is InvoiceState.DELIVERED
    assert [f.code for f in lenient.findings] == ["00305"]


def test_an_invoice_the_package_itself_refuses_never_reaches_the_network():
    run = _env().simulate(_it(number="FT-A"))
    assert run.state is InvoiceState.FAILED
    assert run.submission is None
    assert [f.code for f in run.findings] == ["MOCK-NOT-RENDERED"]
    assert "00425" in run.findings[0].message


def test_unknown_scenarios_are_refused_by_name():
    with pytest.raises(ProviderConfigError, match="sconosciuto"):
        _env().simulate(_it(), scenario="esplodi")
    with pytest.raises(ProviderConfigError, match="non esiste sulla rete"):
        _env(strict_scenarios=True).simulate(_it(), scenario="accepted")
    # Senza la modalità severa, uno scenario che la rete non ha ripiega.
    assert _env().simulate(_it(), scenario="accepted").state is InvoiceState.DELIVERED


# ── l'identificativo ──────────────────────────────────────────────────────


def test_the_identifier_carries_the_state_across_processes():
    """Un'applicazione con più worker, o riavviata fra l'invio e il controllo:
    un secondo ambiente, che non ha mai visto il documento, dice la stessa cosa."""
    clock = MockClock(START)
    first = MockEnvironment(clock=clock, step=10)
    rendered = renderer_for_country("IT").render(_pa())
    submission = first.submit(rendered)
    token = submission.provider_id
    assert is_mock_id(token) and len(token) <= TOKEN_MAX and token.isascii()

    second = MockEnvironment(clock=clock, step=999)       # la sua configurazione non conta
    assert second.status(token).status == "submitted"
    clock.advance(seconds=10)
    assert second.status(token).sdi_status == "RC"
    clock.advance(seconds=10)
    status = second.status(token)
    assert status.sdi_status == "DT" and status.status == "accepted"
    assert status.sdi_id == submission.network_id
    assert [e.key for e in second.events(token)] == ["T0", "RC", "DT"]
    # Senza il file non ci sono ricevute; ripassandolo tornano, identiche.
    assert second.receipts(token) == []
    again = second.receipts(token, content=rendered.content)
    assert [r.content for r in again] == [r.content for r in first.receipts(token)]


def test_the_identifier_remembers_why_a_document_was_discarded():
    clock = MockClock(START)
    first = MockEnvironment(clock=clock)
    submission = first.submit(renderer_for_country("IT").render(_it()), scenario="rejected:00404")
    second = MockEnvironment(clock=clock)
    restored = second.submission(submission.provider_id)
    assert restored.scenario == "rejected"
    assert [f.code for f in restored.findings] == ["00404"]
    assert restored.findings[0].message == "Fattura duplicata"
    assert second.status(submission.provider_id).status == "rejected"


@pytest.mark.parametrize("bad", ["", "DEV_SDI_OK", "mk1~0~1", "mk1~0~1~x~0~y~~~~a.xml~0000"])
def test_a_foreign_or_damaged_identifier_is_unknown_not_an_exception(bad):
    env = _env()
    assert not is_mock_id(bad) or bad.startswith("mk1~")
    status = env.status(bad)
    assert status.status == "unknown"
    with pytest.raises(ProviderConfigError):
        env.submission(bad)


def test_a_tampered_identifier_is_noticed():
    env = _env()
    token = env.submit(renderer_for_country("IT").render(_it())).provider_id
    other = MockEnvironment()
    parts = token.split("~")
    parts[2] = "4"                                        # un altro scenario
    with pytest.raises(ProviderConfigError, match="alterato"):
        other.submission("~".join(parts))


def test_identifiers_always_fit_the_column():
    env = _env()
    for code in sorted(COUNTRY_PROFILES):
        invoice = _eu(code) if code != "IT" else _it()
        for scenario in ("auto", "rejected"):
            env.reset()
            run = env.simulate(invoice, scenario=scenario)
            assert len(run.submission.provider_id) <= TOKEN_MAX, code
            assert MockEnvironment(clock=env.clock).status(
                run.submission.provider_id).status != "unknown", code


# ── il tempo ──────────────────────────────────────────────────────────────


def test_by_default_everything_happens_at_once():
    env = MockEnvironment()
    submission = env.submit(renderer_for_country("IT").render(_it()))
    assert env.result(submission).status == "delivered"


def test_a_step_spaces_the_events_on_the_real_clock():
    clock = MockClock(START)
    env = MockEnvironment(clock=clock, step=5)
    submission = env.submit(renderer_for_country("IT").render(_it()))
    assert env.result(submission).status == "submitted"
    clock.advance(seconds=4)
    assert env.status(submission.provider_id).status == "submitted"
    clock.advance(seconds=1)
    assert env.status(submission.provider_id).status == "delivered"


def test_advance_needs_a_simulated_clock():
    with pytest.raises(ProviderConfigError, match="orologio simulato"):
        MockEnvironment().advance(days=1)


def test_a_stuck_document_never_completes():
    env = _env()
    run = env.simulate(_it(), scenario="stuck")
    assert run.state is InvoiceState.SENT
    assert not run.events[-1].final
    env.advance(days=30)
    status = env.status(run.submission.provider_id)
    assert status.status == "pending" and status.raw["final"] is False


# ── il trasporto ──────────────────────────────────────────────────────────


def test_the_mock_is_a_transport_like_any_other():
    assert {"mock", "sandbox"} <= set(available_transports())
    transport = get_transport("mock")
    assert isinstance(transport, MockTransport)
    assert transport.environment is default_environment()


def test_through_the_engine():
    env = _env(step=0)
    engine = EInvoiceEngine(
        get_renderer("fatturapa"),
        get_transport("mock", TransportConfig(name="mock", extra={"environment": env})))
    result = asyncio.run(engine.process(_it()))
    assert result.lifecycle.state is InvoiceState.DELIVERED
    assert result.submission.transport == "mock"
    assert result.submission.sdi_id.startswith("9")
    assert result.submission.raw["workflow"] == "sdi.b2b"
    status = asyncio.run(engine.transport.fetch_status(result.submission.provider_id))
    assert status.status == "delivered" and status.sdi_status == "RC"


def test_the_engine_follows_a_slow_network_with_notifications():
    clock = MockClock(START)
    env = MockEnvironment(clock=clock)
    transport = MockTransport(TransportConfig(name="mock", extra={
        "environment": env, "step_seconds": "nominal"}))
    engine = EInvoiceEngine(get_renderer("fatturapa"), transport)
    result = asyncio.run(engine.process(_pa()))
    assert result.lifecycle.state is InvoiceState.SENT
    clock.advance(days=20)
    for notification in env.notifications(result.submission.provider_id):
        engine.apply_notification(result.lifecycle, notification)
    assert result.lifecycle.state is InvoiceState.ACCEPTED
    # Rileggere le stesse notifiche non sposta niente e non solleva.
    for notification in env.notifications(result.submission.provider_id):
        engine.apply_notification(result.lifecycle, notification)
    assert result.lifecycle.state is InvoiceState.ACCEPTED


def test_channel_failures():
    env = _env(step=0)
    def engine(scenario: str) -> EInvoiceEngine:
        return EInvoiceEngine(get_renderer("fatturapa"), MockTransport(
            TransportConfig(name="mock", extra={"environment": env, "scenario": scenario})))

    failed = asyncio.run(engine("error").process(_it()))
    assert failed.lifecycle.state is InvoiceState.FAILED
    assert failed.submission.status == "error"

    lifecycle = Lifecycle()
    with pytest.raises(ProviderError, match="timeout"):
        asyncio.run(engine("timeout").process(_it(), lifecycle=lifecycle))
    assert lifecycle.state is InvoiceState.FAILED
    # Né l'uno né l'altro lasciano traccia: lo stesso documento si può rimandare.
    assert asyncio.run(engine("auto").process(_it())).lifecycle.state is InvoiceState.DELIVERED


def test_a_pre_rendered_file_needs_no_invoice_model():
    """Chi ha già reso e salvato l'XML trasmette quello, senza il modello."""
    class _PreRendered:
        def validate(self) -> None:
            return None

    env = _env(step=0)
    rendered = renderer_for_country("IT").render(_it())
    result = asyncio.run(MockTransport(environment=env).transmit(rendered, _PreRendered()))
    assert result.status == "delivered"
    assert result.filename == rendered.filename


def test_webhook_shaped_notifications():
    env = _env()
    run = env.simulate(_it())
    transport = MockTransport(environment=env)
    payloads = [event.to_dict() for event in run.events]
    assert transport.parse_notification(payloads[0]) is None       # la presa in carico
    notification = transport.parse_notification(payloads[1])
    assert notification.type is NotificationType.DELIVERED
    assert notification.at == run.events[1].at
    assert transport.parse_notification({"notification": "boh"}) is None


# ── ogni paese ────────────────────────────────────────────────────────────


def test_every_country_has_a_workflow_for_both_recipients():
    table = workflows_by_country()
    assert set(table) == set(COUNTRY_PROFILES)
    assert table["IT"] == {"b2b": "sdi.b2b", "b2g": "sdi.pa"}
    assert table["FR"] == {"b2b": "fr.pdp", "b2g": "chorus"}
    assert table["ES"] == {"b2b": "peppol", "b2g": "face"}
    assert table["PL"]["b2b"] == "ksef" and table["RO"]["b2b"] == "efactura"
    assert table["GR"]["b2b"] == "mydata" and table["HU"]["b2b"] == "rtir"
    assert table["DE"] == {"b2b": "peppol", "b2g": "peppol"}
    for entry in table.values():
        assert set(entry.values()) <= set(WORKFLOWS)
    assert workflow_for("ZZ").key == "peppol"             # un paese senza profilo
    assert workflow_for("IT", standard="ubl").key == "peppol"   # l'estero di un italiano
    assert workflow_for("DE", standard="fatturapa").key == "sdi.b2b"


@pytest.mark.parametrize("code", sorted(COUNTRY_PROFILES))
@pytest.mark.parametrize("b2g", [False, True], ids=["b2b", "b2g"])
def test_a_domestic_invoice_runs_through_its_country(code, b2g):
    if code == "IT":
        invoice = _pa() if b2g else _it()
    else:
        invoice = _eu(code)
        if code == "NL":
            invoice.seller.registration_number = "12345678"       # KvK
        if code == "US":
            for party in (invoice.seller, invoice.buyer):
                party.endpoint_id, party.endpoint_scheme = "123456789", "0060"
        if code == "ES" and b2g:
            _facturae_ready(invoice)
    run = _env().simulate(invoice, b2g=b2g)
    assert run.submission is not None
    assert run.submission.workflow.key == workflows_by_country()[code]["b2g" if b2g else "b2b"]
    assert [f for f in run.findings if f.blocking] == [], [str(f) for f in run.findings]
    assert run.state in (InvoiceState.DELIVERED, InvoiceState.ACCEPTED)
    assert run.events[-1].final
    assert run.submission.network_id


WORKFLOW_SAMPLES = {
    "sdi.b2b": ("IT", False), "sdi.pa": ("IT", True), "peppol": ("DE", False),
    "ksef": ("PL", False), "chorus": ("FR", True), "fr.pdp": ("FR", False),
    "face": ("ES", True), "efactura": ("RO", False), "mydata": ("GR", False),
    "rtir": ("HU", False),
}


@pytest.mark.parametrize("key", sorted(WORKFLOWS))
def test_every_scenario_of_every_workflow_runs_to_its_end(key):
    code, b2g = WORKFLOW_SAMPLES[key]
    invoice = (_pa() if b2g else _it()) if code == "IT" else _eu(code)
    if key == "face":
        _facturae_ready(invoice)
    runs = _env().scenarios_for(invoice, b2g=b2g)
    workflow = WORKFLOWS[key]
    assert set(runs) == set(workflow.scenarios)
    for name, run in runs.items():
        steps = workflow.steps_for(name)
        assert _keys(run) == [s.key for s in steps], name
        last = steps[-1]
        expected = {
            "delivered": InvoiceState.DELIVERED, "accepted": InvoiceState.ACCEPTED,
            "rejected": InvoiceState.REJECTED, "not_delivered": InvoiceState.NOT_DELIVERED,
            "error": InvoiceState.FAILED,
        }.get(last.status)
        if expected is not None and name not in ("stuck", "paid", "cancelled", "late_delivery"):
            assert run.state is expected, (name, run.state)
        # Il tempo va sempre avanti.
        moments = [e.at for e in run.events]
        assert moments == sorted(moments), name


def test_every_workflow_resolves_every_scenario_name():
    for workflow in WORKFLOWS.values():
        for scenario in SCENARIOS:
            if scenario == "timeout":
                continue
            assert workflow.resolve(scenario) in workflow.scenarios, (workflow.key, scenario)
        assert workflow.default in workflow.scenarios
        assert workflow.reference, workflow.key


def test_what_was_verified_against_its_source_says_so():
    verified = {key for key, w in WORKFLOWS.items() if w.verified_on is not None}
    assert verified == {"sdi.b2b", "sdi.pa", "peppol", "rtir"}


# ── le regole delle altre reti ────────────────────────────────────────────


def test_peppol_needs_a_reference_and_two_addresses():
    env = _env()
    rendered = renderer_for_country("DE").render(_eu("DE"))
    # Il renderer un riferimento lo scrive sempre (ripiega sul numero): la
    # regola si prova su un file a cui è stato tolto.
    rendered.content = rendered.content.replace(
        b"<cbc:BuyerReference>04011000-12345-06</cbc:BuyerReference>", b"")
    submission = env.submit(rendered)
    assert [f.code for f in submission.findings] == ["PEPPOL-EN16931-R003"]
    assert [e.key for e in env.run(submission.provider_id)] == ["C2", "MLR-RE"]

    no_endpoint = _eu("US")
    assert {f.code for f in _env().simulate(no_endpoint).findings} == {
        "PEPPOL-EN16931-R010", "PEPPOL-EN16931-R020"}


def test_a_buyer_not_on_the_network_stops_the_document_before_it_leaves():
    env = _env()
    invoice = _eu("DE")
    rendered = renderer_for_country("DE").render(invoice)
    endpoint = ET.fromstring(rendered.content).find(
        ".//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}"
        "AccountingCustomerParty//"
        "{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}EndpointID").text
    env.unknown_participants.add(endpoint)
    run = env.simulate(invoice)
    assert run.state is InvoiceState.FAILED
    assert _keys(run) == ["SMP"]


def test_xrechnung_asks_for_what_plain_peppol_does_not():
    invoice = _eu("DE")
    assert _env().simulate(invoice, b2g=True).state is InvoiceState.DELIVERED

    bare = _eu("DE")
    bare.buyer_reference = None
    bare.seller.phone = bare.seller.contact_name = None
    run = _env().simulate(bare, b2g=True)
    assert run.state is InvoiceState.REJECTED
    assert {f.code for f in run.findings if f.blocking} == {"BR-DE-5", "BR-DE-6"}
    # Senza una Leitweg-ID il renderer scrive il numero della fattura: passa
    # la regola e non arriva a nessuno. Il mock lo dice.
    assert [f.code for f in run.findings if not f.blocking] == ["MOCK-DE-LEITWEG"]
    assert XRECHNUNG_CUSTOMIZATION in run.rendered.text()


def test_the_dutch_public_sector_wants_a_chamber_of_commerce_number_so_labelled():
    invoice = _eu("NL")
    run = _env().simulate(invoice, b2g=True)
    assert [f.code for f in run.findings] == ["BR-NL-1"]
    invoice.seller.registration_number = "12345678"
    run = _env().simulate(invoice, b2g=True)
    assert run.findings == []
    assert 'schemeID="0106">12345678<' in run.rendered.text()


def test_romania_takes_its_own_profile_between_businesses_too():
    invoice = _eu("RO")
    run = _env().simulate(invoice)
    assert run.submission.workflow.key == "efactura"
    assert run.findings == [] and run.state is InvoiceState.ACCEPTED
    assert "CIUS-RO" in run.rendered.text()

    invoice.seller.address.province = None
    assert [f.code for f in _env().simulate(invoice).findings] == ["MOCK-RO-COUNTY"]
    invoice.seller.address.province = "RO-B"
    assert [f.code for f in _env().simulate(invoice).findings] == ["MOCK-RO-SECTOR"]
    invoice.seller.address.city = "Sector 3"
    assert _env().simulate(invoice).findings == []


@pytest.mark.parametrize(("code", "b2g", "workflow"), [
    ("GR", False, "mydata"), ("HU", False, "rtir"),
])
def test_national_formats_are_accepted_with_a_warning_or_refused_when_strict(code, b2g, workflow):
    run = _env().simulate(_eu(code), b2g=b2g)
    assert run.submission.workflow.key == workflow
    assert [(f.code, f.severity) for f in run.findings] == [("MOCK-NATIONAL-FORMAT", "warning")]
    assert run.state in (InvoiceState.DELIVERED, InvoiceState.ACCEPTED)

    strict = _env(strict_formats=True).simulate(_eu(code), b2g=b2g)
    assert strict.state is InvoiceState.REJECTED
    assert strict.findings[0].blocking


def _facturae_ready(invoice: Invoice) -> Invoice:
    """What Facturae asks of the generic fixture: a province in a Spanish
    address, and the IBAN to credit for a transfer (FACe code 426)."""
    from einvoice import BankAccount

    for party in (invoice.seller, invoice.buyer):
        party.address.province = "Madrid"
    invoice.payments[0].account = BankAccount("ES9121000418450200051332")
    return invoice


def test_spain_b2g_travels_as_facturae_and_face_takes_it_without_a_warning():
    """Da quando il pacchetto scrive Facturae la Spagna verso la PA non passa più
    per un UBL accettato con un avviso: il documento è quello che FACe legge,
    anche con i formati stretti."""
    for env in (_env(), _env(strict_formats=True)):
        run = env.simulate(_facturae_ready(_eu("ES")), b2g=True)
        assert run.submission.workflow.key == "face"
        assert run.rendered.standard == "facturae"
        assert b"Facturaev3_2_2.xml" in run.rendered.content
        assert run.findings == []
        assert run.state in (InvoiceState.DELIVERED, InvoiceState.ACCEPTED)


def test_poland_travels_as_fa3_and_ksef_takes_it_without_a_warning():
    """Da quando il pacchetto scrive FA(3) la Polonia non passa più per un UBL
    accettato «per permettere di provare il flusso»: il documento è quello che
    KSeF vuole, anche con i formati stretti."""
    for env in (_env(), _env(strict_formats=True)):
        run = env.simulate(_eu("PL"))
        assert run.submission.workflow.key == "ksef"
        assert run.rendered.standard == "ksef" and b"crd.gov.pl/wzor/2025/06/25/13775" in run.rendered.content
        assert run.findings == []
        assert run.state in (InvoiceState.DELIVERED, InvoiceState.ACCEPTED)


def test_a_clearance_network_refuses_the_second_copy_and_peppol_does_not():
    env = _env()
    assert env.simulate(_eu("RO")).state is InvoiceState.ACCEPTED
    again = env.simulate(_eu("RO"))
    assert again.state is InvoiceState.REJECTED
    assert [f.code for f in again.findings] == ["MOCK-DUPLICATE"]

    env = _env()
    assert env.simulate(_eu("DE")).state is InvoiceState.DELIVERED
    assert env.simulate(_eu("DE")).state is InvoiceState.DELIVERED


def test_totals_that_do_not_add_up_are_caught_on_the_file():
    env = _env()
    rendered = renderer_for_country("DE").render(_eu("DE"))
    rendered.content = rendered.content.replace(b">238.00</cbc:TaxInclusiveAmount>",
                                                b">239.00</cbc:TaxInclusiveAmount>")
    codes = [f.code for f in env.check(rendered)]
    assert "BR-CO-15" in codes and "BR-CO-16" in codes


def test_factur_x_goes_through_the_french_flows():
    invoice = _eu("FR")
    run = _env().simulate(invoice, standard="cii")
    assert run.submission.workflow.key == "fr.pdp" and run.findings == []
    invoice.buyer.registration_number = "12345678901234"           # SIRET
    b2g = _env().simulate(invoice, b2g=True, standard="cii")
    assert b2g.submission.workflow.key == "chorus" and b2g.findings == []
    assert 'schemeID="0009">12345678901234<' in b2g.rendered.text()


def test_the_network_identifier_looks_like_the_network_and_like_a_mock():
    ids = {code: _env().simulate(_eu(code) if code != "IT" else _it()).submission
           for code in ("IT", "PL", "RO", "GR", "HU", "DE")}
    assert ids["IT"].network_id_label == "IdentificativoSdI"
    assert ids["PL"].network_id_label == "Numer KSeF" and "-MOCK" in ids["PL"].network_id
    assert ids["PL"].network_id.endswith(ids["PL"].network_id[-2:]) and \
        ids["PL"].network_id.split("-")[1] == "20261204"
    assert ids["RO"].network_id_label == "index_incarcare" and ids["RO"].network_id.isdigit()
    assert ids["GR"].network_id_label == "MARK" and len(ids["GR"].network_id) == 15
    assert ids["HU"].network_id.startswith("MOCK") and len(ids["HU"].network_id) == 30
    assert ids["DE"].network_id.startswith("mock-")


def test_non_sdi_events_carry_a_summary_that_says_what_it_is():
    run = _env().simulate(_eu("PL"))
    summary = run.receipts[-1]
    assert summary.mime == "application/json" and summary.kind == "UPO"
    assert '"mock": true' in summary.text() and "non è il formato della rete" in summary.text()


# ── il ciclo passivo ──────────────────────────────────────────────────────


def test_an_inbound_invoice_arrives_with_its_metadata():
    files = _env().inbound(_it())
    assert [f.kind for f in files] == ["invoice", "MT"]
    metadata = parse_sdi_receipt(files[1].content)
    assert metadata.kind == "MT" and metadata.filename == files[0].name
    assert metadata.type is NotificationType.RECEIPT
    assert [f.kind for f in _env().inbound(_eu("DE"))] == ["invoice"]


def test_a_long_lived_process_does_not_grow_with_every_test_invoice():
    """The environment keeps the last submissions only — and what it forgets it
    can still answer for, because the identifier carries the state."""
    env = MockEnvironment(clock=MockClock(START), remember=2)
    tokens = [env.submit(renderer_for_country("IT", progressivo_invio=f"{n:05d}").render(
        _it(number=f"{n}/2026"))).provider_id for n in (1, 2, 3)]
    assert list(env.submissions) == tokens[1:]
    assert env.status(tokens[0]).status == "delivered"
    assert MockEnvironment(remember=0).submit(
        renderer_for_country("IT").render(_it())).provider_id
