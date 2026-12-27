"""Le ricevute SdI.

Il pacchetto sapeva costruire la fattura, firmarla, trasmetterla e modellarne il
ciclo di vita — e non sapeva leggere l'unica cosa che torna indietro. Ogni
integrazione se le riparsava per conto suo.

Su una notifica di scarto il **codice d'errore** è il dato più utile dell'intero
flusso: dice perché la fattura è stata rifiutata, e senza si ricomincia a
tentativi.
"""
import json
from datetime import datetime, timedelta

import pytest

from einvoice import InvoiceState, Notification, NotificationType
from einvoice._clock import italian_time
from einvoice.errors import ValidationError
from einvoice.notifications import (
    SDI_RECEIPT_TYPES,
    parse_sdi_receipt,
    receipt_kind_from_filename,
)

SCARTO = """<?xml version="1.0" encoding="UTF-8"?>
<ns3:NotificaScarto xmlns:ns3="http://ivaservizi.agenziaentrate.gov.it/docs/xsd/messaggi/v1.0">
  <IdentificativoSdI>1234567</IdentificativoSdI>
  <NomeFile>IT12345678903_00001.xml</NomeFile>
  <DataOraRicezione>2026-08-27T10:15:00.000+02:00</DataOraRicezione>
  <ListaErrori>
    <Errore><Codice>00404</Codice><Descrizione>Fattura duplicata</Descrizione></Errore>
    <Errore><Codice>00311</Codice><Descrizione>CodiceDestinatario non valido</Descrizione></Errore>
  </ListaErrori>
  <MessageId>987</MessageId>
</ns3:NotificaScarto>"""

CONSEGNA = """<RicevutaConsegna>
  <IdentificativoSdI>77</IdentificativoSdI>
  <NomeFile>IT12345678903_00001.xml</NomeFile>
  <DataOraConsegna>2026-08-28T09:00:00</DataOraConsegna>
</RicevutaConsegna>"""


def test_a_rejection_carries_the_codes_that_make_the_work_restart():
    receipt = parse_sdi_receipt(SCARTO)

    assert receipt.kind == "NS"
    assert receipt.type is NotificationType.REJECTED
    assert [e.code for e in receipt.errors] == ["00404", "00311"]
    assert receipt.errors[0].description == "Fattura duplicata"


def test_a_rejection_with_two_errors_tells_both():
    """Chi leggeva la notifica vedeva 00404 e non 00311: corretto il primo, il
    secondo arrivava con lo scarto dopo."""
    receipt = parse_sdi_receipt(SCARTO)
    notification = receipt.to_notification()

    assert notification.raw["errors"] == [
        {"code": "00404", "description": "Fattura duplicata"},
        {"code": "00311", "description": "CodiceDestinatario non valido"}]
    assert notification.raw["root"] == "NotificaScarto"
    assert "errors" not in receipt.raw, "la ricevuta letta non cambia"
    json.dumps(notification.raw)                       # si salva com'è


def test_the_hint_of_sdi_travels_with_its_error():
    with_hint = SCARTO.replace("<Descrizione>Fattura duplicata</Descrizione>",
                               "<Descrizione>Fattura duplicata</Descrizione>"
                               "<Suggerimento>Verificare il numero</Suggerimento>")
    first, second = parse_sdi_receipt(with_hint).to_notification().raw["errors"]
    assert first["suggestion"] == "Verificare il numero" and "suggestion" not in second


def test_a_delivery_has_an_empty_list_of_errors():
    """Chi scorre ``raw["errors"]`` non deve chiedersi prima se la chiave c'è."""
    assert parse_sdi_receipt(CONSEGNA).to_notification().raw["errors"] == []


def test_the_receipt_becomes_a_lifecycle_notification():
    """È la forma che il resto del pacchetto sa già applicare: leggere la
    ricevuta e muovere lo stato devono essere lo stesso gesto."""
    notification = parse_sdi_receipt(SCARTO).to_notification()

    assert notification.target_state() is InvoiceState.REJECTED
    assert notification.sdi_id == "1234567"
    assert "00404" in (notification.message or "")


def test_a_delivery_receipt_moves_the_invoice_to_delivered():
    receipt = parse_sdi_receipt(CONSEGNA)

    assert receipt.kind == "RC"
    assert receipt.to_notification().target_state() is InvoiceState.DELIVERED
    assert receipt.at is not None and receipt.at.year == 2026


def test_the_namespace_is_not_trusted():
    """Alcuni intermediari lo riscrivono, altri lo tolgono del tutto. Un parser
    che lo pretendesse fallirebbe su file perfettamente validi."""
    senza = SCARTO.replace(' xmlns:ns3="http://ivaservizi.agenziaentrate.gov.it/docs/xsd/messaggi/v1.0"', "")
    senza = senza.replace("ns3:", "")
    altro = SCARTO.replace("http://ivaservizi.agenziaentrate.gov.it/docs/xsd/messaggi/v1.0", "urn:qualcosa:altro")

    for variante in (senza, altro):
        assert parse_sdi_receipt(variante).kind == "NS"
        assert len(parse_sdi_receipt(variante).errors) == 2


def test_a_customer_rejection_is_negative():
    """EC02 = rifiutata dal committente. Trattarla come positiva chiuderebbe la
    fattura come accettata quando il cliente l'ha respinta."""
    esito = ('<NotificaEsito><IdentificativoSdI>9</IdentificativoSdI>'
             '<EsitoCommittente><Esito>EC02</Esito></EsitoCommittente></NotificaEsito>')

    receipt = parse_sdi_receipt(esito)
    assert receipt.positive is False
    assert receipt.to_notification().target_state() is InvoiceState.REJECTED


def test_a_customer_acceptance_is_positive():
    esito = ('<NotificaEsito><IdentificativoSdI>9</IdentificativoSdI>'
             '<EsitoCommittente><Esito>EC01</Esito></EsitoCommittente></NotificaEsito>')

    assert parse_sdi_receipt(esito).to_notification().target_state() is InvoiceState.ACCEPTED


@pytest.mark.parametrize("root,kind", sorted((k, v[0]) for k, v in SDI_RECEIPT_TYPES.items()))
def test_every_known_root_parses(root, kind):
    assert parse_sdi_receipt(f"<{root}><IdentificativoSdI>1</IdentificativoSdI></{root}>").kind == kind


def test_an_unrecognised_root_raises_instead_of_returning_none():
    """Chi passa un file qui si aspetta una ricevuta. Restituire ``None`` farebbe
    proseguire una riconciliazione su un documento che non è quello che crede."""
    with pytest.raises(ValidationError, match="non riconosciuta"):
        parse_sdi_receipt("<FatturaElettronica/>")


def test_broken_xml_is_a_validation_error_not_a_crash():
    with pytest.raises(ValidationError):
        parse_sdi_receipt("<non chiuso")


def test_an_unreadable_date_does_not_lose_the_receipt():
    """Una data che non si sa leggere non vale una ricevuta persa: gli errori
    servono comunque."""
    rotta = SCARTO.replace("2026-08-27T10:15:00.000+02:00", "27/08/2026 ore 10")

    receipt = parse_sdi_receipt(rotta)
    assert receipt.at is None
    assert len(receipt.errors) == 2


@pytest.mark.parametrize("name,kind", [
    ("IT12345678903_00001_NS_001.xml", "NS"),
    ("IT12345678903_00001_RC_001.xml", "RC"),
    ("IT12345678903_00001.xml", None),
    (None, None),
])
def test_the_filename_gives_the_kind_as_a_cross_check(name, kind):
    assert receipt_kind_from_filename(name) == kind


# ── 0.11.0: le ricevute fra privati, l'istante giusto, la nota giusta ──────

B2B = "http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fattura/messaggi/v1.0"


def _b2b(root: str, body: str) -> str:
    return (f'<?xml version="1.0" encoding="UTF-8"?><ns3:{root} xmlns:ns3="{B2B}" versione="1.0">'
            "<IdentificativoSdI>111</IdentificativoSdI><NomeFile>IT01234567890_11111.xml</NomeFile>"
            f"<Hash>abc</Hash>{body}<MessageId>123456</MessageId></ns3:{root}>")


def test_the_undeliverable_receipt_between_private_parties_is_read():
    """`RicevutaImpossibilitaRecapito` is what EVERY invoice to a consumer or to
    a recipient without a channel gets back. Its root was not in the table:
    reading the most common receipt after the delivery one raised."""
    receipt = parse_sdi_receipt(_b2b(
        "RicevutaImpossibilitaRecapito",
        "<DataOraRicezione>2026-12-01T10:00:00.000+01:00</DataOraRicezione>"
        "<DataMessaADisposizione>2026-12-02T08:30:00.000+01:00</DataMessaADisposizione>"
        "<Descrizione>Messa a disposizione nell'area riservata</Descrizione>"))

    assert (receipt.kind, receipt.type) == ("MC", NotificationType.NOT_DELIVERED)
    # The moment that matters is when it was made available, not when SdI got the file.
    assert receipt.at.isoformat() == "2026-12-02T08:30:00+01:00"
    assert receipt.received_at.isoformat() == "2026-12-01T10:00:00+01:00"
    assert receipt.note == "Messa a disposizione nell'area riservata"


def test_a_delivery_receipt_is_dated_when_the_invoice_was_delivered():
    """T0 (`DataOraRicezione`) is when SdI received the file; T1
    (`DataOraConsegna`) is the delivery. The first date in document order is
    always T0, so the trail said "delivered" at the time it was sent."""
    receipt = parse_sdi_receipt(_b2b(
        "RicevutaConsegna",
        "<DataOraRicezione>2026-12-01T10:00:00.000+01:00</DataOraRicezione>"
        "<DataOraConsegna>2026-12-01T10:05:00.000+01:00</DataOraConsegna>"
        "<Destinatario><Codice>ABCDEFG</Codice><Descrizione>Destinatario Srl</Descrizione></Destinatario>"))

    assert receipt.at.isoformat() == "2026-12-01T10:05:00+01:00"
    assert receipt.received_at.isoformat() == "2026-12-01T10:00:00+01:00"
    # The recipient's name is not what the receipt has to say.
    assert receipt.note is None
    assert receipt.to_notification().message is None


def test_the_customers_reason_for_refusing_is_the_note():
    receipt = parse_sdi_receipt(
        '<types:NotificaEsito xmlns:types="http://www.fatturapa.gov.it/sdi/messaggi/v1.0" versione="1.0">'
        "<IdentificativoSdI>111</IdentificativoSdI><NomeFile>IT01234567890_11111.xml</NomeFile>"
        "<EsitoCommittente><IdentificativoSdI>111</IdentificativoSdI><Esito>EC02</Esito>"
        "<Descrizione>Importo non concordato</Descrizione></EsitoCommittente>"
        "<MessageId>1</MessageId></types:NotificaEsito>")

    assert not receipt.positive
    assert receipt.note == "Importo non concordato"


def test_the_attestation_is_a_final_non_delivery_not_a_generic_receipt():
    """`AttestazioneTrasmissioneFattura` follows a failed delivery to the PA: it
    used to map to a generic receipt, i.e. back to SENT, and applying it after
    the MC it follows raised IllegalTransition."""
    from einvoice import InvoiceState, Lifecycle

    attestation = parse_sdi_receipt(
        '<types:AttestazioneTrasmissioneFattura xmlns:types="http://www.fatturapa.gov.it/sdi/messaggi/v1.0">'
        "<IdentificativoSdI>111</IdentificativoSdI><NomeFile>IT01234567890_11111.xml</NomeFile>"
        "<DataOraRicezione>2026-12-01T10:00:00+01:00</DataOraRicezione>"
        "<MessageId>1</MessageId><HashFileOriginale>abc</HashFileOriginale>"
        "</types:AttestazioneTrasmissioneFattura>")
    assert attestation.type is NotificationType.NOT_DELIVERED

    lifecycle = Lifecycle(InvoiceState.SENT)
    lifecycle.apply(Notification(type=NotificationType.NOT_DELIVERED))
    lifecycle.apply(attestation.to_notification())
    assert lifecycle.state is InvoiceState.NOT_DELIVERED


@pytest.mark.parametrize("name", ["IT01234567890_00001_MT_001.xml", "IT01234567890_00001_SE_001.xml"])
def test_the_files_of_the_receiving_side_are_recognised(name):
    assert receipt_kind_from_filename(name) == name.split("_")[2]


@pytest.mark.parametrize("root", ["MetadatiInvioFile", "FileMetadati", "ScartoEsitoCommittente"])
def test_metadata_and_outcome_rejections_parse_without_moving_an_issued_invoice(root):
    from einvoice import InvoiceState, Lifecycle

    receipt = parse_sdi_receipt(f"<{root}><IdentificativoSdI>9</IdentificativoSdI></{root}>")
    lifecycle = Lifecycle(InvoiceState.DELIVERED)
    lifecycle.apply(receipt.to_notification())
    assert lifecycle.state is InvoiceState.DELIVERED


# ── l'ora senza fuso ───────────────────────────────────────────────────────


def _received(when: str) -> datetime | None:
    return parse_sdi_receipt(
        "<RicevutaConsegna><IdentificativoSdI>1</IdentificativoSdI>"
        f"<DataOraRicezione>{when}</DataOraRicezione></RicevutaConsegna>").received_at


@pytest.mark.parametrize("written, instant", [
    ("2026-12-20T10:30:00", "2026-12-20T09:30:00+00:00"),        # ora solare
    ("2026-07-20T10:30:00", "2026-07-20T08:30:00+00:00"),        # ora legale
    ("2026-12-20-10:30", "2026-12-20T09:30:00+00:00"),           # la forma delle specifiche
    ("2026-03-29T01:59:00", "2026-03-29T00:59:00+00:00"),        # la notte del cambio
    ("2026-03-29T03:00:00", "2026-03-29T01:00:00+00:00"),
    ("2026-10-25T03:00:00", "2026-10-25T02:00:00+00:00"),
    ("2026-12-20T10:30:00Z", "2026-12-20T10:30:00+00:00"),       # chi il fuso lo dice
    ("2026-12-20T10:30:00.000+01:00", "2026-12-20T09:30:00+00:00"),
])
def test_a_time_without_a_zone_is_italian(written, instant):
    """Senza fuso l'istante valeva quello del server, e non si confrontava con gli altri."""
    read = _received(written)
    assert read is not None and read.utcoffset() is not None
    assert read == datetime.fromisoformat(instant)


def test_receipts_with_and_without_a_zone_have_an_order():
    times = [_received(w) for w in ("2026-12-20T10:30:00", "2026-12-20T09:00:00Z", "2026-12-20-08:00")]
    assert [t.hour for t in sorted(times)] == [8, 9, 10]


def test_the_italian_clock_is_that_of_the_time_zone_archive():
    zone = pytest.importorskip("zoneinfo").ZoneInfo("Europe/Rome")
    for day in range(0, 366 * 6):
        when = datetime(2024, 1, 1, 12) + timedelta(days=day)
        assert italian_time(when).utcoffset() == when.replace(tzinfo=zone).utcoffset()
