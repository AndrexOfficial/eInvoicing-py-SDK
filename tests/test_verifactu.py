"""VERI*FACTU: the fingerprint against the AEAT's worked examples, the records
against the official schemas, the answer, the QR and the flow control.

The judges are the AEAT's: the three examples of «Detalle de las
especificaciones técnicas para generación de la huella o hash» v0.1.2 (input
and expected output, character for character), the schemas
``SuministroLR.xsd`` / ``SuministroInformacion.xsd`` / ``RespuestaSuministro.xsd``
(tikeV1.0) and the URL examples of the QR specification v0.5.0 — all
vendored in ``tests/schemas/verifactu`` (see the README there).
"""
from __future__ import annotations

import dataclasses
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

from einvoice import (
    Address,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    VatNature,
    WithholdingTax,
)
from einvoice.errors import ValidationError
from einvoice.verifactu import (
    ERRORS_ACCEPTED,
    ERRORS_REJECTING_RECORD,
    ERRORS_REJECTING_SUBMISSION,
    MAX_RECORDS,
    Chain,
    Counterparty,
    FlowControl,
    ForeignId,
    InvoiceId,
    InvoiceRecord,
    PreviousRecord,
    SoftwareInfo,
    TaxLine,
    VerifactuFault,
    VerifactuRenderer,
    build_submission,
    cancellation_record,
    error_category,
    fingerprint,
    fingerprint_input,
    invoice_record,
    parse_response,
    qr_png,
    qr_svg,
    qr_url,
    qr_url_for,
    record_for_invoice,
    soap_envelope,
)

SCHEMAS = Path(__file__).parent / "schemas" / "verifactu"
SI = "{https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws/SuministroInformacion.xsd}"


def _schema(name: str) -> etree.XMLSchema:
    info = (SCHEMAS / "SuministroInformacion.xsd").read_text(encoding="utf-8").replace(
        "http://www.w3.org/TR/xmldsig-core/xmldsig-core-schema.xsd",
        (SCHEMAS / "xmldsig-core-schema.xsd").as_uri())

    class _Local(etree.Resolver):
        def resolve(self, url, pubid, context):
            if url.endswith("SuministroInformacion.xsd"):
                return self.resolve_string(info.encode("utf-8"), context)
            return None

    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False)
    parser.resolvers.add(_Local())
    source = (SCHEMAS / name).read_bytes()
    return etree.XMLSchema(etree.fromstring(source, parser, base_url=SCHEMAS.as_uri() + "/"))


SUBMISSION_SCHEMA = _schema("SuministroLR.xsd")
RESPONSE_SCHEMA = _schema("RespuestaSuministro.xsd")


def assert_valid(xml: bytes, schema: etree.XMLSchema = SUBMISSION_SCHEMA) -> etree._Element:
    doc = etree.fromstring(xml)
    if not schema.validate(doc):
        pytest.fail("non conforme allo schema AEAT:\n" + "\n".join(
            f"  riga {e.line}: {e.message}" for e in schema.error_log))
    return doc


CET = timezone(timedelta(hours=1))
SOFTWARE = SoftwareInfo(producer_name="Productor de Software SL", producer_nif="89890001K",
                        name="MiTPV", system_id="77", version="1.0.03",
                        installation_number="383")


# ── the fingerprint: the AEAT's own worked examples ────────────────────────


def _example(number: str, when: str, previous: str = "") -> dict[str, str]:
    return {"IDEmisorFactura": "89890001K", "NumSerieFactura": number,
            "FechaExpedicionFactura": "01-01-2024", "TipoFactura": "F1",
            "CuotaTotal": "12.35", "ImporteTotal": "123.45", "Huella": previous,
            "FechaHoraHusoGenRegistro": when}


CASE_1 = "3C464DAF61ACB827C65FDA19F352A4E3BDC2C640E9E9FC4CC058073F38F12F60"
CASE_2 = "F7B94CFD8924EDFF273501B01EE5153E4CE8F259766F88CF6ACB8935802A2B97"
CASE_3 = "177547C0D57AC74748561D054A9CEC14B4C4EA23D1BEFD6F2E69E3A388F90C68"


def test_case_1_first_record_of_a_system():
    fields = _example("12345678/G33", "2024-01-01T19:20:30+01:00")
    assert fingerprint_input(fields) == (
        "IDEmisorFactura=89890001K&NumSerieFactura=12345678/G33&FechaExpedicionFactura="
        "01-01-2024&TipoFactura=F1&CuotaTotal=12.35&ImporteTotal=123.45&Huella=&"
        "FechaHoraHusoGenRegistro=2024-01-01T19:20:30+01:00")
    assert fingerprint(fields) == CASE_1


def test_case_2_a_record_chained_to_the_previous_one():
    assert fingerprint(_example("12345679/G34", "2024-01-01T19:20:35+01:00", CASE_1)) == CASE_2


def test_case_3_a_cancellation_chained_to_the_previous_one():
    fields = {"IDEmisorFacturaAnulada": "89890001K", "NumSerieFacturaAnulada": "12345679/G34",
              "FechaExpedicionFacturaAnulada": "01-01-2024", "Huella": CASE_2,
              "FechaHoraHusoGenRegistro": "2024-01-01T19:20:40+01:00"}
    assert fingerprint(fields) == CASE_3


def _bare_record(number: str, at: datetime, previous: PreviousRecord | None) -> InvoiceRecord:
    """The examples as records: built directly, because their dates (2024-01-01)
    predate the Order and :func:`invoice_record` rightly refuses them."""
    return InvoiceRecord(
        invoice=InvoiceId("89890001K", number, date(2024, 1, 1)), issuer_name="Empresa",
        invoice_type="F1", description="Ejemplo",
        breakdown=(TaxLine(base=Decimal("111.10"), rate=Decimal("10"), amount=Decimal("12.35")),),
        total_tax=Decimal("12.35"), total_amount=Decimal("123.45"), previous=previous,
        software=SOFTWARE, generated_at=at, fingerprint="")


def test_the_records_reproduce_the_examples_field_by_field():
    """Same three cases, from the dataclasses: proves the record → string
    mapping (date format, two-decimal amounts, empty previous hash)."""
    first = _bare_record("12345678/G33", datetime(2024, 1, 1, 19, 20, 30, tzinfo=CET), None)
    assert fingerprint(first) == CASE_1
    second = _bare_record("12345679/G34", datetime(2024, 1, 1, 19, 20, 35, tzinfo=CET),
                          PreviousRecord(first.invoice, CASE_1))
    assert fingerprint(second) == CASE_2
    cancel = cancellation_record(
        InvoiceId("89890001K", "12345679/G34", date(2024, 1, 1)),
        previous=PreviousRecord(second.invoice, CASE_2), software=SOFTWARE,
        generated_at=datetime(2024, 1, 1, 19, 20, 40, tzinfo=CET))
    assert cancel.fingerprint == CASE_3


def test_a_naive_timestamp_is_refused():
    with pytest.raises(ValidationError, match="fuso"):
        fingerprint(_bare_record("1", datetime(2024, 1, 1, 19, 20, 30), None))


# ── records ────────────────────────────────────────────────────────────────


ISSUE = date(2026, 11, 30)
AT = datetime(2026, 11, 30, 21, 15, 2, tzinfo=CET)
BUYER = Counterparty("Cliente SL", nif="B12345674")


def _record(**kw) -> InvoiceRecord:
    number = kw.pop("number", "A-2026/157")
    base = {"issuer_name": "Restaurante El Sol SL", "invoice_type": "F1",
                "description": "Comida de empresa",
                "breakdown": [TaxLine(base=Decimal("100"), rate=Decimal("10"), amount=Decimal("10"))],
                "previous": None, "software": SOFTWARE, "generated_at": AT, "recipients": [BUYER]}
    base.update(kw)
    return invoice_record(InvoiceId("89890001K", number, ISSUE), **base)


def test_totals_are_the_formula_the_aeat_checks():
    record = _record(breakdown=[
        TaxLine(base=Decimal("100"), rate=Decimal("10"), amount=Decimal("10"),
                surcharge_rate=Decimal("1.4"), surcharge_amount=Decimal("1.40")),
        TaxLine(base=Decimal("50"), rate=Decimal("21"), amount=Decimal("10.50")),
        TaxLine(base=Decimal("20"), exemption="E1")])
    assert record.total_tax == Decimal("21.90")           # quotas + surcharge
    assert record.total_amount == Decimal("191.90")       # bases + quotas + surcharge
    assert record.fingerprint == fingerprint(record) and len(record.fingerprint) == 64


SUBMISSIONS = {
    "f1": lambda: [_record()],
    "f2_simplified": lambda: [_record(invoice_type="F2", recipients=[],
                                      no_recipient_art_61d=True)],
    "r1_by_differences": lambda: [_record(
        invoice_type="R1", correction_type="I",
        corrected=[InvoiceId("89890001K", "A-2026/150", date(2026, 11, 20))],
        breakdown=[TaxLine(base=Decimal("-20"), rate=Decimal("10"), amount=Decimal("-2"))])],
    "r4_by_substitution": lambda: [_record(
        invoice_type="R4", correction_type="S",
        corrected=[InvoiceId("89890001K", "A-2026/150", date(2026, 11, 20))],
        corrected_base=Decimal("120"), corrected_tax=Decimal("12"))],
    "f3_replacing_simplified": lambda: [_record(
        invoice_type="F3", replaced=[InvoiceId("89890001K", "T-881", date(2026, 11, 29))])],
    "foreign_recipient_and_exemptions": lambda: [_record(
        recipients=[Counterparty("Trattoria Roma Srl", foreign=ForeignId("02", "IT07643520567", "IT"))],
        breakdown=[TaxLine(base=Decimal("300"), regime="01", exemption="E5"),
                   TaxLine(base=Decimal("40"), operation="N2"),
                   TaxLine(base=Decimal("10"), rate=Decimal("0"), amount=Decimal("0"),
                           operation="S2")])],
    "everything_optional": lambda: [_record(
        operation_date=date(2026, 11, 28), external_ref="TPV-1-000157", issued_by="T",
        third_party=Counterparty("Asesoría SL", nif="A28015865"), coupon=False,
        simplified_art_7273=True, agreement_number="ACU-2026-1", system_agreement_id="SIS-1")],
    "amendment_after_rejection": lambda: [_record(amendment=True, previous_rejection="S")],
    "with_cancellation": lambda: (lambda r: [r, cancellation_record(
        r.invoice, previous=r.link, software=SOFTWARE, generated_at=AT + timedelta(seconds=5),
        external_ref="anula-157", generated_by="E", generator=Counterparty("Empresa", nif="89890001K"))])(
        _record()),
    "cancellation_without_previous_record": lambda: [cancellation_record(
        InvoiceId("89890001K", "A-2026/9", ISSUE), previous=None, software=SOFTWARE,
        generated_at=AT, no_previous_record=True, previous_rejection=True)],
}


@pytest.mark.parametrize("case", sorted(SUBMISSIONS))
def test_every_submission_passes_the_official_schema(case):
    records = SUBMISSIONS[case]()
    xml = build_submission(records, taxpayer_name="Restaurante El Sol SL", taxpayer_nif="89890001K")
    doc = assert_valid(xml)
    for record, holder in zip(records, doc.findall("{*}RegistroFactura"), strict=True):
        assert holder[0].findtext(f"{SI}Huella") == record.fingerprint


def test_the_header_carries_representative_incident_and_end_date():
    xml = build_submission([_record()], taxpayer_name="Restaurante El Sol SL",
                           taxpayer_nif="89890001K", incident=True,
                           representative=Counterparty("Gestoría SL", nif="B12345674"),
                           verifactu_end=date(2026, 12, 31))
    doc = assert_valid(xml)
    header = doc.find("{*}Cabecera")
    assert header.findtext(f"{SI}Representante/{SI}NIF") == "B12345674"
    assert header.findtext(f"{SI}RemisionVoluntaria/{SI}FechaFinVeriFactu") == "31-12-2026"
    assert header.findtext(f"{SI}RemisionVoluntaria/{SI}Incidencia") == "S"


def test_the_written_amounts_are_the_fingerprinted_amounts():
    record = _record()
    doc = assert_valid(build_submission([record], taxpayer_name="X", taxpayer_nif="89890001K"))
    alta = doc.find(f"{{*}}RegistroFactura/{SI}RegistroAlta")
    written = {name: alta.findtext(f"{SI}{name}") for name in ("CuotaTotal", "ImporteTotal")}
    assert f"CuotaTotal={written['CuotaTotal']}&ImporteTotal={written['ImporteTotal']}" \
        in fingerprint_input(record)
    assert alta.findtext(f"{SI}FechaHoraHusoGenRegistro") == "2026-11-30T21:15:02+01:00"
    assert alta.findtext(f"{SI}Encadenamiento/{SI}PrimerRegistro") == "S"


@pytest.mark.parametrize("kwargs,message", [
    ({"invoice_type": "F9"}, "TipoFactura"),
    ({"invoice_type": "R1"}, "TipoRectificativa"),
    ({"invoice_type": "R1", "correction_type": "S"}, "ImporteRectificacion"),
    ({"invoice_type": "F2"}, "non ammette Destinatarios"),
    ({"recipients": []}, "almeno un destinatario"),
    ({"breakdown": [TaxLine(base=Decimal("100"), rate=Decimal("12"), amount=Decimal("12"))]},
     "aliquota IVA 12"),
    ({"breakdown": [TaxLine(base=Decimal("100"), rate=Decimal("21"), amount=Decimal("21"),
                            surcharge_rate=Decimal("1.4"))]}, "recargo"),
    ({"breakdown": [TaxLine(base=Decimal("10"), rate=Decimal("10"), amount=Decimal("1"),
                            operation="N1")]}, "non soggetta"),
    ({"breakdown": [TaxLine(base=Decimal("10"), rate=Decimal("10"), amount=Decimal("1"),
                            exemption="E1")]}, "esente"),
    ({"breakdown": [TaxLine(base=Decimal("1"), rate=Decimal("10"), amount=Decimal("0.1"))] * 13},
     "da 1 a 12"),
    ({"amendment": False, "previous_rejection": "X"}, "Subsanacion"),
    ({"coupon": True}, "Cupon"),
])
def test_combinations_the_aeat_rejects_are_refused_before_sending(kwargs, message):
    with pytest.raises(ValidationError, match=message):
        _record(**kwargs)


def test_the_temporary_rates_are_admitted_only_in_their_window():
    five = [TaxLine(base=Decimal("100"), rate=Decimal("5"), amount=Decimal("5"))]
    with pytest.raises(ValidationError, match="aliquota IVA 5"):
        _record(breakdown=five)
    record = _record(breakdown=five, operation_date=date(2024, 6, 1))
    assert record.breakdown[0].rate == 5


@pytest.mark.parametrize("number", ['A"1', "A'1", "A<1", "A>1", "A=1", "Ñ-1", ""])
def test_a_number_with_characters_the_aeat_refuses_is_refused(number):
    with pytest.raises(ValidationError):
        InvoiceId("89890001K", number, ISSUE)


def test_dates_before_the_order_are_refused():
    with pytest.raises(ValidationError, match="28/10/2024"):
        invoice_record(InvoiceId("89890001K", "1", date(2024, 10, 27)), issuer_name="X",
                       invoice_type="F2", description="x",
                       breakdown=[TaxLine(base=Decimal("1"), rate=Decimal("21"), amount=Decimal("0.21"))],
                       previous=None, software=SOFTWARE, generated_at=AT)


def test_a_submission_holds_one_taxpayer_and_at_most_a_thousand_records():
    record = _record()
    with pytest.raises(ValidationError, match="NIF diverso"):
        build_submission([record], taxpayer_name="Otro", taxpayer_nif="B12345674")
    with pytest.raises(ValidationError, match=str(MAX_RECORDS)):
        build_submission([record] * (MAX_RECORDS + 1), taxpayer_name="X", taxpayer_nif="89890001K")


def test_the_software_identifier_is_two_capitals_or_digits():
    with pytest.raises(ValidationError, match="IdSistemaInformatico"):
        dataclasses.replace(SOFTWARE, system_id="Ñ1")


# ── the chain ──────────────────────────────────────────────────────────────


def test_the_chain_links_each_record_to_the_previous_one():
    chain = Chain()
    first = _record()
    chain.append(first)
    second = _record(number="A-2026/158", previous=chain.last,
                     generated_at=AT + timedelta(seconds=3))
    chain.append(second)
    cancel = cancellation_record(first.invoice, previous=chain.last, software=SOFTWARE,
                                 generated_at=AT + timedelta(seconds=9))
    chain.append(cancel)
    xml = build_submission(chain.records, taxpayer_name="X", taxpayer_nif="89890001K")
    doc = assert_valid(xml)
    previous = [r[0].findtext(f".//{SI}RegistroAnterior/{SI}Huella")
                for r in doc.findall("{*}RegistroFactura")]
    assert previous == [None, first.fingerprint, second.fingerprint]
    assert PreviousRecord.from_dict(chain.last.to_dict()) == chain.last


def test_a_record_built_on_a_stale_link_is_refused_by_the_chain():
    chain = Chain()
    first = _record()
    chain.append(first)
    stale = _record(number="A-2026/158", previous=None)
    with pytest.raises(ValidationError, match="catena"):
        chain.append(stale)


# ── from an invoice ────────────────────────────────────────────────────────


SELLER = Party(name="Restaurante El Sol SL", vat_number="89890001K", country_code="ES",
               address=Address("Calle Mayor 1", "28013", "Madrid", "Madrid", "ES"))
BUYER_PARTY = Party(name="Cliente SL", vat_number="B12345674", country_code="ES",
                    address=Address("Calle Luna 3", "28004", "Madrid", "Madrid", "ES"))


def _invoice(**kw) -> Invoice:
    base = {"number": "A-2026/157", "date": ISSUE, "seller": SELLER, "buyer": BUYER_PARTY,
                "lines": [LineItem("Menú", 10, Decimal("12.50"), 10), LineItem("Vino", 2, Decimal("8"), 21)]}
    base.update(kw)
    return Invoice(**base)


def test_an_invoice_becomes_an_f1_with_its_vat_buckets():
    record = record_for_invoice(_invoice(), software=SOFTWARE, previous=None, generated_at=AT)
    assert record.invoice_type == "F1"
    assert [(ln.rate, ln.base, ln.amount) for ln in record.breakdown] == [
        (Decimal("10"), Decimal("125.00"), Decimal("12.50")),
        (Decimal("21"), Decimal("16.00"), Decimal("3.36"))]
    assert record.total_amount == _invoice().total_document()
    assert record.recipients == (Counterparty("Cliente SL", nif="B12345674"),)
    assert_valid(build_submission([record], taxpayer_name="X", taxpayer_nif="89890001K"))


def test_the_withholding_stays_out_of_the_record():
    invoice = _invoice(lines=[LineItem("Asesoría", 1, Decimal("1000"), 21)],
                       withholdings=[WithholdingTax(amount=Decimal("150"), rate=Decimal("15"))])
    record = record_for_invoice(invoice, software=SOFTWARE, previous=None, generated_at=AT)
    assert record.total_amount == Decimal("1210.00")


def test_a_simplified_invoice_has_no_recipient():
    record = record_for_invoice(_invoice(document_type=DocumentType.SIMPLIFIED_INVOICE),
                                software=SOFTWARE, previous=None, generated_at=AT)
    assert (record.invoice_type, record.recipients) == ("F2", ())


def test_a_credit_note_needs_its_reason_and_goes_negative_by_differences():
    note = _invoice(number="R-1", document_type=DocumentType.CREDIT_NOTE,
                    lines=[LineItem("Menú", 2, Decimal("12.50"), 10)],
                    references=[DocumentReference(kind="invoice", doc_id="A-2026/157", date=ISSUE)])
    with pytest.raises(ValidationError, match="R1, R2, R3 o R4"):
        record_for_invoice(note, software=SOFTWARE, previous=None, generated_at=AT)
    record = record_for_invoice(note, software=SOFTWARE, previous=None, generated_at=AT,
                                invoice_type="R1")
    assert record.correction_type == "I"
    assert record.total_amount == Decimal("-27.50")
    assert record.corrected == (InvoiceId("89890001K", "A-2026/157", ISSUE),)
    assert_valid(build_submission([record], taxpayer_name="X", taxpayer_nif="89890001K"))


def test_zero_rated_natures_map_to_the_aeat_codes():
    invoice = _invoice(buyer=dataclasses.replace(BUYER_PARTY, country_code="IT", vat_number="07643520567",
                                                 address=Address("Via Roma 1", "20100", "Milano", "MI", "IT")),
                       lines=[LineItem("Export", 1, Decimal("10"), 0, nature=VatNature.NOT_TAXABLE_EXPORT),
                              LineItem("Intra", 1, Decimal("10"), 0, nature=VatNature.NOT_TAXABLE),
                              LineItem("Fuori campo", 1, Decimal("10"), 0, nature=VatNature.NOT_SUBJECT_ART7),
                              LineItem("Rottami", 1, Decimal("10"), 0, nature=VatNature.REVERSE_CHARGE)])
    record = record_for_invoice(invoice, software=SOFTWARE, previous=None, generated_at=AT)
    assert [(ln.regime, ln.exemption or ln.operation) for ln in record.breakdown] == [
        ("02", "E2"), ("01", "E5"), ("01", "N2"), ("01", "S2")]
    assert record.recipients[0].foreign == ForeignId("02", "IT07643520567", "IT")
    assert_valid(build_submission([record], taxpayer_name="X", taxpayer_nif="89890001K"))


def test_a_margin_scheme_line_wants_an_explicit_breakdown():
    invoice = _invoice(lines=[LineItem("Usado", 1, Decimal("10"), 0, nature=VatNature.MARGIN)])
    with pytest.raises(ValidationError, match="breakdown"):
        record_for_invoice(invoice, software=SOFTWARE, previous=None, generated_at=AT)


def test_the_renderer_writes_one_record_and_moves_the_chain():
    renderer = VerifactuRenderer(software=SOFTWARE, previous=None, generated_at=AT)
    rendered = renderer.render(_invoice())
    assert rendered.standard == "verifactu"
    assert_valid(rendered.content)
    assert renderer.last_record is not None
    assert renderer.previous == renderer.last_record.link


# ── the answer ─────────────────────────────────────────────────────────────


R = "https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws"


def _answer(status: str, lines: str, wait: int = 60) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<env:Envelope xmlns:env="http://schemas.xmlsoap.org/soap/envelope/"><env:Header/><env:Body>
<tikR:RespuestaRegFactuSistemaFacturacion xmlns:tikR="{R}/RespuestaSuministro.xsd" xmlns:tik="{R}/SuministroInformacion.xsd">
<tikR:CSV>A-YDSW8NLFLANWPM</tikR:CSV>
<tikR:DatosPresentacion><tik:NIFPresentador>89890001K</tik:NIFPresentador><tik:TimestampPresentacion>2026-11-30T21:15:05+01:00</tik:TimestampPresentacion></tikR:DatosPresentacion>
<tikR:Cabecera><tik:ObligadoEmision><tik:NombreRazon>Restaurante El Sol SL</tik:NombreRazon><tik:NIF>89890001K</tik:NIF></tik:ObligadoEmision></tikR:Cabecera>
<tikR:TiempoEsperaEnvio>{wait}</tikR:TiempoEsperaEnvio>
<tikR:EstadoEnvio>{status}</tikR:EstadoEnvio>
{lines}
</tikR:RespuestaRegFactuSistemaFacturacion></env:Body></env:Envelope>""".encode()


def _line(number: str, status: str, code: str = "", extra: str = "") -> str:
    error = (f"<tikR:CodigoErrorRegistro>{code}</tikR:CodigoErrorRegistro>"
             f"<tikR:DescripcionErrorRegistro>Descripción {code}</tikR:DescripcionErrorRegistro>"
             if code else "")
    return (f"<tikR:RespuestaLinea><tikR:IDFactura><tik:IDEmisorFactura>89890001K</tik:IDEmisorFactura>"
            f"<tik:NumSerieFactura>{number}</tik:NumSerieFactura><tik:FechaExpedicionFactura>30-11-2026"
            f"</tik:FechaExpedicionFactura></tikR:IDFactura><tikR:Operacion><tik:TipoOperacion>Alta"
            f"</tik:TipoOperacion></tikR:Operacion><tikR:EstadoRegistro>{status}</tikR:EstadoRegistro>"
            f"{error}{extra}</tikR:RespuestaLinea>")


def _body(xml: bytes) -> bytes:
    return etree.tostring(etree.fromstring(xml).find(".//{*}RespuestaRegFactuSistemaFacturacion"))


def test_a_mixed_answer_is_read_record_by_record():
    duplicate = ("<tikR:RegistroDuplicado><tik:IdPeticionRegistroDuplicado>202611301234"
                 "</tik:IdPeticionRegistroDuplicado><tik:EstadoRegistroDuplicado>Correcta"
                 "</tik:EstadoRegistroDuplicado></tikR:RegistroDuplicado>")
    xml = _answer("ParcialmenteCorrecto", _line("A-1", "Correcto") + _line("A-2", "AceptadoConErrores", "2000")
                  + _line("A-3", "Incorrecto", "3000", duplicate) + _line("A-4", "AceptadoConErrores", "2004"),
                  wait=90)
    assert_valid(_body(xml), RESPONSE_SCHEMA)       # the fixture has the real shape
    answer = parse_response(xml)
    assert (answer.status, answer.wait_seconds, answer.csv) == ("ParcialmenteCorrecto", 90, "A-YDSW8NLFLANWPM")
    assert answer.submitted_at == datetime(2026, 11, 30, 21, 15, 5, tzinfo=CET)
    a1, a2, a3, a4 = answer.records
    assert a1.accepted and not a1.needs_amendment
    assert a2.accepted and a2.needs_amendment and a2.error_code == 2000
    assert not a3.accepted and a3.duplicate_status == "Correcta"
    assert a4.accepted and not a4.needs_amendment          # 2004 needs no amendment
    assert answer.rejected == (a3,) and answer.outcome_for("A-2") is a2
    assert a1.invoice == InvoiceId("89890001K", "A-1", ISSUE)


@pytest.mark.parametrize("faultcode,retryable", [("env:Client", False), ("env:Server", True)])
def test_a_soap_fault_rejects_the_whole_message(faultcode, retryable):
    fault = f"""<env:Envelope xmlns:env="http://schemas.xmlsoap.org/soap/envelope/"><env:Body><env:Fault>
<faultcode>{faultcode}</faultcode><faultstring>Codigo[4104].El NIF del titular en la cabecera no está identificado.</faultstring>
</env:Fault></env:Body></env:Envelope>""".encode()
    with pytest.raises(VerifactuFault) as info:
        parse_response(fault)
    assert info.value.code == 4104 and info.value.retryable is retryable
    assert error_category(info.value.code) == "submission"


def test_the_error_families_are_those_of_the_official_list():
    """``errores.properties`` (tikeV1.0), vendored: three headed sections."""
    text = (SCHEMAS / "errores.properties").read_bytes().decode("latin-1")
    sections = re.split(r"\*{5,}[^\n]*\*{5,}", text)[1:]
    codes = [{int(m) for m in re.findall(r"^\s*(\d+)\s*=", s, re.M)} for s in sections]
    assert codes == [set(ERRORS_REJECTING_SUBMISSION), set(ERRORS_REJECTING_RECORD), set(ERRORS_ACCEPTED)]
    assert error_category(1100) == "record" and error_category(2001) == "accepted"
    assert error_category(9999) is None


# ── flow control ───────────────────────────────────────────────────────────


def test_flow_control_waits_or_fills_a_batch_whichever_comes_first():
    flow = FlowControl()
    t0 = datetime(2026, 11, 30, 21, 0, tzinfo=CET)
    assert flow.can_send(1, t0)                      # nothing sent yet
    flow.sent(t0, parse_response(_answer("Correcto", _line("A-1", "Correcto"), wait=120)))
    assert flow.wait_seconds == 120 and flow.next_send_at() == t0 + timedelta(seconds=120)
    assert not flow.can_send(5, t0 + timedelta(seconds=60))
    assert flow.can_send(MAX_RECORDS, t0 + timedelta(seconds=60))   # a full batch goes
    assert flow.can_send(5, t0 + timedelta(seconds=120))
    assert not flow.can_send(0, t0 + timedelta(seconds=500))
    assert flow.batch_size(2500) == MAX_RECORDS


# ── the QR ─────────────────────────────────────────────────────────────────


def test_the_qr_url_matches_the_specification_examples():
    """The values of the examples in §4 and §8 of the QR specification v0.5.0,
    written in the §5 format «importe=NNNNNNNNN.DD» (the examples print 241.4;
    the amount is always written with the record's two decimals)."""
    assert qr_url("89890001K", "12345678&G33", date(2024, 1, 1), Decimal("241.4"), production=False) == (
        "https://prewww2.aeat.es/wlpl/TIKE-CONT/ValidarQR?nif=89890001K&numserie=12345678%26G33"
        "&fecha=01-01-2024&importe=241.40")
    assert qr_url("89890001K", "12345678-G33", date(2024, 9, 1), Decimal("241.4")) == (
        "https://www2.agenciatributaria.gob.es/wlpl/TIKE-CONT/ValidarQR?nif=89890001K"
        "&numserie=12345678-G33&fecha=01-09-2024&importe=241.40")


def test_the_qr_of_a_record_carries_its_total():
    record = _record()
    assert qr_url_for(record).endswith("&importe=110.00")
    assert "formato=" not in qr_url_for(record)


def test_the_qr_is_drawn_at_error_level_m():
    import segno

    url = qr_url_for(_record())
    assert segno.make_qr(url, error="m", boost_error=False).error == "M"
    assert qr_svg(url).startswith("<svg")
    assert qr_png(url)[:8] == b"\x89PNG\r\n\x1a\n"


def test_the_envelope_wraps_the_message():
    body = build_submission([_record()], taxpayer_name="X", taxpayer_nif="89890001K")
    envelope = etree.fromstring(soap_envelope(body))
    assert envelope.tag == "{http://schemas.xmlsoap.org/soap/envelope/}Envelope"
    assert_valid(etree.tostring(envelope.find(".//{*}RegFactuSistemaFacturacion")))
