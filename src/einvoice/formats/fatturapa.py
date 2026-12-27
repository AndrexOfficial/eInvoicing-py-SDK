"""FatturaPA 1.2 renderer (Italy / SdI).

Covers the mandatory backbone plus the common optional fiscal blocks:
ritenuta d'acconto, bollo virtuale, cassa previdenziale, sconto/maggiorazione
di documento e di linea, codice articolo, periodo di competenza, natura IVA
con riferimento normativo, esigibilità (immediata/differita/split payment),
arrotondamento, art. 73, riferimenti (ordine/contratto/fatture collegate/DDT),
dati di trasporto (fattura accompagnatoria), allegati, ``AltriDatiGestionali``
di riga e ``SoggettoEmittente`` per i documenti che emette il cessionario.
Element ORDER follows the XSD sequence (schema 1.2.3, specifiche tecniche 1.9.1;
the sequences of schema 1.2.4, specifiche 1.10, are the same).

What the schema and SdI demand beyond the element order, and this renderer
enforces instead of leaving to a *scarto* days later:

* **Text** goes through :func:`~einvoice.formats.latin.to_latin` — Latin-1 only,
  per-field maximum lengths; typography rewritten, non-Latin letters refused.
* **The line-level discount is per unit.** SdI recomputes
  ``PrezzoTotale = (PrezzoUnitario − ΣSconti + ΣMaggiorazioni) × Quantita``
  (check 00423, tolerance 1 cent). The model's line discount is a line-total
  amount, as in EN 16931, so it is divided by the quantity here — and the
  result is re-checked with SdI's own formula before the file is returned.
* **Quantities are never negative** (``QuantitaType`` has no sign): a returned
  item is written as a positive quantity at a negative price, which is the
  same amount in the only shape the schema accepts.
* **Causale** longer than 200 characters becomes several ``Causale``
  elements, which is what the schema's 0..N is for.

Foreign recipients follow the SdI conventions: CodiceDestinatario "XXXXXXX"
(via the model), CAP "00000" when the foreign postcode is not a 5-digit
number, no Provincia.

The output is NOT signed; SDI requires a CAdES ``.xml.p7m`` (the transport /
signer adds it).

**Which schema.** From 11 January 2027 SdI accepts the specifiche tecniche
1.10, schema 1.2.4 (fattura semplificata FSM10 1.0.3); before that day, 1.2.3
(FSM10 1.0.2). The file does not name its schema — same root, same namespace,
``versione`` is still ``FPR12``/``FPA12`` — and SdI checks the format when it
receives the file, so the choice follows the **transmission** date:
``transmission_date`` (today when not given) picks
:meth:`~einvoice.enums.FatturaPASchema.for_transmission`, and ``schema`` forces
one. 1.2.4 only adds the regime RF21, so a file for 1.2.3 stays valid after the
switch; RF21 is refused, with the reason, when the file is for 1.2.3.

**Which law the references cite.** The default ``RiferimentoNormativo`` of a
zero-rated summary follows the date of the *document*: DPR 633/72 up to 31
December 2026, the testo unico IVA (D.Lgs. 10/2026) from 1 January 2027
(:meth:`~einvoice.enums.VatNature.exemption_reason_on`). A text the caller
wrote is written as it is.
"""
from __future__ import annotations

import base64
import re
from datetime import date
from decimal import Decimal
from itertools import groupby
from pathlib import PurePosixPath
from typing import Any
from xml.etree import ElementTree as ET

from .._xml import serialize
from ..enums import TESTO_UNICO_IVA_FROM, FatturaPASchema, VatNature
from ..errors import RenderError, ValidationError
from ..models import (
    Address,
    Carrier,
    Invoice,
    LineItem,
    Party,
    Payment,
    TransportDetails,
    VatSummary,
)
from ..money import D, fmt2, fmt6, fmt_rate, q2
from ..naming import sdi_filename, to_base36
from ..taxid import ascii_code
from .base import InvoiceRenderer, RenderedDocument, require_invoice
from .latin import to_latin

FATTURAPA_NS = "http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2"

#: ``DatiGenerali`` children in schema order. The renderer used to follow the
#: caller's order, so a credit note listing the invoice before the purchase
#: order produced a file SdI refuses — the XSD is a ``sequence``.
_REF_ORDER = ("order", "contract", "invoice", "ddt")
_REF_TAG = {
    "order": "DatiOrdineAcquisto",
    "contract": "DatiContratto",
    "invoice": "DatiFattureCollegate",
    "ddt": "DatiDDT",
}

_CAUSALE_MAX = 200
#: TipoDocumento valid only in the simplified format (schema VFSM10).
_SIMPLIFIED_ONLY = frozenset({"TD07", "TD08", "TD09"})
_EMAIL = re.compile(r".+@.+[.]+.+")
_REA = re.compile(r"^([A-Za-z]{2})\s*[-/ ]\s*(.{1,20})$")


#: The coded fields nothing else checks: the pattern of their XSD type (the same
#: in 1.2.3 and 1.2.4) and what to tell the operator. Written as they came, they
#: were a file SdI discards with 00200 hours after the invoice was issued.
_ATOM = "[!#-'*+/-9=?A-Z^-~-]+"
_CODED = {tag: (re.compile(pattern), wanted) for tag, pattern, wanted in (
    ("IdPaese", "[A-Z]{2}", "due lettere maiuscole"),
    ("Nazione", "[A-Z]{2}", "due lettere maiuscole"),
    ("CAP", "[0-9]{5}", "cinque cifre"),
    ("PECDestinatario", rf"{_ATOM}([.]{_ATOM})*@{_ATOM}([.]{_ATOM})*", "un indirizzo PEC"),
    ("TipoCassa", "TC(0[1-9]|1[0-9]|2[0-2])", "un codice da TC01 a TC22"),
    ("CausalePagamento", "[A-EG-IL-Z]|L1|M1|M2|O1|V1|ZO", "una causale del modello CU (A, B, L1…)"),
    ("CondizioniPagamento", "TP0[1-3]", "TP01, TP02 o TP03"),
    ("IBAN", "[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", "due lettere, due cifre e da 11 a 30 caratteri"),
    ("BIC", "[A-Z]{6}[A-Z2-9][A-NP-Z0-9]([A-Z0-9]{3})?", "8 o 11 caratteri"),
)}


def _el(parent: ET.Element, tag: str, text=None) -> ET.Element:
    e = ET.SubElement(parent, tag)
    if text is not None:
        e.text = str(text)
        pattern, wanted = _CODED.get(tag, (None, ""))
        if pattern is not None and not pattern.fullmatch(e.text):
            raise ValidationError(f"{tag}: valore non ammesso da FatturaPA, serve {wanted} "
                                  "(SdI scarterebbe il file con 00200)")
    return e


def _txt(parent: ET.Element, tag: str, value: str | None, *, field: str,
         max_len: int, ascii_only: bool = False, required: bool = True) -> None:
    """A text element in the alphabet and length its XSD type allows."""
    if value is None and not required:
        return
    text = to_latin(value or "", field=field, max_len=max_len,
                    ascii_only=ascii_only, required=required)
    if text:
        _el(parent, tag, text)


def _fmt_decimals(value: Decimal, *, minimum: int, maximum: int) -> str:
    """``value`` with as many decimals as it carries, within the type's range."""
    quantized = D(value).quantize(Decimal(1).scaleb(-maximum)).normalize()
    decimals = max(minimum, min(-int(quantized.as_tuple().exponent), maximum))
    return f"{quantized:.{decimals}f}"


def _fmt_qty(value: Decimal) -> str:
    """``QuantitaType``: ``[0-9]{1,12}\\.[0-9]{2,8}``."""
    return _fmt_decimals(value, minimum=2, maximum=8)


def _fmt_amount8(value: Decimal) -> str:
    """``Amount8DecimalType``: ``[\\-]?[0-9]{1,11}\\.[0-9]{2,8}``."""
    return _fmt_decimals(value, minimum=2, maximum=8)


def _anagrafica(parent: ET.Element, party: Party | Carrier, role: str) -> None:
    ana = _el(parent, "Anagrafica")
    name = getattr(party, "name", None)
    if name:
        _txt(ana, "Denominazione", name, field=f"{role}: denominazione", max_len=80)
    else:
        _txt(ana, "Nome", getattr(party, "first_name", None), field=f"{role}: nome", max_len=60)
        _txt(ana, "Cognome", getattr(party, "last_name", None),
             field=f"{role}: cognome", max_len=60)


def _indirizzo(parent: ET.Element, tag: str, a: Address, role: str) -> None:
    sede = _el(parent, tag)
    _txt(sede, "Indirizzo", a.street, field=f"{role}: indirizzo", max_len=60)
    postcode = ascii_code(a.postcode)
    foreign = a.country != "IT" and not re.fullmatch("[0-9]{5}", postcode)
    _el(sede, "CAP", "00000" if foreign else postcode)
    _txt(sede, "Comune", a.city, field=f"{role}: comune", max_len=60)
    if a.province and a.country == "IT":
        province = a.province.strip().upper()
        if not (len(province) == 2 and province.isascii() and province.isalpha()):
            raise ValidationError(
                f"{role}: provincia non valida (serve la sigla di due lettere)")
        _el(sede, "Provincia", province)
    _el(sede, "Nazione", a.country)


def _codice_fiscale(parent: ET.Element, value: str | None, role: str) -> None:
    if not value:
        return
    cf = "".join(ascii_code(value).split()).upper()
    if not (11 <= len(cf) <= 16 and cf.isascii() and cf.isalnum()):
        raise ValidationError(
            f"{role}: codice fiscale non valido (da 11 a 16 lettere e cifre)")
    _el(parent, "CodiceFiscale", cf)


def _email(parent: ET.Element, value: str, role: str) -> None:
    email = value.strip()
    if not 7 <= len(email) <= 256 or not email.isprintable() or not _EMAIL.fullmatch(email):
        raise ValidationError(f"{role}: indirizzo email non valido")
    _el(parent, "Email", email)


def _causali(parent: ET.Element, causale: str) -> None:
    """``Causale`` is 0..N elements of at most 200 characters each: a long one
    is split on word boundaries instead of being refused or cut."""
    text = to_latin(causale, field="Causale", required=False)
    while text:
        if len(text) <= _CAUSALE_MAX:
            _el(parent, "Causale", text)
            return
        cut = text.rfind(" ", 0, _CAUSALE_MAX + 1)
        if cut <= 0:
            cut = _CAUSALE_MAX
        _el(parent, "Causale", text[:cut].rstrip())
        text = text[cut:].lstrip()


def _dati_trasporto(parent: ET.Element, t: TransportDetails, seller_country: str) -> None:
    from ..i18n import locale_for_country, translate

    block = _el(parent, "DatiTrasporto")
    carrier = t.carrier
    # DatiAnagraficiVettore requires IdFiscaleIVA: a carrier without a VAT
    # number cannot be described in this block, so it is left out rather than
    # written with an invented identifier.
    if carrier is not None and carrier.vat_number:
        dav = _el(block, "DatiAnagraficiVettore")
        idf = _el(dav, "IdFiscaleIVA")
        _el(idf, "IdPaese", carrier.country_code)
        _txt(idf, "IdCodice", "".join(carrier.vat_number.split()),
             field="Vettore: partita IVA", max_len=28, ascii_only=True)
        _codice_fiscale(dav, carrier.tax_code, "Vettore")
        _anagrafica(dav, carrier, "Vettore")
        _txt(dav, "NumeroLicenzaGuida", carrier.license_number,
             field="Vettore: numero licenza di guida", max_len=20,
             ascii_only=True, required=False)
    _txt(block, "MezzoTrasporto", t.means, field="Mezzo di trasporto",
         max_len=80, required=False)
    # The reason is written in the seller's language: an Italian DDT says
    # «Vendita», and that is also what the parser matches on the way back.
    label = translate(f"transport_reason.{t.reason.value}", locale_for_country(seller_country))
    extra = (t.reason_text or "").strip()
    qualified = f"{label}: {extra}" if extra else label
    reason = extra if t.reason.value == "other" else qualified
    _txt(block, "CausaleTrasporto", reason, field="Causale del trasporto",
         max_len=100, required=False)
    if t.packages is not None:
        _el(block, "NumeroColli", t.packages)
    _txt(block, "Descrizione", t.goods_appearance, field="Aspetto esteriore dei beni",
         max_len=100, required=False)
    if t.gross_weight is not None or t.net_weight is not None:
        _txt(block, "UnitaMisuraPeso", t.weight_unit, field="Unità di misura del peso",
             max_len=10, ascii_only=True, required=False)
    if t.gross_weight is not None:
        _el(block, "PesoLordo", fmt2(t.gross_weight))
    if t.net_weight is not None:
        _el(block, "PesoNetto", fmt2(t.net_weight))
    if t.start is not None:
        _el(block, "DataOraRitiro", t.start.replace(microsecond=0).isoformat())
        _el(block, "DataInizioTrasporto", t.start.date().isoformat())
    if t.incoterm:
        _el(block, "TipoResa", t.incoterm)
    if t.delivery_address is not None:
        _indirizzo(block, "IndirizzoResa", t.delivery_address, "Luogo di consegna")


def _line_discounts(number: int, ln: LineItem) -> list[tuple[str, Decimal]]:
    """The line's discounts as FatturaPA wants them: ``(Tipo, Importo per unità)``."""
    if not ln.discounts:
        return []
    if ln.quantity == 0:
        raise ValidationError(
            f"Riga {number}: sconto su una riga a quantità zero — in "
            "FatturaPA lo sconto di riga è per unità, e non c'è unità a cui applicarlo")
    per = abs(ln.quantity)
    return [("MG" if d.is_charge else "SC", D(d.amount) / per) for d in ln.discounts]


def _line_percentages(ln: LineItem, price: str, qty: str,
                      discounts: list[tuple[str, str]], total: str) -> list[str | None]:
    """``Percentuale`` of each line discount, or ``None`` where the amount goes alone.

    The specifications describe ``Percentuale`` and ``Importo`` (2.2.1.10) and
    the formula of 00423, and do not say which one counts when both are there
    (Allegato A 1.10). So the percentages go beside their amounts only if the
    line adds up whichever of the two is read, each percentage applied to what
    the ones before it left; otherwise the amounts go alone, as they always did
    up to 0.12.1. ``RateType`` has two decimals and no sign: a third of a price
    is an amount, not a percentage.
    """
    rates = [p if p is not None and 0 < p <= 100 and p == q2(p) else None
             for p in ln.discount_percentages()]
    unit = D(price)
    for (kind, amount), rate in zip(discounts, rates, strict=True):
        step = D(amount) if rate is None else unit * rate / Decimal("100")
        unit += step if kind == "MG" else -step
    if abs(unit * D(qty) - D(total)) >= Decimal("0.01"):
        return [None] * len(rates)
    return [None if rate is None else fmt_rate(rate) for rate in rates]


def _altri_dati_gestionali(det: ET.Element, ln: LineItem, number: int) -> None:
    """``AltriDatiGestionali`` (2.2.1.16): the last children of the line.

    ``TipoDato`` is String10 (Basic Latin), ``RiferimentoTesto`` String60Latin,
    ``RiferimentoNumero`` Amount8Decimal (eleven integer digits at most) — a
    value that does not fit is an error that names the line, not a file SdI
    discards with 00200.
    """
    for data in ln.management_data:
        block = _el(det, "AltriDatiGestionali")
        _txt(block, "TipoDato", data.kind, field=f"Riga {number}: TipoDato",
             max_len=10, ascii_only=True)
        _txt(block, "RiferimentoTesto", data.text, field=f"Riga {number}: RiferimentoTesto",
             max_len=60, required=False)
        if data.number is not None:
            value = _fmt_amount8(data.number)
            if len(value.lstrip("-").split(".", 1)[0]) > 11:
                raise ValidationError(
                    f"Riga {number}: RiferimentoNumero {data.number} oltre le 11 cifre intere "
                    "ammesse")
            _el(block, "RiferimentoNumero", value)
        if data.date is not None:
            _el(block, "RiferimentoData", data.date.isoformat())


def _writes_nature(rate: Decimal, nature: Any, doc_type: str) -> bool:
    """``Natura`` goes with a zero rate — and, in TD16 only, beside the rate:
    the buyer integrating a reverse-charge invoice repeats its N6 code (SdI
    00401/00430 admit it on that type alone)."""
    return nature is not None and (rate == 0 or doc_type == "TD16")


def _check_line_total(number: int, price: str, qty: str,
                      discounts: list[tuple[str, str]], total: str) -> None:
    """SdI check 00423, recomputed on the strings actually written.

    Rounding is where a correct model becomes a rejected file: six decimals of
    unit price, eight of quantity, eight of per-unit discount. Recomputing from
    the written values — not from the model — is the only way to know what SdI
    will compute.
    """
    unit = D(price)
    for kind, amount in discounts:
        unit += D(amount) if kind == "MG" else -D(amount)
    expected = unit * D(qty)
    if abs(expected - D(total)) >= Decimal("0.01"):
        raise RenderError(
            f"Riga {number}: PrezzoTotale {total} diverso da "
            f"(PrezzoUnitario ± sconti) × Quantità = {expected:.8f}. SdI la "
            "scarterebbe con codice 00423."
        )


def _require_an_italian_party(invoice: Invoice) -> None:
    """00476: a FatturaPA with neither party identified as Italian.

    The renderer can be chosen explicitly for any seller, and the profile that
    validated the invoice is then the seller's own, which knows nothing of SdI.
    """
    countries = {(invoice.seller.country_code or "").upper(),
                 (invoice.buyer.country_code or "").upper()}
    if "IT" not in countries:
        raise ValidationError(
            f"FatturaPA con cedente {invoice.seller.country_code} e cessionario "
            f"{invoice.buyer.country_code}: almeno uno dei due deve essere italiano (SdI "
            "scarta con codice 00476). Per due parti estere usare UBL o CII.")


def fatturapa_schema_for(transmission_date: date | None = None) -> FatturaPASchema:
    """The schema a file transmitted on ``transmission_date`` is written for.

    Today when no date is given: the renderer writes a file to send it, and
    SdI checks it on arrival. A file prepared today and sent on another day is
    the case for the explicit date (or for ``schema=`` on the renderer).
    """
    return FatturaPASchema.for_transmission(transmission_date or date.today())


def _resolve_schema(schema: FatturaPASchema | str | None,
                    transmission_date: date | None) -> FatturaPASchema:
    if schema is None:
        return fatturapa_schema_for(transmission_date)
    try:
        return FatturaPASchema(getattr(schema, "value", schema))
    except ValueError:
        known = ", ".join(s.value for s in FatturaPASchema)
        raise RenderError(f"Schema FatturaPA sconosciuto: {schema!r}. Disponibili: {known}") \
            from None


def _require_regime_of_schema(regime: str, schema: FatturaPASchema) -> None:
    """The ``RegimeFiscale`` the schema of the file admits.

    The profile accepts every regime the package knows; only here is it known
    which schema the file is for. RF21 written for 1.2.3 is a file SdI
    discards with 00200 — before 11 January 2027, the only schema it has.
    """
    if regime in schema.tax_regimes:
        return
    newer = [s for s in FatturaPASchema if regime in s.tax_regimes]
    if newer:
        first = newer[0]
        raise ValidationError(
            f"Cedente/Prestatore: RegimeFiscale {regime} non è ammesso dallo schema "
            f"{schema.value} (specifiche {schema.specifications}): lo introduce lo schema "
            f"{first.value} (specifiche {first.specifications}), che SdI accetta dal "
            f"{first.usable_from:%d/%m/%Y}. Prima di quella data SdI scarta il file con "
            "codice 00200; per un file trasmesso da quel giorno indicare transmission_date "
            f"o schema='{first.value}'.")
    raise ValidationError(f"Cedente/Prestatore: RegimeFiscale '{regime}' non valido")


def _riferimento_normativo(vs: VatSummary, day: date) -> str | None:
    """The ``RiferimentoNormativo`` of a summary, citing the law of ``day``.

    The package's own default (:attr:`VatNature.default_exemption_reason`,
    DPR 633/72) is swapped for the one of the document's date — also when it
    reaches here as a line's explicit text, which is how a credit note or a
    balance invoice copies it from the document it follows, or as read back
    from a file (where the dashes are already Latin-1). Anything else is the
    caller's text, written as it is.
    """
    reason = vs.exemption_reason
    if vs.nature is not None and reason is not None and _same_text(
            reason, vs.nature.default_exemption_reason):
        return vs.nature.exemption_reason_on(day)
    return reason


def legal_reference_on(reason: str | None, nature: VatNature | None, day: date) -> str | None:
    """``reason`` for a UBL or CII document dated ``day``: the package's default
    text moves to the testo unico from 2027, as :func:`_riferimento_normativo`
    does for FatturaPA; before 2027 every text is written as it was."""
    if reason is None or nature is None or day < TESTO_UNICO_IVA_FROM:
        return reason
    return _riferimento_normativo(
        VatSummary(Decimal("0"), Decimal("0"), Decimal("0"), nature, reason), day)


def _same_text(a: str, b: str) -> bool:
    """Equal once written: the comparison FatturaPA itself would make."""
    try:
        return (to_latin(a, field="RiferimentoNormativo", required=False)
                == to_latin(b, field="RiferimentoNormativo", required=False))
    except ValidationError:
        return False


def _payments(body: ET.Element, invoice: Invoice) -> None:
    """``DatiPagamento``, one block for each run of payments with the same
    condition: an advance already paid (TP03) and the instalments of the rest
    (TP01) are two, and written in one they all took the condition of the first."""
    payable = invoice.total_payable() if invoice.payments else Decimal("0")
    for condition, payments in groupby(invoice.payments, key=lambda p: p.condition):
        pay = _el(body, "DatiPagamento")
        _el(pay, "CondizioniPagamento", condition)
        for p in payments:
            _payment(pay, p, payable)


def _payment(pay: ET.Element, p: Payment, payable: Decimal) -> None:
    det = _el(pay, "DettaglioPagamento")
    has_account = bool(p.account and p.account.iban)
    # Beneficiario is the FIRST child of DettaglioPagamento. It used to
    # be written after ImportoPagamento, beside the bank — where a
    # comment said the schema wanted it, and where the schema refuses it.
    if has_account and p.account is not None:
        _txt(det, "Beneficiario", p.account.holder, field="Beneficiario",
             max_len=200, required=False)
    _el(det, "ModalitaPagamento", p.means.value)
    if p.due_date:
        _el(det, "DataScadenzaPagamento", p.due_date.isoformat())
    _el(det, "ImportoPagamento", fmt2(p.amount if p.amount is not None else payable))
    if has_account and p.account is not None:
        _txt(det, "IstitutoFinanziario", p.account.bank_name,
             field="Istituto finanziario", max_len=80, required=False)
        # IBANs are printed in groups of four; the schema wants none of
        # the spaces a person copies along with the number.
        _el(det, "IBAN", "".join(p.account.iban.split()).upper())
        if p.account.bic:
            _el(det, "BIC", "".join(p.account.bic.split()).upper())


def _progressive(value: int | str) -> str:
    """The sender's progressive as SdI reads it: a counter becomes five base-36 characters."""
    if isinstance(value, str):
        return value
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError("progressivo_invio è un contatore intero o un testo di 1-5 lettere e cifre")
    return to_base36(value)


def build_fattura_xml(
    invoice: Invoice,
    *,
    progressivo_invio: int | str = "00001",
    transmitter: tuple[str, str] | None = None,
    schema: FatturaPASchema | str | None = None,
    transmission_date: date | None = None,
) -> bytes:
    """Render ``invoice`` to FatturaPA 1.2 XML bytes.

    ``progressivo_invio`` is the sender's progressive of the file, a counter or
    its text. SdI refuses a repeated file name (00002), so every file needs its own.

    ``schema`` (``"1.2.3"``, ``"1.2.4"`` or a :class:`FatturaPASchema`) forces
    the schema the file is written for; otherwise ``transmission_date`` —
    today when not given — picks the one SdI accepts that day (see the module
    docstring).
    """
    require_invoice(invoice, "FatturaPA")
    if invoice.document_type.value in _SIMPLIFIED_ONLY:
        # TD07–TD09 exist only in the SIMPLIFIED invoice format (FSM10, a
        # different schema): the ordinary FPR12/FPA12 schema does not list
        # them. The type decides the schema, so the caller does not have to.
        return build_simplified_fattura_xml(
            invoice, progressivo_invio=progressivo_invio, transmitter=transmitter,
            schema=schema, transmission_date=transmission_date)
    chosen = _resolve_schema(schema, transmission_date)
    invoice.validate()
    _require_an_italian_party(invoice)
    _require_regime_of_schema(invoice.seller.tax_regime, chosen)
    code, pec = invoice.resolved_recipient()
    # The issuer transmits by default: for an integration that is the Italian
    # buyer, never the foreign supplier whose number SdI cannot even check.
    issuer = invoice.issuer()
    tx_country, tx_code = transmitter or (issuer.country_code, issuer.normalized_vat())
    esigibilita = invoice.resolved_exigibility()
    doc_type = invoice.document_type.value

    root = ET.Element(
        "p:FatturaElettronica",
        {"versione": invoice.transmission_format.value},
    )

    # ── Header ────────────────────────────────────────────────────────
    header = _el(root, "FatturaElettronicaHeader")
    trasm = _el(header, "DatiTrasmissione")
    idt = _el(trasm, "IdTrasmittente")
    _el(idt, "IdPaese", tx_country)
    _el(idt, "IdCodice", tx_code)
    _el(trasm, "ProgressivoInvio", _progressive(progressivo_invio))
    _el(trasm, "FormatoTrasmissione", invoice.transmission_format.value)
    _el(trasm, "CodiceDestinatario", code)
    if pec:
        _el(trasm, "PECDestinatario", pec.strip())

    cedente = _el(header, "CedentePrestatore")
    cd = _el(cedente, "DatiAnagrafici")
    civa = _el(cd, "IdFiscaleIVA")
    _el(civa, "IdPaese", invoice.seller.country_code)
    # The bare number: a P.IVA stored as "IT 01234567890" must not come out as
    # IdPaese IT + IdCodice "IT 01234567890".
    _el(civa, "IdCodice", invoice.seller.normalized_vat())
    _codice_fiscale(cd, invoice.seller.tax_code, "Cedente/Prestatore")
    _anagrafica(cd, invoice.seller, "Cedente/Prestatore")
    _el(cd, "RegimeFiscale", invoice.seller.tax_regime)
    _indirizzo(cedente, "Sede", invoice.seller.postal_address, "Cedente/Prestatore")
    # IscrizioneREA and Contatti come after Sede in the schema sequence.
    if invoice.seller.registration_number:
        # The REA is printed as "MI-123456": the office is the two-letter
        # province. Anything else used to be split blindly and written as an
        # Ufficio SdI refuses (the XSD wants exactly [A-Z]{2}).
        match = _REA.match(invoice.seller.registration_number.strip())
        if match is None:
            raise ValidationError(
                "Cedente/Prestatore: iscrizione REA non leggibile — atteso "
                "'PR-NUMERO', es. MI-1234567")
        rea = _el(cedente, "IscrizioneREA")
        _el(rea, "Ufficio", match.group(1).upper())
        _txt(rea, "NumeroREA", match.group(2), field="Cedente/Prestatore: numero REA",
             max_len=20, ascii_only=True)
        _el(rea, "StatoLiquidazione", "LN")
    # `Telefono` is 5–12 Basic Latin characters (TelFaxType): a number that
    # does not fit once its spaces are gone is left out rather than cut — half
    # a telephone number is worse than none.
    telefono = "".join((invoice.seller.phone or "").split())
    if not (5 <= len(telefono) <= 12 and telefono.isascii()):
        telefono = ""
    if telefono or invoice.seller.email or invoice.seller.pec:
        contatti = _el(cedente, "Contatti")
        if telefono:
            _el(contatti, "Telefono", telefono)
        if invoice.seller.email or invoice.seller.pec:
            _email(contatti, invoice.seller.email or invoice.seller.pec or "",
                   "Cedente/Prestatore")

    cess = _el(header, "CessionarioCommittente")
    bd = _el(cess, "DatiAnagrafici")
    if invoice.buyer.vat_number:
        biva = _el(bd, "IdFiscaleIVA")
        _el(biva, "IdPaese", invoice.buyer.country_code)
        _txt(biva, "IdCodice", invoice.buyer.normalized_vat(),
             field="Cessionario/Committente: partita IVA", max_len=28, ascii_only=True)
    _codice_fiscale(bd, invoice.buyer.tax_code, "Cessionario/Committente")
    _anagrafica(bd, invoice.buyer, "Cessionario/Committente")
    _indirizzo(cess, "Sede", invoice.buyer.postal_address, "Cessionario/Committente")
    # No `Contatti` here: in schema 1.2.3 `CessionarioCommittenteType` is DatiAnagrafici, Sede,
    # StabileOrganizzazione, RappresentanteFiscale — and nothing else. Writing the buyer's email
    # made every invoice to a customer with an email a file SdI discards (00200), while the
    # parser read it back and the round-trip test called FatturaPA lossless. The buyer's address
    # for delivery is `PECDestinatario`/`CodiceDestinatario`; the email stays in UBL/CII (BG-9).

    # «Nei casi di documenti emessi da un soggetto diverso dal cedente/prestatore va valorizzato»
    # (specifiche 1.9.1, 1.6): the integrations and self-invoices the buyer writes say so.
    if invoice.issued_by_buyer:
        _el(header, "SoggettoEmittente", "CC")

    # ── Body ──────────────────────────────────────────────────────────
    body = _el(root, "FatturaElettronicaBody")
    generali = _el(body, "DatiGenerali")
    doc = _el(generali, "DatiGeneraliDocumento")
    _el(doc, "TipoDocumento", invoice.document_type.value)
    _el(doc, "Divisa", invoice.currency)
    _el(doc, "Data", invoice.date.isoformat())
    _el(doc, "Numero", invoice.number)
    for w in invoice.withholdings:
        dr = _el(doc, "DatiRitenuta")
        _el(dr, "TipoRitenuta", w.kind.value)
        _el(dr, "ImportoRitenuta", fmt2(w.amount))
        _el(dr, "AliquotaRitenuta", fmt_rate(w.rate))
        _el(dr, "CausalePagamento", w.reason)
    if invoice.stamp_duty:
        db = _el(doc, "DatiBollo")
        _el(db, "BolloVirtuale", "SI")
        _el(db, "ImportoBollo", fmt2(invoice.stamp_duty))
    for fund in invoice.funds:
        dc = _el(doc, "DatiCassaPrevidenziale")
        _el(dc, "TipoCassa", fund.kind)
        _el(dc, "AlCassa", fmt_rate(fund.rate))
        _el(dc, "ImportoContributoCassa", fmt2(fund.amount))
        if fund.taxable is not None:
            _el(dc, "ImponibileCassa", fmt2(fund.taxable))
        _el(dc, "AliquotaIVA", fmt_rate(fund.vat_rate))
        if fund.withheld:
            _el(dc, "Ritenuta", "SI")
        if fund.nature:
            _el(dc, "Natura", fund.nature.value)
    # Document-level allowances and charges are NOT written here as
    # `ScontoMaggiorazione` (2.1.1.8) any more: see the lines block below.
    _el(doc, "ImportoTotaleDocumento", fmt2(invoice.total_document()))
    if invoice.rounding:
        _el(doc, "Arrotondamento", fmt2(invoice.rounding))
    if invoice.causale:
        _causali(doc, invoice.causale)
    if invoice.art73:
        _el(doc, "Art73", "SI")

    # BT-10 (BuyerReference) has one home in FatturaPA: `CodiceCommessaConvenzione` of a
    # purchase order covering the whole document (AgID, Regole tecniche v2.4, 2.1.2.5). Up to
    # 0.10.0 it went into CessionarioCommittente as `RiferimentoAmministrazione`: the schema has
    # no such element there (00200 on every invoice carrying it), and where it does exist,
    # 1.2.6, it is BT-19. With no document-level order there is nowhere to put it: a documented
    # loss, like the buyer's email.
    bt10_order = next((r for r in invoice.references
                       if r.kind == "order" and not r.line_numbers), None)
    for ref in sorted((r for r in invoice.references if r.kind in _REF_TAG),
                      key=lambda r: _REF_ORDER.index(r.kind)):
        rb = _el(generali, _REF_TAG[ref.kind])
        if ref.kind == "ddt":
            # DatiDDTType is NOT DatiDocumentiCorrelatiType: number and date
            # first (both mandatory), then the invoice lines it covers. It used
            # to be written like a purchase order — IdDocumento/Data — which
            # is a file SdI refuses.
            if ref.date is None:
                raise ValidationError(
                    f"DDT '{ref.doc_id}': manca la data (DataDDT è obbligatoria)")
            _el(rb, "NumeroDDT", ref.doc_id)
            _el(rb, "DataDDT", ref.date.isoformat())
            for line_no in ref.line_numbers:
                _el(rb, "RiferimentoNumeroLinea", line_no)
            continue
        for line_no in ref.line_numbers:
            _el(rb, "RiferimentoNumeroLinea", line_no)
        _el(rb, "IdDocumento", ref.doc_id)
        if ref.date:
            _el(rb, "Data", ref.date.isoformat())
        if ref is bt10_order and invoice.buyer_reference:
            _txt(rb, "CodiceCommessaConvenzione", invoice.buyer_reference,
                 field="Riferimento del committente", max_len=100)

    if invoice.transport is not None:
        _dati_trasporto(generali, invoice.transport, invoice.seller.country_code)

    beni = _el(body, "DatiBeniServizi")
    for i, ln in enumerate(invoice.lines, start=1):
        det = _el(beni, "DettaglioLinee")
        _el(det, "NumeroLinea", i)
        for article in ln.all_article_codes():       # 2.2.1.3, 0..N
            ca = _el(det, "CodiceArticolo")
            _txt(ca, "CodiceTipo", article.kind, field=f"Riga {i}: tipo codice articolo",
                 max_len=35, ascii_only=True)
            _txt(ca, "CodiceValore", article.value,
                 field=f"Riga {i}: codice articolo {article.kind}", max_len=35)
        _txt(det, "Descrizione", ln.description, field=f"Riga {i}: descrizione", max_len=1000)
        # A negative quantity is a returned item; QuantitaType has no sign, so
        # the sign moves to the price — same amount, the only shape allowed.
        sign = Decimal("-1") if ln.quantity < 0 else Decimal("1")
        qty = _fmt_qty(abs(ln.quantity))
        _el(det, "Quantita", qty)
        if ln.unit_of_measure:
            _txt(det, "UnitaMisura", ln.unit_of_measure, field=f"Riga {i}: unità di misura",
                 max_len=10, ascii_only=True, required=False)
        if ln.period_start:
            _el(det, "DataInizioPeriodo", ln.period_start.isoformat())
        if ln.period_end:
            _el(det, "DataFinePeriodo", ln.period_end.isoformat())
        price = fmt6(ln.unit_price * sign)
        _el(det, "PrezzoUnitario", price)
        total = fmt2(ln.total)
        written = [(kind, _fmt_amount8(per_unit)) for kind, per_unit in _line_discounts(i, ln)]
        percentages = _line_percentages(ln, price, qty, written, total)
        for (kind, importo), percent in zip(written, percentages, strict=True):
            sm = _el(det, "ScontoMaggiorazione")
            _el(sm, "Tipo", kind)
            if percent is not None:
                _el(sm, "Percentuale", percent)
            _el(sm, "Importo", importo)
        _el(det, "PrezzoTotale", total)
        _check_line_total(i, price, qty, written, total)
        _el(det, "AliquotaIVA", fmt_rate(ln.vat_rate))
        if ln.nature is not None and _writes_nature(ln.vat_rate, ln.nature, doc_type):
            _el(det, "Natura", ln.nature.value)
        _altri_dati_gestionali(det, ln, i)

    # A document-level allowance or charge becomes a LINE of its own, typed
    # `TipoCessionePrestazione` SC (sconto) or AC (spesa accessoria).
    #
    # Up to 0.10.1 it was written as `ScontoMaggiorazione` in
    # DatiGeneraliDocumento (2.1.1.8) while the riepilogo carried the taxable
    # amount already reduced by it. SdI recomputes that amount from the lines
    # alone — check 00422: Σ PrezzoTotale + Σ ImportoContributoCassa +
    # Σ Arrotondamento per rate, tolerance ±1 € — and the 2.1.1.8 block is not
    # in the formula. So every invoice with a document discount above one euro
    # was a file SdI discards, and the XSD (which only checks shape) said it
    # was fine. The schema has no VAT rate on 2.1.1.8 either: as a line the
    # discount finally says which rate it reduces, instead of leaving it to be
    # guessed from the riepiloghi on the way back.
    for offset, ac in enumerate(invoice.allowances_charges, start=1):
        number = len(invoice.lines) + offset
        rate, nature = invoice.allowance_bucket(ac)
        det = _el(beni, "DettaglioLinee")
        _el(det, "NumeroLinea", number)
        _el(det, "TipoCessionePrestazione", "AC" if ac.is_charge else "SC")
        _txt(det, "Descrizione", ac.reason or ("Maggiorazione" if ac.is_charge else "Sconto"),
             field=f"Riga {number}: descrizione", max_len=1000)
        _el(det, "PrezzoUnitario", fmt6(ac.signed))
        _el(det, "PrezzoTotale", fmt2(ac.signed))
        _el(det, "AliquotaIVA", fmt_rate(rate))
        if nature is not None and _writes_nature(rate, nature, doc_type):
            _el(det, "Natura", nature.value)

    for vs in invoice.vat_summary():
        riep = _el(beni, "DatiRiepilogo")
        _el(riep, "AliquotaIVA", fmt_rate(vs.vat_rate))
        if vs.nature is not None and _writes_nature(vs.vat_rate, vs.nature, doc_type):
            _el(riep, "Natura", vs.nature.value)
        _el(riep, "ImponibileImporto", fmt2(vs.taxable))
        _el(riep, "Imposta", fmt2(vs.tax))
        _el(riep, "EsigibilitaIVA", esigibilita)
        reference = _riferimento_normativo(vs, invoice.date)
        if vs.nature and reference:
            _txt(riep, "RiferimentoNormativo", reference,
                 field="Riferimento normativo", max_len=100)

    _payments(body, invoice)

    for n, att in enumerate(invoice.attachments, start=1):
        a = _el(body, "Allegati")
        _txt(a, "NomeAttachment", att.filename, field=f"Allegato {n}: nome", max_len=60)
        ext = PurePosixPath(att.filename).suffix.lstrip(".").upper()
        if ext:
            _txt(a, "FormatoAttachment", ext, field=f"Allegato {n}: formato",
                 max_len=10, ascii_only=True)
        if att.description:
            _txt(a, "DescrizioneAttachment", att.description,
                 field=f"Allegato {n}: descrizione", max_len=100)
        _el(a, "Attachment", base64.b64encode(att.content).decode("ascii"))

    return serialize(root, {"p": FATTURAPA_NS})


# ── la fattura semplificata (FSM10) ───────────────────────────────────────

FATTURA_SEMPLIFICATA_NS = "http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.0"


def _gross_amounts(invoice: Invoice) -> list[tuple[str, Decimal, Decimal, Any]]:
    """The simplified invoice's entries: ``(description, gross, rate, nature)``.

    The simplified format has no net price, no quantity and no riepilogo: each
    entry is one amount **with the VAT inside** and the rate that lets a reader
    take it out (art. 21-bis, c. 1, lett. f). The model, like every ordinary
    invoice, is built the other way — net lines, VAT per rate on their sum —
    and rounding each line's gross on its own would make the entries add up to
    a cent more or less than :meth:`Invoice.total_document`, the number shown
    to the customer and booked.

    So the gross of each rate comes from the invoice's own VAT summary, and
    the lines share it: every line gets its rounded gross, and the last one of
    its rate absorbs the cent. The document then says exactly what the invoice
    says.
    """
    entries: list[list] = []
    for ln in invoice.lines:
        text = ln.description
        if ln.quantity != 1:
            text = f"{ln.quantity.normalize():f} x {text}"
        entries.append([text, ln.total, ln.vat_rate, ln.nature])
    for ac in invoice.allowances_charges:
        rate, nature = invoice.allowance_bucket(ac)
        entries.append([ac.reason or ("Maggiorazione" if ac.is_charge else "Sconto"),
                        ac.signed, rate, nature])

    out: list[tuple[str, Decimal, Decimal, Any]] = []
    summaries = {(vs.vat_rate, vs.nature): vs.taxable + vs.tax for vs in invoice.vat_summary()}
    spent: dict[tuple, Decimal] = {}
    last_of: dict[tuple, int] = {}
    for index, (_text, _net, rate, nature) in enumerate(entries):
        last_of[(rate, nature)] = index
    for index, (text, net, rate, nature) in enumerate(entries):
        key = (rate, nature)
        gross = D(fmt2(net * (Decimal("1") + rate / Decimal("100"))))
        if last_of[key] == index and key in summaries:
            gross = summaries[key] - spent.get(key, Decimal("0"))
        spent[key] = spent.get(key, Decimal("0")) + gross
        out.append((text, gross, rate, nature))
    if invoice.rounding and out:
        # The simplified format has no element for a document rounding: it goes
        # into the last amount, so the entries still add up to the total.
        last_text, last_gross, last_rate, last_nature = out[-1]
        out[-1] = (last_text, last_gross + D(invoice.rounding), last_rate, last_nature)
    return out


def build_simplified_fattura_xml(
    invoice: Invoice,
    *,
    progressivo_invio: int | str = "00001",
    transmitter: tuple[str, str] | None = None,
    schema: FatturaPASchema | str | None = None,
    transmission_date: date | None = None,
) -> bytes:
    """Render ``invoice`` as a *fattura semplificata* (schema FSM10 1.0.2, or
    1.0.3 for files transmitted from 11 January 2027: ``schema`` and
    ``transmission_date`` as in :func:`build_fattura_xml`, where ``"1.2.4"``
    stands for the specifiche 1.10 that publish FSM10 1.0.3).

    For ``TD07`` (invoice), ``TD08`` (credit note) and ``TD09`` (debit note).
    It is the invoice a shop or a restaurant issues at the till: up to 400 euro
    VAT included, and the customer identified by a VAT number or a codice
    fiscale alone — name and address are written when known, and are not
    required (art. 21-bis DPR 633/72; from 2027 art. 73 D.Lgs. 10/2026).

    Each line becomes one ``DatiBeniServizi`` block: the description, the
    amount with the VAT inside, the rate. See :func:`_gross_amounts` for why
    the amounts are derived from the invoice's totals rather than line by line.
    """
    require_invoice(invoice, "FatturaPA semplificata")
    if invoice.document_type.value not in _SIMPLIFIED_ONLY:
        raise RenderError(
            f"{invoice.document_type.value} non è un tipo della fattura semplificata: "
            "usare TD07, TD08 o TD09 (oppure einvoice.documents.simplified_invoice).")
    chosen = _resolve_schema(schema, transmission_date)
    invoice.validate()
    _require_an_italian_party(invoice)
    _require_regime_of_schema(invoice.seller.tax_regime, chosen)
    code, pec = invoice.resolved_recipient()
    tx_country, tx_code = transmitter or (invoice.seller.country_code,
                                          invoice.seller.normalized_vat())
    seller, buyer = invoice.seller, invoice.buyer

    root = ET.Element("ps:FatturaElettronicaSemplificata",
                      {"versione": "FSM10"})
    header = _el(root, "FatturaElettronicaHeader")
    trasm = _el(header, "DatiTrasmissione")
    idt = _el(trasm, "IdTrasmittente")
    _el(idt, "IdPaese", tx_country)
    _el(idt, "IdCodice", tx_code)
    _el(trasm, "ProgressivoInvio", _progressive(progressivo_invio))
    _el(trasm, "FormatoTrasmissione", "FSM10")
    _el(trasm, "CodiceDestinatario", code)
    if pec:
        _el(trasm, "PECDestinatario", pec.strip())

    def names(parent: ET.Element, party: Party, role: str) -> None:
        if party.name:
            _txt(parent, "Denominazione", party.name, field=f"{role}: denominazione", max_len=80)
        else:
            _txt(parent, "Nome", party.first_name, field=f"{role}: nome", max_len=60)
            _txt(parent, "Cognome", party.last_name, field=f"{role}: cognome", max_len=60)

    cedente = _el(header, "CedentePrestatore")
    civa = _el(cedente, "IdFiscaleIVA")
    _el(civa, "IdPaese", seller.country_code)
    _el(civa, "IdCodice", seller.normalized_vat())
    _codice_fiscale(cedente, seller.tax_code, "Cedente/Prestatore")
    names(cedente, seller, "Cedente/Prestatore")
    _indirizzo(cedente, "Sede", seller.postal_address, "Cedente/Prestatore")
    if seller.registration_number:
        match = _REA.match(seller.registration_number.strip())
        if match is None:
            raise ValidationError(
                "Cedente/Prestatore: iscrizione REA non leggibile — atteso "
                "'PR-NUMERO', es. MI-1234567")
        rea = _el(cedente, "IscrizioneREA")
        _el(rea, "Ufficio", match.group(1).upper())
        _txt(rea, "NumeroREA", match.group(2), field="Cedente/Prestatore: numero REA",
             max_len=20, ascii_only=True)
        _el(rea, "StatoLiquidazione", "LN")
    _el(cedente, "RegimeFiscale", seller.tax_regime)

    cess = _el(header, "CessionarioCommittente")
    ids = _el(cess, "IdentificativiFiscali")
    if buyer.vat_number:
        biva = _el(ids, "IdFiscaleIVA")
        _el(biva, "IdPaese", buyer.country_code)
        _txt(biva, "IdCodice", buyer.normalized_vat(),
             field="Cessionario/Committente: partita IVA", max_len=28, ascii_only=True)
    _codice_fiscale(ids, buyer.tax_code, "Cessionario/Committente")
    # Name and address are one optional block, all or nothing: the schema
    # wants both inside AltriDatiIdentificativi, so a buyer known only by
    # name — or only by address — is written with identifiers alone.
    if buyer.address is not None and (buyer.name or (buyer.first_name and buyer.last_name)):
        altri = _el(cess, "AltriDatiIdentificativi")
        names(altri, buyer, "Cessionario/Committente")
        _indirizzo(altri, "Sede", buyer.address, "Cessionario/Committente")

    body = _el(root, "FatturaElettronicaBody")
    generali = _el(body, "DatiGenerali")
    doc = _el(generali, "DatiGeneraliDocumento")
    _el(doc, "TipoDocumento", invoice.document_type.value)
    _el(doc, "Divisa", invoice.currency)
    _el(doc, "Data", invoice.date.isoformat())
    _el(doc, "Numero", invoice.number)
    if invoice.stamp_duty:
        _el(doc, "BolloVirtuale", "SI")
    rectified = next((r for r in invoice.references if r.kind == "invoice"), None)
    if rectified is not None and rectified.date is not None:
        fr = _el(generali, "DatiFatturaRettificata")
        _el(fr, "NumeroFR", rectified.doc_id)
        _el(fr, "DataFR", rectified.date.isoformat())
        _txt(fr, "ElementiRettificati",
             invoice.causale or f"Rettifica della fattura n. {rectified.doc_id}",
             field="Elementi rettificati", max_len=1000)

    for index, (text, gross, rate, nature) in enumerate(_gross_amounts(invoice), start=1):
        beni = _el(body, "DatiBeniServizi")
        _txt(beni, "Descrizione", text, field=f"Voce {index}: descrizione", max_len=1000)
        _el(beni, "Importo", fmt2(gross))
        _el(_el(beni, "DatiIVA"), "Aliquota", fmt_rate(rate))
        if rate == 0 and nature is not None:
            _el(beni, "Natura", getattr(nature, "value", nature))

    for n, att in enumerate(invoice.attachments, start=1):
        a = _el(body, "Allegati")
        _txt(a, "NomeAttachment", att.filename, field=f"Allegato {n}: nome", max_len=60)
        ext = PurePosixPath(att.filename).suffix.lstrip(".").upper()
        if ext:
            _txt(a, "FormatoAttachment", ext, field=f"Allegato {n}: formato",
                 max_len=10, ascii_only=True)
        if att.description:
            _txt(a, "DescrizioneAttachment", att.description,
                 field=f"Allegato {n}: descrizione", max_len=100)
        _el(a, "Attachment", base64.b64encode(att.content).decode("ascii"))

    return serialize(root, {"ps": FATTURA_SEMPLIFICATA_NS})


class FatturaPARenderer(InvoiceRenderer):
    """FatturaPA (and the simplified FSM10 for TD07–TD09).

    ``progressivo_invio`` ends up in the name of the file, which SdI accepts
    once (00002 the second time): one renderer per document, with the next
    number of the sender's counter. An ``int`` is written in base 36.

    ``schema`` forces the schema of the file (``"1.2.3"`` or ``"1.2.4"``);
    without it ``transmission_date`` — today when ``None`` — picks the one SdI
    accepts on the day the file is sent (:func:`fatturapa_schema_for`).
    """

    standard = "fatturapa"

    def __init__(self, *, progressivo_invio: int | str = "00001",
                 transmitter: tuple[str, str] | None = None,
                 schema: FatturaPASchema | str | None = None,
                 transmission_date: date | None = None):
        self.progressivo_invio = _progressive(progressivo_invio)
        self.transmitter = transmitter
        self.schema = schema
        self.transmission_date = transmission_date

    def render(self, invoice: Invoice) -> RenderedDocument:
        xml = build_fattura_xml(
            invoice, progressivo_invio=self.progressivo_invio, transmitter=self.transmitter,
            schema=self.schema, transmission_date=self.transmission_date,
        )
        # An IT seller always has a P.IVA (the profile enforces it), but this
        # renderer can be selected explicitly for a foreign seller — and a
        # missing number used to be stringified straight into the name as
        # "ITNone_00001.xml". The name is the ISSUER's: the Italian buyer of a
        # TD17 sends it, and naming it after the German supplier would make
        # that supplier's number the key of the buyer's progressivo.
        issuer = invoice.issuer()
        seller_id = issuer.normalized_vat() or issuer.tax_code
        if not seller_id:
            raise ValidationError(
                "FatturaPA: chi emette il documento deve avere P.IVA o codice fiscale per "
                "comporre il nome file di trasmissione SdI"
            )
        filename = sdi_filename(
            issuer.country_code, seller_id, self.progressivo_invio
        )
        return RenderedDocument("fatturapa", xml, "application/xml", filename)
