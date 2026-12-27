"""Il contenuto di una fattura francese, con le regole che la piattaforma applica dopo.

Le regole sono quelle di FNFE-MPE, versione 1.4.0.4, in https://github.com/fnfempe/France_RFE
(``BR-FR-Flux2-Schematron-UBL.sch`` e ``-CII.sch``), lette il 2026-12-26. Le due fatture di partenza sono quelle di
``test_adapter_esker.py``, e le regole le accettano; ogni caso ne cambia un pezzo, nelle due sintassi.
"""
from __future__ import annotations

import asyncio
import re
import warnings

import pytest
from test_adapter_esker import APP, CII, UBL, changed, invoice

from einvoice.errors import ValidationError
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._french_invoice import french_invoice_in, refusals, warn_of_refusals
from wire_tools import ScriptedWire

#: Che cosa cambia nella UBL, e che cosa nella CII: prima e dopo.
Change = tuple[tuple[str, str], tuple[str, str]]

#: La riga che la CII di partenza non ha.
_LINE = """<ram:IncludedSupplyChainTradeLineItem><ram:AssociatedDocumentLineDocument><ram:LineID>1</ram:LineID>
</ram:AssociatedDocumentLineDocument><ram:SpecifiedLineTradeAgreement><ram:NetPriceProductTradePrice>
<ram:ChargeAmount>40.00</ram:ChargeAmount></ram:NetPriceProductTradePrice></ram:SpecifiedLineTradeAgreement>
<ram:SpecifiedLineTradeDelivery><ram:BilledQuantity unitCode="HUR">250</ram:BilledQuantity></ram:SpecifiedLineTradeDelivery>
<ram:SpecifiedLineTradeSettlement></ram:SpecifiedLineTradeSettlement></ram:IncludedSupplyChainTradeLineItem>"""
_STARTS = (UBL, CII.replace("<ram:ApplicableHeaderTradeAgreement>", f"{_LINE}<ram:ApplicableHeaderTradeAgreement>"))
_NUMBER, _QDT = "F202500003", "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"


def _both(before: str, after: str) -> Change:
    return (before, after), (before, after)


def _put(ubl: str, ubl_mark: str, cii: str, cii_mark: str) -> Change:
    """Un pezzo in più, prima di un segno."""
    return (ubl_mark, ubl + ubl_mark), (cii_mark, cii + cii_mark)


def _kind(code: str) -> Change:
    return ("<cbc:InvoiceTypeCode>380<", f"<cbc:InvoiceTypeCode>{code}<"), ("<ram:TypeCode>380<", f"<ram:TypeCode>{code}<")


def _mode(code: str) -> Change:
    return ("<cbc:ProfileID>S1<", f"<cbc:ProfileID>{code}<"), ("<ram:ID>S1<", f"<ram:ID>{code}<")


def _note(code: str, text: str) -> Change:
    return _put(f"<cbc:Note>#{code}#{text}</cbc:Note>", "<cbc:DocumentCurrencyCode>",
                f"<ram:IncludedNote><ram:Content>{text}</ram:Content><ram:SubjectCode>{code}</ram:SubjectCode></ram:IncludedNote>",
                "\n</rsm:ExchangedDocument>")


def _due(day: str) -> Change:
    when = f'<udt:DateTimeString format="102">{day.replace("-", "")}</udt:DateTimeString>'
    return ("2025-07-31", day), _put("", "", f"<ram:SpecifiedTradePaymentTerms><ram:DueDateDateTime>{when}</ram:DueDateDateTime>"
                                             "</ram:SpecifiedTradePaymentTerms>",
                                     "<ram:SpecifiedTradeSettlementHeaderMonetarySummation>")[1]


def _currency(ubl: str, cii: str) -> Change:
    return ("<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>", ubl), ("<ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>", cii)


def _earlier(number: str = "F202500001", day: str = "2025-06-01", *, on: str = "header", times: int = 1) -> Change:
    """La fattura che questa corregge, in testa o su una riga."""
    ubl = f"<cbc:ID>{number}</cbc:ID>" + (day and f"<cbc:IssueDate>{day}</cbc:IssueDate>")
    cii = f"<ram:IssuerAssignedID>{number}</ram:IssuerAssignedID>" + (day and (
        f'<ram:FormattedIssueDateTime><qdt:DateTimeString xmlns:qdt="{_QDT}" format="102">{day.replace("-", "")}</qdt:DateTimeString>'
        "</ram:FormattedIssueDateTime>"))
    header = on == "header"
    return _put(f"<cac:BillingReference><cac:InvoiceDocumentReference>{ubl}</cac:InvoiceDocumentReference></cac:BillingReference>" * times,
                "<cac:AccountingSupplierParty>" if header else "<cac:Item>",
                f"<ram:InvoiceReferencedDocument>{cii}</ram:InvoiceReferencedDocument>" * times,
                "</ram:ApplicableHeaderTradeSettlement>" if header else "</ram:SpecifiedLineTradeSettlement>")


def _attached(*described: str) -> Change:
    return _put("".join("<cac:AdditionalDocumentReference><cbc:ID>a</cbc:ID><cbc:DocumentDescription>"
                        f"{one}</cbc:DocumentDescription></cac:AdditionalDocumentReference>" for one in described),
                "<cac:AccountingSupplierParty>",
                "".join("<ram:AdditionalReferencedDocument><ram:IssuerAssignedID>a</ram:IssuerAssignedID><ram:TypeCode>916"
                        f"</ram:TypeCode><ram:Name>{one}</ram:Name></ram:AdditionalReferencedDocument>" for one in described),
                "</ram:ApplicableHeaderTradeAgreement>")


def _row(kind: str) -> Change:
    """Il tipo di una riga: una UBL lo dice nominando la fattura stessa."""
    return _put(f"<cac:BillingReference><cac:InvoiceDocumentReference><cbc:ID>{_NUMBER}</cbc:ID><cbc:DocumentStatusCode>{kind}"
                "</cbc:DocumentStatusCode></cac:InvoiceDocumentReference></cac:BillingReference>", "<cac:Item>",
                f"<ram:LineStatusReasonCode>{kind}</ram:LineStatusReasonCode>", "\n</ram:AssociatedDocumentLineDocument>")


#: Una nota di credito: in una UBL cambiano anche i nomi.
_CREDIT = (
    (("<Invoice ", "<CreditNote "), ("</Invoice>", "</CreditNote>"), (":xsd:Invoice-2", ":xsd:CreditNote-2"),
     ("InvoiceTypeCode>380<", "InvoiceTypeCode>381<"), ("InvoiceTypeCode", "CreditNoteTypeCode"),
     ("cac:InvoiceLine", "cac:CreditNoteLine"), ("InvoicedQuantity", "CreditedQuantity")),
    (("<ram:TypeCode>380<", "<ram:TypeCode>381<"),))


_WHOLE_LINE = re.compile(rb"<(cac:InvoiceLine|ram:IncludedSupplyChainTradeLineItem)>.*</\1>", re.S)


def _file(syntax: int, *changes: Change, credit: bool = False, lines: int = 1) -> bytes:
    content = changed(_STARTS[syntax], *(one[syntax] for one in changes), *(_CREDIT[syntax] if credit else ()))
    return _WHOLE_LINE.sub(lambda line: line[0] * lines, content)


_IN_EURO = _currency("<cbc:DocumentCurrencyCode>USD</cbc:DocumentCurrencyCode><cbc:TaxCurrencyCode>EUR</cbc:TaxCurrencyCode>",
                     "<ram:TaxCurrencyCode>EUR</ram:TaxCurrencyCode><ram:InvoiceCurrencyCode>USD</ram:InvoiceCurrencyCode>")
_PAID = (('<cbc:PayableAmount currencyID="EUR">12000.00<', '<cbc:PrepaidAmount currencyID="EUR">12000.00</cbc:PrepaidAmount>'
                                                          '<cbc:PayableAmount currencyID="EUR">0.00<'),
         ("<ram:DuePayableAmount>12000.00<", "<ram:TotalPrepaidAmount>12000.00</ram:TotalPrepaidAmount><ram:DuePayableAmount>0.00<"))
_UNDATED: Change = (("<cbc:DueDate>2025-07-31</cbc:DueDate>", ""), ("", ""))
_BUYER, _SELLER = 'schemeID="0225">200000008<', 'schemeID="0225">100000009_STATUTS<'
_DOMESTIC, _LONG = _note("BAR", "B2B"), "A" * 116
_WITHOUT_SIREN = _both('schemeID="0002">200000008<', 'schemeID="0009">20000000800017<')
_BELOW_ZERO, _GROUP = _both(">40.00<", ">-40.00<"), _row("GROUP")
_REFUSED: dict[str, tuple[str, tuple[Change, ...]]] = {
    "debit-note": ("BR-FR-04", (_kind("383"),)),
    "note-twice": ("BR-FR-06", (_note("PMT", "Indemnité"),)),
    "treatment-invented": ("BR-FR-20", (_note("BAR", "DOMESTIQUE"),)),
    "domestic-without-siren": ("BR-FR-11", (_DOMESTIC, _WITHOUT_SIREN)),
    "domestic-elsewhere": ("BR-FR-21", (_DOMESTIC, _both(_BUYER, 'schemeID="9957">FR37200000008<'))),
    "domestic-of-another": ("BR-FR-21", (_DOMESTIC, _both(_BUYER, 'schemeID="0225">300000007<'))),
    "domestic-of-another-scheme": ("BR-FR-21", (_DOMESTIC, _both(_BUYER, 'schemeID="0009">200000008<'))),
    "address-empty": ("BR-FR-12", (_both(_BUYER, 'schemeID="0225"><'),)),
    "address-with-spaces": ("BR-FR-23", (_both(_BUYER, 'schemeID="0225">200000008 A<'),)),
    "address-too-long": ("BR-FR-25", (_both(_BUYER, f'schemeID="0225">200000008_{_LONG}<'),)),
    "address-too-long-of-the-seller": ("BR-FR-25", (_both(_SELLER, f'schemeID="0225">100000009_{_LONG}<'),)),
    "advance-that-closes": ("BR-FR-CO-08", (_mode("M4"), _kind("386"))),
    "due-before": ("BR-FR-CO-07", (_due("2025-06-30"),)),
    "paid-and-still-due": ("BR-FR-CO-09", (_mode("S2"), _due("2025-07-01"))),
    "paid-who-knows-when": ("BR-FR-CO-09", (_mode("S2"), _PAID, _UNDATED)),
    "dollars": ("BR-FR-CO-12", (_currency("<cbc:DocumentCurrencyCode>USD</cbc:DocumentCurrencyCode>",
                                          "<ram:InvoiceCurrencyCode>USD</ram:InvoiceCurrencyCode>"),)),
    "dollars-without-the-vat-in-euro": ("BR-FR-CO-12", (_IN_EURO, _both('currencyID="EUR"', 'currencyID="USD"'))),
    "italian-rate": ("BR-FR-16", (_both("Percent>20.00<", "Percent>22.00<"),)),
    "attached-in-words": ("BR-FR-17", (_attached("RIB", "Photo du produit"),)),
    "two-readable-copies": ("BR-FR-18", (_attached("LISIBLE", "LISIBLE"),)),
    "correction-of-none": ("BR-FR-CO-04", (_kind("384"),)),
    "correction-of-two": ("BR-FR-CO-04", (_kind("384"), _earlier(times=2))),
    "earlier-with-spaces": ("BR-FR-01", (_earlier("F 1"),)),
    "earlier-with-spaces-on-a-line": ("BR-FR-01", (_earlier("F 1", on="line"),)),
    "quantity-too-fine": ("BR-FR-DEC-02", (_both(">250<", ">1.23456<"),)),
    "price-too-fine": ("BR-FR-DEC-03", (_both(">40.00<", ">1.2345678<"),)),
    "price-below-zero": ("BR-FR-DEC-03", (_BELOW_ZERO,)),
    "price-below-zero-of-many-sellers": ("BR-FR-DEC-03", (_mode("M8"), _GROUP, _BELOW_ZERO)),
    "many-sellers": ("BR-FR-MV-02", (_mode("M8"),)),
    "two-ways": ("BR-FR-BD-02", (_mode("S9"),)),
}
_CREDITS_REFUSED: dict[str, tuple[Change, ...]] = {
    "credit-of-none": (),
    "credit-without-the-day": (_earlier(day=""),),
    "credit-without-the-day-on-a-line": (_earlier(day="", on="line"),),
    "credit-with-a-detail-of-nothing": (_row("DETAIL"),),
}


def _only_reason(content: bytes) -> str:
    [why] = refusals(french_invoice_in(content))
    assert not re.search(r"\d{9}|F2025|2025-|F 1", why), "un messaggio non dice di chi è la fattura"
    return why


@pytest.mark.parametrize("syntax", [0, 1], ids=["ubl", "cii"])
@pytest.mark.parametrize("name", _REFUSED)
def test_what_a_rule_refuses_is_said_and_nothing_else(name, syntax):
    rule, changes = _REFUSED[name]
    assert re.search(rf"\b{rule}\b", _only_reason(_file(syntax, *changes)))


@pytest.mark.parametrize("syntax", [0, 1], ids=["ubl", "cii"])
@pytest.mark.parametrize("name", _CREDITS_REFUSED)
def test_a_credit_note_names_what_it_corrects(name, syntax):
    """«soit au moins une référence … avec sa date … au niveau entête, soit chaque ligne»."""
    assert "BR-FR-CO-05" in _only_reason(_file(syntax, *_CREDITS_REFUSED[name], credit=True))


_ACCEPTED: dict[str, tuple[Change, ...]] = {
    "as-it-is": (),
    "domestic": (_DOMESTIC,),
    "international": (_note("BAR", "B2BINT"),),
    "domestic-self-billed": (_DOMESTIC, _kind("389")),
    "without-a-treatment-nor-a-siren": (_WITHOUT_SIREN,),
    "elsewhere-without-a-treatment": (_both(_BUYER, 'schemeID="9957">FR37200000008<'),),
    "free-address-of-another-scheme": (_both(_BUYER, 'schemeID="EM">achats@client.example<'),),
    "longest-address": (_both(_BUYER, f'schemeID="0225">200000008_{_LONG[1:]}<'),),
    "other-notes-twice": (_note("REG", "Capital"), _note("REG", "RCS")),
    "closing-advances": (_mode("M4"),),
    "advance-due-before": (_kind("386"), _due("2025-06-30")),
    "due-on-the-day": (_due("2025-07-01"),),
    "paid-before": (_mode("S2"), _due("2025-06-30"), _PAID),
    "overseas-rate": (_both("Percent>20.00<", "Percent>8.50<"),),
    "dollars-with-the-vat-in-euro": (_IN_EURO,),
    "attached": (_attached("RIB", "LISIBLE", "DOCUMENT_ANNEXE"),),
    "correction": (_kind("384"), _earlier()),
    "finest-numbers": (_both(">250<", ">-1.2345<"), _both(">40.00<", ">1.234567<")),
    "two-ways": (_mode("S9"), _GROUP, _BELOW_ZERO),
    "many-sellers": (_mode("M8"), _GROUP),
}
_CREDITS_ACCEPTED: dict[str, tuple[Change, ...]] = {
    "in-the-header": (_earlier(),), "on-every-line": (_earlier(on="line"),), "grouped": (_GROUP,),
    "detailed": (_row("DETAIL"), _earlier(on="line")),
}


@pytest.mark.parametrize("syntax", [0, 1], ids=["ubl", "cii"])
@pytest.mark.parametrize("name", [*_ACCEPTED, *_CREDITS_ACCEPTED])
def test_what_the_rules_accept_is_left_alone(name, syntax):
    credit = name in _CREDITS_ACCEPTED
    changes = _CREDITS_ACCEPTED[name] if credit else _ACCEPTED[name]
    assert refusals(french_invoice_in(_file(syntax, *changes, credit=credit, lines=2))) == []


def test_a_detail_that_names_the_credit_note_itself():
    """In una UBL quel riferimento dice che riga è. In una CII è una fattura come un'altra."""
    ubl, cii = (_file(syntax, _row("DETAIL"), _earlier(_NUMBER, on="line"), credit=True) for syntax in (0, 1))
    assert "BR-FR-CO-05" in _only_reason(ubl)
    assert refusals(french_invoice_in(cii)) == []


@pytest.mark.parametrize("syntax", [0, 1], ids=["ubl", "cii"])
def test_an_invoice_without_its_day_is_read(syntax):
    """Che la data manchi lo dice EN 16931 (BR-03)."""
    undated = ("<cbc:IssueDate>2025-07-01</cbc:IssueDate>", ""), (">20250701<", "><")
    assert refusals(french_invoice_in(_file(syntax, _due("2025-07-31"), undated))) == []


def test_the_rules_are_not_for_an_invoice_from_abroad():
    abroad = ("<cbc:IdentificationCode>FR<", "<cbc:IdentificationCode>IT<")
    read = french_invoice_in(changed(UBL, abroad, _kind("383")[0]))
    assert read.flaws and refusals(read) == []


def test_an_address_that_is_not_french_stops_at_esker_alone():
    """Due degli esempi di FNFE-MPE hanno indirizzi di posta. Esker: «The scheme identifier of this address must be
    0225»."""
    content = _file(0, _both(_SELLER, 'schemeID="EM">compta@vendeur.example<'))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warn_of_refusals("Piattaforma", content)
    wire = ScriptedWire()
    transport = transport_for_provider("esker", environment="production", wire=wire, extra=APP)
    with pytest.raises(ValidationError, match="di chi vende, che la manda, non è francese"):
        asyncio.run(transport.transmit(*invoice(content)))
    assert wire.seen == []
