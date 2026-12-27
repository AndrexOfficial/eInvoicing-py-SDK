"""Le domande che Exact Online capisce: ``$select``, ``$filter``, ``$top``.

I campi, i loro tipi e quelli per cui si filtra sono quelli di
https://start.exactonline.nl/docs/HlpRestAPIResources.aspx, letta il 2026-12-26; la forma di una domanda è quella di
https://www.odata.org/documentation/odata-version-2-0/uri-conventions/. Di ogni risorsa ci sono i campi che servono a
mandare una fattura. Un campo che non c'è, che non si può filtrare o che ha un altro tipo è un errore: così un nome
sbagliato si vede. Il testo degli errori è nostro.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, NamedTuple

__all__ = ["ACCOUNTS", "ATTACHMENTS", "DIVISIONS", "DOCUMENTS", "FIELDS", "FIXED", "INVOICES", "ITEMS", "LINES",
           "PRINTED", "WRITABLE", "picked"]

ACCOUNTS, ITEMS, DIVISIONS = "crm/Accounts", "logistics/Items", "system/Divisions"
INVOICES, LINES = "salesinvoice/SalesInvoices", "salesinvoice/SalesInvoiceLines"
DOCUMENTS, ATTACHMENTS = "documents/Documents", "documents/DocumentAttachments"


def _typed(**kinds: str) -> dict[str, str]:
    """``guid="ID Item"`` → ``{"ID": "guid", "Item": "guid"}``."""
    return {name: kind for kind, names in kinds.items() for name in names.split()}


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


#: Risorsa → i suoi campi, col tipo.
FIELDS: dict[str, dict[str, str]] = {
    "current/Me": _typed(number="CurrentDivision AccountingDivision", text="FullName Email"),
    DIVISIONS: _typed(number="Code", text="CustomerName Description AddressLine1 Postcode City Country VATNumber "
                                          "OBNumber ChamberOfCommerceNumber SiretNumber"),
    "financial/Journals": _typed(guid="ID", number="Type", flag="IsBlocked AllowVariableCurrency",
                                 text="Code Description Currency BankAccountIBAN"),
    "vat/VATCodes": _typed(guid="ID", number="Percentage VatMargin", flag="IsBlocked Charged",
                           text="Code Description Type OssCountry VATTransactionType"),
    "logistics/Units": _typed(guid="ID", flag="Active", text="Code Description TimeUnit Type"),
    "cashflow/PaymentConditions": _typed(guid="ID", number="PaymentDays", text="Code Description PaymentMethod"),
    ITEMS: _typed(guid="ID", flag="IsSalesItem IsFractionAllowedItem", text="Code Description Unit UnitType"),
    ACCOUNTS: _typed(
        guid="ID InvoiceAccount", number="InvoicingMethod PeppolIdentifierType", flag="Blocked",
        text="Code Name Status VATNumber ChamberOfCommerce AddressLine1 Postcode City State Country Email Phone "
             "OINNumber GlnNumber PeppolIdentifier"),
    INVOICES: _typed(
        guid="InvoiceID OrderedBy InvoiceTo", number="InvoiceNumber Status Type AmountFC AmountFCExclVat VATAmountFC",
        day="InvoiceDate DueDate OrderDate",
        text="Journal Currency Description YourRef PaymentCondition InvoiceStatusInformation"),
    LINES: _typed(guid="ID InvoiceID Item", number="LineNumber Quantity UnitPrice AmountFC VATAmountFC VATPercentage",
                  day="StartTime EndTime", text="ItemCode VATCode Description UnitCode"),
    DOCUMENTS: _typed(guid="ID FinancialTransactionEntryID", number="Type SalesInvoiceNumber", text="Subject"),
    ATTACHMENTS: _typed(guid="ID Document", number="FileSize", text="FileName Url")}
#: «This API allows to filter only on specific fields»: dove la pagina lo dice, quali.
_FILTERED = {
    ITEMS: {"ID", "Code", "Description", "IsSalesItem", "IsFractionAllowedItem", "Unit"},
    ACCOUNTS: {"ID", "InvoiceAccount", "Blocked", "Code", "Name", "Status", "VATNumber", "ChamberOfCommerce",
               "AddressLine1", "Postcode", "City", "Country", "Email", "Phone"},
    INVOICES: {"InvoiceID", "OrderedBy", "InvoiceTo", "InvoiceNumber", "Status", "Type", "InvoiceDate", "Journal",
               "Description", "YourRef"},
    LINES: {"ID", "InvoiceID", "Item", "LineNumber", "VATCode", "Description"}}
PRINTED = "salesinvoice/PrintedSalesInvoices"
#: Risorsa → i campi che si scrivono quando la si crea.
WRITABLE = {
    ACCOUNTS: _names(
        "ID Accountant AccountManager ActivitySector ActivitySubSector AddressLine1 AddressLine2 AddressLine3 "
        "AutomaticProcessProposedEntry Blocked BSN BusinessType CanDropShip ChamberOfCommerce City Classification1 "
        "Classification2 Classification3 Classification4 Classification5 Classification6 Classification7 "
        "Classification8 ClientGroup Code CodeAtSupplier CompanySize ConsolidationScenario ControlledDate Country "
        "CreditLinePurchase CreditLineSales DatevCreditorCode DatevDebtorCode DeliveryAdvice DiscountPurchase "
        "DiscountSales Email EnableSalesPaymentLink EndDate EORINumber EstablishedDate Fax GLAccountPurchase "
        "GLAccountSales GLAP GLAR GlnNumber HasWithholdingTaxSales IgnoreDatevWarningMessage IncotermAddressPurchase "
        "IncotermAddressSales IncotermCodePurchase IncotermCodeSales IncotermVersionPurchase IncotermVersionSales "
        "IntraStatArea IntraStatDeliveryTerm IntraStatSystem IntraStatTransactionA IntraStatTransactionB "
        "IntraStatTransportMethod InvoiceAccount InvoiceAttachmentType InvoicingMethod IsAccountant IsAgency "
        "IsCompetitor IsExtraDuty IsMailing IsPilot IsReseller IsSupplier Language Latitude LeadPurpose LeadSource "
        "Logo LogoFileName Longitude MainContact Name OINNumber Parent PayAsYouEarn PaymentConditionPurchase "
        "PaymentConditionSales PeppolIdentifier PeppolIdentifierType Phone PhoneExtension Postcode PriceList "
        "PurchaseCurrency PurchaseLeadDays PurchaseVATCode RecepientOfCommissions Remarks Reseller RSIN "
        "SalesCurrency SalesTaxSchedule SalesVATCode SearchCode SecurityLevel SeparateInvPerProject "
        "SeparateInvPerSubscription ShippingLeadDays ShippingMethod ShowRemarkForSales StartDate State Status "
        "TradeName UniqueTaxpayerReference VATLiability VATNumber Website"),
    INVOICES: _names(
        "InvoiceID AmountDiscount AmountDiscountExclVat Currency DeliverTo DeliverToAddress DeliverToContactPerson "
        "Description Discount Document DueDate ExtraDutyAmountFC GAccountAmountFC IncotermAddress IncotermCode "
        "IncotermVersion InvoiceStatusInformation InvoiceTo InvoiceToContactPerson IsExtraDuty Journal OrderDate "
        "OrderedBy OrderedByContactPerson OrderNumber PaymentCondition PaymentReference Remarks SalesChannel "
        "SalesInvoiceLines SalesInvoiceOrderChargeLines Salesperson SelectionCode ShippingMethod TaxSchedule Type "
        "Warehouse WithholdingTaxAmountFC WithholdingTaxBaseAmount WithholdingTaxPercentage YourRef"),
    LINES: _names(
        "ID AmountFC CostCenter CostUnit DeliveryDate Description Discount Employee EndTime ExtraDutyAmountFC "
        "ExtraDutyPercentage GLAccount InvoiceID Item NetPrice Notes Pricelist Project ProjectWBS Quantity StartTime "
        "TaxSchedule UnitCode UnitPrice VATAmountDC VATAmountFC VATCode VATPercentage"),
    PRINTED: _names(
        "InvoiceID DocumentLayout EmailLayout ExtraText InvoiceDate PostboxSender ReportingPeriod ReportingYear "
        "SendEmailToCustomer SenderEmailAddress SendInvoiceToCustomerPostbox SendInvoiceViaPeppol "
        "SendOutputBasedOnAccount")}
#: Quelli che in una fattura già creata non si cambiano.
FIXED = _names("InvoiceID DeliverTo InvoiceTo Journal OrderedBy SalesInvoiceOrderChargeLines Type")

_TEXT = r"'(?:[^']|'')*'"
_CLAUSE = re.compile(
    rf"(?:startswith\((?P<begins>\w+),(?P<start>{_TEXT})\) eq true"
    rf"|(?P<field>\w+) eq (?P<value>guid'[^']*'|{_TEXT}|true|false|-?\d+(?:\.\d+)?))(?: (?P<link>and|or) |$)")


class _Clause(NamedTuple):
    """``field eq value``, o ``startswith(field,value) eq true``."""

    field: str
    kind: str
    value: Any
    begins: bool

    def holds(self, entry: Mapping[str, Any]) -> bool:
        given = entry.get(self.field)
        if self.kind in ("text", "guid"):
            written = str(given if given is not None else "")
            return written.startswith(self.value) if self.begins else (
                written.lower() == self.value.lower() if self.kind == "guid" else written == self.value)
        return given is not None and given == self.value


def _valued(written: str) -> tuple[str, Any]:
    """Il tipo e il valore di ciò che segue ``eq``."""
    if written.startswith("guid'"):
        return "guid", written[5:-1]
    if written.startswith("'"):
        return "text", written[1:-1].replace("''", "'")
    return ("flag", written == "true") if written in ("true", "false") else ("number", Decimal(written))


def _clauses(resource: str, where: str) -> list[list[_Clause]]:
    """Le condizioni, a gruppi: dentro un gruppo valgono tutte, fra i gruppi ne basta uno.

    :raises ValueError: il filtro non si legge, o confronta un campo con un altro tipo.
    """
    groups: list[list[_Clause]] = [[]]
    place = 0
    while True:
        found = _CLAUSE.match(where, place)
        if found is None:
            raise ValueError(f"$filter non si legge dal carattere {place + 1}")
        name, (kind, value) = found["begins"] or found["field"], _valued(found["start"] or found["value"])
        if name not in _FILTERED.get(resource, FIELDS[resource]):
            raise ValueError(f"{resource} non si filtra per {name}")
        if FIELDS[resource][name] != kind:
            raise ValueError(f"$filter confronta {name} con un valore di un altro tipo")
        groups[-1].append(_Clause(name, kind, value, bool(found["begins"])))
        if found["link"] is None:
            return groups
        if found["link"] == "or":
            groups.append([])
        place = found.end()


def picked(resource: str, query: Mapping[str, str], entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Le voci chieste, coi soli campi chiesti.

    :raises ValueError: la domanda non si legge, e il motivo.
    """
    known = FIELDS[resource]
    names = [name.strip() for name in query["$select"].split(",")] if query.get("$select") else list(known)
    unknown = next((name for name in names if name not in known), None)
    if unknown is not None:
        raise ValueError(f"{resource} non ha il campo {unknown}")
    groups = _clauses(resource, query["$filter"]) if query.get("$filter") else [[]]
    found = [entry for entry in entries if any(all(one.holds(entry) for one in group) for group in groups)]
    top = query.get("$top", "")
    return [{name: entry.get(name) for name in names} for entry in (found[:int(top)] if top.isdecimal() else found)]
