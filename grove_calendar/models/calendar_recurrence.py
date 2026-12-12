"""`calendar.recurrence` additions for the Grove Discord integration (GOL-3830).

A recurring Gmail meeting becomes one Discord event per *series*, never one per
occurrence (ruled 2026-11-08), so the Discord bookkeeping for a series lives on
``calendar.recurrence`` rather than on each expanded ``calendar.event`` row. The
fields mirror those on ``calendar.event``; they stay empty in phase B (the weekly
digest) and are filled by the native-events sync in phase D (Train #6).

It also corrects how core reads a series' start. Core takes the weekday and the
week from the UTC start, so a series whose UTC date differs from its local one
(from 7 PM Eastern in winter, 8 PM in summer) landed on the wrong weekday or the
wrong fortnight. ``_rrule_parse`` and ``_get_start_of_period`` are wrapped to read
the start in the series' own timezone.
"""

import os
from datetime import datetime

import pytz
from odoo import api, fields, models


class CalendarRecurrence(models.Model):
    _inherit = "calendar.recurrence"

    discord_event_id = fields.Char(
        string="Discord Event ID",
        index=True,
        readonly=True,
        copy=False,
        help=(
            "Snowflake of the Discord scheduled event for this series. Empty "
            "until the native-events sync (phase D) creates one."
        ),
    )
    discord_payload_hash = fields.Char(
        string="Discord Payload Hash",
        readonly=True,
        copy=False,
        help=(
            "SHA-256 of the last payload pushed to Discord for this series, "
            "compared instead of write_date. Filled by the native-events sync (phase D)."
        ),
    )
    discord_url = fields.Char(
        string="Discord Event URL",
        compute="_compute_discord_url",
        help="Link to the Discord scheduled event for this series, when one exists.",
    )
    discord_alerted_exceptions = fields.Char(
        string="Discord Alerted Exceptions",
        readonly=True,
        copy=False,
        help=(
            "JSON list of ISO dates of this series' original occurrences already "
            "announced as skipped/moved in the events channel (phase D, spec D.7). "
            "The dedupe for one-alert-per-exception; past dates are pruned each run."
        ),
    )
    discord_fallback_warned = fields.Char(
        string="Discord Fallback Warned On",
        readonly=True,
        copy=False,
        help=(
            "ISO date of the ops warning that this series repeats in a way "
            "Discord cannot express (phase D, spec D.3). Dedupes the warning to "
            "once per series."
        ),
    )

    @api.depends("discord_event_id")
    def _compute_discord_url(self):
        # DISCORD_GUILD_ID is a phase-D env var; until it (and an event id) exist
        # the URL is empty.
        guild = os.environ.get("DISCORD_GUILD_ID", "")
        for recurrence in self:
            if recurrence.discord_event_id and guild:
                recurrence.discord_url = f"https://discord.com/events/{guild}/{recurrence.discord_event_id}"
            else:
                recurrence.discord_url = False

    def _inverse_rrule(self):
        # Core parses every rule on the whole recordset; go one by one so
        # _rrule_parse knows which series' timezone to use.
        for recurrence in self:
            super(CalendarRecurrence, recurrence)._inverse_rrule()

    def _rrule_parse(self, rule_str, date_start):
        """Parse the rule against the series' local start instead of the UTC one.

        A rule that names no day (Google often omits BYDAY) takes it from the
        start, so the start has to be the local one.
        """
        if len(self) == 1 and self._is_timed_start(date_start):
            date_start = self._utc_to_local(date_start)
        return super()._rrule_parse(rule_str, date_start)

    def _get_start_of_period(self, dt):
        """Find the start of the local week (or month), not of the UTC one.

        Callers pass a UTC start and convert the result to local time themselves,
        so the local answer goes back to them in UTC.
        """
        if not self._is_timed_start(dt):
            return super()._get_start_of_period(dt)
        local_start = super()._get_start_of_period(self._utc_to_local(dt))
        return self._get_timezone().localize(local_start).astimezone(pytz.utc).replace(tzinfo=None)

    def _is_timed_start(self, dt):
        """Whether *dt* is a naive UTC start of a timed series (all-day starts have no timezone)."""
        return isinstance(dt, datetime) and not dt.tzinfo and not self._is_allday()

    def _utc_to_local(self, dt):
        return pytz.utc.localize(dt).astimezone(self._get_timezone()).replace(tzinfo=None)

    def unlink(self):
        """Delete the series' Discord event at once, so a removed series does not
        linger for up to 15 minutes before the sweep (spec D.6 step 5)."""
        discord = self.env["grove.calendar.discord"]
        for recurrence in self:
            if recurrence.discord_event_id:
                discord._delete_discord_event(recurrence.discord_event_id)
        # A split series keeps one Discord event per weekday on slot rows; the DB
        # cascade would drop them without their unlink hook, so remove them here.
        self.env["grove.calendar.discord.slot"].sudo().search([("recurrence_id", "in", self.ids)]).unlink()
        return super().unlink()
