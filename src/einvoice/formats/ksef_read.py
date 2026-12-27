"""Reading a KSeF FA(3) invoice back into the neutral model.

The package's rule holds here too: **totals are recomputed from the lines**,
never read as fact — ``P_15`` and the ``P_13_x``/``P_14_x`` sums are what the
supplier *declares*, and :func:`ksef_declared_total` returns the former so
:func:`~einvoice.parsing.compare_declared_totals` can show a disagreement.

    from einvoice import parse_invoice              # detects FA(3) by namespace
    from einvoice.formats.ksef_read import read_ksef_details

    invoice = parse_invoice(xml)
    details = read_ksef_details(xml)    # KSeF numbers, rate codes, order…

Signs are turned back into the package's convention: a corrective invoice
(``KOR``) whose difference is negative becomes a credit note with **positive**
amounts; one whose difference is positive becomes a debit note.

What does not come back, and why, is listed in ``docs/PARSING.md`` (section
«KSeF FA(3)»). In short: a province, a person's first and last name, payment
instalment amounts, the dates of warehouse documents (``WZ``), several line
discounts (they come back as one), and document allowances (they come back as
lines, with the same totals).
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from xml.etree import ElementTree as ET

from .._xml import parse_untrusted as parse_untrusted
from .._xml import read_root, reader
from ..enums import DocumentType, PaymentMeans, VatNature
from ..errors import ValidationError
from ..models import (
    Address,
    AllowanceCharge,
    BankAccount,
    DocumentReference,
    Invoice,
    LineItem,
    Party,
    Payment,
)
from ..money import D, q2, q6
from .en16931 import GTIN_SCHEME, article_codes_from
from .ksef import (
    _PAYMENT_FORM,
    _TAXED_FIELD,
    _UNTAXED_FIELD,
    FA3_NAMESPACE,
    NOTE_KEY,
    PAYMENT_TERMS_KEY,
    KsefDetails,
)

__all__ = ["is_ksef_root", "parse_ksef_xml", "read_ksef_details", "ksef_declared_total"]

_NS = {"f": FA3_NAMESPACE}

#: ``P_12`` → ``(rate, nature)``. The way back is narrower than the way out:
#: ``oo`` cannot say which ``N6.x`` it was and returns ``N6.9``; ``np I`` and
#: ``np II`` return ``N2.2`` and ``N2.1`` with their code in
#: :attr:`KsefDetails.rate_codes`, so the document renders back unchanged.
_CODE_TO_RATE: dict[str, tuple[Decimal, VatNature | None]] = {
    "0 KR": (Decimal("0"), None),
    "0 WDT": (Decimal("0"), VatNature.NOT_TAXABLE),
    "0 EX": (Decimal("0"), VatNature.NOT_TAXABLE_EXPORT),
    "zw": (Decimal("0"), VatNature.EXEMPT),
    "oo": (Decimal("0"), VatNature.REVERSE_CHARGE_OTHER),
    "np I": (Decimal("0"), VatNature.NOT_SUBJECT),
    "np II": (Decimal("0"), VatNature.NOT_SUBJECT_ART7),
}
#: Codes a reader must hand back explicitly: the forward mapping cannot derive
#: them from the nature alone.
_EXPLICIT_CODES = frozenset({"np I", "np II"})

_FORM_TO_MEANS = {code: means for means, code in _PAYMENT_FORM.items()
                  if means is not PaymentMeans.BANKERS_DRAFT}
_MP_CODE = re.compile(r"MP\d{2}")


def is_ksef_root(root: ET.Element) -> bool:
    """Whether a parsed root element is an FA(3) ``Faktura``."""
    return root.tag == f"{{{FA3_NAMESPACE}}}Faktura"


def _checked(root: ET.Element) -> ET.Element:
    if not is_ksef_root(root):
        raise ValidationError(f"Non è una fattura FA(3): radice {root.tag[:120]!r}")
    return root


def _t(el: ET.Element | None, path: str) -> str | None:
    if el is None:
        return None
    value = el.findtext(path, namespaces=_NS)
    return value.strip() if value is not None and value.strip() else None


def _d(el: ET.Element | None, path: str) -> Decimal | None:
    value = _t(el, path)
    return D(value) if value is not None else None


def _day(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


# ── parties ────────────────────────────────────────────────────────────────


def _address(el: ET.Element | None) -> Address | None:
    if el is None:
        return None
    country = _t(el, "f:KodKraju") or "PL"
    second = _t(el, "f:AdresL2") or ""
    postcode, _, city = second.partition(" ")
    return Address(street=_t(el, "f:AdresL1") or "", postcode=postcode, city=city,
                   country=country)


def _contacts(party_el: ET.Element, party: Party) -> None:
    contact = party_el.find("f:DaneKontaktowe", _NS)
    party.email = _t(contact, "f:Email")
    party.phone = _t(contact, "f:Telefon")


def _seller(root: ET.Element) -> Party:
    el = root.find("f:Podmiot1", _NS)
    if el is None:
        raise ValidationError("FA(3): Podmiot1 mancante")
    party = Party(name=_t(el, "f:DaneIdentyfikacyjne/f:Nazwa"),
                  vat_number=_t(el, "f:DaneIdentyfikacyjne/f:NIP"), country_code="PL",
                  address=_address(el.find("f:Adres", _NS)))
    _contacts(el, party)
    registers = root.find("f:Stopka/f:Rejestry", _NS)
    party.registration_number = _t(registers, "f:KRS") or _t(registers, "f:REGON")
    return party


def _buyer(root: ET.Element) -> Party:
    el = root.find("f:Podmiot2", _NS)
    if el is None:
        raise ValidationError("FA(3): Podmiot2 mancante")
    ids = el.find("f:DaneIdentyfikacyjne", _NS)
    address = _address(el.find("f:Adres", _NS))
    country = address.country if address else "PL"
    vat: str | None = None
    if _t(ids, "f:NIP"):
        vat, country = _t(ids, "f:NIP"), "PL"
    elif _t(ids, "f:NrVatUE"):
        prefix = _t(ids, "f:KodUE") or country
        vat, country = _t(ids, "f:NrVatUE"), ("GR" if prefix == "EL" else prefix)
    elif _t(ids, "f:NrID"):
        vat, country = _t(ids, "f:NrID"), _t(ids, "f:KodKraju") or country
    party = Party(name=_t(ids, "f:Nazwa"), vat_number=vat, country_code=country,
                  address=address)
    _contacts(el, party)
    return party


# ── lines ──────────────────────────────────────────────────────────────────


def _rate(code: str | None, line_no: int, codes: dict[int, str]) -> tuple[Decimal, VatNature | None]:
    if code is None:
        return Decimal("0"), None
    if code in _TAXED_FIELD or code in ("4", "3"):
        return D(code), None
    if code in _EXPLICIT_CODES:
        codes[line_no] = code
    pair = _CODE_TO_RATE.get(code)
    if pair is None:
        raise ValidationError(f"FA(3): stawka P_12 '{code}' sconosciuta")
    return pair


def _line(el: ET.Element, number: int, codes: dict[int, str], exemption: str | None) -> LineItem:
    rate, nature = _rate(_t(el, "f:P_12"), number, codes)
    quantity = _d(el, "f:P_8B") or Decimal("1")
    price = _d(el, "f:P_9A")
    total = _d(el, "f:P_11")
    per_unit = _d(el, "f:P_10")
    # P_10 is per unit (the Ministry's sample 4: 20 × (1000 − 100) = 18000).
    discount = q2(per_unit * quantity) if per_unit else None
    if price is None and total is not None:
        price = q6((total + (discount or Decimal("0"))) / quantity) if quantity else total
    if price is None:
        # Only gross amounts (art. 106e ust. 7): the net is derived from the
        # rate, as the brochure's simplified-invoice example does.
        gross = _d(el, "f:P_9B")
        gross_total = _d(el, "f:P_11A")
        factor = Decimal("1") + rate / Decimal("100")
        if gross is not None:
            price = q6(gross / factor)
        elif gross_total is not None:
            price = q6(gross_total / factor / quantity) if quantity else Decimal("0")
        else:
            price = Decimal("0")
    discounts = []
    if discount:
        discounts.append(AllowanceCharge(abs(discount), is_charge=discount < 0))
    period = _day(_t(el, "f:P_6A"))
    line = LineItem(
        description=_t(el, "f:P_7") or "", quantity=quantity, unit_price=price,
        vat_rate=rate, unit_of_measure=_t(el, "f:P_8A"), nature=nature,
        discounts=discounts, article_code=_t(el, "f:Indeks"),
        article_codes=article_codes_from(standard=(GTIN_SCHEME, _t(el, "f:GTIN"))),
        period_start=period, period_end=period,
        exemption_reason=exemption if nature is VatNature.EXEMPT else None,
    )
    if _t(el, "f:StanPrzed") == "1":
        # «stan przed korektą»: the row restates the corrected invoice, so it
        # subtracts; with the row «after» it makes the difference.
        line.unit_price = -line.unit_price
        for d in line.discounts:
            d.amount = -d.amount
    return line


def _lines_from_totals(fa: ET.Element, description: str) -> list[LineItem]:
    """A document without ``FaWiersz`` (an advance, a collective rebate): one
    line per rate field, so the totals survive even where the lines do not."""
    out: list[LineItem] = []
    for slot, rates in (("1", ("23", "22")), ("2", ("8", "7")), ("3", ("5",))):
        net = _d(fa, f"f:P_13_{slot}")
        if net is None:
            continue
        tax = _d(fa, f"f:P_14_{slot}") or Decimal("0")
        chosen = next((r for r in rates if q2(net * D(r) / 100) == tax), rates[0])
        out.append(LineItem(description, Decimal("1"), net, D(chosen)))
    for code, field_name in _UNTAXED_FIELD.items():
        untaxed = _d(fa, f"f:{field_name}")
        if untaxed is not None:
            zero, nature = _CODE_TO_RATE[code]
            out.append(LineItem(description, Decimal("1"), untaxed, zero, nature=nature))
    return out


# ── the document ───────────────────────────────────────────────────────────


def _document_type(kind: str, lines: list[LineItem]) -> DocumentType:
    if kind in ("KOR", "KOR_ZAL", "KOR_ROZ"):
        total = sum((ln.total for ln in lines), Decimal("0"))
        return DocumentType.CREDIT_NOTE if total < 0 else DocumentType.DEBIT_NOTE
    return {"ZAL": DocumentType.ADVANCE, "UPR": DocumentType.SIMPLIFIED_INVOICE}.get(
        kind, DocumentType.INVOICE)


def _payments(fa: ET.Element) -> list[Payment]:
    block = fa.find("f:Platnosc", _NS)
    if block is None:
        return []
    form = _t(block, "f:FormaPlatnosci")
    other = _t(block, "f:OpisPlatnosci")
    means: PaymentMeans
    if form is not None:
        # 3 bon, 5 kredyt, 7 mobilna have no ModalitaPagamento: they come back
        # as the model's default (bank transfer) — declared in PARSING.md.
        means = _FORM_TO_MEANS.get(form, PaymentMeans.BANK_TRANSFER)
    elif other and _MP_CODE.fullmatch(other):
        means = PaymentMeans(other)
    else:
        means = PaymentMeans.BANK_TRANSFER
    accounts = [
        BankAccount(iban=_t(acc, "f:NrRB") or "", bic=_t(acc, "f:SWIFT"),
                    bank_name=_t(acc, "f:NazwaBanku"))
        for acc in block.findall("f:RachunekBankowy", _NS)
    ]
    terms = [_day(_t(t, "f:Termin")) for t in block.findall("f:TerminPlatnosci", _NS)]
    terms = [t for t in terms if t is not None]
    count = max(len(terms), len(accounts), 1)
    return [
        Payment(means=means, due_date=terms[i] if i < len(terms) else None,
                account=accounts[i] if i < len(accounts) else (accounts[0] if accounts else None))
        for i in range(count)
    ]


def _references(fa: ET.Element) -> list[DocumentReference]:
    refs: list[DocumentReference] = []
    for block in fa.findall("f:DaneFaKorygowanej", _NS):
        refs.append(DocumentReference("invoice", _t(block, "f:NrFaKorygowanej") or "",
                                      _day(_t(block, "f:DataWystFaKorygowanej"))))
    for wz in fa.findall("f:WZ", _NS):
        if wz.text and wz.text.strip():
            refs.append(DocumentReference("ddt", wz.text.strip()))
    terms = fa.find("f:WarunkiTransakcji", _NS)
    if terms is not None:
        for tag, date_tag, number_tag, kind in (("Umowy", "DataUmowy", "NrUmowy", "contract"),
                                                ("Zamowienia", "DataZamowienia", "NrZamowienia",
                                                 "order")):
            for item in terms.findall(f"f:{tag}", _NS):
                number = _t(item, f"f:{number_tag}")
                if number:
                    refs.append(DocumentReference(kind, number, _day(_t(item, f"f:{date_tag}"))))
    return refs


def _notes(fa: ET.Element, key: str) -> str | None:
    pieces = [_t(n, "f:Wartosc") or "" for n in fa.findall("f:DodatkowyOpis", _NS)
              if _t(n, "f:Klucz") == key and _t(n, "f:NrWiersza") is None]
    return " ".join(p for p in pieces if p) or None


@reader
def parse_ksef_xml(xml: bytes | str) -> Invoice:
    """An FA(3) file as an :class:`~einvoice.models.Invoice`."""
    return ksef_invoice(read_root(xml))


def ksef_invoice(root: ET.Element) -> Invoice:
    """:func:`parse_ksef_xml` on a file already parsed."""
    fa = _checked(root).find("f:Fa", _NS)
    if fa is None:
        raise ValidationError("FA(3): elemento Fa mancante")
    issue = _day(_t(fa, "f:P_1"))
    if issue is None:
        raise ValidationError("FA(3): data di emissione (P_1) mancante o non valida")
    kind = _t(fa, "f:RodzajFaktury") or "VAT"
    exemption = _t(fa, "f:Adnotacje/f:Zwolnienie/f:P_19A") or _t(
        fa, "f:Adnotacje/f:Zwolnienie/f:P_19B") or _t(fa, "f:Adnotacje/f:Zwolnienie/f:P_19C")
    codes: dict[int, str] = {}
    lines = [_line(el, n, codes, exemption)
             for n, el in enumerate(fa.findall("f:FaWiersz", _NS), start=1)]
    if not lines or all(ln.total == 0 for ln in lines):
        # No rows, or rows that only name the goods (a collective rebate, a
        # simplified invoice): the amounts are in the P_13_x fields alone.
        from_totals = _lines_from_totals(fa, _t(fa, "f:PrzyczynaKorekty") or (
            "Zaliczka" if kind == "ZAL" else "Pozycja"))
        if from_totals:
            lines = from_totals
    document_type = _document_type(kind, lines)
    if document_type.is_credit_note:
        for ln in lines:
            ln.unit_price = -ln.unit_price
            for d in ln.discounts:
                d.amount = -d.amount
    _document_period(fa, lines)
    return Invoice(
        number=_t(fa, "f:P_2") or "",
        date=issue,
        seller=_seller(root),
        buyer=_buyer(root),
        lines=lines,
        document_type=document_type,
        currency=_t(fa, "f:KodWaluty") or "PLN",
        causale=_notes(fa, NOTE_KEY),
        payment_terms_note=_notes(fa, PAYMENT_TERMS_KEY),
        payments=_payments(fa),
        references=_references(fa),
        split_payment=_t(fa, "f:Adnotacje/f:P_18A") == "1",
    )


def _document_period(fa: ET.Element, lines: list[LineItem]) -> None:
    single = _day(_t(fa, "f:P_6"))
    start = _day(_t(fa, "f:OkresFa/f:P_6_Od"))
    end = _day(_t(fa, "f:OkresFa/f:P_6_Do"))
    if single is not None:
        start = end = single
    if start is None and end is None:
        return
    for ln in lines:
        ln.period_start, ln.period_end = start, end


@reader
def read_ksef_details(xml: bytes | str) -> KsefDetails:
    """The KSeF facts of a file that the neutral model has no field for — the
    same :class:`~einvoice.formats.ksef.KsefDetails` the renderer takes, so a
    document read and rendered again comes out the same."""
    root = _checked(read_root(xml))
    fa = root.find("f:Fa", _NS)
    header = root.find("f:Naglowek", _NS)
    created = _t(header, "f:DataWytworzeniaFa")
    numbers = {
        (_t(b, "f:NrFaKorygowanej") or ""): (_t(b, "f:NrKSeFFaKorygowanej") or "")
        for b in (fa.findall("f:DaneFaKorygowanej", _NS) if fa is not None else [])
        if _t(b, "f:NrKSeFFaKorygowanej")
    }
    codes: dict[int, str] = {}
    for n, el in enumerate(fa.findall("f:FaWiersz", _NS) if fa is not None else [], start=1):
        _rate(_t(el, "f:P_12"), n, codes)
    order: list[LineItem] = []
    for el in fa.findall("f:Zamowienie/f:ZamowienieWiersz", _NS) if fa is not None else []:
        code = _t(el, "f:P_12Z")
        rate, nature = _rate(code, 0, {})
        order.append(LineItem(
            description=_t(el, "f:P_7Z") or "", quantity=_d(el, "f:P_8BZ") or Decimal("1"),
            unit_price=_d(el, "f:P_9AZ") or _d(el, "f:P_11NettoZ") or Decimal("0"),
            vat_rate=rate, nature=nature, unit_of_measure=_t(el, "f:P_8AZ"),
            article_code=_t(el, "f:IndeksZ"),
            article_codes=article_codes_from(standard=(GTIN_SCHEME, _t(el, "f:GTINZ")))))
    rate_text = _t(fa, "f:FaWiersz/f:KursWaluty")
    correction_type = _t(fa, "f:TypKorekty")
    return KsefDetails(
        created_at=datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None,
        system_info=_t(header, "f:SystemInfo"),
        ksef_numbers=numbers,
        correction_reason=_t(fa, "f:PrzyczynaKorekty"),
        correction_type=int(correction_type) if correction_type else None,
        cash_accounting=_t(fa, "f:Adnotacje/f:P_16") == "1",
        self_billing=_t(fa, "f:Adnotacje/f:P_17") == "1",
        exchange_rate=D(rate_text) if rate_text else None,
        rate_codes=codes,
        order_lines=order,
    )


@reader
def ksef_declared_total(xml: bytes | str) -> Decimal | None:
    """``P_15`` in the model's orientation: a credit note's negative
    difference comes back positive, like the amounts of its lines."""
    return declared_total(read_root(xml))


def declared_total(root: ET.Element) -> Decimal | None:
    """:func:`ksef_declared_total` on a file already parsed."""
    fa = _checked(root).find("f:Fa", _NS)
    declared = _d(fa, "f:P_15")
    if declared is None:
        return None
    if ksef_invoice(root).document_type.is_credit_note:
        return -declared
    return declared
