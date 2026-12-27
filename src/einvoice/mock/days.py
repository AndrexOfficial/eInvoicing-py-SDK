"""Il giorno di calendario delle reti fiscali.

SdI, KSeF e l'AEAT confrontano la data di una fattura col giorno in cui arriva,
sul calendario di Roma, Varsavia e Madrid, che è lo stesso. Un server sta in
UTC: fino all'una di notte (le due d'estate) per lui è ancora ieri, e una
fattura emessa oggi sembrerebbe datata domani.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from .._clock import italian_time

__all__ = ["fiscal_day"]

_HOUR = timedelta(hours=1)


def fiscal_day(moment: datetime) -> date:
    """Il giorno in cui ``moment`` cade in Italia, Polonia e Spagna."""
    winter = moment.astimezone(UTC).replace(tzinfo=None) + _HOUR
    summer = italian_time(winter).utcoffset() == 2 * _HOUR
    return (winter + _HOUR if summer else winter).date()
