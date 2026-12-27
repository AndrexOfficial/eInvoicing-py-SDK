import asyncio
import logging
from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    EInvoiceEngine,
    FileArchive,
    Invoice,
    InvoiceState,
    LineItem,
    Party,
)
from einvoice.enums import NotificationType
from einvoice.errors import CredentialsRejected, OutcomeUnknown
from einvoice.formats import get_renderer
from einvoice.lifecycle import Lifecycle, Notification
from einvoice.transport import TransportConfig, get_transport
from einvoice.transport.base import SubmissionResult, Transport


def _invoice():
    return Invoice(
        number="2026/0001", date=date(2026, 6, 5),
        seller=Party(name="Trattoria da Mario", vat_number="01234567897",
                     address=Address("Via Roma 1", "20100", "Milano", "MI")),
        buyer=Party(name="ACME Srl", vat_number="09876543217",
                    address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        lines=[LineItem.from_gross("Cena", 1, Decimal("122.00"), 22)],
    )


def test_engine_fatturapa_file(tmp_path):
    engine = EInvoiceEngine(
        get_renderer("fatturapa"),
        get_transport("file", TransportConfig(name="file", extra={"output_dir": str(tmp_path)})),
    )
    result = asyncio.run(engine.process(_invoice()))
    assert result.rendered.standard == "fatturapa"
    assert result.submission.status == "exported"
    assert result.lifecycle.state == InvoiceState.SENT
    states = [e["state"] for e in result.lifecycle.audit_trail()]
    assert states == ["draft", "validated", "queued", "sent"]
    assert (tmp_path / result.rendered.filename).exists()


def test_engine_ubl_with_archive(tmp_path):
    archive_dir = tmp_path / "archive"
    engine = EInvoiceEngine(
        get_renderer("ubl"),
        get_transport("file", TransportConfig(name="file")),
        archive=FileArchive(str(archive_dir)),
    )
    result = asyncio.run(engine.process(_invoice()))
    assert result.rendered.standard == "ubl"
    assert result.archive_ref is not None
    assert (archive_dir / result.rendered.filename).exists()


def test_the_archive_keeps_the_file_that_left(tmp_path):
    """Fatture in Cloud manda a SdI una FatturaPA scritta da sé: l'archivio teneva la nostra."""
    sent = SubmissionResult(transport="canale", status="submitted", provider_id="7", transmitted=b"<la-loro/>")
    engine = EInvoiceEngine(get_renderer("fatturapa"), _Channel(sent), archive=FileArchive(str(tmp_path)))
    result = asyncio.run(engine.process(_invoice()))
    assert (tmp_path / result.rendered.filename).read_bytes() == b"<la-loro/>" == result.document.content
    assert result.rendered.content.startswith(b"<?xml") and result.document.filename == result.rendered.filename


def test_a_pdf_the_provider_wrote_is_kept_as_a_pdf(tmp_path):
    """bexio e SmartBill scrivono loro la fattura: con il nome del nostro XML non si aprirebbe."""
    sent = SubmissionResult(transport="canale", status="submitted", provider_id="7", transmitted=b"%PDF-1.4 fattura")
    engine = EInvoiceEngine(get_renderer("ubl"), _Channel(sent), archive=FileArchive(str(tmp_path)))
    result = asyncio.run(engine.process(_invoice()))
    kept = result.document
    assert (kept.mime, kept.filename) == ("application/pdf", result.rendered.filename.removesuffix(".xml") + ".pdf")
    assert (tmp_path / kept.filename).read_bytes() == b"%PDF-1.4 fattura"
    assert not (tmp_path / result.rendered.filename).exists() and result.rendered.filename.endswith(".xml")


@pytest.mark.parametrize("answer", [
    SubmissionResult(transport="canale", status="submitted"),
    type("Answer", (), {"status": "submitted", "message": None})(),   # un adattatore scritto altrove
])
def test_the_document_to_keep_is_ours_when_the_provider_writes_none(answer):
    result = asyncio.run(EInvoiceEngine(get_renderer("fatturapa"), _Channel(answer)).process(_invoice()))
    assert result.document is result.rendered


class _FullDisk:
    """Un archivio che non riesce a scrivere."""

    async def store(self, rendered, invoice, *, result=None):
        raise OSError(28, "No space left on device", f"/archivio/{rendered.filename}")


def test_a_broken_archive_does_not_lose_a_sent_invoice(caplog):
    """L'eccezione dell'archivio usciva da ``process``: chi chiamava restava senza
    identificativo, credeva l'invio fallito e lo rifaceva."""
    sent = SubmissionResult(transport="canale", status="submitted", provider_id="7")
    engine = EInvoiceEngine(get_renderer("fatturapa"), _Channel(sent), archive=_FullDisk())
    with caplog.at_level(logging.ERROR, "einvoice.engine"):
        result = asyncio.run(engine.process(_invoice()))

    assert result.submission.provider_id == "7" and result.lifecycle.state is InvoiceState.SENT
    assert result.archive_ref is None and isinstance(result.archive_error, OSError)
    last = result.lifecycle.audit_trail()[-1]
    assert last["ignored"] is True and last["detail"].startswith("non conservato")
    [record] = caplog.records
    assert "OSError" in record.getMessage() and result.rendered.filename not in record.getMessage()


class _Channel(Transport):
    """Un canale il cui invio finisce come si vuole."""

    name = "canale"

    def __init__(self, outcome):
        super().__init__(TransportConfig(name="canale", environment="production"))
        self._result = outcome

    async def transmit(self, rendered, invoice):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result

    async def fetch_status(self, provider_id):
        raise NotImplementedError


def test_an_unknown_outcome_is_not_a_failure():
    """«Fallito» invita a rimandare, e rimandare fa due fatture. Da «inviato» la
    ricevuta che arriva dopo muove ancora il documento."""
    lifecycle = Lifecycle()
    engine = EInvoiceEngine(get_renderer("fatturapa"), _Channel(OutcomeUnknown("persa", raw={"session": "S1"})))
    with pytest.raises(OutcomeUnknown) as caught:
        asyncio.run(engine.process(_invoice(), lifecycle=lifecycle))
    assert lifecycle.state is InvoiceState.SENT
    assert "esito sconosciuto" in lifecycle.audit_trail()[-1]["detail"]
    attempt = caught.value.attempt
    assert attempt.submission.status == "unknown" and attempt.submission.raw["session"] == "S1"
    assert attempt.rendered.content.startswith(b"<?xml"), "recover vuole lo stesso documento"
    lifecycle.apply(Notification(NotificationType.DELIVERED))
    assert lifecycle.state is InvoiceState.DELIVERED


def test_a_document_the_provider_never_got_can_go_again():
    lifecycle = Lifecycle()
    engine = EInvoiceEngine(get_renderer("fatturapa"), _Channel(OutcomeUnknown("persa")))
    with pytest.raises(OutcomeUnknown):
        asyncio.run(engine.process(_invoice(), lifecycle=lifecycle))
    for state in (InvoiceState.FAILED, InvoiceState.QUEUED, InvoiceState.SENT):
        lifecycle.transition(state, "recover: non ricevuto")


def test_a_refusal_is_still_a_failure():
    lifecycle = Lifecycle()
    engine = EInvoiceEngine(get_renderer("fatturapa"), _Channel(CredentialsRejected("no")))
    with pytest.raises(CredentialsRejected):
        asyncio.run(engine.process(_invoice(), lifecycle=lifecycle))
    assert lifecycle.state is InvoiceState.FAILED


def test_the_engine_writes_the_transmitter_the_channel_imposes():
    """Aruba rifiuta (0094) un file che non la indica come trasmittente."""
    aruba = get_transport("aruba", TransportConfig(name="aruba", username="u", password="p",
                                                   environment="production"))
    renderer = get_renderer("fatturapa")
    engine = EInvoiceEngine(renderer, aruba)
    assert b"<IdCodice>01879020517</IdCodice>" in engine.renderer.render(_invoice()).content
    assert renderer.transmitter is None, "il renderer di chi chiama resta com'era"
    chosen = get_renderer("fatturapa", transmitter=("IT", "01234567897"))
    assert EInvoiceEngine(chosen, aruba).renderer is chosen
