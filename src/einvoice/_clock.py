"""L'ora di un messaggio che non dice il fuso.

Le specifiche SdI danno a ``DataOraRicezione`` la precisione «YYYY-MM-DD-HH:MM», senza
fuso (specifiche tecniche SdI 1.8.5 del 20/11/2026, tracciati dei messaggi). Un'ora
senza fuso non si confronta con le altre e, letta da un server che sta in UTC, sposta
di un'ora o due l'istante da cui decorrono i termini: qui diventa ora italiana.

``zoneinfo`` ha bisogno dell'archivio dei fusi, che in un contenitore minimo o su
Windows manca; le regole europee dell'ora legale stanno in tre righe.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import UTC, date, datetime, timedelta, timezone

#: I tre orologi dell'Unione, per ore di differenza da UTC d'inverno: i nomi d'inverno e
#: d'estate.
_CLOCKS = {0: ("WET", "WEST"), 1: ("CET", "CEST"), 2: ("EET", "EEST")}


def _last_sunday(year: int, month: int, hour: int) -> datetime:
    last = datetime(year, month, monthrange(year, month)[1], hour)
    return last - timedelta(days=(last.weekday() + 1) % 7)


def european_time(when: datetime, winter: int) -> datetime:
    """``when`` as it is if it says its zone, otherwise read on the clock of an EU
    country that in winter is ``winter`` hours ahead of UTC (1 in Italy, 2 in Romania).

    The whole Union changes at the same instant, 1:00 UTC of the last Sunday of March
    and of October (direttiva 2000/84/CE). The hour that October repeats is taken as the
    first.
    """
    if when.tzinfo is not None:
        return when
    summer = _last_sunday(when.year, 3, 1 + winter) <= when < _last_sunday(when.year, 10, 2 + winter)
    return when.replace(tzinfo=timezone(timedelta(hours=winter + summer), _CLOCKS[winter][summer]))


def european_clock(when: datetime, winter: int) -> datetime:
    """The instant ``when`` as the clocks of that country show it. ``when`` says its zone."""
    instant = when.astimezone(UTC).replace(tzinfo=None)
    summer = _last_sunday(instant.year, 3, 1) <= instant < _last_sunday(instant.year, 10, 1)
    zone = timezone(timedelta(hours=winter + summer), _CLOCKS[winter][summer])
    return when.astimezone(zone)


def italian_time(when: datetime) -> datetime:
    """``when`` as it is if it says its zone, otherwise read on an Italian clock."""
    return european_time(when, 1)


def start_of(since: date | datetime) -> datetime:
    """The UTC instant from which to look for what arrived «since» a day or a moment.

    A day begins where it begins first in the Union, on the clocks of Helsinki: elsewhere
    the last hours of the evening before come along, and no document of that day is left
    out. A moment without a zone is UTC.
    """
    if not isinstance(since, datetime):
        return european_time(datetime(since.year, since.month, since.day), 2).astimezone(UTC)
    return since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)
