"""Slack messages of the bot after the switch (WM-130, PROPOSAL.md 4.7 and 4.10).

Five scheduler jobs, one switch per message type in the instance config (`[messages]`, all off by
default) and all of them off while SLACK_BOT_TOKEN is not set:

- After the course (`after_course`): a DM to the Kursleitung of a Termin from Bestätigt on whose
  participants or Herkunft are still missing (`planning.after.gaps`), with the link to the phone
  form. The first goes out on the day itself, 30 minutes after the Termin's end (17:00 for a Termin
  without an end time), from a job that runs every 15 minutes (WM-166); a Termin whose end + 30
  minutes is not before SEND_UNTIL gets none that day. The follow-ups go out at 09:00 one, three and
  seven days after the Termin (local dates); the day-1 DM is the greeting when no same-day DM went
  out. At most one DM per Termin and day, and no more once the form is filled in or the Termin is
  Abgeschlossen. Afterwards Mein Bereich and the hints keep showing the task.
- The day before (`reminder`, daily at 15:00): a DM to each person of the team (lead and support) of
  every Bestätigt Termin of tomorrow: time, place, team. Moving the Termin to another day gives a new
  reminder for the new day.
- Weekly status (`weekly_status`, Monday at 09:00, caught up on a later day of the same week if
  Monday's run was missed): to the team channel (`channel`): the held Termine and participants of
  this calendar year, counted exactly like the key figures on the front page (`metrics.metrics.totals`,
  period "this_year"), and the Termine of this week from today to Sunday (Bestätigt, Geplant
  marked; the lead, then the support, WM-193). One message per week (key `weekly_status:{monday}`).
- Before a Geplant Termin (`confirm_reminder`, daily at 09:00, WM-165): a DM to the Kursleitung of a
  Termin that is still Geplant 7 and 2 days before its earliest date (its own or an alternative's,
  `hints.earliest_option`, the same date the hint "geplant-bald" counts down to): confirm or cancel.
  Moving the Termin to another day gives new DMs for the new day.

At most once: every message gets a key (occasion, Termin, date, person) and a row in
`slack_messages` is written before the request goes out. A row that is `sent`, still `sending` or
`unclear` (the request broke off and may have arrived) is never sent again; only a `failed` row
(Slack answered with an error or HTTP 429/5xx, so nothing was posted) is tried again while its
occasion lasts. A job with failed messages is recorded as failed, so the scheduler retries it an
hour later. A permanent error of one recipient (e.g. `channel_not_found` for a stale Slack ID) is
recorded as `undeliverable` and is final: it neither fails the job nor is tried again.

The occasion is the day of the scheduled slot a run belongs to (09:00 or 15:00), not the day of the
clock, and a run sends only until SEND_UNTIL (21:00) of that day. A retry after that gives up for
the occasion, so nothing goes out at night and a retry after midnight never sends the next day's
messages ahead of their own run. The same-day after-course job (every 15 minutes) has no slot: it
sends only for Termine of the current day and only before SEND_UNTIL; a failed DM is tried again by
its next run.

This module and the people sync (`ingest/instructors.py`) are what remains of the Slack integration;
the one-time transfer from the Slack Lists was removed with WM-161. Logs name counts only, never people,
Slack IDs or message texts.
"""

import datetime as dt
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, selectinload

from metrics import equipment, hints, metrics
from metrics.config import get_settings
from metrics.db import (
    BESTAETIGT,
    DURCHGEFUEHRT,
    GEPLANT,
    AlternativeDate,
    Appointment,
    Course,
    Person,
    SlackMessage,
    get_sessionmaker,
)
from metrics.instance import get_instance
from metrics.planning import after
from metrics.planning.workload import monday_of
from metrics.scheduler import LOCAL, SLACK_AFTERNOON, SLACK_MORNING, Daily

log = logging.getLogger(__name__)

API_URL = "https://slack.com/api/chat.postMessage"

AFTER_COURSE, REMINDER, WEEKLY_STATUS = "after_course", "reminder", "weekly_status"
CONFIRM_REMINDER = "confirm_reminder"
# Days before a Geplant Termin on which its lead is asked to confirm or cancel it (WM-165).
CONFIRM_DAYS = (7, 2)
# Days after the Termin on which the lead gets the 09:00 DM while something is missing (day 2 was
# dropped with WM-166; its keys sent before stay).
AFTER_DAYS = (1, 3, 7)
# The same-day DM (day 0, WM-166): this long after the Termin's end, or at SAME_DAY_UNTIMED for a
# Termin without an end time.
SAME_DAY_DELAY = dt.timedelta(minutes=30)
SAME_DAY_UNTIMED = dt.time(17, 0)
# Stages that get messages about a Termin: from Bestätigt on, never Abgesagt (and Geplant only the
# confirm_reminder).
REMINDED = (BESTAETIGT, DURCHGEFUEHRT)
# The weekly status goes out on Monday; a later day of the same week catches up if Monday's run was
# missed (one message per week, so it never goes out twice).
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")

SENDING, SENT, FAILED, UNCLEAR = "sending", "sent", "failed", "unclear"
UNDELIVERABLE = "undeliverable"
# Slack errors about the recipient that do not go away by trying again.
PERMANENT = frozenset(
    {"channel_not_found", "user_not_found", "account_inactive", "not_in_channel", "is_archived"}
)
# A run (or a retry) sends for its slot until this local time of the slot's day, then gives up.
SEND_UNTIL = dt.time(21, 0)


# --- The Slack client ---------------------------------------------------------------------------


class SlackError(RuntimeError):
    """Slack answered `ok: false`: the message was not posted."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Client(Protocol):
    def post(self, channel: str, text: str) -> str:
        """Post `text` (Slack mrkdwn) to a channel or, with a user ID, as a DM; returns the message ts."""
        ...


@dataclass
class SlackClient:
    """`chat.postMessage` with the bot token (scope `chat:write`)."""

    token: str
    timeout: float = 30

    def post(self, channel: str, text: str) -> str:
        body = json.dumps({"channel": channel, "text": text, "unfurl_links": False}).encode()
        request = urllib.request.Request(
            API_URL,
            data=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            result = json.load(response)
        if not result.get("ok"):
            raise SlackError(str(result.get("error") or "unknown_error"))
        return str(result.get("ts") or "")


def get_client() -> Client | None:
    """The bot, or None while SLACK_BOT_TOKEN is not set (then no message is sent)."""
    token = get_settings().slack_bot_token
    return SlackClient(token) if token else None


# --- Sending at most once -----------------------------------------------------------------------


@dataclass
class Outcome:
    sent: int = 0
    skipped: int = 0  # already sent (or unclear or undeliverable) before
    failed: list[str] = field(default_factory=list)  # Slack error codes
    undeliverable: list[str] = field(default_factory=list)  # permanent Slack error codes

    def summary(self, what: str) -> str:
        text = f"{self.sent} {what} sent, {self.skipped} already sent"
        if self.undeliverable:
            codes = ", ".join(sorted(set(self.undeliverable)))
            text += f", {len(self.undeliverable)} undeliverable ({codes})"
        if self.failed:
            text += f", {len(self.failed)} failed ({', '.join(sorted(set(self.failed)))})"
        return text


class MessagesFailed(RuntimeError):
    """Some messages could not be sent; the scheduler records the run as failed and retries."""


def _finish(
    row_id: int, status: str, now: dt.datetime, ts: str | None = None, error: str | None = None
) -> None:
    with get_sessionmaker()() as session, session.begin():
        row = session.get_one(SlackMessage, row_id)
        row.status, row.ts, row.error = status, ts, error
        if status == SENT:
            row.sent_at = now


def deliver(
    client: Client,
    outcome: Outcome,
    now: dt.datetime,
    *,
    key: str,
    kind: str,
    channel: str,
    text: str,
    appointment_id: int | None = None,
    person_id: int | None = None,
) -> None:
    row_id = claim(key, kind, channel, appointment_id, person_id)
    if row_id is None:
        outcome.skipped += 1
        return
    try:
        ts = client.post(channel, text)
    except SlackError as error:
        if error.code in PERMANENT:  # e.g. a stale Slack ID: final, so it does not fail the job forever
            _finish(row_id, UNDELIVERABLE, now, error=error.code[:200])
            outcome.undeliverable.append(error.code)
        else:
            _finish(row_id, FAILED, now, error=error.code[:200])
            outcome.failed.append(error.code)
        return
    except urllib.error.HTTPError as error:  # Slack answered with an error status: nothing was posted
        code = f"http_{error.code}"
        _finish(row_id, FAILED, now, error=code)
        outcome.failed.append(code)
        return
    except Exception as error:  # timeout, connection reset: it may have been posted
        _finish(row_id, UNCLEAR, now, error=type(error).__name__)
        outcome.failed.append(type(error).__name__)
        return
    _finish(row_id, SENT, now, ts=ts)
    outcome.sent += 1


def claim(key: str, kind: str, channel: str, appointment_id: int | None, person_id: int | None) -> int | None:
    """Record the message as `sending` before it goes out; returns its row, or None when it must not
    be sent: a row with this key exists and is not `failed`."""
    with get_sessionmaker()() as session, session.begin():
        inserted = session.scalar(
            insert(SlackMessage)
            .values(
                kind=kind,
                key=key,
                channel=channel,
                status=SENDING,
                appointment_id=appointment_id,
                person_id=person_id,
            )
            .on_conflict_do_nothing(index_elements=["key"])
            .returning(SlackMessage.id)
        )
        if inserted is not None:
            return inserted
        row = session.scalars(select(SlackMessage).where(SlackMessage.key == key).with_for_update()).one()
        if row.status != FAILED:
            return None
        row.status, row.attempts, row.error, row.channel = SENDING, row.attempts + 1, None, channel
        return row.id


# --- Texts ----------------------------------------------------------------------------------------


def escape(text: str) -> str:
    """Slack mrkdwn treats &, < and > as markup."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(url: str, label: str) -> str:
    return f"<{url}|{escape(label)}>"


def day_label(day: dt.date) -> str:
    return f"{WEEKDAYS[day.weekday()]} {day:%d.%m.}"


def time_label(t: Appointment) -> str:
    if t.start_time and t.end_time:
        return f"{t.start_time:%H:%M}–{t.end_time:%H:%M} Uhr"
    if t.start_time:
        return f"ab {t.start_time:%H:%M} Uhr"
    return "Uhrzeit noch offen"


def title(t: Appointment) -> str:
    return escape(hints.title(t))


def place_label(t: Appointment, with_address: bool = False) -> str:
    place = t.place
    if place is None:
        return "Ort noch offen"
    if with_address and place.address:
        return escape(f"{place.name}, {place.address}")
    return escape(place.name)


def team_label(t: Appointment) -> str:
    names = [f"{t.lead.short_name} (Kursleitung)"] if t.lead else []
    names += [p.short_name for p in t.support]
    return escape(", ".join(names)) if names else "noch niemand"


def weekly_team(t: Appointment) -> str:
    """The team in the weekly status (WM-193): the lead first, then the support, by short name
    (display name, else first name) and without roles."""
    names = [t.lead.short_name] if t.lead else ["ohne Leitung"]
    names += [p.short_name for p in t.support if p is not t.lead]
    return escape(", ".join(names))


def _base() -> str:
    return get_settings().public_url or ""


def after_course_text(t: Appointment, days: int, same_day_sent: bool = False) -> str:
    """The DM `days` after the Termin (0: the same day); the day-1 DM is a reminder instead of the
    greeting when the same-day DM went out."""
    missing = after.gaps(t)
    what = " und ".join(
        x for x, gap in (("die Teilnehmenden", missing.counts), ("die Herkunft", missing.origins)) if gap
    )
    when = "gestern" if days == 1 else f"am {day_label(t.date)}"
    if days == 0:
        lead = f"Wie lief *{title(t)}* heute ({place_label(t)})? Bitte trag noch {what} ein."
    elif days == AFTER_DAYS[0] and not same_day_sent:
        lead = f"Hallo! Wie lief *{title(t)}* {when} ({place_label(t)})? Bitte trag noch {what} ein."
    elif days == AFTER_DAYS[-1]:
        lead = f"Letzte Erinnerung: Für *{title(t)}* {when} ({place_label(t)}) fehlen noch {what}."
    else:
        lead = f"Erinnerung: Für *{title(t)}* {when} ({place_label(t)}) fehlen noch {what}."
    base = _base()
    path = f"/mein-bereich/nach-dem-kurs/{t.id}"
    action = link(base + path, "Jetzt eintragen") if base else "Eintragen unter „Mein Bereich“ in Zahlen."
    return f"{lead}\n{action}"


def reminder_text(t: Appointment) -> str:
    lines = [
        f"Morgen, {day_label(t.date)}: *{title(t)}*" + (f" ({escape(t.context.name)})" if t.context else ""),
        f"• Zeit: {time_label(t)}",
        f"• Ort: {place_label(t, with_address=True)}",
        f"• Team: {team_label(t)}",
    ]
    if t.class_age_text:
        lines.append(f"• Klasse/Alter: {escape(t.class_age_text)}")
    if t.equipment:
        lines.append(f"• Material: {escape(equipment.text(t.equipment))}")
    if base := _base():
        lines.append(link(f"{base}/planung/{t.course_id}?termin={t.id}", "Termin ansehen"))
    return "\n".join(lines)


def confirm_reminder_text(t: Appointment, option: hints.Option) -> str:
    if option.start and option.end:
        when = f"{option.start:%H:%M}–{option.end:%H:%M} Uhr"
    elif option.start:
        when = f"ab {option.start:%H:%M} Uhr"
    else:
        when = "Uhrzeit noch offen"
    which = "Alternativdatum, " if option.alternative else ""
    text = (
        f"„{title(t)}“ am {day_label(option.date)} ({which}{when}, {place_label(t)}) ist noch geplant: "
        "bestätigen oder absagen?"
    )
    if base := _base():
        text += "\n" + link(f"{base}/planung/{t.course_id}?termin={t.id}", "Termin ansehen")
    return text


def number(value: int) -> str:
    """1.234 like the front page (German thousands separator)."""
    return f"{value:,}".replace(",", ".")


@dataclass(frozen=True)
class WeeklyFigures:
    year: int
    totals: metrics.Totals  # held Termine of the calendar year, as on the front page
    termine: list[Appointment]  # the rest of this week, Geplant and Bestätigt


def weekly_text(monday: dt.date, figures: WeeklyFigures) -> str:
    sunday = monday + dt.timedelta(days=6)
    totals = figures.totals
    lines = [
        f"*Wochenstatus für {monday:%d.%m.}–{sunday:%d.%m.%Y}*",
        "",
        f"*{figures.year} bisher:* {number(totals.sessions)} Einsätze, "
        f"{number(totals.participants)} Teilnehmende",
        "",
    ]
    if figures.termine:
        lines.append(f"*Termine diese Woche ({len(figures.termine)})*")
        for t in figures.termine:
            when = f"{day_label(t.date)} {t.start_time:%H:%M}" if t.start_time else day_label(t.date)
            parts = [
                when,
                f"*{title(t)}*",
                place_label(t),
                weekly_team(t),
            ]
            stage = " _(geplant)_" if t.stage == GEPLANT else ""
            lines.append("• " + " · ".join(parts) + stage)
    else:
        lines.append("Diese Woche stehen keine Termine mehr an.")
    if base := _base():
        lines += ["", link(base + "/kalender", "Kalender")]
    return "\n".join(lines)


# --- What is due --------------------------------------------------------------------------------


def _termine():
    """The Termine messages may name, with what the texts read: never the excluded ones (WM-182)."""
    return (
        select(Appointment)
        .where(~Appointment.excluded)
        .options(
            selectinload(Appointment.course).selectinload(Course.format),
            selectinload(Appointment.course).selectinload(Course.context),
            selectinload(Appointment.course).selectinload(Course.place),
            selectinload(Appointment.lead),
            selectinload(Appointment.support),
            selectinload(Appointment.origins),
            selectinload(Appointment.equipment),
            selectinload(Appointment.alternatives),
        )
    )


def _reachable(person: Person | None) -> bool:
    return person is not None and person.active and bool(person.slack_id)


def _after_key(t: Appointment, days: int) -> str:
    return f"{AFTER_COURSE}:{t.id}:{t.date.isoformat()}:{days}"


def _wants_after_course(t: Appointment) -> bool:
    return _reachable(t.lead) and after.open_for_entry(t) and after.gaps(t).any


def same_day_at(t: Appointment) -> dt.datetime | None:
    """When the same-day DM is due (local, naive), or None when that would be too late in the day."""
    if t.end_time is not None:
        at = dt.datetime.combine(t.date, t.end_time) + SAME_DAY_DELAY
    else:
        at = dt.datetime.combine(t.date, SAME_DAY_UNTIMED)
        if t.start_time is not None:  # an evening Termin with only a start: not before it began
            at = max(at, dt.datetime.combine(t.date, t.start_time) + SAME_DAY_DELAY)
    if at.date() != t.date or at.time() >= SEND_UNTIL:
        return None
    return at


def after_course_today_due(session: Session, now: dt.datetime) -> list[Appointment]:
    """Today's Termine whose lead gets the same-day DM at local time `now` (WM-166)."""
    local = now.astimezone(LOCAL).replace(tzinfo=None)
    found = session.scalars(
        _termine()
        .where(
            Appointment.stage.in_(REMINDED),
            Appointment.date == local.date(),
            Appointment.lead_id.is_not(None),
        )
        .order_by(Appointment.end_time.nulls_last(), Appointment.id)
    )
    due = []
    for t in found:
        at = same_day_at(t)
        if at is not None and at <= local and _wants_after_course(t):
            due.append(t)
    return due


def after_course_due(session: Session, today: dt.date) -> list[tuple[Appointment, int, bool]]:
    """Termine whose lead gets the 09:00 DM today, with the days since the Termin and whether the
    same-day DM went out (sent, or unclear: it may have arrived)."""
    earliest = today - dt.timedelta(days=max(AFTER_DAYS))
    found = session.scalars(
        _termine()
        .where(
            Appointment.stage.in_(REMINDED),
            Appointment.date >= earliest,
            Appointment.date < today,
            Appointment.lead_id.is_not(None),
        )
        .order_by(Appointment.date, Appointment.id)
    )
    due = []
    for t in found:
        days = (today - t.date).days
        if days in AFTER_DAYS and _wants_after_course(t):
            due.append((t, days, days == 1 and _same_day_sent(session, t)))
    return due


def _same_day_sent(session: Session, t: Appointment) -> bool:
    status = session.scalar(select(SlackMessage.status).where(SlackMessage.key == _after_key(t, 0)))
    return status in (SENT, UNCLEAR)


def confirm_reminders_due(session: Session, today: dt.date) -> list[tuple[Appointment, hints.Option, int]]:
    """Geplant Termine whose lead is asked today to confirm or cancel, with the earliest date and the
    days until it. Termine without a lead or without the lead's Slack ID get none."""
    until = today + dt.timedelta(days=max(CONFIRM_DAYS))
    in_range = AlternativeDate.date.between(today, until)
    found = session.scalars(
        _termine()
        .where(
            Appointment.stage == GEPLANT,
            Appointment.lead_id.is_not(None),
            or_(Appointment.date.between(today, until), Appointment.alternatives.any(in_range)),
        )
        .order_by(Appointment.date, Appointment.id)
    )
    due = []
    for t in found:
        option = hints.earliest_option(t, today)
        if option is not None and (option.date - today).days in CONFIRM_DAYS and _reachable(t.lead):
            due.append((t, option, (option.date - today).days))
    return due


def reminders_due(session: Session, today: dt.date) -> list[tuple[Appointment, Person]]:
    """(Termin, person) for every person of the team of tomorrow's Bestätigt Termine."""
    tomorrow = today + dt.timedelta(days=1)
    found = session.scalars(
        _termine()
        .where(Appointment.stage.in_(REMINDED), Appointment.date == tomorrow)
        .order_by(Appointment.start_time.nulls_last(), Appointment.id)
    )
    due = []
    for t in found:
        team = ([t.lead] if t.lead else []) + [p for p in t.support if p is not t.lead]
        due += [(t, p) for p in dict.fromkeys(team) if _reachable(p)]
    return due


def weekly_figures(session: Session, today: dt.date) -> WeeklyFigures:
    """The year's totals as the front page shows them on `today`, and this week's Termine from
    `today` to Sunday."""
    instance = get_instance()
    year_total = metrics.totals(
        session, metrics.Filters(preset="this_year"), today, instance.school_year_start_month
    )
    sunday = monday_of(today) + dt.timedelta(days=6)
    termine = list(
        session.scalars(
            _termine()
            .where(
                Appointment.stage.in_((GEPLANT, BESTAETIGT)),
                Appointment.date >= today,
                Appointment.date <= sunday,
            )
            .order_by(Appointment.date, Appointment.start_time.nulls_last(), Appointment.id)
        )
    )
    return WeeklyFigures(year=today.year, totals=year_total, termine=termine)


# --- The jobs -----------------------------------------------------------------------------------


def _ready(switch: str) -> tuple[Client | None, str | None]:
    """The client, or why this message type is off right now (for job_runs)."""
    client = get_client()
    if client is None:
        log.info("Slack messaging is off: SLACK_BOT_TOKEN is not set")
        return None, "messaging off: SLACK_BOT_TOKEN not set"
    if not getattr(get_instance().messages, switch):
        return None, f"switched off ([messages] {switch})"
    return client, None


def occasion(now: dt.datetime, schedule: Daily) -> dt.date | None:
    """The local day of the scheduled slot this run belongs to, or None when it is too late to send
    for that slot: from SEND_UNTIL of its day on, or already the next day (a retry after midnight)."""
    slot = schedule.latest_slot(now)
    local = now.astimezone(LOCAL)
    if local.date() != slot.date() or local.time() >= SEND_UNTIL:
        return None
    return slot.date()


def _too_late(schedule: Daily, now: dt.datetime, what: str) -> str:
    slot = schedule.latest_slot(now)
    log.info("Slack %s: too late for the %s slot, nothing sent", what, f"{slot:%H:%M}")
    return f"too late for the {slot:%Y-%m-%d %H:%M} {what}; nothing sent"


def _done(outcome: Outcome, what: str) -> str:
    summary = outcome.summary(what)
    log.info("Slack %s", summary)
    if outcome.failed:
        raise MessagesFailed(summary)
    return summary


def send_after_course(now: dt.datetime) -> str:
    client, off = _ready(AFTER_COURSE)
    if client is None:
        return off or ""
    today = occasion(now, SLACK_MORNING)
    if today is None:
        return _too_late(SLACK_MORNING, now, "after-course DMs")
    with get_sessionmaker()() as session:
        due = [
            (t.id, _after_key(t, days), t.lead.slack_id, t.lead_id, after_course_text(t, days, same_day))
            for t, days, same_day in after_course_due(session, today)
        ]
    return _deliver_after_course(client, now, due, "after-course DMs")


def send_after_course_today(now: dt.datetime) -> str:
    """The same-day DM, 30 minutes after the Termin's end (WM-166). Runs every 15 minutes; it sends
    only for today's Termine and only before SEND_UNTIL, so a retry never sends at night."""
    client, off = _ready(AFTER_COURSE)
    if client is None:
        return off or ""
    if now.astimezone(LOCAL).time() >= SEND_UNTIL:
        return "after the send window; nothing sent"
    with get_sessionmaker()() as session:
        due = [
            (t.id, _after_key(t, 0), t.lead.slack_id, t.lead_id, after_course_text(t, 0))
            for t in after_course_today_due(session, now)
        ]
    if not due:
        return "no same-day after-course DMs due"
    return _deliver_after_course(client, now, due, "same-day after-course DMs")


def _deliver_after_course(client: Client, now: dt.datetime, due: list, what: str) -> str:
    outcome = Outcome()
    for t_id, key, slack_id, person_id, text in due:
        deliver(
            client,
            outcome,
            now,
            key=key,
            kind=AFTER_COURSE,
            channel=slack_id,
            text=text,
            appointment_id=t_id,
            person_id=person_id,
        )
    return _done(outcome, what)


def send_confirm_reminders(now: dt.datetime) -> str:
    client, off = _ready(CONFIRM_REMINDER)
    if client is None:
        return off or ""
    today = occasion(now, SLACK_MORNING)
    if today is None:
        return _too_late(SLACK_MORNING, now, "confirm reminders")
    with get_sessionmaker()() as session:
        due = [
            (t.id, option.date, days, t.lead_id, t.lead.slack_id, confirm_reminder_text(t, option))
            for t, option, days in confirm_reminders_due(session, today)
        ]
    outcome = Outcome()
    for t_id, day, days, person_id, slack_id, text in due:
        deliver(
            client,
            outcome,
            now,
            key=f"{CONFIRM_REMINDER}:{t_id}:{day.isoformat()}:{days}",
            kind=CONFIRM_REMINDER,
            channel=slack_id,
            text=text,
            appointment_id=t_id,
            person_id=person_id,
        )
    return _done(outcome, "confirm reminders")


def send_reminders(now: dt.datetime) -> str:
    client, off = _ready(REMINDER)
    if client is None:
        return off or ""
    today = occasion(now, SLACK_AFTERNOON)
    if today is None:
        return _too_late(SLACK_AFTERNOON, now, "reminders")
    with get_sessionmaker()() as session:
        due = [(t.id, t.date, p.id, p.slack_id, reminder_text(t)) for t, p in reminders_due(session, today)]
    outcome = Outcome()
    for t_id, day, person_id, slack_id, text in due:
        deliver(
            client,
            outcome,
            now,
            key=f"{REMINDER}:{t_id}:{day.isoformat()}:{person_id}",
            kind=REMINDER,
            channel=slack_id,
            text=text,
            appointment_id=t_id,
            person_id=person_id,
        )
    return _done(outcome, "reminders")


def send_weekly_status(now: dt.datetime) -> str:
    client, off = _ready(WEEKLY_STATUS)
    if client is None:
        return off or ""
    channel = get_instance().messages.channel
    if not channel:
        return "no team channel configured ([messages] channel)"
    today = occasion(now, SLACK_MORNING)
    if today is None:  # a later day of the week catches up at its own 09:00
        return _too_late(SLACK_MORNING, now, "weekly status")
    monday = monday_of(today)
    # Monday's run, or the first run of the week after it was missed; the key keeps it to one.
    with get_sessionmaker()() as session:
        text = weekly_text(monday, weekly_figures(session, today))
    outcome = Outcome()
    deliver(
        client,
        outcome,
        now,
        key=f"{WEEKLY_STATUS}:{monday.isoformat()}",
        kind=WEEKLY_STATUS,
        channel=channel,
        text=text,
    )
    return _done(outcome, "weekly status")
