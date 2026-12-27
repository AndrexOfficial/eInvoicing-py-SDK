"""Che cosa si batte, e su quale registratore.

Una vendita qui è fatta di **prezzi lordi**: è quello che il cliente paga e quello che il
registratore vuole. L'IVA la calcola lui, dal reparto: per questo ogni riga porta la sua
aliquota, e :class:`RegisterSettings` dice quale reparto la batte su quell'apparecchio.

    from einvoice.registers import Maker, RegisterSale, RegisterSettings, SaleLine, Tender

    sale = RegisterSale(
        lines=[SaleLine.of("Caffè", "1.20", 2, vat_rate=10), SaleLine.of("Vino", "18.00", vat_rate=22)],
        tenders=[Tender("card", "20.40")])
    epson = RegisterSettings(Maker.EPSON)
"""
from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import ROUND_DOWN, Decimal
from enum import Enum
from typing import Any

from .._fields import Fields, member
from ..errors import ValidationError
from ..money import D, q2
from ..pos import PosPaymentMethod, validate_lottery_code
from ..taxid import ascii_code, validate_codice_fiscale
from .outcome import RegisterDepartment, _written
from .problems import Problem

__all__ = ["Maker", "OriginalReceipt", "RegisterSale", "RegisterSettings", "SaleLine", "Tender"]

_CENT = Decimal("0.01")
_REFERENCE = re.compile(r"\s*(\d{1,4})\s*[-/ ]\s*(\d{1,4})\s*")


class Maker(str, Enum):
    """I costruttori di cui il pacchetto parla la lingua."""

    EPSON = "epson"
    RCH = "rch"
    CUSTOM = "custom"

    @property
    def label(self) -> str:
        return {"epson": "Epson", "rch": "RCH", "custom": "Custom"}[self.value]


def _money(value: Any, what: str) -> Decimal:
    amount = D(value)
    if amount != amount.quantize(_CENT, rounding=ROUND_DOWN):
        raise ValidationError(f"{what}: un registratore conta i centesimi, non le frazioni")
    return q2(amount)


#: Le nature che un registratore distingue: i sottogruppi (N2.1, N6.9) sono della fattura.
_NATURES = frozenset(f"N{number}" for number in range(1, 8))


def nature_group(nature: str | None) -> str | None:
    """``N2.2`` → ``N2``: un registratore conosce solo i gruppi."""
    if not nature:
        return None
    return str(getattr(nature, "value", nature)).split(".")[0].upper()


@dataclass(frozen=True)
class SaleLine:
    """Una riga da battere, a prezzo lordo."""

    description: str
    #: Importo lordo della riga intera, prima del suo sconto.
    amount: Decimal
    vat_rate: Decimal | None = None
    quantity: Decimal = Decimal(1)
    unit_price: Decimal | None = None
    #: Per le righe senza IVA: ``N4`` esente, ``N2.2`` fuori campo, e così via.
    nature: str | None = None
    #: Il reparto, se chi chiama lo sa già. Altrimenti lo dice l'aliquota.
    department: int | None = None
    discount: Decimal = Decimal(0)
    discount_label: str = ""

    def __post_init__(self) -> None:
        def put(name: str, value: Any) -> None:
            object.__setattr__(self, name, value)

        put("amount", _money(self.amount, "Importo della riga"))
        put("discount", _money(self.discount, "Sconto della riga"))
        put("quantity", D(self.quantity))
        put("unit_price", None if self.unit_price is None else D(self.unit_price))
        put("nature", nature_group(self.nature))
        # Chi scrive una natura intende senza IVA, come per i reparti.
        rate = Decimal(0) if self.vat_rate is None and self.nature else self.vat_rate
        put("vat_rate", None if rate is None else D(rate))
        if self.amount <= 0:
            raise ValidationError("Importo della riga: deve essere maggiore di zero")
        if self.quantity <= 0:
            raise ValidationError("Quantità della riga: deve essere maggiore di zero")
        if not 0 <= self.discount <= self.amount:
            raise ValidationError("Sconto della riga: deve stare fra zero e l'importo")

    @classmethod
    def of(cls, description: str, unit_price: Any, quantity: Any = 1, **more: Any) -> SaleLine:
        """Una riga dal prezzo di uno e dalla quantità."""
        price, pieces = D(unit_price), D(quantity)
        return cls(description, q2(price * pieces), quantity=pieces, unit_price=price, **more)

    @property
    def net(self) -> Decimal:
        """Quanto si paga per la riga, tolto il suo sconto."""
        return self.amount - self.discount

    @property
    def taxed_as(self) -> str:
        """L'aliquota o la natura, come la distingue un registratore: ``22``, ``N4``.

        Una riga che indica solo il reparto vale per il suo reparto.
        """
        if self.vat_rate is None:
            return f"reparto {self.department}"
        return f"{self.vat_rate.normalize():f}" if self.vat_rate else self.nature or "0"

    def pieces(self) -> tuple[Decimal, Decimal] | None:
        """Quantità e prezzo di uno, quando moltiplicati danno l'importo al centesimo.

        Un registratore moltiplica da sé, e arrotonda per conto suo: se il conto non torna
        esatto si batte un pezzo solo all'importo della riga, e il totale resta quello del
        gestionale.
        """
        price = self.unit_price if self.unit_price is not None else self.amount / self.quantity
        whole = price == price.quantize(_CENT, rounding=ROUND_DOWN)
        thousandths = self.quantity == self.quantity.quantize(Decimal("0.001"), rounding=ROUND_DOWN)
        if whole and thousandths and price * self.quantity == self.amount and self.quantity < 10000:
            return self.quantity, q2(price)
        return None

    def quantity_text(self) -> str:
        """``3 x 2,50``, o vuoto per un pezzo solo."""
        if self.quantity == 1:
            return ""
        count = f"{self.quantity.normalize():f} x"
        price = self.unit_price if self.unit_price is not None else self.amount / self.quantity
        if q2(price) == price:                  # un prezzo arrotondato non tornerebbe a chi conta
            count += f" {q2(price)}"
        return count.replace(".", ",")

    def to_dict(self) -> dict[str, Any]:
        return {**_written(self), "quantity": f"{self.quantity:f}",
                "vat_rate": None if self.vat_rate is None else f"{self.vat_rate:f}",
                "unit_price": None if self.unit_price is None else f"{self.unit_price:f}"}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SaleLine:
        read = Fields(data, "riga", root=True)
        return cls(description=read.text("description") or "", amount=read.required_amount("amount"),
                   vat_rate=read.amount("vat_rate"), quantity=read.amount("quantity") or Decimal(1),
                   unit_price=read.amount("unit_price"), nature=read.text("nature"),
                   department=read.whole("department"), discount=read.amount("discount") or Decimal(0),
                   discount_label=read.text("discount_label") or "")


@dataclass(frozen=True)
class Tender:
    """Una parte del pagamento."""

    method: PosPaymentMethod
    amount: Decimal
    #: Quanti buoni pasto valgono in tutto ``amount``. Per gli altri modi non conta.
    count: int = 1
    #: Che cosa scrivere accanto all'importo («Visa», «Satispay»).
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "method", member(PosPaymentMethod, self.method, "Pagamento"))
        object.__setattr__(self, "amount", _money(self.amount, "Importo del pagamento"))
        if self.amount <= 0:
            raise ValidationError("Importo del pagamento: deve essere maggiore di zero")
        if not 1 <= self.count <= 99:
            raise ValidationError("Numero dei buoni: da 1 a 99")

    @property
    def in_cash(self) -> bool:
        return self.method is PosPaymentMethod.CASH

    def vouchers(self) -> list[Decimal]:
        """Il valore di ogni buono: se non si divide in parti uguali, l'ultimo si adegua."""
        each = (self.amount / self.count).quantize(_CENT, rounding=ROUND_DOWN)
        return [*[each] * (self.count - 1), self.amount - each * (self.count - 1)]

    def to_dict(self) -> dict[str, Any]:
        return _written(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Tender:
        read = Fields(data, "pagamento", root=True)
        return cls(method=read.required_choice(PosPaymentMethod, "method"),
                   amount=read.required_amount("amount"), count=read.whole("count") or 1,
                   label=read.text("label") or "")


@dataclass(frozen=True)
class RegisterSale:
    """Una vendita da battere, o gli articoli da rendere."""

    lines: Sequence[SaleLine]
    tenders: Sequence[Tender]
    #: Sconto sul totale: il registratore lo divide da sé fra le aliquote.
    discount: Decimal = Decimal(0)
    discount_label: str = ""
    #: Il codice lotteria del cliente **oppure** il suo codice fiscale (o la partita IVA):
    #: sullo stesso documento la norma ne ammette uno solo.
    lottery_code: str = ""
    customer_tax_id: str = ""
    #: Righe prima degli articoli («Tavolo 12») e in fondo («Grazie e a presto»).
    header: Sequence[str] = ()
    footer: Sequence[str] = ()

    def __post_init__(self) -> None:
        def put(name: str, value: Any) -> None:
            object.__setattr__(self, name, value)

        put("lines", tuple(self.lines))
        put("header", tuple(self.header))
        put("footer", tuple(self.footer))
        put("discount", _money(self.discount, "Sconto sul totale"))
        put("lottery_code", (self.lottery_code or "").strip().upper())
        put("customer_tax_id", _italian_tax_id(self.customer_tax_id))
        # I contanti per ultimi: solo loro danno il resto, e il resto si calcola su ciò
        # che gli altri pagamenti non hanno coperto.
        put("tenders", tuple(sorted(self.tenders, key=lambda one: one.in_cash)))
        if not self.lines:
            raise ValidationError("Vendita: manca almeno una riga")
        if not self.tenders:
            raise ValidationError("Vendita: manca il pagamento")
        if not 0 <= self.discount < self.gross:
            raise ValidationError("Sconto sul totale: deve lasciare qualcosa da pagare")
        if self.total <= 0:
            raise ValidationError("Totale: deve essere maggiore di zero")
        if self.tendered < self.total:
            raise ValidationError("Pagamento: non copre il totale")
        if self.tendered - self.cash > self.total:
            raise ValidationError("Pagamento: solo i contanti possono superare il totale")
        if self.lottery_code and self.customer_tax_id:
            raise ValidationError(
                "Codice lotteria e codice fiscale: sullo stesso documento va uno solo dei due")

    @property
    def gross(self) -> Decimal:
        """Le righe con i loro sconti, prima dello sconto sul totale."""
        return sum((line.net for line in self.lines), Decimal(0))

    @property
    def total(self) -> Decimal:
        return self.gross - self.discount

    @property
    def tendered(self) -> Decimal:
        return sum((one.amount for one in self.tenders), Decimal(0))

    @property
    def cash(self) -> Decimal:
        return sum((one.amount for one in self.tenders if one.in_cash), Decimal(0))

    @property
    def change(self) -> Decimal:
        """Il resto da dare, prima dell'arrotondamento ai cinque centesimi."""
        return self.tendered - self.total

    def problem(self) -> Problem | None:
        """Il codice del cliente che il registratore rifiuterebbe, se ce n'è uno."""
        if self.customer_tax_id and not validate_codice_fiscale(self.customer_tax_id):
            return Problem.TAX_ID_REFUSED
        if self.lottery_code and not validate_lottery_code(self.lottery_code):
            return Problem.LOTTERY_REFUSED
        return None

    def netted(self) -> RegisterSale:
        """La stessa vendita con ogni sconto già dentro gli importi delle righe.

        Serve ai resi e agli annulli: lì le righe sono merce che torna, e uno sconto non
        ha posto. Lo sconto sul totale si divide come fa il registratore: prima fra le
        aliquote, poi fra le righe di ognuna. Diviso riga per riga darebbe a un'aliquota
        qualche centesimo in più di quanto ha incassato, e il reso verrebbe rifiutato.
        """
        if not self.discount and not any(line.discount for line in self.lines):
            return self
        taken: dict[object, dict[int, Decimal]] = {}
        for index, line in enumerate(self.lines):
            taken.setdefault(line.taxed_as, {})[index] = line.net
        gross = {rate: sum(lines.values(), Decimal(0)) for rate, lines in taken.items()}
        off = _shared(self.discount, gross)
        shares: dict[int, Decimal] = {}
        for rate, lines in taken.items():
            shares |= _shared(gross[rate] - off[rate], lines)
        netted = [replace(line, amount=shares[index], discount=Decimal(0), discount_label="",
                          quantity=Decimal(1), unit_price=None,
                          description=f"{line.quantity_text()} {line.description}".strip())
                  for index, line in enumerate(self.lines) if shares[index] > 0]
        return replace(self, lines=netted, discount=Decimal(0), discount_label="")

    def to_dict(self) -> dict[str, Any]:
        return _written(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RegisterSale:
        read = Fields(data, "vendita", root=True)
        return cls(lines=[SaleLine.from_dict(one) for one in data.get("lines") or ()],
                   tenders=[Tender.from_dict(one) for one in data.get("tenders") or ()],
                   discount=read.amount("discount") or Decimal(0),
                   discount_label=read.text("discount_label") or "",
                   lottery_code=read.text("lottery_code") or "",
                   customer_tax_id=read.text("customer_tax_id") or "",
                   header=read.texts("header"), footer=read.texts("footer"))


def _shared(amount: Decimal, among: Mapping[Any, Decimal]) -> dict[Any, Decimal]:
    """``amount`` diviso in proporzione, al centesimo: ciò che avanza va alla parte più grande."""
    whole = sum(among.values(), Decimal(0))
    if not whole:
        return dict.fromkeys(among, Decimal(0))
    parts = {key: (amount * part / whole).quantize(_CENT, rounding=ROUND_DOWN) for key, part in among.items()}
    parts[max(among, key=lambda key: among[key])] += amount - sum(parts.values(), Decimal(0))
    return parts


def _italian_tax_id(value: str) -> str:
    """Il codice fiscale o la partita IVA, senza spazi e senza ``IT``.

    ``IT`` si toglie solo davanti a undici cifre: un cognome può cominciare così.
    """
    cleaned = re.sub("[^0-9A-Z]", "", ascii_code(value or "").upper())
    return cleaned[2:] if re.fullmatch(r"IT\d{11}", cleaned) else cleaned


@dataclass(frozen=True)
class OriginalReceipt:
    """Lo scontrino di vendita da annullare o da rendere, come sta scritto sulla carta."""

    closure: int
    number: int
    date: dt.date
    #: La matricola stampata in fondo. Vuota: il registratore su cui si opera.
    serial: str = ""
    #: Serve solo se lo scontrino è di un altro registratore e partecipava alla lotteria.
    lottery_code: str = ""

    def __post_init__(self) -> None:
        if not 1 <= self.closure <= 9999 or not 1 <= self.number <= 9999:
            raise ValidationError("Numero dello scontrino: quattro cifre, un trattino, quattro cifre")
        object.__setattr__(self, "serial", "".join(self.serial.split()).upper())

    @classmethod
    def read(cls, reference: str, day: dt.date, serial: str = "", **more: Any) -> OriginalReceipt:
        """Dal numero come lo si legge sullo scontrino: ``0042-0007``."""
        found = _REFERENCE.fullmatch(reference)
        if found is None:
            raise ValidationError("Numero dello scontrino: quattro cifre, un trattino, quattro cifre")
        return cls(int(found[1]), int(found[2]), day, serial, **more)

    @property
    def reference(self) -> str:
        return f"{self.closure:04d}-{self.number:04d}"

    def to_dict(self) -> dict[str, Any]:
        return _written(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OriginalReceipt:
        reader = Fields(data, "scontrino", root=True)
        return cls(closure=reader.whole("closure") or 0, number=reader.whole("number") or 0,
                   date=reader.required_day("date"), serial=reader.text("serial") or "",
                   lottery_code=reader.text("lottery_code") or "")


def _programmed(one: RegisterDepartment) -> RegisterDepartment:
    """Un reparto come lo indica chi configura. Chi scrive una natura intende senza IVA."""
    if not 1 <= one.index <= 99:
        raise ValidationError("Reparto: da 1 a 99")
    nature = nature_group(one.nature)
    if nature is None:
        return one
    if nature not in _NATURES:
        raise ValidationError("Natura del reparto: da N1 a N7")
    if one.rate:
        raise ValidationError("Reparto: una natura va con l'IVA a zero")
    return replace(one, rate=Decimal(0), nature=nature)


@dataclass(frozen=True)
class RegisterSettings:
    """Com'è fatto *quel* registratore: ciò che il gestionale deve sapere di lui.

    Reparti e forme di pagamento li programma il tecnico, e due apparecchi dello stesso
    modello possono averli diversi. Per Epson, se non si indicano, valgono quelli di
    fabbrica; per RCH e Custom i reparti vanno indicati.
    """

    maker: Maker
    departments: Sequence[RegisterDepartment] = ()
    #: Il pagamento dell'apparecchio per ogni nostro modo: ``"4"`` per RCH e Custom (la
    #: riga della loro tabella), ``"2/1"`` per Epson (tipo e indice).
    payments: Mapping[PosPaymentMethod, str] = field(default_factory=dict)
    #: La matricola attesa. Se all'indirizzo risponde un altro apparecchio, non si stampa.
    serial: str = ""
    operator: int = 1
    #: Utente e password delle pagine web dell'apparecchio, se le chiede.
    user: str = ""
    password: str = field(default="", repr=False)
    #: La password per le funzioni protette (Epson: ristampa e giornale).
    journal_password: str = field(default="", repr=False)
    #: Caratteri di una descrizione, se l'apparecchio ne stampa meno del solito.
    description_length: int = 0
    #: Si sta provando con l'apparecchio in modalità di prova. Senza dirlo, un registratore
    #: in prova viene rifiutato; dicendolo, viene rifiutato uno in servizio.
    training: bool = False

    def __post_init__(self) -> None:
        def put(name: str, value: Any) -> None:
            object.__setattr__(self, name, value)

        put("maker", member(Maker, self.maker, "Marca del registratore"))
        put("departments", tuple(
            _programmed(one if isinstance(one, RegisterDepartment) else RegisterDepartment.from_dict(one))
            for one in self.departments))
        put("payments", {member(PosPaymentMethod, key, "Pagamento"): str(value).strip()
                         for key, value in dict(self.payments).items() if str(value or "").strip()})
        put("serial", "".join((self.serial or "").split()).upper())
        if not 1 <= self.operator <= 12:
            raise ValidationError("Operatore: da 1 a 12")
    def department_for(self, vat_rate: Any, nature: str | None = None) -> RegisterDepartment | None:
        """Il reparto che batterebbe una riga con questa aliquota, o ``None`` se manca.

        Senza IVA conta la natura: esente e fuori campo stanno in reparti diversi, e uno non
        vale per l'altro. Un reparto che chiude lo scontrino da solo non si usa.
        """
        rate = _money(vat_rate, "Aliquota")
        same = [one for one in self.departments if one.rate == rate]
        if not rate:
            nature = nature_group(nature)
            exact = [one for one in same if one.nature and one.nature == nature]
            generic = [one for one in same if not one.nature]
            same = exact or generic or (same if nature is None and len(same) == 1 else [])
        return next((one for one in same if not one.closes_receipt), None)

    def to_dict(self, *, secrets: bool = False) -> dict[str, Any]:
        """Per un database. Le password si scrivono solo se lo si chiede."""
        written = {**_written(self),
                   "payments": {key.value: value for key, value in self.payments.items()}}
        if not secrets:
            del written["password"], written["journal_password"]
        return written

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RegisterSettings:
        read = Fields(data, "registratore", root=True)
        return cls(maker=read.required_choice(Maker, "maker"),
                   departments=[RegisterDepartment.from_dict(one) for one in data.get("departments") or ()],
                   payments=dict(data.get("payments") or {}), serial=read.text("serial") or "",
                   operator=read.whole("operator") or 1, user=read.text("user") or "",
                   password=read.text("password") or "",
                   journal_password=read.text("journal_password") or "",
                   description_length=read.whole("description_length") or 0,
                   training=read.flag("training"))
