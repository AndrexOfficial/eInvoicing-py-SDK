"""La fattura come la vuole Banqup, letta dal file UBL che parte.

Banqup tiene ogni documento in JSON: con quello fa i controlli, trova il cliente e compila l'archivio.
Accanto sta il file da consegnare. Il JSON si ricava dal file, così i due dicono la stessa cosa. Ciò
che il JSON non ha (gli allegati, le proprietà di un articolo) resta nel file.

I nomi sono quelli degli esempi di «Create document» e dello schema di «Convert document format», in
https://docs.btx.banqup.com/docs/einvoicing/einvoicing_core/, letti il 2026-12-26. Ogni valore è un
testo. I totali, le quantità e gli importi di riga non hanno il segno meno, nemmeno in una nota di
credito: una riga negativa non si può scrivere.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from ..._xml import read_root
from ...errors import ValidationError
from ._sbdh import envelope_of

__all__ = ["Described", "described"]

_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_NS = {"cac": f"{_UBL}CommonAggregateComponents-2", "cbc": f"{_UBL}CommonBasicComponents-2"}
_SCHEMAS = "https://btx.unifiedpost.com/btx/datastore/document/"
_METADATA = f"{_SCHEMAS}document_metadata/v1/document-metadata-schema.json"
_LINE = f"{_SCHEMAS}document_line/v1/document-line-schema.json"
#: L'unico UBL che la pagina «Create and send UBL and PDF documents» descrive (``eu.peppol.bis3``).
_BIS3 = "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
_AMOUNT = re.compile(r"[0-9]+(\.[0-9]+)?")
_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}")
_CATEGORIES = {"Invoice": "INVOICE", "CreditNote": "CREDIT_NOTE"}
#: I paesi di cui Banqup nomina la partita IVA (``be:vat``). Quella italiana ha un altro nome
#: (``it:iva``) e nessuna pagina dice come si scrive.
_VAT_COUNTRIES = frozenset({
    "al", "ad", "at", "ba", "be", "bg", "ch", "cy", "cz", "de", "dk", "ee", "es", "fi", "fr", "gb", "gr", "hr", "hu",
    "ie", "li", "lt", "lu", "lv", "ma", "mc", "me", "mk", "mt", "nl", "no", "pl", "pt", "ro", "rs", "se", "si", "sk",
    "sm", "tn", "tr", "va", "vn"})
#: Il codice dello schema (ISO 6523) di un numero di registro, e il nome che ha per Banqup.
_REGISTERS = {"0208": "be:en", "0002": "fr:siren", "0009": "fr:siret", "0106": "nl:kvk"}


@dataclass(frozen=True)
class Described:
    """Ciò che Banqup chiede di sapere di un file UBL."""

    number: str
    #: La data della fattura, ``AAAA-MM-GG``.
    issued_on: str
    #: Il cliente, per l'anagrafica.
    customer: dict[str, Any]
    #: Categoria, testata e righe del documento.
    document: dict[str, Any]


def described(content: bytes) -> Described:
    """Il file, coi nomi di Banqup.

    :raises ValidationError: non è una fattura di Peppol BIS Billing 3.0, o porta un importo che
        Banqup non sa scrivere.
    """
    envelope = envelope_of(content)
    if envelope.customization != _BIS3:
        raise ValidationError("Banqup: serve un file nel formato Peppol BIS Billing 3.0, e questo segue un profilo "
                              "nazionale. Scriverlo col renderer «ubl».")
    root = read_root(content)
    credit = envelope.kind == "CreditNote"
    metadata = _metadata(root, credit)
    lines = root.findall("cac:CreditNoteLine" if credit else "cac:InvoiceLine", _NS)
    quantity = "cbc:CreditedQuantity" if credit else "cbc:InvoicedQuantity"
    return Described(
        number=metadata["documentNumber"], issued_on=metadata["issueDate"],
        customer=_customer(root.find("cac:AccountingCustomerParty/cac:Party", _NS), envelope.receiver),
        document={"category": _CATEGORIES[envelope.kind], "metadata": metadata,
                  "lines": [_line(line, quantity, place) for place, line in enumerate(lines, start=1)]})


# ── leggere il file ────────────────────────────────────────────────────


def _text(scope: ET.Element | None, path: str) -> str:
    return ((scope.findtext(path, "", _NS) if scope is not None else "") or "").strip()


def _amount(scope: ET.Element, path: str, where: str) -> str:
    """Un importo o una quantità. :raises ValidationError: è negativo."""
    written = _text(scope, path)
    if written and _AMOUNT.fullmatch(written) is None:
        raise ValidationError(f"Banqup non ha un modo di scrivere un valore negativo, e ce n'è uno {where}. Per "
                              "togliere un importo si usa uno sconto, o una nota di credito.")
    return written


def _told(**values: Any) -> dict[str, Any]:
    """Solo ciò che il file dice."""
    return {name: value for name, value in values.items() if value not in ("", None, [], {})}


# ── la testata ─────────────────────────────────────────────────────────


def _metadata(root: ET.Element, credit: bool) -> dict[str, Any]:
    currency = _text(root, "cbc:DocumentCurrencyCode")
    due = _text(root, "cbc:DueDate") or _text(root, "cac:PaymentMeans/cbc:PaymentDueDate")
    changes = root.findall("cac:AllowanceCharge", _NS)
    return {"$schema": _METADATA, **_told(
        documentNumber=_text(root, "cbc:ID"), issueDate=_text(root, "cbc:IssueDate"), dueDate=due,
        invoiceType=_text(root, "cbc:CreditNoteTypeCode" if credit else "cbc:InvoiceTypeCode"),
        currencyCode=currency, buyerReference=_text(root, "cbc:BuyerReference"),
        buyerAccountingReference=_text(root, "cbc:AccountingCost"),
        purchaseOrderReference=_text(root, "cac:OrderReference/cbc:ID"),
        contractReference=_text(root, "cac:ContractDocumentReference/cbc:ID"),
        paymentTerms=_text(root, "cac:PaymentTerms/cbc:Note"),
        notes=[{"text": note} for note in _texts(root, "cbc:Note")],
        invoiceReferences=[_told(invoiceReference=_text(one, "cbc:ID"), issueDate=_text(one, "cbc:IssueDate"))
                           for one in root.findall("cac:BillingReference/cac:InvoiceDocumentReference", _NS)],
        supplier=_party(root.find("cac:AccountingSupplierParty/cac:Party", _NS)),
        customer=_party(root.find("cac:AccountingCustomerParty/cac:Party", _NS)),
        delivery=_told(deliveryDate=_text(root, "cac:Delivery/cbc:ActualDeliveryDate")),
        paymentMeans=[_payment(means, currency) for means in root.findall("cac:PaymentMeans", _NS)],
        allowances=_changes(changes, charges=False, where="fra gli sconti"),
        charges=_changes(changes, charges=True, where="fra le maggiorazioni"),
        documentTotals=_totals(root, currency), vatDetails=_vat(root))}


def _texts(scope: ET.Element, path: str) -> list[str]:
    return [text for found in scope.findall(path, _NS) if (text := (found.text or "").strip())]


def _totals(root: ET.Element, currency: str) -> dict[str, str]:
    total, where = root.find("cac:LegalMonetaryTotal", _NS), "fra i totali"
    if total is None:
        raise ValidationError("Banqup: nel documento mancano i totali (cac:LegalMonetaryTotal).")
    # Con un'altra valuta per l'IVA i totali dell'imposta sono due: vale quello della fattura.
    tax = next((one for one in root.findall("cac:TaxTotal", _NS)
                if (amount := one.find("cbc:TaxAmount", _NS)) is not None
                and amount.get("currencyID") == currency), None)
    return _told(
        linesNetAmount=_amount(total, "cbc:LineExtensionAmount", where),
        allowancesNetAmount=_amount(total, "cbc:AllowanceTotalAmount", where),
        chargesNetAmount=_amount(total, "cbc:ChargeTotalAmount", where),
        netAmount=_amount(total, "cbc:TaxExclusiveAmount", where),
        vatAmount=_amount(tax, "cbc:TaxAmount", where) if tax is not None else "0.00",
        grossAmount=_amount(total, "cbc:TaxInclusiveAmount", where),
        prepaidAmount=_amount(total, "cbc:PrepaidAmount", where),
        roundingAmount=_amount(total, "cbc:PayableRoundingAmount", "nell'arrotondamento"),
        payableAmount=_amount(total, "cbc:PayableAmount", where))


def _vat(root: ET.Element) -> list[dict[str, str]]:
    return [_told(vatCategory=_text(one, "cac:TaxCategory/cbc:ID"),
                  vatPercentage=_text(one, "cac:TaxCategory/cbc:Percent"),
                  netAmount=_amount(one, "cbc:TaxableAmount", "nel riepilogo dell'IVA"),
                  vatAmount=_amount(one, "cbc:TaxAmount", "nel riepilogo dell'IVA"),
                  exemptionReason=_text(one, "cac:TaxCategory/cbc:TaxExemptionReason"),
                  exemptionReasonCode=_text(one, "cac:TaxCategory/cbc:TaxExemptionReasonCode"))
            for one in root.findall("cac:TaxTotal/cac:TaxSubtotal", _NS)]


def _payment(means: ET.Element, currency: str) -> dict[str, Any]:
    account = _text(means, "cac:PayeeFinancialAccount/cbc:ID")
    bank = _text(means, "cac:PayeeFinancialAccount/cac:FinancialInstitutionBranch/cbc:ID")
    reference = _text(means, "cbc:PaymentID")
    return _told(
        code=_text(means, "cbc:PaymentMeansCode"),
        paymentReference={"value": reference, "type": "UNSTRUCTURED"} if reference else None,
        paymentAccount=_told(
            identifier=account, scheme="IBAN" if _IBAN.fullmatch(account.replace(" ", "")) else "",
            currency=currency, bank={"identifier": bank, "scheme": "BIC"} if bank else None) if account else None)


def _changes(found: list[ET.Element], *, charges: bool, where: str) -> list[dict[str, str]]:
    """Gli sconti, o le maggiorazioni."""
    return [_told(netAmount=_amount(one, "cbc:Amount", where), baseAmount=_amount(one, "cbc:BaseAmount", where),
                  percentage=_text(one, "cbc:MultiplierFactorNumeric"),
                  vatCategory=_text(one, "cac:TaxCategory/cbc:ID"),
                  vatPercentage=_text(one, "cac:TaxCategory/cbc:Percent"),
                  description=_text(one, "cbc:AllowanceChargeReason"),
                  reasonCode=_text(one, "cbc:AllowanceChargeReasonCode"))
            for one in found if (_text(one, "cbc:ChargeIndicator") == "true") is charges]


# ── le parti ───────────────────────────────────────────────────────────


def _address(party: ET.Element | None) -> dict[str, str]:
    where = party.find("cac:PostalAddress", _NS) if party is not None else None
    street = ", ".join(filter(None, (_text(where, "cbc:StreetName"), _text(where, "cbc:AdditionalStreetName"))))
    return _told(streetName=street, townName=_text(where, "cbc:CityName"), postCode=_text(where, "cbc:PostalZone"),
                 country=_text(where, "cac:Country/cbc:IdentificationCode"))


def _names(party: ET.Element | None) -> dict[str, str]:
    legal = _text(party, "cac:PartyLegalEntity/cbc:RegistrationName")
    return _told(legalName=legal, tradeName=_text(party, "cac:PartyName/cbc:Name") or legal)


def _identifiers(party: ET.Element | None) -> dict[str, Any]:
    """Partita IVA, numero di registro, recapito di Peppol, posta e telefono."""
    if party is None:
        return {}
    found: dict[str, Any] = {}
    vat = "".join(_text(party, "cac:PartyTaxScheme/cbc:CompanyID").split()).upper()
    country = {"el": "gr"}.get(vat[:2].lower(), vat[:2].lower())
    if country in _VAT_COUNTRIES and vat.isalnum():
        found[f"{country}:vat"] = vat
    for path in ("cac:PartyLegalEntity/cbc:CompanyID", "cbc:EndpointID"):
        given = party.find(path, _NS)
        name = _REGISTERS.get(given.get("schemeID") or "") if given is not None else None
        if name:
            found.setdefault(name, _text(party, path))
    endpoint = party.find("cbc:EndpointID", _NS)
    if endpoint is not None and endpoint.get("schemeID"):
        found["global:participantId"] = f"{endpoint.get('schemeID')}:{_text(party, 'cbc:EndpointID')}"
    for name, path in (("global:email", "ElectronicMail"), ("global:phoneNumber", "Telephone")):
        told = _text(party, f"cac:Contact/cbc:{path}")
        if told:
            found[name] = [told]
    return found


def _party(party: ET.Element | None) -> dict[str, Any]:
    """Una parte, nella testata."""
    return _told(**_names(party), address=_address(party), partyContactName=_text(party, "cac:Contact/cbc:Name"),
                 globalIdentifiers=_identifiers(party))


def _customer(party: ET.Element | None, participant: str) -> dict[str, Any]:
    """Il cliente, per l'anagrafica: Banqup lo riconosce dal recapito di Peppol."""
    return {"type": "BUSINESS", "relationTypes": ["CUSTOMER"], **_names(party),
            "globalIdentifiers": {**_identifiers(party), "global:participantId": participant},
            "addresses": {"main": _address(party)}, "tags": [], "metadata": {}}


# ── le righe ───────────────────────────────────────────────────────────


def _line(line: ET.Element, quantity: str, place: int) -> dict[str, Any]:
    where, changes = f"nella riga {place}", line.findall("cac:AllowanceCharge", _NS)
    counted, net = line.find(quantity, _NS), line.find("cbc:LineExtensionAmount", _NS)
    metadata = {"allowances": _changes(changes, charges=False, where=where),
                "charges": _changes(changes, charges=True, where=where),
                **_told(externalLineId=_text(line, "cbc:ID"),
                        notes=[{"text": note} for note in _texts(line, "cbc:Note")],
                        buyerAccountingReference=_text(line, "cbc:AccountingCost"),
                        startDate=_text(line, "cac:InvoicePeriod/cbc:StartDate"),
                        endDate=_text(line, "cac:InvoicePeriod/cbc:EndDate"))}
    return {"$schema": _LINE, "quantity": _amount(line, quantity, where),
            **_told(unit=counted.get("unitCode") if counted is not None else "",
                    currency=net.get("currencyID") if net is not None else ""),
            "netAmount": _amount(line, "cbc:LineExtensionAmount", where), "metadata": metadata,
            "pricing": _pricing(line, where), "vatDetails": _told(
                vatCategory=_text(line, "cac:Item/cac:ClassifiedTaxCategory/cbc:ID"),
                vatPercentage=_text(line, "cac:Item/cac:ClassifiedTaxCategory/cbc:Percent")),
            "productIdentifiers": _told(
                itemId=_text(line, "cac:Item/cac:SellersItemIdentification/cbc:ID"),
                itemName=_text(line, "cac:Item/cbc:Name"), itemDescription=_text(line, "cac:Item/cbc:Description"))}


def _pricing(line: ET.Element, where: str) -> dict[str, str]:
    """Il prezzo, prima dello sconto di riga; quello di listino, se il file lo porta."""
    return _told(itemNetPrice=_amount(line, "cac:Price/cbc:PriceAmount", where),
                 itemPriceQuantity=_amount(line, "cac:Price/cbc:BaseQuantity", where) or "1",
                 itemGrossPrice=_amount(line, "cac:Price/cac:AllowanceCharge/cbc:BaseAmount", where),
                 itemPriceDiscount=_amount(line, "cac:Price/cac:AllowanceCharge/cbc:Amount", where))
