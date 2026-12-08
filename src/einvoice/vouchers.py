"""Buoni corrispettivo e buoni pasto: ciò che il cliente paga con un titolo.

Due famiglie diverse, che al banco si somigliano.

**Buoni corrispettivo** (carte regalo, pacchetti prepagati, il buono della
cena regalata): uno strumento che va accettato come corrispettivo e che indica
i beni o i servizi, o chi li fornisce. L'IVA dipende da una sola domanda: al
momento dell'emissione si sa già quale disciplina IVA avrà ciò che il buono
compra?

* **Sì → monouso** (art. 6-ter DPR 633/72). Ogni trasferimento del buono
  *è* la cessione o la prestazione: l'IVA si applica **quando si vende il
  buono**, all'aliquota di ciò che compra. Al riscatto non si tassa di nuovo:
  sul registratore la parte pagata col buono va nei ``BeniInSospeso`` (Tipi
  dati per i corrispettivi 7.1, campo 4.1.9), fuori dall'imponibile del giorno.
* **No → multiuso** (art. 6-quater). Venderlo **non** è un'operazione: niente
  IVA, niente documento fiscale. L'IVA si applica **al riscatto**, sulla
  vendita intera, assumendo il buono come pagamento; sul registratore il buono
  è uno «sconto a pagare» (``ScontoApagare``, campo 4.2.4), che non tocca
  l'imponibile. La base imponibile è il corrispettivo pagato per il buono, o in
  mancanza il suo valore al netto dell'IVA (art. 13 c.5-bis).

La disciplina vale per i buoni emessi dal 1° gennaio 2019 (D.Lgs. 141/2018,
art. 2 c.1). Dal 1° gennaio 2027 gli stessi testi sono gli artt. 12, 13, 14 e
27 c.6 del testo unico IVA (D.Lgs. 19 gennaio 2026 n. 10, art. 171).

**Buoni pasto** (ticket restaurant): non sono buoni corrispettivo che il
ristorante emette, sono titoli che riceve e poi **fattura alla società
emettitrice**. Sullo scontrino il valore dei buoni è un corrispettivo «non
riscosso», con un'IVA solo figurativa all'aliquota della somministrazione; con
l'«opzione per i buoni pasto» del registratore il loro valore netto va nel
``NonRiscossoServizi`` del 10% con riferimento ``TICKET``. L'IVA vera la porta
la fattura alla società emettitrice (:func:`meal_voucher_invoice`), che cita gli
scontrini così che lo stesso incasso non risulti due volte.

**Fonti** (lette l'8 dicembre 2026): Normattiva, DPR 633/72 vigente all'8/12/2026,
artt. 6-bis, 6-ter, 6-quater, 13 c.5-bis; D.Lgs. 10/2026, artt. 12–14, 27 c.6,
171. Agenzia delle Entrate, «Allegato – Tipi Dati per i Corrispettivi» v7.1
(gennaio 2023), campi 4.1.4, 4.1.6, 4.1.9, 4.1.10, 4.2.4, 4.2.5; «Specifiche
tecniche RT» v11.2 (4 marzo 2026, agg. 21 aprile 2026), §2.1 (buoni pasto e
aliquota figurativa) e §2.7.1 (opzione per i buoni pasto); «Variazioni alle ST
corrispettivi» del 4 marzo 2026.

**Cosa non è codificato.** Il buono scaduto e mai usato: per il monouso l'IVA
è stata applicata alla vendita e niente nella norma la fa tornare indietro;
per il multiuso l'IVA nasce solo dall'accettazione come pagamento, che non
avviene. La norma non dice altro, e il pacchetto non emette niente:
:meth:`Voucher.check` lo segnala, la decisione resta al commercialista. Non
sono modellati i servizi di distribuzione dei buoni multiuso fra intermediari
(art. 6-quater c.4) né la commissione che la società emettitrice dei buoni pasto
trattiene: quella la fattura lei.
"""
from __future__ import annotations

import copy
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date as _date
from decimal import Decimal
from enum import Enum
from typing import Any

from .enums import DocumentType, VatNature
from .errors import ValidationError
from .i18n import locale_for_country, translate
from .models import Advisory, Invoice, LineItem, Party
from .money import D, q2
from .pos import PosPaymentMethod
from .receipt import CommercialDocument, ReceiptKind, ReceiptPayment

__all__ = [
    "VoucherKind",
    "Voucher",
    "voucher_kind",
    "voucher_line",
    "sell_voucher",
    "voucher_invoice",
    "redeem_voucher",
    "voucher_balance",
    "meal_voucher_invoice",
]


class VoucherKind(str, Enum):
    """Monouso o multiuso: si sa, quando lo si emette, che IVA avrà ciò che compra?"""

    SINGLE_PURPOSE = "single_purpose"
    MULTI_PURPOSE = "multi_purpose"

    @property
    def taxed_on_sale(self) -> bool:
        return self is VoucherKind.SINGLE_PURPOSE

    @property
    def payment_method(self) -> PosPaymentMethod:
        """Come il riscatto entra nello scontrino."""
        return (PosPaymentMethod.SINGLE_PURPOSE_VOUCHER if self is VoucherKind.SINGLE_PURPOSE
                else PosPaymentMethod.MULTI_PURPOSE_VOUCHER)


def voucher_kind(treatments: Iterable[tuple[Decimal | int | str, VatNature | None]]) -> VoucherKind:
    """Monouso se tutto ciò che il buono può comprare ha **una** disciplina IVA.

    ``treatments`` sono le coppie ``(aliquota, natura)`` di ciò che il buono può
    comprare. Una sola → monouso (art. 6-ter c.1); più d'una, o nessuna nota →
    multiuso (art. 6-quater c.1): la cena regalata al 10% è monouso, la carta
    regalo che vale per la cena e per il vino al 22% è multiuso. Chi chiama
    dichiara anche che il luogo dell'operazione è noto (l'Italia): è parte della
    stessa «disciplina applicabile».
    """
    distinct = {(q2(D(rate)), nature) for rate, nature in treatments}
    return VoucherKind.SINGLE_PURPOSE if len(distinct) == 1 else VoucherKind.MULTI_PURPOSE


@dataclass
class Voucher:
    """Un buono corrispettivo emesso dall'esercente.

    ``face_value`` è ciò che il buono vale come pagamento, IVA inclusa.
    ``price`` è ciò che il cliente l'ha pagato, se diverso (un buono da 50
    venduto a 45): per il multiuso è la base imponibile al riscatto (art. 13
    c.5-bis). ``vat_rate`` (e ``nature``) è la disciplina nota all'emissione,
    obbligatoria per il monouso e senza senso per il multiuso.
    """

    code: str
    kind: VoucherKind
    face_value: Decimal
    issued_on: _date
    expires_on: _date | None = None
    vat_rate: Decimal | None = None
    nature: VatNature | None = None
    description: str | None = None
    price: Decimal | None = None
    currency: str = "EUR"

    def __post_init__(self) -> None:
        self.kind = VoucherKind(self.kind)
        self.face_value = D(self.face_value)
        if self.vat_rate is not None:
            self.vat_rate = D(self.vat_rate)
        if self.price is not None:
            self.price = D(self.price)

    def validate(self) -> None:
        if not (self.code or "").strip():
            raise ValidationError("Buono: codice mancante")
        if self.face_value <= 0 or self.face_value != q2(self.face_value):
            raise ValidationError(f"Buono {self.code}: valore {self.face_value} non valido")
        if self.price is not None and not Decimal("0") <= self.price <= self.face_value:
            raise ValidationError(
                f"Buono {self.code}: prezzo {self.price} fuori da [0, {self.face_value}]")
        if self.kind is VoucherKind.SINGLE_PURPOSE and self.vat_rate is None:
            raise ValidationError(
                f"Buono monouso {self.code}: serve l'aliquota di ciò che compra: è ciò che "
                "lo rende monouso (art. 6-ter c.1 DPR 633/72)")
        if self.kind is VoucherKind.SINGLE_PURPOSE and self.vat_rate == 0 and self.nature is None:
            raise ValidationError(f"Buono monouso {self.code}: aliquota zero senza natura")
        if self.kind is VoucherKind.MULTI_PURPOSE and self.vat_rate is not None:
            raise ValidationError(
                f"Buono multiuso {self.code}: non ha un'aliquota, l'IVA si sceglie al "
                "riscatto, su ciò che compra (art. 6-quater c.3)")
        if self.expires_on is not None and self.expires_on < self.issued_on:
            raise ValidationError(f"Buono {self.code}: scadenza anteriore all'emissione")

    def is_expired(self, on: _date) -> bool:
        """Scaduto il giorno dopo ``expires_on``: l'ultimo giorno vale."""
        return self.expires_on is not None and on > self.expires_on

    def check(self, on: _date | None = None) -> list[Advisory]:
        """Rilievi. Non solleva mai."""
        out: list[Advisory] = []
        if on is not None and self.is_expired(on):
            out.append(Advisory(
                "voucher_expired",
                f"Buono {self.code} scaduto il {self.expires_on:%d/%m/%Y}. Accettarlo è una "
                "scelta commerciale; se non viene usato, la norma non prevede un documento: "
                "per il monouso l'IVA è stata applicata alla vendita, per il multiuso non è "
                "mai nata. Parlarne con il commercialista."))
        if (self.kind is VoucherKind.MULTI_PURPOSE and self.price is not None
                and self.price < self.face_value):
            out.append(Advisory(
                "voucher_discounted_multi_purpose",
                f"Buono multiuso {self.code} venduto a {self.price} per un valore di "
                f"{self.face_value}: la base imponibile al riscatto è il corrispettivo pagato "
                "per il buono (art. 13 c.5-bis DPR 633/72), mentre il registratore mette il "
                "buono nello sconto a pagare senza toccare l'imponibile. Verificare come "
                "documentare la differenza."))
        return out


def voucher_line(voucher: Voucher, *, locale: str = "it") -> LineItem:
    """La riga con cui si **vende** un buono monouso: con l'IVA, adesso.

    All'aliquota di ciò che il buono compra (art. 6-ter c.2), per il prezzo
    pagato. Un buono multiuso non ha riga: venderlo non è un'operazione.
    """
    voucher.validate()
    if voucher.kind is not VoucherKind.SINGLE_PURPOSE:
        raise ValidationError(
            f"Buono multiuso {voucher.code}: la vendita non è un'operazione IVA "
            "(art. 6-quater c.2), non ha una riga da battere")
    text = (voucher.description or "").strip() or translate("voucher.line", locale,
                                                             code=voucher.code)
    price = voucher.price if voucher.price is not None else voucher.face_value
    assert voucher.vat_rate is not None
    line = LineItem.from_gross(text, Decimal("1"), price, voucher.vat_rate,
                               nature=voucher.nature)
    line.article_code = voucher.code
    return line


def sell_voucher(voucher: Voucher, *, number: str, date: _date,
                 payments: Sequence[ReceiptPayment] = (),
                 **fields: Any) -> CommercialDocument | None:
    """Il documento commerciale della vendita di un buono, se ne serve uno.

    Monouso: lo scontrino con la riga del buono, all'aliquota di ciò che compra.
    Multiuso: ``None`` — non è un'operazione (art. 6-quater c.2), non va al
    registratore; la ricevuta di cortesia la stampa chi vuole.
    """
    voucher.validate()
    if voucher.kind is VoucherKind.MULTI_PURPOSE:
        return None
    country = fields.get("country", "IT")
    line = voucher_line(voucher, locale=fields.get("locale") or locale_for_country(country))
    return CommercialDocument(number=number, date=date, lines=[line],
                              payments=list(payments), **fields)


def voucher_invoice(voucher: Voucher, *, seller: Party, buyer: Party, number: str,
                    date: _date, quantity: int = 1, **overrides: Any) -> Invoice:
    """La fattura per chi compra buoni monouso (un'azienda che regala cene).

    Monouso soltanto: il multiuso venduto non è un'operazione, e fatturarlo con
    l'IVA la farebbe pagare due volte — adesso e al riscatto.
    """
    voucher.validate()
    if voucher.kind is not VoucherKind.SINGLE_PURPOSE:
        raise ValidationError(
            f"Buono multiuso {voucher.code}: la vendita non è un'operazione IVA "
            "(art. 6-quater c.2): nessuna fattura con IVA, l'IVA si applica al riscatto")
    if int(quantity) != quantity or quantity < 1:
        raise ValidationError(f"Buoni: quantità {quantity} non valida")
    from .documents import _settle

    line = voucher_line(voucher, locale=locale_for_country(seller.country_code))
    line.quantity = D(quantity)
    fields: dict[str, Any] = {"number": number, "date": date, "seller": copy.deepcopy(seller),
                              "buyer": copy.deepcopy(buyer), "lines": [line],
                              "document_type": DocumentType.INVOICE, "currency": voucher.currency}
    fields.update(overrides)
    # Dieci buoni da 50 sono 500,00: lo scorporo per unità non deve dire 500,01.
    price = voucher.price if voucher.price is not None else voucher.face_value
    return _settle(Invoice(**fields), q2(price * D(quantity)))


def voucher_balance(voucher: Voucher, redemptions: Iterable[ReceiptPayment]) -> Decimal:
    """Ciò che resta del buono, dati i riscatti precedenti (che lo citano)."""
    used = sum((p.amount for p in redemptions
                if p.reference == voucher.code and p.method is voucher.kind.payment_method),
               Decimal("0"))
    return q2(voucher.face_value - used)


def redeem_voucher(voucher: Voucher, amount: Decimal | int | str | None = None, *,
                   on: _date | None = None,
                   already_redeemed: Iterable[ReceiptPayment] = ()) -> ReceiptPayment:
    """La tranche con cui un buono paga uno scontrino.

    Monouso: ``SINGLE_PURPOSE_VOUCHER`` — la parte pagata è già stata tassata
    alla vendita del buono e va nei beni in sospeso. Multiuso:
    ``MULTI_PURPOSE_VOUCHER`` — l'IVA si applica ora, sulla vendita intera, e il
    buono va nello sconto a pagare. ``amount`` è quanto si usa adesso
    (predefinito: tutto ciò che resta); ``already_redeemed`` i riscatti
    precedenti, così che un buono non paghi più del suo valore. Un buono
    scaduto non è rifiutato: accettarlo è una scelta commerciale, e
    :meth:`Voucher.check` lo segnala.

    :raises ValidationError: un importo oltre ciò che resta del buono.
    """
    voucher.validate()
    if on is not None and on < voucher.issued_on:
        raise ValidationError(
            f"Buono {voucher.code}: riscatto del {on:%d/%m/%Y} prima dell'emissione")
    left = voucher_balance(voucher, already_redeemed)
    used = left if amount is None else q2(D(amount))
    if used <= 0:
        raise ValidationError(f"Buono {voucher.code}: niente da riscattare")
    if used > left:
        raise ValidationError(
            f"Buono {voucher.code}: {used} supera ciò che resta del buono ({left})")
    return ReceiptPayment(voucher.kind.payment_method, used,
                          vat_rate=voucher.vat_rate, reference=voucher.code)


def meal_voucher_invoice(receipts: Sequence[CommercialDocument], *, seller: Party,
                         issuer: Party, number: str, date: _date,
                         meal_voucher_option: bool = False, **overrides: Any) -> Invoice:
    """La fattura alla **società emettitrice** per i buoni pasto ricevuti.

    Una riga per scontrino e per aliquota, con il valore facciale dei buoni
    **scorporato** all'aliquota a cui lo scontrino li ha attribuiti — quella
    della somministrazione, che le specifiche RT indicano come aliquota propria
    del buono pasto (ST RT v11.2, §2.1): il pacchetto la legge dagli scontrini,
    non la presume. Ogni riga cita il documento commerciale (numero e data), e
    la causale il periodo: è il collegamento che impedisce allo stesso incasso
    di risultare due volte, sullo scontrino come non riscosso e qui come
    fattura. Il totale è la somma dei valori facciali, al centesimo: il
    centesimo dello scorporo va nell'arrotondamento.

    La ripartizione sulle aliquote è quella di
    :func:`~einvoice.commerce.daily_takings`: l'aliquota indicata dalla
    tranche, o il 10% con ``meal_voucher_option``, o in proporzione.

    Gli scontrini annullati non si fatturano; gli stessi scontrini due volte, o
    nessun buono, sono rifiutati. La commissione che l'emettitrice trattiene è
    una fattura sua, non questa.
    """
    from .commerce import _tranche_by_rate
    from .documents import _net_for_gross, _settle

    voided = {(d.refers_to.number, d.refers_to.date) for d in receipts
              if d.kind is ReceiptKind.VOID and d.refers_to is not None}
    sales = [d for d in receipts if d.kind is ReceiptKind.SALE
             and (d.number, d.date) not in voided]
    keys = [(d.number, d.date) for d in sales]
    if len(set(keys)) != len(keys):
        raise ValidationError("Buoni pasto: lo stesso documento commerciale compare due volte")
    locale = locale_for_country(seller.country_code)
    lines: list[LineItem] = []
    total = Decimal("0")
    days: list[_date] = []
    for doc in sorted(sales, key=lambda d: (d.date, d.number)):
        gross = doc.gross_by_rate()
        per_rate: dict[tuple[Decimal, VatNature | None], Decimal] = {}
        for payment in doc.payments:
            if payment.method is not PosPaymentMethod.MEAL_VOUCHER:
                continue
            for key, share in _tranche_by_rate(doc, payment, gross, meal_voucher_option).items():
                per_rate[key] = per_rate.get(key, Decimal("0")) + share
        if not per_rate:
            continue
        days.append(doc.date)
        text = translate("meal_voucher.invoice_line", locale, number=doc.number,
                         date=f"{doc.date:%d/%m/%Y}")
        for (rate, nature), share in per_rate.items():
            if share <= 0:
                continue
            label = text if len(per_rate) == 1 else f"{text} ({rate.normalize():f}%)"
            lines.append(LineItem(label, Decimal("1"), _net_for_gross(share, rate), rate,
                                  nature=nature))
            total += share
    if not lines:
        raise ValidationError("Buoni pasto: nessun buono pasto negli scontrini indicati")
    causale = translate("meal_voucher.invoice_causale", locale,
                        start=f"{min(days):%d/%m/%Y}", end=f"{max(days):%d/%m/%Y}")
    fields: dict[str, Any] = {"number": number, "date": date, "seller": copy.deepcopy(seller),
                              "buyer": copy.deepcopy(issuer), "lines": lines,
                              "document_type": DocumentType.INVOICE, "causale": causale}
    fields.update(overrides)
    return _settle(Invoice(**fields), q2(total))
