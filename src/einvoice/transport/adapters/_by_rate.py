"""Un importo pagato o incassato, diviso per aliquota IVA.

In Francia lo stato di una fattura incassata porta quanto è stato incassato per ogni aliquota:
con quei numeri l'amministrazione conta l'IVA di chi la deve all'incasso.
"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from ...errors import ValidationError

__all__ = ["divided_by_rate"]


def divided_by_rate(totals: Mapping[Decimal, Decimal], amount: Decimal | None) -> list[tuple[Decimal, Decimal]]:
    """Aliquota e importo, IVA compresa, di ogni parte di ``amount``.

    ``totals`` è il totale della fattura per aliquota, IVA compresa. Senza ``amount`` vale tutta
    la fattura.

    :raises ValidationError: l'importo è solo una parte, e le aliquote sono più d'una: quanto va
        a ciascuna lo sa solo chi paga. O la fattura non ha un riepilogo IVA, o l'importo è zero.
    """
    parts = {rate: total for rate, total in totals.items() if total}
    if not parts:
        raise ValidationError("La fattura non porta un importo per nessuna aliquota, e un incasso si dichiara aliquota "
                              "per aliquota.")
    if amount is None or amount == sum(parts.values()):
        return sorted(parts.items())
    if not amount:
        raise ValidationError("L'importo è zero: non c'è un incasso da dichiarare.")
    if len(parts) == 1:
        return [(next(iter(parts)), amount)]
    raise ValidationError("La fattura ha più aliquote e l'importo ne copre una parte: quanto va a ciascuna non si "
                          "può ricavare. Indicarlo sul portale del fornitore.")
