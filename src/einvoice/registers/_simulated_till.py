"""La memoria di un registratore che non esiste: giornata, giornale, cassetto, carta.

È uguale per ogni marca. Le tre lingue (:mod:`._simulated_epson`, :mod:`._simulated_rch`,
:mod:`._simulated_custom`) leggono i comandi ognuna a modo suo, li eseguono qui, e
traducono un :class:`Refusal` nel codice d'errore del loro costruttore.

Gli importi sono centesimi interi, come dentro un registratore vero.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

__all__ = ["Refusal", "Slip", "Till"]

#: Quanti documenti ricorda. Un apparecchio vero ne tiene per anni; questo finisce in un database.
JOURNAL = 400


class Refusal(Exception):
    """L'apparecchio dice di no. ``reason`` è una parola che ogni marca traduce nel suo codice."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class Slip:
    """Un documento, aperto o già nel giornale."""

    kind: str = "sale"                          # sale | refund | void
    #: Descrizione, centesimi e IVA («22», «N4») di ogni riga. Gli sconti sono righe negative.
    lines: list[tuple[str, int, str]] = field(default_factory=list)
    #: Nome, centesimi e se sono contanti.
    payments: list[tuple[str, int, bool]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    closure: int = 0
    number: int = 0
    #: Data e ora, come le segna l'apparecchio.
    at: str = ""
    lottery: str = ""
    tax_id: str = ""
    #: Per un annullo o un reso: chiusura, numero, data e matricola dello scontrino di origine.
    reference: tuple[int, int, str, str] | None = None
    #: Per una vendita: quanto se n'è già reso, IVA per IVA, e se è stata annullata.
    given_back: dict[str, int] = field(default_factory=dict)
    voided: bool = False

    @property
    def total(self) -> int:
        return sum(cents for _, cents, _ in self.lines)

    @property
    def paid(self) -> int:
        return sum(cents for _, cents, _ in self.payments)

    @property
    def due(self) -> int:
        """Quanto manca. Se è tutto in contanti, il totale si arrotonda ai cinque centesimi."""
        only_cash = all(cash for _, _, cash in self.payments)
        return (rounded(self.total) if only_cash else self.total) - self.paid

    def by_vat(self) -> dict[str, int]:
        found: dict[str, int] = {}
        for _, cents, vat in self.lines:
            found[vat] = found.get(vat, 0) + cents
        return found

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Slip:
        kept = dict(data)
        for key in ("lines", "payments"):
            kept[key] = [tuple(one) for one in kept.get(key) or ()]
        if kept.get("reference"):
            kept["reference"] = tuple(kept["reference"])
        return cls(**kept)


def rounded(cents: int) -> int:
    """Ai cinque centesimi più vicini (D.L. 50/2017)."""
    return (cents + 2) // 5 * 5


@dataclass
class Till:
    """Lo stato di un registratore simulato. Tutto si salva in JSON."""

    serial: str
    #: L'IVA di ogni reparto programmato: ``{"1": "22", "10": "N4"}``.
    departments: dict[str, str] = field(default_factory=dict)
    closures: int = 0
    #: Il numero dell'ultimo documento di oggi.
    number: int = 0
    journal: list[Slip] = field(default_factory=list)
    open: Slip | None = None
    #: I totali della giornata, e quanto c'è nel cassetto.
    takings: int = 0
    refunds: int = 0
    voids: int = 0
    cancelled: int = 0
    cash: int = 0
    #: Il giorno del primo documento non ancora chiuso.
    day: str = ""
    in_service: bool = True
    training: bool = False
    paper: str = "ok"                           # ok | low | out
    cover_open: bool = False
    #: Senza Internet le chiusure restano nell'apparecchio.
    offline: bool = False
    files_waiting: int = 0
    #: Un documento annullato a metà consuma il suo numero (Epson), oppure no.
    cancelling_uses_a_number: bool = False
    #: L'ultima cosa uscita di carta, riga per riga.
    printed: list[str] = field(default_factory=list)
    #: Ciò che ricorda soltanto la lingua di una marca: il modo della chiave, un foglio aperto.
    memo: dict[str, Any] = field(default_factory=dict)
    #: L'ora dell'apparecchio: la mette chi lo interroga.
    now: datetime = datetime(2027, 1, 11, 10, 25)

    # ── lo stato ───────────────────────────────────────────────────────

    @property
    def day_open(self) -> bool:
        return self.number > 0

    @property
    def closure_needed(self) -> bool:
        """La giornata di ieri non è stata chiusa: fino alla chiusura non si vende."""
        return self.day_open and bool(self.day) and self.day < self.now.date().isoformat()

    def _can_print(self) -> None:
        if self.cover_open:
            raise Refusal("cover")
        if self.paper == "out":
            raise Refusal("paper")

    # ── un documento ───────────────────────────────────────────────────

    def begin(self, kind: str = "sale", reference: tuple[int, int, str, str] | None = None) -> Slip:
        self._can_print()
        if not self.in_service and not self.training:
            raise Refusal("not_in_service")
        if self.open is not None:
            raise Refusal("document_open")
        if self.closure_needed:
            raise Refusal("closure_needed")
        if reference is not None and (reason := self.refuses(kind, reference)) not in (None, "not_found"):
            raise Refusal(str(reason))
        self.open = Slip(kind, reference=reference)
        return self.open

    def _slip(self) -> Slip:
        if self.open is None:
            raise Refusal("no_document")
        return self.open

    def sell(self, description: str, cents: int, department: int) -> None:
        slip = self._slip()
        if slip.payments:
            raise Refusal("sequence")
        vat = self.departments.get(str(department))
        if vat is None:
            raise Refusal("department")
        if cents <= 0:
            raise Refusal("amount")
        slip.lines.append((description, cents, vat))

    def discount(self, label: str, cents: int) -> None:
        """Sull'ultima riga venduta."""
        slip = self._slip()
        if not slip.lines or slip.payments:
            raise Refusal("sequence")
        if not 0 < cents <= slip.lines[-1][1]:
            raise Refusal("amount")
        slip.lines.append((label, -cents, slip.lines[-1][2]))

    def discount_total(self, label: str, cents: int) -> None:
        """Sul totale: si divide fra le aliquote in proporzione."""
        slip = self._slip()
        if not slip.lines or slip.payments:
            raise Refusal("sequence")
        if not 0 < cents < slip.total:
            raise Refusal("amount")
        total, shares = slip.total, slip.by_vat()
        parts = {vat: cents * amount // total for vat, amount in shares.items()}
        parts[max(shares, key=lambda vat: shares[vat])] += cents - sum(parts.values())
        slip.lines += [(label, -part, vat) for vat, part in parts.items() if part]

    def note(self, text: str) -> None:
        self._slip().notes.append(text)

    def identify(self, *, lottery: str = "", tax_id: str = "") -> None:
        slip = self._slip()
        if lottery and not (len(lottery) == 8 and lottery.isascii() and lottery.isalnum()):
            raise Refusal("lottery")
        if tax_id and not (len(tax_id) in (11, 16) and tax_id.isascii() and tax_id.isalnum()):
            raise Refusal("tax_id")
        slip.lottery, slip.tax_id = lottery, tax_id        # vale l'ultimo dei due

    def pay(self, label: str, cents: int | None, *, cash: bool) -> int:
        """Un pagamento. ``None`` è tutto ciò che resta. Torna il resto da dare."""
        slip = self._slip()
        if slip.total <= 0 or self.covered:
            raise Refusal("sequence")
        due = slip.due if cash else slip.total - slip.paid      # con una carta di mezzo non si arrotonda
        if cents is not None and cents <= 0:
            raise Refusal("amount")
        given = due if cents is None else cents
        if given > due and not cash:
            raise Refusal("change")
        slip.payments.append((label, min(given, due), cash))
        return max(0, given - due)

    @property
    def covered(self) -> bool:
        return self.open is not None and bool(self.open.payments) and self.open.due <= 0

    def close(self) -> Slip:
        """Emette il documento aperto: prende il numero e muove i totali della giornata."""
        slip = self._slip()
        if not self.covered:
            raise Refusal("payment_short")
        if slip.kind != "sale":
            self._give_back(slip)
        in_cash = sum(cents for _, cents, cash in slip.payments if cash)
        if slip.kind == "sale":
            self.takings += slip.total
        elif slip.kind == "refund":
            self.refunds += slip.total
        else:
            self.voids += slip.total
        self.cash += in_cash if slip.kind == "sale" else -in_cash
        self.number += 1
        self.day = self.day or self.now.date().isoformat()
        slip.closure, slip.number, slip.at = self.closures + 1, self.number, self.now.isoformat()
        self.open = None
        self.journal = [*self.journal, slip][-JOURNAL:]
        self.printed = _receipt(slip, self.serial)
        return slip

    def cancel(self) -> None:
        """Annulla il documento aperto, se c'è."""
        if self.open is None:
            return
        self.open = None
        self.cancelled += 1
        if self.cancelling_uses_a_number:
            self.number += 1
            self.day = self.day or self.now.date().isoformat()
        self.printed = ["TRANSAZIONE ANNULLATA", f"{'TOTALE EURO':<32}{'0,00':>10}"]

    # ── annulli e resi ─────────────────────────────────────────────────

    def find(self, reference: tuple[int, int, str, str]) -> Slip | None:
        closure, number, day, serial = reference
        if serial and serial != self.serial:
            return None
        return next((slip for slip in self.journal if (slip.closure, slip.number) == (closure, number)
                     and slip.at[:10] == day), None)

    def refuses(self, kind: str, reference: tuple[int, int, str, str]) -> str | None:
        """Perché uno scontrino non si può annullare o rendere, o ``None``."""
        slip = self.find(reference)
        if slip is None:
            return "not_found"
        if slip.kind != "sale":
            return "not_a_sale"
        if slip.voided:
            return "already_voided"
        left = sum(slip.by_vat().values()) - sum(slip.given_back.values())
        # Dopo un reso, anche parziale, l'annullo dell'intero scontrino non ha più senso.
        if left <= 0 or (kind == "void" and slip.given_back):
            return "already_refunded"
        return None

    def _give_back(self, slip: Slip) -> None:
        assert slip.reference is not None
        original = self.find(slip.reference)
        if original is None:
            return                              # di un altro registratore: qui non si può controllare
        if slip.kind == "void":
            if slip.by_vat() != original.by_vat():
                raise Refusal("too_much")
            original.voided = True
            return
        sold, given = original.by_vat(), dict(original.given_back)
        for vat, cents in slip.by_vat().items():
            given[vat] = given.get(vat, 0) + cents
            if given[vat] > sold.get(vat, 0):
                raise Refusal("too_much")
        original.given_back = given

    def void_whole(self, reference: tuple[int, int, str, str]) -> Slip:
        """Annulla uno scontrino di questo apparecchio riscrivendolo da sé."""
        slip = self.begin("void", reference)
        original = self.find(reference)
        if original is None:
            self.open = None
            raise Refusal("not_found")
        slip.lines, slip.payments = list(original.lines), list(original.payments)
        return self.close()

    # ── la giornata ────────────────────────────────────────────────────

    def close_day(self, *, empty: bool = True) -> int:
        """La chiusura giornaliera. Torna il totale chiuso."""
        self._can_print()
        if self.open is not None:
            raise Refusal("document_open")
        if not self.day_open and not empty:
            raise Refusal("nothing_to_close")
        closed = self.takings
        self.closures += 1
        self.number = self.takings = self.refunds = self.voids = self.cancelled = 0
        self.day = ""
        self.files_waiting = self.files_waiting + 1 if self.offline else 0
        self.printed = [f"CHIUSURA GIORNALIERA N. {self.closures:04d}",
                        f"{'CORRISPETTIVI':<32}{_written(closed):>10}"]
        return closed

    def read_day(self) -> None:
        self._can_print()
        if self.open is not None:
            raise Refusal("document_open")
        self.printed = ["LETTURA GIORNALIERA", f"{'CORRISPETTIVI':<32}{_written(self.takings):>10}"]

    def move_cash(self, cents: int) -> None:
        """Versa contanti nel cassetto, o li preleva se ``cents`` è negativo."""
        self._can_print()
        if self.open is not None:
            raise Refusal("document_open")
        if self.cash + cents < 0:
            raise Refusal("cash")
        self.cash += cents
        self.printed = [f"{'VERSAMENTO' if cents > 0 else 'PRELIEVO':<32}{_written(abs(cents)):>10}"]

    def write(self, lines: Iterable[str]) -> None:
        """Un foglio non fiscale."""
        self._can_print()
        if self.open is not None:
            raise Refusal("document_open")
        self.printed = [*lines]

    def copy_last(self) -> Slip:
        """La copia dell'ultimo documento di oggi."""
        self._can_print()
        last = self.last()
        if last is None:
            raise Refusal("not_found")
        self.printed = ["COPIA", *_receipt(last, self.serial)]
        return last

    def last(self) -> Slip | None:
        """L'ultimo documento di oggi."""
        found = self.journal[-1] if self.journal else None
        return found if found is not None and found.closure == self.closures + 1 else None

    # ── salvare ────────────────────────────────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        written = asdict(self)
        del written["now"]
        return written

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Till:
        kept = {**data, "journal": [Slip.from_dict(one) for one in data.get("journal") or ()],
                "open": Slip.from_dict(data["open"]) if data.get("open") else None}
        return cls(**kept)


def _written(cents: int) -> str:
    return f"{cents / 100:.2f}".replace(".", ",")


_TITLES = {"sale": ("DOCUMENTO COMMERCIALE", "di vendita o prestazione"),
           "refund": ("DOCUMENTO COMMERCIALE", "emesso per RESO MERCE"),
           "void": ("DOCUMENTO COMMERCIALE", "emesso per ANNULLAMENTO")}


def _receipt(slip: Slip, serial: str) -> list[str]:
    """Il documento come uscirebbe, su quarantadue colonne."""
    def row(text: str, vat: str, cents: int) -> str:
        return f"{text[:26]:<26}{vat:>6}{_written(cents):>10}"

    lines = ["PROVA - SENZA VALORE FISCALE".center(42).rstrip(),
             *(text.center(42).rstrip() for text in _TITLES[slip.kind])]
    if slip.reference is not None:
        closure, number, day, origin = slip.reference
        lines.append(f"Documento N. {closure:04d}-{number:04d} del {day} {origin}")
    lines += [row(text, f"{vat}%" if vat.isdigit() else vat, cents) for text, cents, vat in slip.lines]
    lines.append(f"{'TOTALE COMPLESSIVO':<32}{_written(slip.total):>10}")
    lines += [f"{label[:32]:<32}{_written(cents):>10}" for label, cents, _ in slip.payments]
    if slip.lottery:
        lines.append(f"Codice lotteria: {slip.lottery}")
    if slip.tax_id:
        lines.append(f"C.F./P.IVA cliente: {slip.tax_id}")
    lines += slip.notes
    moment = slip.at.replace("T", " ")[:16]
    return [*lines, moment, f"DOCUMENTO N. {slip.closure:04d}-{slip.number:04d}", f"RT {serial}"]
