"""Evening series must keep their local weekday and fortnight.

Odoo core reads a series' start in UTC in two places. From 7 PM Eastern (8 PM in
summer) the UTC date is already tomorrow, so a Friday-evening series synced from
Google landed on Saturday, then Sunday after the next sync, and an
every-other-week one on the wrong fortnight.

Odoo-runtime TransactionCase. Series are built the way ``google_calendar`` builds
them (base event + raw RRULE), without depending on that module.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from odoo.tests.common import TransactionCase, tagged

_UTC = ZoneInfo("UTC")
_EASTERN = "America/New_York"

_BIWEEKLY_NO_DAY = "RRULE:FREQ=WEEKLY;WKST=SU;INTERVAL=2"
_BIWEEKLY_FRIDAY = "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=FR"


@tagged("grove_calendar", "post_install", "-at_install")
class EveningRecurrenceCase(TransactionCase):
    def _series(self, local_start, rrule, tz=_EASTERN, **event_values):
        """A synced series whose first event starts at naive local *local_start*."""
        start = local_start.replace(tzinfo=ZoneInfo(tz)).astimezone(_UTC).replace(tzinfo=None)
        event = self.env["calendar.event"].create(
            {"name": "Evening Game", "start": start, "stop": start + timedelta(hours=3), **event_values}
        )
        recurrence = self.env["calendar.recurrence"].create(
            {
                "rrule": rrule,
                "event_tz": tz,
                "base_event_id": event.id,
                "calendar_event_ids": [(4, event.id)],
            }
        )
        recurrence._apply_recurrence()
        return recurrence

    def _local_starts(self, recurrence, count, tz=_EASTERN):
        events = recurrence.calendar_event_ids.sorted("start")[:count]
        return [e.start.replace(tzinfo=_UTC).astimezone(ZoneInfo(tz)).replace(tzinfo=None) for e in events]

    def _assert_fortnightly(self, recurrence, first, count=8, tz=_EASTERN):
        expected = [first + timedelta(weeks=2 * i) for i in range(count)]
        self.assertEqual(self._local_starts(recurrence, count, tz=tz), expected)

    def test_rule_without_a_day_uses_the_local_weekday(self):
        # 8 PM EDT Friday is 00:00 UTC Saturday; the run also crosses the Nov DST change.
        first = datetime(2026, 8, 21, 20, 0)
        recurrence = self._series(first, _BIWEEKLY_NO_DAY)
        self.assertTrue(recurrence.fri)
        self.assertFalse(recurrence.sat)
        self._assert_fortnightly(recurrence, first)

    def test_first_event_stays_in_the_series(self):
        # Core detached it, and google_calendar then pushed it back as a duplicate.
        recurrence = self._series(datetime(2026, 8, 21, 20, 0), _BIWEEKLY_NO_DAY)
        self.assertIn(recurrence.base_event_id, recurrence.calendar_event_ids)

    def test_named_day_keeps_the_fortnight(self):
        first = datetime(2026, 12, 25, 20, 0)
        self._assert_fortnightly(self._series(first, _BIWEEKLY_FRIDAY), first)

    def test_resync_does_not_drift(self):
        first = datetime(2026, 8, 21, 20, 0)
        recurrence = self._series(first, _BIWEEKLY_NO_DAY)
        for _sync in range(2):
            recurrence.write({"rrule": _BIWEEKLY_NO_DAY})
            recurrence._apply_recurrence()
        self._assert_fortnightly(recurrence, first)

    def test_several_series_in_one_write_each_use_their_own_start(self):
        friday = self._series(datetime(2026, 8, 21, 20, 0), _BIWEEKLY_NO_DAY)
        tuesday = self._series(datetime(2026, 8, 25, 20, 0), _BIWEEKLY_NO_DAY)
        (friday | tuesday).write({"rrule": _BIWEEKLY_NO_DAY})
        self.assertEqual((friday.fri, friday.tue), (True, False))
        self.assertEqual((tuesday.fri, tuesday.tue), (False, True))

    def test_monthly_by_date_uses_the_local_day(self):
        recurrence = self._series(datetime(2026, 9, 10, 20, 0), "RRULE:FREQ=MONTHLY;COUNT=3")
        self.assertEqual(
            self._local_starts(recurrence, 3),
            [datetime(2026, 9, 10, 20, 0), datetime(2026, 10, 10, 20, 0), datetime(2026, 11, 10, 20, 0)],
        )

    def test_until_rule_keeps_the_fortnight(self):
        # The shape of the Wednesday 7 PM class Odoo had on Dec 9 instead of Dec 16.
        first = datetime(2026, 12, 2, 19, 0)
        recurrence = self._series(first, "RRULE:FREQ=WEEKLY;WKST=SU;UNTIL=20261217T045959Z;INTERVAL=2;BYDAY=WE")
        self.assertEqual(self._local_starts(recurrence, 5), [first, datetime(2026, 12, 16, 19, 0)])

    def test_morning_east_of_utc_keeps_the_local_weekday(self):
        # The mirror case: 8 AM Friday in Sydney is still Thursday in UTC.
        first = datetime(2026, 8, 21, 8, 0)
        recurrence = self._series(first, _BIWEEKLY_NO_DAY, tz="Australia/Sydney")
        self.assertTrue(recurrence.fri)
        self._assert_fortnightly(recurrence, first, tz="Australia/Sydney")

    def test_daytime_series_is_unchanged(self):
        first = datetime(2026, 9, 15, 18, 0)
        recurrence = self._series(first, _BIWEEKLY_NO_DAY)
        self.assertTrue(recurrence.tue)
        self._assert_fortnightly(recurrence, first)

    def test_all_day_series_is_unchanged(self):
        event = self.env["calendar.event"].create(
            {"name": "Market Day", "allday": True, "start_date": "2026-08-21", "stop_date": "2026-08-21"}
        )
        recurrence = self.env["calendar.recurrence"].create(
            {
                "rrule": _BIWEEKLY_NO_DAY,
                "event_tz": _EASTERN,
                "base_event_id": event.id,
                "calendar_event_ids": [(4, event.id)],
            }
        )
        recurrence._apply_recurrence()
        dates = [str(e.start_date) for e in recurrence.calendar_event_ids.sorted("start")[:3]]
        self.assertEqual(dates, ["2026-08-21", "2026-09-04", "2026-09-18"])
