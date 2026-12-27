"""Decimal money helpers shared across the module.

Every amount in the package goes through :func:`D`, which makes it the one
place to enforce what "an amount" means here: a finite decimal. Nothing else
has to re-check.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, getcontext

from ._messages import shown
from .errors import EInvoiceError, ValidationError

CENTS = Decimal("0.01")
MICRO = Decimal("0.000001")

#: The digits the arithmetic of the package counts on: the default of ``decimal``.
_PRECISION = 28

#: No amount reaches 10^15, and none starts a hundred places after the point.
#: ``1E+999999999`` fits in twelve characters of a received file, and written out
#: as a quantity it is a text of a gigabyte.
_MAX_EXPONENT, _MIN_EXPONENT = 15, -100


def D(value) -> Decimal:
    """Coerce to :class:`Decimal`, rejecting anything that is not a real amount.

    ``NaN`` and the infinities are valid Decimals and arithmetically contagious:
    one of them in a line price used to pass ``validate()`` untouched and then
    surface either as a document total of ``NaN`` or as an ``InvalidOperation``
    from deep inside XML generation. Both are worse than refusing the value at
    the point it enters — which is here, because this is the funnel.
    """
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValidationError(f"Importo non valido: {shown(value)}") from exc
    if not result.is_finite():
        raise ValidationError(
            f"Importo non finito: {shown(value)}. Gli importi devono essere numeri reali."
        )
    if not _MIN_EXPONENT < result.adjusted() < _MAX_EXPONENT:
        raise ValidationError(f"Importo fuori scala: {shown(value)}")
    return result


def _rounded(value, step: Decimal) -> Decimal:
    """``value`` rounded half up to ``step``.

    The products and the sums that come here were made with the precision of the
    thread, which belongs to the host: with ``getcontext().prec = 6``, the example
    of the Python tutorial, 3 pieces at 12,345.67 are 37,037.00 and not 37,037.01.
    Every total passes through here, so this is where it is refused.
    """
    if (precision := getcontext().prec) < _PRECISION:
        raise EInvoiceError(
            f"Il contesto decimal di questo thread ha {precision} cifre e gli importi ne "
            f"vogliono almeno {_PRECISION}: racchiudere i propri calcoli in "
            "decimal.localcontext() invece di cambiare getcontext().prec")
    return D(value).quantize(step, rounding=ROUND_HALF_UP)


def q2(value) -> Decimal:
    return _rounded(value, CENTS)


def q6(value) -> Decimal:
    return _rounded(value, MICRO)


def fmt2(value) -> str:
    return f"{q2(value):.2f}"


def fmt6(value) -> str:
    return f"{q6(value):.6f}"


def fmt_rate(value) -> str:
    return f"{q2(value):.2f}"


def fmt_price(value) -> str:
    """A unit price with the precision it actually carries: 2 decimals minimum,
    up to 6 when the number needs them.

    Formatting a unit price with :func:`fmt2` looks harmless and is not. A price
    of ``0.123456`` becomes ``0.12``, and the line total — computed from the
    full-precision value — no longer follows from the quantity and the price
    printed beside it. That is an internally inconsistent document: EN 16931
    requires the line net amount to equal quantity x price, and a receiver
    recomputing it gets a different answer. FatturaPA never had the problem
    because it always wrote six decimals.
    """
    quantized = q6(value).normalize()
    exponent = quantized.as_tuple().exponent
    # `D` guarantees a finite value, so the exponent is an int rather than one
    # of the NaN/Infinity markers the type allows.
    decimals = -int(exponent)
    return f"{quantized:.{max(2, min(decimals, 6))}f}"


def fmt_quantity(value, minimum: int = 2) -> str:
    """A quantity with every decimal it carries, and at least ``minimum``.

    A quantity is not money: nothing rounds it. UBL wrote it with two decimals
    and CII with four, so 2.353 kg became 2.35 next to a line amount computed
    on 2.353, a document whose line no longer equals quantity x price
    (EN 16931 BR-CO-10 and Peppol R120 check exactly that) and that a reader
    re-totals to a different amount. Quantities in kilograms, litres and
    fractions of an hour carry three decimals as a matter of course.
    """
    exact = D(value)
    exponent = exact.normalize().as_tuple().exponent
    decimals = max(minimum, -int(exponent)) if isinstance(exponent, int) else minimum
    return f"{exact:.{decimals}f}"

