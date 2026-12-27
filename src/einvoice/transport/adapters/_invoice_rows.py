"""Ciò che più di una rete chiede di una fattura e che il modello non dice da solo: l'imposta di una riga, i
documenti che la riguardano, la riga dell'ordine a cui risponde, ciò che si può dire soltanto a parole.

* La somma delle imposte delle righe è quella del riepilogo, al centesimo.
* Un documento citato vale per tutta la fattura, o per le righe di ``line_numbers``.
* Il numero della riga **dell'ordine** si scrive nei ``ManagementData`` della riga: il modello non ha un campo suo.
* Le parole per chi legge sono in inglese.
"""
from __future__ import annotations

import re
from collections.abc import Container
from datetime import date
from decimal import Decimal

from ...enums import PaymentMeans, VatNature
from ...models import BankAccount, DocumentReference, Invoice, LineItem, Payment
from ...money import D, fmt2, q2

__all__ = ["account_number", "cited", "common_period", "is_iban", "line_taxes", "order_line", "payment_note",
           "pays_everything", "pointed", "stamp_note", "unsaid"]

_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{10,30}")
#: Come si paga (UNCL 4461). Il bonifico è il modo consueto e non si dice.
_MEANS = {"10": "in cash", "20": "by cheque", "42": "payment to bank account", "48": "by card",
          "49": "by direct debit", "59": "by SEPA direct debit", "60": "by promissory note",
          "68": "by online payment service", "97": "by other means"}


# ── righe ──────────────────────────────────────────────────────────────────


def _taxed(taxable: Decimal, line: LineItem) -> Decimal:
    return q2(taxable * D(f"{line.vat_rate:.2f}") / Decimal("100"))


def line_taxes(invoice: Invoice) -> list[Decimal]:
    """L'imposta di ogni riga: la differenza fra due totali progressivi della sua aliquota, così la somma è
    quella del riepilogo."""
    so_far: dict[tuple[str, VatNature | None], Decimal] = {}
    taxes = []
    for line in invoice.lines:
        rate = (f"{line.vat_rate:.2f}", line.nature)
        before = so_far.get(rate, Decimal("0"))
        so_far[rate] = before + line.total
        taxes.append(_taxed(so_far[rate], line) - _taxed(before, line))
    return taxes


def order_line(line: LineItem, wanted: str, otherwise: int | None = None) -> int | None:
    """Il numero della riga dell'ordine, nel ``ManagementData`` di nome ``wanted``: ``None`` se non è un numero
    intero, ``otherwise`` se quel dato non c'è."""
    for data in line.management_data:
        if data.kind.strip().casefold() == wanted.casefold():
            value = (data.text or "").strip() or ("" if data.number is None else f"{data.number.normalize():f}")
            return int(value) if value.isascii() and value.isdigit() and int(value) else None
    return otherwise


def common_period(invoice: Invoice) -> tuple[date, date] | None:
    """Il periodo, se è lo stesso per tutte le righe e ha un inizio e una fine."""
    periods = {(line.period_start, line.period_end) for line in invoice.lines}
    start, end = periods.pop() if len(periods) == 1 else (None, None)
    return (start, end) if start and end else None


# ── documenti citati ───────────────────────────────────────────────────────


def cited(invoice: Invoice, kind: str, number: int = 0) -> list[DocumentReference]:
    """I documenti di un tipo che la fattura cita, o quelli che cita una riga. Un documento ripetuto è uno."""
    found: dict[str, DocumentReference] = {}
    for reference in invoice.references:
        lines = reference.line_numbers
        if reference.kind == kind and (not number or not lines or number in lines):
            found.setdefault(reference.doc_id.strip(), reference)
    return list(found.values())


def pointed(label: str, reference: DocumentReference) -> str:
    """Un documento citato, a parole."""
    day = f" of {reference.date.isoformat()}" if reference.date else ""
    numbers = ", ".join(map(str, reference.line_numbers))
    lines = f" (line{'s' if len(reference.line_numbers) > 1 else ''} {numbers})" if numbers else ""
    return f"{label}: {reference.doc_id}{day}{lines}"


# ── pagamenti ──────────────────────────────────────────────────────────────


def account_number(account: BankAccount) -> str:
    """Il numero del conto, senza spazi."""
    return "".join(account.iban.split()).upper()


def is_iban(number: str) -> bool:
    """Il numero ha la forma di un IBAN. La cifra di controllo non è guardata."""
    return _IBAN.fullmatch(number) is not None


def pays_everything(invoice: Invoice, payment: Payment) -> bool:
    """Il pagamento è uno solo e vale tutto il dovuto."""
    return len(invoice.payments) == 1 and (payment.amount is None or q2(payment.amount) == invoice.total_payable())


def payment_note(label: str, payment: Payment, currency: str, written: Container[str] = ()) -> str:
    """Ciò che un pagamento dice, a parole. ``written`` è ciò che ha già un campo: ``amount``, ``due``,
    ``means``, ``account``, ``bic``, ``holder``, ``bank``."""
    means, account = payment.means, payment.account
    facts = {
        "advance": "advance" if payment.condition == "TP03" else "",
        "amount": f"{fmt2(payment.amount)} {currency}" if payment.amount is not None else "",
        "due": f"due {payment.due_date.isoformat()}" if payment.due_date is not None else "",
        "means": "" if means in (None, PaymentMeans.BANK_TRANSFER) else _MEANS.get(means.uncl4461, "by other means"),
    }
    if account is not None:
        facts |= {name: f"{what} {value}" if value else "" for name, what, value in (
            ("account", "account", account_number(account)), ("bic", "BIC", account.bic),
            ("holder", "holder", account.holder), ("bank", "bank", account.bank_name))}
    said = ", ".join(words for name, words in facts.items() if words and name not in written)
    return f"{label}: {said}" if said else ""


# ── il resto ───────────────────────────────────────────────────────────────


def unsaid(invoice: Invoice) -> list[tuple[str, bool]]:
    """Ciò che cambia quanto si deve, o chi lo deve, e che una fattura di rete non ha come dire. Vero se la
    fattura ce l'ha."""
    return [
        ("ritenute", bool(invoice.withholdings)),
        ("arrotondamento", bool(invoice.rounding)),
        ("scissione dei pagamenti o IVA a esigibilità differita", invoice.resolved_exigibility() != "I"),
        ("dati di trasporto", invoice.transport is not None),
        ("articolo 73", invoice.art73),
    ]


def stamp_note(invoice: Invoice) -> str:
    """Il bollo, che è sempre in euro, dove la rete non ha un campo per dirlo."""
    duty = invoice.stamp_duty
    return f"Stamp duty of {fmt2(duty)} EUR: paid by the issuer, not charged here" if duty else ""
