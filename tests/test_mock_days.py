"""Il giorno in cui una rete riceve: quello italiano, su qualunque server."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from einvoice import get_renderer
from einvoice.mock import MockClock, MockEnvironment
from einvoice.mock.days import fiscal_day
from test_mock_environment import _it


@pytest.mark.parametrize(("moment", "day"), [
    # D'inverno l'Italia è un'ora avanti a UTC.
    (datetime(2026, 12, 26, 22, 59, 59, tzinfo=UTC), date(2026, 12, 26)),
    (datetime(2026, 12, 26, 23, 0, tzinfo=UTC), date(2026, 12, 27)),
    # D'estate due.
    (datetime(2026, 7, 1, 21, 59, 59, tzinfo=UTC), date(2026, 7, 1)),
    (datetime(2026, 7, 1, 22, 0, tzinfo=UTC), date(2026, 7, 2)),
    # Il giorno in cui si cambia l'ora: il 29 marzo e il 25 ottobre 2026.
    (datetime(2026, 3, 28, 22, 30, tzinfo=UTC), date(2026, 3, 28)),
    (datetime(2026, 3, 29, 22, 30, tzinfo=UTC), date(2026, 3, 30)),
    (datetime(2026, 10, 24, 22, 30, tzinfo=UTC), date(2026, 10, 25)),
    (datetime(2026, 10, 25, 22, 30, tzinfo=UTC), date(2026, 10, 25)),
    # Un istante scritto in un altro fuso è lo stesso istante.
    (datetime(2026, 12, 26, 18, 30, tzinfo=timezone(timedelta(hours=-5))), date(2026, 12, 27)),
])
def test_the_day_is_the_one_on_the_italian_calendar(moment, day):
    assert fiscal_day(moment) == day


@pytest.mark.parametrize(("now", "today"), [
    (datetime(2026, 12, 26, 23, 30, tzinfo=UTC), date(2026, 12, 27)),
    (datetime(2026, 7, 1, 22, 30, tzinfo=UTC), date(2026, 7, 2)),
])
def test_an_invoice_of_today_sent_after_midnight_is_not_in_the_future(now, today):
    """Un ristorante chiude la cassa a mezzanotte e mezza: su un server in UTC è ancora ieri."""
    env = MockEnvironment(clock=MockClock(now), step=timedelta(0))
    renderer = get_renderer("fatturapa")

    assert env.check(renderer.render(_it(date=today))) == []
    tomorrow = env.check(renderer.render(_it(date=today + timedelta(days=1))))
    assert [finding.code for finding in tomorrow] == ["00403"]
    assert env.submit(renderer.render(_it(date=today))).scenario == "delivered"


def test_the_availability_date_of_a_receipt_is_an_italian_day():
    env = MockEnvironment(clock=MockClock(datetime(2026, 12, 26, 23, 30, tzinfo=UTC)),
                          step=timedelta(0), scenario="not_delivered")
    sent = env.submit(get_renderer("fatturapa").render(_it()), _it())
    receipt = next(a for a in env.receipts(sent.provider_id) if a.kind == "MC")
    assert b"<DataMessaADisposizione>2026-12-27</DataMessaADisposizione>" in receipt.content
