"""The course calendar over CalDAV, with invitations (WM-110, PROPOSAL.md 4.11).

One event per Termin in the course calendar (a Nextcloud calendar of the app's own account);
`Appointment.calendar_uid` links them, and the event's description carries the Termin ID and a link
to the course page. Ported from the prototype's `calendar.py`.

Invitations: with `CALDAV_ORGANIZER` set (the e-mail address of the app's account), the event gets
that `ORGANIZER` and one `ATTENDEE` per lead and support who has an e-mail address. Nextcloud
schedules on its own (implicit scheduling, RFC 6638): it sends the invitation when the event is
created, an update when it changes (time, place, title, team; `SEQUENCE` goes up), a cancellation
to a person taken out of the team, and a cancellation to everyone when the event is set to
`STATUS:CANCELLED`. A cancelled Termin cancels its event. A deleted Termin (WM-192, Alex 2026-12-07)
cancels an event with attendees, so they are told, and deletes every event that invites nobody (its
blocker, its alternatives' blockers, its mirror events), so nothing struck through is left behind
(`remove_events`). Nothing else is ever deleted.
Responses (PARTSTAT) are read back by the check and shown on the course page; a decline becomes a
Wichtig hint (rule "einladung-abgelehnt").

Blockers and automatic entry (WM-136, Alex 2026-12-01; replaces "only Bestätigt, only by a
person" of 2026-11-13). The course calendar shows the whole plan:
- A **Geplant** Termin with a date (today or later) has a **blocker**: an event titled
  "Geplant: …", `STATUS:TENTATIVE`, without organizer and attendees, so nobody is mailed however
  often it changes, and never in a mirror calendar (`block`). It is created and kept up to date
  right after a save and by the check; a missing blocker is simply created again.
- Without start or end the blocker is **all-day** (WM-167, Alex 2026-12-01): `DTSTART;VALUE=DATE`
  and `DTEND;VALUE=DATE` of the next day (`Event.all_day`). Times added later turn the same event
  (same UID) into a timed blocker; times removed make it all-day again. Alternatives follow the
  same rule with their own times or else the Termin's. A real (Bestätigt) event is always timed,
  since confirming needs start and end; an all-day blocker that becomes the real event turns timed.
- When the Termin is **confirmed**, the same event becomes the real one (prefix gone, CONFIRMED,
  attendees: the invitations go out). Not right after the save but with the next check run, so
  corrections made just after confirming do not mail anyone twice: the save only marks the Termin
  `CAL_PENDING`. "In Kalender eintragen" does it at once.
- A Bestätigt Termin **without an event** (today or later, with date, start and end) is entered
  by the check with its invitations, however it became Bestätigt (WM-167, Alex 2026-12-01; until
  then only Termine confirmed in the app, to avoid an invitation wave at the release, so the
  Termine of the Slack transfer are now entered too).
- A Termin that goes **back to Geplant** gets its event cancelled with a note (attendees get the
  cancellation, as for a cancelled Termin), the link is dropped (`withdraw`) and a new blocker under
  a **new UID** takes its place. A later confirmation then never re-sends a UID the attendees saw
  cancelled: attendee calendars (Nextcloud, Thunderbird, Outlook) treat that differently (some drop
  it, some keep it struck through), while a new UID is a plain new invitation everywhere.
  `workflow.back_to_planned` marks the event outdated, so a calendar that is down is retried.
- An event **without attendees** is treated as a blocker while the Termin is Geplant (one linked on
  "Prüfen" too); a Geplant Termin linked to an event **with** attendees (entered before 2026-11-13)
  keeps it untouched until it is confirmed or goes through `withdraw`.

When the calendar is written:
- "In Kalender eintragen" (`enter`) by a person, for a Bestätigt Termin.
- After a save or stage change (`push`): only when the event would change, so a save without
  calendar-relevant changes sends nothing; a Geplant Termin without an event gets its blocker.
- "Kalender aktualisieren" (`push` from the course page) after the course page showed what it
  would change (`preview`), e.g. when someone edited the event in the calendar.
- By the check (`check`, scheduler job "calendar" every 15 minutes; Alex, 2026-11-13): an event
  that is outdated (a push that failed because the calendar was down, a Termin back in Geplant, an
  event changed in the calendar, a pending invitation) is brought up to date with the same rules as
  "Kalender aktualisieren" (`push`: one update per Termin, SEQUENCE up, cancelled =
  STATUS:CANCELLED), with a Verlauf row by "Kalenderabgleich (automatisch)". It creates blockers
  and enters Bestätigt Termine without an event (above); it never re-creates a missing real event
  (that is a hint for a person) and never touches events without a Termin.
Otherwise the check reads: it marks events as missing or outdated, stores the responses and lists
future events without a Termin.

Excluded Termine (WM-182, `Appointment.excluded`) are left out of all of it: no blocker, no entry, no
update and no cancellation, neither by a save nor by the check. Events entered before the exclusion
stay as they are in the calendars (never deleted, never cancelled automatically) and, being linked to a
Termin, are not listed as events without a Termin either.

The public calendar (`CALDAV_PUBLIC_URL`, same account; Alex, 2026-11-19, option a): a Termin with
an event whose context is marked "Im öffentlichen Kalender" (e.g. Ferienprogramm) also gets a
second event there, with only the format, time, place and the context's name: no organizer, no
attendees (so nobody is mailed), no internal link, no notes. It follows the internal event
(`sync_mirror`): created with it, updated when it changes, cancelled when the Termin is cancelled or
goes back to Geplant or when its context no longer asks for it, and deleted when the Termin is. Its UID
is the internal UID plus `-oeffentlich`, so it needs no column of its own. A public calendar that is
down never stops the internal one: the check (every 15 minutes) catches up.

The internal Oberlab calendar (`CALDAV_INTERNAL_URL`, the makerspace's own calendar shared with the
same account; Alex, 2026-12-01, WM-163) works the same way for Termine whose (effective) place is
marked "Im internen Oberlab Kalender" on the Orte page: format, time, place, the context's name, and
lead and support by short name. UID suffix `-makerspace`. Both are "mirrors" (`Mirror`, `MIRRORS`):
one table row each with its calendar, UID suffix, wanted rule and Verlauf wording; the code that
writes and checks them is shared. Neither shows a Geplant blocker.

Standard library only. Times inside the app are naive local times (Europe/Berlin); events are
written in that local time with its zone (`VTIMEZONE`), so calendars and e-mails show it as is.
"""

import base64
import datetime as dt
import secrets
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from metrics import hints, lists
from metrics.config import Settings, get_settings
from metrics.db import (
    ABGESAGT,
    BESTAETIGT,
    CAL_MISSING,
    CAL_OK,
    CAL_OUTDATED,
    CAL_PENDING,
    GEPLANT,
    AlternativeDate,
    Appointment,
    CalendarOrphan,
    CalendarResponse,
    Course,
    Person,
)

LOCAL = ZoneInfo("Europe/Berlin")
TIMEOUT = 10
LOOKAHEAD_DAYS = 400
IN_CALENDAR = (BESTAETIGT,)  # stages with a real event (with invitations); Geplant has a blocker
BLOCKER_PREFIX = "Geplant: "  # title of a Geplant Termin's blocker (WM-136)
ORGANIZER_NAME = "Kursplanung"
PRODID = "-//workshop-calculator//Planung//DE"
LINK_LINE = "Planung: "  # depends on the address used, so it is not compared
DECLINED = "DECLINED"
PARTSTATS = {
    "NEEDS-ACTION": "noch keine Antwort",
    "ACCEPTED": "zugesagt",
    "TENTATIVE": "vielleicht",
    DECLINED: "abgesagt",
    "DELEGATED": "weitergeleitet",
}


class CalendarError(Exception):
    """The calendar could not be reached or refused the request (message in German)."""


@dataclass
class Attendee:
    email: str
    name: str = ""
    partstat: str = "NEEDS-ACTION"
    role: str = "REQ-PARTICIPANT"


@dataclass
class Event:
    uid: str
    summary: str
    start: dt.datetime  # naive, local time; all-day: midnight of the day
    end: dt.datetime  # all-day: midnight of the next day (exclusive, as in iCalendar)
    location: str | None = None
    description: str | None = None
    status: str = "CONFIRMED"  # TENTATIVE (Geplant), CONFIRMED, CANCELLED
    organizer: str | None = None  # e-mail address
    attendees: list[Attendee] = field(default_factory=list)
    sequence: int = 0
    all_day: bool = False  # written as VALUE=DATE (WM-167: a Geplant blocker without times)


def _whole_day(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """Start and (exclusive) end of an all-day event on `day`."""
    start = dt.datetime.combine(day, dt.time())
    return start, start + dt.timedelta(days=1)


# --- iCalendar ------------------------------------------------------------------------------------


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _unescape(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            out.append("\n" if nxt in "nN" else nxt)
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _param(value: str) -> str:
    return f'"{value}"' if any(c in value for c in ':;,"') else value


def _fold(line: str) -> list[str]:
    """Lines of at most 75 octets (RFC 5545 3.1), continued with a space."""
    parts, current = [], ""
    for char in line:
        limit = 75 if not parts else 74
        if len((current + char).encode()) > limit:
            parts.append(current)
            current = char
        else:
            current += char
    parts.append(current)
    return [parts[0], *(" " + p for p in parts[1:])]


def _local(moment: dt.datetime) -> str:
    """A local time with its zone, so calendars and Nextcloud's e-mails show 09:00, not 08:00 UTC."""
    return f";TZID={TZID}:{moment:%Y%m%dT%H%M%S}"


# The zone the times are written in (the rules since 1996, enough for any future course).
TZID = "Europe/Berlin"
VTIMEZONE = [
    "BEGIN:VTIMEZONE",
    f"TZID:{TZID}",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0200",
    "TZNAME:CEST",
    "DTSTART:19700329T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:+0200",
    "TZOFFSETTO:+0100",
    "TZNAME:CET",
    "DTSTART:19701025T030000",
    "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
]


def _when(event: Event) -> list[str]:
    if event.all_day:
        return [f"DTSTART;VALUE=DATE:{event.start:%Y%m%d}", f"DTEND;VALUE=DATE:{event.end:%Y%m%d}"]
    return [f"DTSTART{_local(event.start)}", f"DTEND{_local(event.end)}"]


def to_ics(event: Event) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        *VTIMEZONE,
        "BEGIN:VEVENT",
        f"UID:{event.uid}",
        f"DTSTAMP:{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}",
        *_when(event),
        f"SEQUENCE:{event.sequence}",
        f"STATUS:{event.status}",
        f"SUMMARY:{_escape(event.summary)}",
    ]
    if event.location:
        lines.append(f"LOCATION:{_escape(event.location)}")
    if event.description:
        lines.append(f"DESCRIPTION:{_escape(event.description)}")
    if event.organizer:
        lines.append(f"ORGANIZER;CN={_param(ORGANIZER_NAME)}:mailto:{event.organizer}")
        for a in event.attendees:
            params = f"CN={_param(a.name or a.email)};ROLE={a.role};PARTSTAT={a.partstat};RSVP=TRUE"
            lines.append(f"ATTENDEE;{params}:mailto:{a.email}")
    lines += ["END:VEVENT", "END:VCALENDAR", ""]
    return "\r\n".join(folded for line in lines for folded in _fold(line))


def _split_params(name_params: str) -> tuple[str, dict[str, str]]:
    """'ATTENDEE;CN="A, B";PARTSTAT=ACCEPTED' -> ('ATTENDEE', {'CN': 'A, B', 'PARTSTAT': 'ACCEPTED'})."""
    parts, current, quoted = [], "", False
    for char in name_params:
        if char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            parts.append(current)
            current = ""
            continue
        current += char
    parts.append(current)
    params = {}
    for p in parts[1:]:
        key, _, value = p.partition("=")
        params[key.upper()] = value.strip('"')
    return parts[0].upper(), params


def _content_line(line: str) -> tuple[str, dict[str, str], str]:
    """Split at the first colon outside quotes."""
    quoted = False
    for i, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == ":" and not quoted:
            name, params = _split_params(line[:i])
            return name, params, line[i + 1 :]
    return line.upper(), {}, ""


def _is_date(params: dict[str, str], value: str) -> bool:
    return params.get("VALUE") == "DATE" or len(value) == 8


def _parse_time(params: dict[str, str], value: str) -> dt.datetime:
    if _is_date(params, value):  # all-day
        return dt.datetime.strptime(value[:8], "%Y%m%d")
    moment = dt.datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        return moment.replace(tzinfo=dt.UTC).astimezone(LOCAL).replace(tzinfo=None)
    if "TZID" in params:
        try:
            return moment.replace(tzinfo=ZoneInfo(params["TZID"])).astimezone(LOCAL).replace(tzinfo=None)
        except (KeyError, ValueError):
            pass
    return moment  # floating time: taken as local


def _mail(value: str) -> str:
    return value[7:] if value.lower().startswith("mailto:") else value


def parse_ics(text: str) -> list[Event]:
    """The VEVENTs of an iCalendar text (recurrence rules are not expanded)."""
    unfolded: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if line[:1] in (" ", "\t") and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    events, current, depth = [], None, 0
    for line in unfolded:
        if line == "BEGIN:VEVENT":
            current, depth = {"ATTENDEE": []}, 0
        elif line.startswith("BEGIN:") and current is not None:
            depth += 1  # a VALARM inside the event
        elif line.startswith("END:") and current is not None and depth:
            depth -= 1
        elif line == "END:VEVENT" and current is not None:
            if "UID" in current and "DTSTART" in current:
                start = _parse_time(*current["DTSTART"])
                all_day = _is_date(*current["DTSTART"])
                default = dt.timedelta(days=1) if all_day else dt.timedelta(hours=1)
                end = _parse_time(*current["DTEND"]) if "DTEND" in current else start + default
                fields = current

                def text_of(key: str, fields=fields) -> str | None:
                    return _unescape(fields[key][1]) if key in fields else None

                events.append(
                    Event(
                        uid=current["UID"][1],
                        summary=text_of("SUMMARY") or "",
                        start=start,
                        end=end,
                        location=text_of("LOCATION"),
                        description=text_of("DESCRIPTION"),
                        status=(text_of("STATUS") or "CONFIRMED").upper(),
                        organizer=_mail(current["ORGANIZER"][1]) if "ORGANIZER" in current else None,
                        attendees=[
                            Attendee(
                                _mail(value),
                                params.get("CN", ""),
                                params.get("PARTSTAT", "NEEDS-ACTION").upper(),
                                params.get("ROLE", "REQ-PARTICIPANT").upper(),
                            )
                            for params, value in current["ATTENDEE"]
                        ],
                        sequence=int(text_of("SEQUENCE") or 0),
                        all_day=all_day,
                    )
                )
            current = None
        elif current is not None and not depth and ":" in line:
            name, params, value = _content_line(line)
            if name == "ATTENDEE":
                current["ATTENDEE"].append((params, value))
            elif name in (
                "UID",
                "SUMMARY",
                "LOCATION",
                "DESCRIPTION",
                "DTSTART",
                "DTEND",
                "STATUS",
                "ORGANIZER",
                "SEQUENCE",
            ):
                current.setdefault(name, (params, value))
    return events


# --- The client -----------------------------------------------------------------------------------


class CalDavCalendar:
    """A CalDAV collection. Events created by the app are stored as `<uid>.ics`."""

    def __init__(self, url: str, username: str | None, password: str | None, organizer: str | None = None):
        self.url = url.rstrip("/") + "/"
        self.organizer = organizer
        self.headers = {}
        if username:
            token = base64.b64encode(f"{username}:{password or ''}".encode()).decode()
            self.headers["Authorization"] = f"Basic {token}"

    def _request(self, method: str, url: str, body: str | None = None, headers: dict | None = None):
        request = urllib.request.Request(
            url,
            data=body.encode() if body is not None else None,
            method=method,
            headers={**self.headers, **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return response.status, response.read().decode("utf-8", errors="replace"), response.headers
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return 404, "", error.headers
            if error.code == 412:
                raise CalendarError(
                    "Der Kalendereintrag wurde inzwischen im Kalender geändert. Bitte die Seite neu laden."
                ) from error
            raise CalendarError(f"Der Kalender hat die Anfrage abgelehnt ({error.code}).") from error
        except OSError as error:
            raise CalendarError("Der Kalender ist nicht erreichbar.") from error

    def get(self, uid: str) -> tuple[Event, str | None] | None:
        """The event and its ETag, or None if there is none."""
        status, body, headers = self._request("GET", f"{self.url}{uid}.ics")
        if status == 404:
            return None
        events = parse_ics(body)
        return (events[0], headers.get("ETag")) if events else None

    def put(self, event: Event, etag: str | None = None, create: bool = False) -> None:
        """Create (only if no event has that UID) or replace (only if unchanged since `etag`)."""
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if create:
            headers["If-None-Match"] = "*"
        elif etag:
            headers["If-Match"] = etag
        self._request("PUT", f"{self.url}{event.uid}.ics", to_ics(event), headers)

    def delete(self, uid: str) -> bool:
        """Delete the event (only for events that invite nobody, WM-192); False if there was none."""
        status, _, _ = self._request("DELETE", f"{self.url}{uid}.ics")
        return status != 404

    def events(self, start: dt.date, end: dt.date) -> list[Event]:
        utc = lambda d: dt.datetime.combine(d, dt.time()).replace(tzinfo=LOCAL).astimezone(dt.UTC)  # noqa: E731
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><c:calendar-data/></d:prop>
  <c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">
    <c:time-range start="{utc(start):%Y%m%dT%H%M%SZ}" end="{utc(end):%Y%m%dT%H%M%SZ}"/>
  </c:comp-filter></c:comp-filter></c:filter>
</c:calendar-query>"""
        _, text, _ = self._request(
            "REPORT", self.url, body, {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"}
        )
        found = []
        try:
            root = ET.fromstring(text)
        except ET.ParseError as error:
            raise CalendarError("Der Kalender hat unlesbar geantwortet.") from error
        for data in root.iter("{urn:ietf:params:xml:ns:caldav}calendar-data"):
            found += parse_ics(data.text or "")
        return found


def get_calendar() -> CalDavCalendar | None:
    """The course calendar, or None while `CALDAV_URL` is not set."""
    s = get_settings()
    if not s.caldav_url:
        return None
    return CalDavCalendar(s.caldav_url, s.caldav_username, s.caldav_password, s.caldav_organizer)


def link_base() -> str:
    return get_settings().public_url or ""


# --- The event of a Termin ------------------------------------------------------------------------


def _team(t: Appointment) -> list[tuple[Person, str]]:
    people = ([t.lead] if t.lead else []) + list(t.support)
    return [(p, "Kursleitung" if p is t.lead else "Unterstützung") for p in people]


def uninvited(t: Appointment) -> list[Person]:
    """People of the team without an e-mail address: they get no invitation."""
    return [p for p, _ in _team(t) if not p.email]


def expected_event(
    t: Appointment,
    base: str,
    organizer: str | None,
    previous: Event | None = None,
    uid: str | None = None,
    blocker: bool = False,
) -> Event | None:
    """The event the Termin should have; None without date, start and end.

    `previous` (the event as it is) keeps the answers of people who stay invited, unless the time
    changed, and gives the sequence: one up when anything that matters changes. `blocker`: the
    Geplant form (WM-136): "Geplant: " title, tentative, no organizer and no attendees; it needs
    only the date and is all-day while start or end is missing (WM-167).
    """
    timed = bool(t.date and t.start_time and t.end_time)
    if not (timed or (blocker and t.date)):
        return None
    status = {GEPLANT: "TENTATIVE", ABGESAGT: "CANCELLED"}.get(t.stage, "CONFIRMED")
    if blocker:
        organizer = None
        status = "CANCELLED" if t.stage == ABGESAGT else "TENTATIVE"
    names = lambda role: ", ".join(p.short_name for p, r in _team(t) if r == role) or "–"  # noqa: E731
    lines = [
        f"Kontext: {t.context.name if t.context else '–'}",
        f"Klasse/Alter: {t.class_age_text or '–'}",
        f"Kursleitung: {names('Kursleitung')}",
        f"Unterstützung: {names('Unterstützung')}",
        f"Termin-ID: {t.id}",
    ]
    if t.stage == ABGESAGT and t.cancel_reason:
        lines.insert(0, f"Abgesagt: {t.cancel_reason}")
    if base:
        lines.append(f"{LINK_LINE}{base}/planung/{t.course_id}?termin={t.id}")
    title = hints.title(t)
    place = t.place.name if t.place else None
    # The address too, so the entry leads there (calendar apps link it to a map).
    where = ", ".join(x for x in (place, t.place.address if t.place else None) if x) or None
    if blocker:
        lines.insert(0, "Noch nicht bestätigt: niemand ist eingeladen.")
    if timed:
        start, end = dt.datetime.combine(t.date, t.start_time), dt.datetime.combine(t.date, t.end_time)
    else:
        start, end = _whole_day(t.date)
    event = Event(
        uid=uid or t.calendar_uid or new_uid(t),
        summary=(BLOCKER_PREFIX if blocker else "") + " · ".join(x for x in (title, place) if x),
        start=start,
        end=end,
        location=where,
        description="\n".join(lines),
        status=status,
        all_day=not timed,
    )
    if organizer:
        event.organizer = organizer
        before = {a.email.lower(): a for a in previous.attendees} if previous else {}
        moved = previous is None or _slot(previous) != _slot(event)
        for person, role in _team(t):
            if not person.email:
                continue
            old = before.get(person.email.lower())
            event.attendees.append(
                Attendee(
                    person.email,
                    person.short_name,
                    old.partstat if old and not moved else "NEEDS-ACTION",
                    "CHAIR" if role == "Kursleitung" else "REQ-PARTICIPANT",
                )
            )
    if previous is not None:
        event.sequence = previous.sequence + (1 if changes(event, previous) else 0)
    return event


def new_uid(t: Appointment) -> str:
    return f"zahlen-termin-{t.id}-{secrets.token_hex(4)}"


def is_blocker(event: Event) -> bool:
    """An event that invites nobody: while its Termin is Geplant, it is (or becomes) the blocker."""
    return not event.attendees


def _as_blocker(t: Appointment, actual: Event | None) -> bool:
    """Whether the Termin's event takes the blocker form: Geplant (an event with attendees then
    stays as it is, see `_push`), or Abgesagt while it still was a blocker."""
    if t.stage == GEPLANT:
        return True
    return t.stage == ABGESAGT and actual is not None and actual.summary.startswith(BLOCKER_PREFIX)


def _expected(t: Appointment, base: str, organizer: str | None, actual: Event | None) -> Event | None:
    return expected_event(t, base, organizer, previous=actual, blocker=_as_blocker(t, actual))


def wants_blocker(t: Appointment, today: dt.date | None = None) -> bool:
    """A Geplant Termin with a date gets a blocker (WM-136), all-day while start or end is missing
    (WM-167); with `today`, only from that day on (the check and the pages pass it; a save of an
    older one updates what exists)."""
    return t.stage == GEPLANT and t.date is not None and (today is None or t.date >= today)


def _description_lines(description: str | None) -> list[str]:
    return [line for line in (description or "").splitlines() if not line.startswith(LINK_LINE)]


def _slot(e: Event) -> tuple[dt.datetime, dt.datetime, bool]:
    return e.start, e.end, e.all_day


STATUS_LABELS = {"TENTATIVE": "vorläufig", "CONFIRMED": "bestätigt", "CANCELLED": "abgesagt"}


def changes(expected: Event, actual: Event) -> list[tuple[str, str, str]]:
    """(what, in the calendar, from the Termin) for everything an update would change."""

    def when(e: Event) -> str:
        if e.all_day:
            return f"{e.start:%d.%m.%Y} ganztägig"
        return f"{e.start:%d.%m.%Y %H:%M}–{e.end:%H:%M}"

    def team(e: Event) -> str:
        return ", ".join(sorted(f"{a.name or a.email} <{a.email.lower()}>" for a in e.attendees)) or "–"

    found = []
    if _slot(expected) != _slot(actual):
        found.append(("Termin", when(actual), when(expected)))
    if (expected.location or "") != (actual.location or ""):
        found.append(("Ort", actual.location or "–", expected.location or "–"))
    if expected.summary != actual.summary:
        found.append(("Titel", actual.summary, expected.summary))
    if expected.status != actual.status:
        found.append(
            (
                "Status",
                STATUS_LABELS.get(actual.status, actual.status),
                STATUS_LABELS.get(expected.status, expected.status),
            )
        )
    if {a.email.lower() for a in expected.attendees} != {a.email.lower() for a in actual.attendees} or (
        (expected.organizer or "").lower() != (actual.organizer or "").lower()
    ):
        found.append(("Eingeladen", team(actual), team(expected)))
    old, new = _description_lines(actual.description), _description_lines(expected.description)
    if old != new:
        found.append(("Beschreibung", " / ".join(old) or "–", " / ".join(new) or "–"))
    return found


# --- The mirror calendars: public and makerspace -----------------------------------------------


@dataclass(frozen=True)
class Mirror:
    """A calendar that shows a copy of a Bestätigt Termin's event (see the module docstring): no
    organizer, no attendees (nobody is mailed), no link, no notes. Its UID is the internal UID plus
    `suffix`. `wanted`: the Termin's flag asks for it (the stage aside); `names`: the description
    also names lead and support (internal calendars only)."""

    key: str  # its list in `CheckResult`
    suffix: str
    url: Callable[[Settings], str | None]
    wanted: Callable[[Appointment], bool]
    names: bool
    entered: tuple[str, str]  # (Verlauf reason, note for the page)
    updated: tuple[str, str]
    cancelled: tuple[str, str]
    deleted: tuple[str, str]
    down: str  # the note when it cannot be reached
    name: str  # in the check's failures: the calendar,
    label: str  # and a Termin in it

    def calendar(self) -> CalDavCalendar | None:
        """The calendar, or None. Same login as the internal one; no organizer: nobody is invited."""
        s = get_settings()
        if not (s.caldav_url and (url := self.url(s))):
            return None
        return CalDavCalendar(url, s.caldav_username, s.caldav_password)

    def uid(self, t: Appointment) -> str | None:
        return f"{t.calendar_uid}{self.suffix}" if t.calendar_uid else None


PUBLIC = Mirror(
    key="public",
    suffix="-oeffentlich",
    url=lambda s: s.caldav_public_url,
    wanted=lambda t: t.context is not None and t.context.public_calendar,
    names=False,
    entered=("in den öffentlichen Kalender eingetragen", "Im öffentlichen Kalender eingetragen."),
    updated=("öffentlicher Kalender aktualisiert", "Öffentlicher Kalender aktualisiert."),
    cancelled=("im öffentlichen Kalender abgesagt", "Im öffentlichen Kalender abgesagt."),
    deleted=(
        "aus dem öffentlichen Kalender gelöscht (Termin gelöscht)",
        "Aus dem öffentlichen Kalender gelöscht.",
    ),
    down="Der öffentliche Kalender ist nicht erreichbar; der Abgleich holt es nach.",
    name="öffentlicher Kalender",
    label="öffentlich",
)
MAKERSPACE = Mirror(
    key="makerspace",
    suffix="-makerspace",
    url=lambda s: s.caldav_internal_url,
    wanted=lambda t: t.place is not None and t.place.makerspace_calendar,
    names=True,
    entered=("in den internen Oberlab-Kalender eingetragen", "Im internen Oberlab-Kalender eingetragen."),
    updated=("interner Oberlab-Kalender aktualisiert", "Interner Oberlab-Kalender aktualisiert."),
    cancelled=("im internen Oberlab-Kalender abgesagt", "Im internen Oberlab-Kalender abgesagt."),
    deleted=(
        "aus dem internen Oberlab-Kalender gelöscht (Termin gelöscht)",
        "Aus dem internen Oberlab-Kalender gelöscht.",
    ),
    down="Der interne Oberlab-Kalender ist nicht erreichbar; der Abgleich holt es nach.",
    name="interner Oberlab-Kalender",
    label="intern",
)
MIRRORS = (PUBLIC, MAKERSPACE)


def get_public_calendar() -> CalDavCalendar | None:
    return PUBLIC.calendar()


def get_makerspace_calendar() -> CalDavCalendar | None:
    return MAKERSPACE.calendar()


def mirror_event(mirror: Mirror, t: Appointment, uid: str) -> Event | None:
    """What a mirror shows: format, time, place with address, the context's name; in an internal
    one also lead and support by short name. Nothing else."""
    if not (t.date and t.start_time and t.end_time):
        return None
    place = t.place.name if t.place else None
    where = ", ".join(x for x in (place, t.place.address if t.place else None) if x) or None
    lines = [(t.context.page_title or t.context.name)] if t.context else []
    if mirror.names and (team := _team(t)):
        lines.append(" · ".join(f"{role}: {p.short_name}" for p, role in team))
    return Event(
        uid=uid,
        summary=t.format.name if t.format else hints.title(t),
        start=dt.datetime.combine(t.date, t.start_time),
        end=dt.datetime.combine(t.date, t.end_time),
        location=where,
        description="\n".join(lines) or None,
        status="CONFIRMED",
    )


_UNREAD = object()


def sync_mirror(
    mirror: Mirror, session: Session, t: Appointment, by: str, current=_UNREAD, gone: bool = False
) -> str | None:
    """Bring the Termin's event in a mirror calendar in line: there while the Termin is Bestätigt,
    has an event and its flag asks for it; otherwise cancelled (not deleted). Returns what
    happened, or None. `current`: the event as the check already read it (None: there is none).
    `gone`: the Termin is about to be deleted (WM-187), so its mirror event is deleted whatever its
    stage, cancelled or not (WM-192: it invites nobody, and a struck-through copy of a Termin that
    no longer exists only misleads). Raises CalendarError."""
    calendar = mirror.calendar()
    uid = mirror.uid(t)
    if calendar is None or uid is None:
        return None
    if current is _UNREAD:
        current = calendar.get(uid)
    shown = not gone and t.stage in IN_CALENDAR and mirror.wanted(t)
    if shown and (expected := mirror_event(mirror, t, uid)) is not None:
        if current is None:
            calendar.put(expected, create=True)
            reason, note = mirror.entered
        else:
            actual, etag = current
            if not changes(expected, actual):
                return None
            expected.sequence = actual.sequence + 1
            calendar.put(expected, etag=etag)
            reason, note = mirror.updated
    elif gone and current is not None:
        calendar.delete(uid)
        reason, note = mirror.deleted
    elif not shown and current is not None and current[0].status != "CANCELLED":
        actual, etag = current
        calendar.put(replace(actual, status="CANCELLED", sequence=actual.sequence + 1), etag=etag)
        reason, note = mirror.cancelled
    else:
        return None
    _log(session, t, by, reason, uid)
    return note


def _mirrors(session: Session, t: Appointment, by: str, gone: bool = False) -> str | None:
    """`sync_mirror` for every mirror, for the pages: one that is down only gets a note."""
    notes = []
    for mirror in MIRRORS:
        try:
            notes.append(sync_mirror(mirror, session, t, by, gone=gone))
        except CalendarError:
            notes.append(mirror.down)
    return " ".join(x for x in notes if x) or None


# --- Writing --------------------------------------------------------------------------------------


def _log(session: Session, t: Appointment, by: str, reason: str, new: str | None) -> None:
    lists._log(session, "appointments", t.id, "calendar_uid", None, new, by, reason)


def enter(session: Session, calendar: CalDavCalendar, t: Appointment, base: str, by: str) -> str:
    """ "In Kalender eintragen": create the event (or bring a known one up to date)."""
    if t.excluded:
        raise CalendarError("Ausgeschlossene Termine kommen nicht in den Kalender.")
    if t.stage not in IN_CALENDAR:
        raise CalendarError("Nur bestätigte Termine kommen in den Kalender.")
    if not (t.date and t.start_time and t.end_time):
        raise CalendarError("Für den Kalender braucht es Datum, Beginn und Ende.")
    if t.calendar_uid and (current := calendar.get(t.calendar_uid)) is not None:
        return push(session, calendar, t, base, by, current=current) or "Der Kalendereintrag ist aktuell."
    uid = t.calendar_uid or new_uid(t)
    event = expected_event(t, base, calendar.organizer, uid=uid)
    calendar.put(event, create=True)
    t.calendar_uid = uid
    t.calendar_state = CAL_OK
    invited = ", ".join(a.name for a in event.attendees)
    _log(session, t, by, "in den Kalender eingetragen" + (f", eingeladen: {invited}" if invited else ""), uid)
    _store_responses(session, t, event)
    hints.refresh(session, [t.id])
    note = "In den Kalender eingetragen." + (f" Eingeladen: {invited}." if invited else "")
    return " ".join(x for x in (note, _mirrors(session, t, by)) if x)


def push(
    session: Session,
    calendar: CalDavCalendar,
    t: Appointment,
    base: str,
    by: str,
    current: tuple[Event, str | None] | None = None,
    defer: bool = False,
) -> str | None:
    """`_push` for the internal event, then the mirrors (`sync_mirror`); returns what happened.
    `defer` (after a save on the pages): a blocker that would now invite people is left to the
    next check run (`CAL_PENDING`), and so are the mirror events. An excluded Termin (WM-182) is
    left alone: its event is neither written nor cancelled."""
    if t.excluded:
        return None
    note = _push(session, calendar, t, base, by, current, defer)
    mirrored = (
        _mirrors(session, t, by)
        if t.calendar_uid and t.stage != GEPLANT and t.calendar_state != CAL_PENDING
        else None
    )
    return " ".join(x for x in (note, mirrored) if x) or None


def _push(
    session: Session,
    calendar: CalDavCalendar,
    t: Appointment,
    base: str,
    by: str,
    current: tuple[Event, str | None] | None = None,
    defer: bool = False,
) -> str | None:
    """Bring the Termin's event up to date if it would change; returns what happened (or None).

    A Geplant Termin gets or updates its blocker (`_push_planned`); a Bestätigt Termin updates its
    event, a blocker becoming the real one with the invitations; an Abgesagt one sets it to
    `STATUS:CANCELLED`. Nothing is sent when nothing changes. The event is never deleted.
    """
    if t.stage == GEPLANT:
        return _push_planned(session, calendar, t, base, by, current)
    if not t.calendar_uid or t.stage not in (*IN_CALENDAR, ABGESAGT):
        return None
    current = current or calendar.get(t.calendar_uid)
    if current is None:
        t.calendar_state = CAL_MISSING if t.stage != ABGESAGT else None
        hints.refresh(session, [t.id])
        return (
            "Der Kalendereintrag fehlt; „In Kalender eintragen“ legt ihn neu an."
            if t.stage != ABGESAGT
            else None
        )
    actual, etag = current
    expected = _expected(t, base, calendar.organizer, actual)
    if expected is None:  # times removed: the event keeps the last known time
        t.calendar_state = CAL_OUTDATED
        hints.refresh(session, [t.id])
        return "Ohne Datum, Beginn und Ende bleibt der Kalendereintrag wie er ist."
    found = changes(expected, actual)
    if not found:
        t.calendar_state = CAL_OK
        hints.refresh(session, [t.id])
        return None
    invites = is_blocker(actual) and bool(expected.attendees)
    if invites and defer:
        t.calendar_state = CAL_PENDING
        hints.refresh(session, [t.id])
        return PENDING_NOTE
    calendar.put(expected, etag=etag)
    t.calendar_state = CAL_OK
    what = ", ".join(what for what, _, _ in found)
    if invites:
        invited = ", ".join(a.name for a in expected.attendees)
        reason = f"im Kalender bestätigt, eingeladen: {invited}"
        note = f"Im Kalender bestätigt. Eingeladen: {invited}."
    elif expected.status == "CANCELLED":
        reason, note = "im Kalender abgesagt", "Kalendereintrag abgesagt."
    else:
        reason, note = f"Kalender aktualisiert ({what})", f"Kalender aktualisiert: {what}."
    _log(session, t, by, reason, t.calendar_uid)
    _store_responses(session, t, expected)
    hints.refresh(session, [t.id])
    return note


PENDING_NOTE = (
    "Kursleitung und Unterstützung werden mit dem nächsten Kalenderabgleich "
    "(spätestens in 15 Minuten) eingeladen."
)


def _push_planned(
    session: Session,
    calendar: CalDavCalendar,
    t: Appointment,
    base: str,
    by: str,
    current: tuple[Event, str | None] | None = None,
) -> str | None:
    """`_push_main_blocker`, then the blockers of the alternative dates (`sync_alternatives`)."""
    note = _push_main_blocker(session, calendar, t, base, by, current)
    return " ".join(x for x in (note, sync_alternatives(session, calendar, t, base, by)) if x) or None


def _push_main_blocker(
    session: Session,
    calendar: CalDavCalendar,
    t: Appointment,
    base: str,
    by: str,
    current: tuple[Event, str | None] | None = None,
) -> str | None:
    """A Geplant Termin: without an event it gets its blocker (`block`); a blocker is kept up to
    date (created again if it went missing); an event with attendees is cancelled when the Termin
    went back to Geplant (`withdraw`, marked outdated by `workflow.back_to_planned`) and otherwise
    left as it is until the Termin is confirmed."""
    if not t.calendar_uid:
        return block(session, calendar, t, base, by)
    current = current or calendar.get(t.calendar_uid)
    if current is not None and not is_blocker(current[0]):
        return withdraw(session, calendar, t, by, base) if t.calendar_state == CAL_OUTDATED else None
    expected = expected_event(t, base, None, previous=current[0] if current else None, blocker=True)
    if expected is None:  # date removed: the blocker keeps the last known one
        t.calendar_state = CAL_OK
        hints.refresh(session, [t.id])
        return None
    if current is None:
        calendar.put(expected, create=True)
        t.calendar_state = CAL_OK
        _log(session, t, by, "als „Geplant“ wieder in den Kalender eingetragen (fehlte)", t.calendar_uid)
        hints.refresh(session, [t.id])
        return BLOCKED_NOTE
    actual, etag = current
    found = changes(expected, actual)
    t.calendar_state = CAL_OK
    if found:
        calendar.put(expected, etag=etag)
        what = ", ".join(what for what, _, _ in found)
        _log(session, t, by, f"Kalender aktualisiert ({what})", t.calendar_uid)
    hints.refresh(session, [t.id])
    return f"Kalender aktualisiert: {what}." if found else None


BLOCKED_NOTE = "Als „Geplant“ im Kalender eingetragen (ohne Einladungen)."

# --- Blockers of the alternative dates (WM-136, Alex 2026-12-01) ----------------------------------
# Each alternative date of a Geplant Termin gets its own blocker at its own times or else the
# Termin's (WM-139), under a UID derived from the Termin's (no column of its own):
# "<uid>-alternativ-YYYYMMDD-<id>" with the alternative's id, since several alternatives can share
# a date (migration 0022). The id stays while the alternative keeps its date (`workflow._keep_ids`),
# so a time change updates the blocker in place. v0.10.0 wrote "<uid>-alternativ-YYYYMMDD"
# (`legacy_alt_uid`): the check cancels those like any blocker no longer wanted and enters the new
# one. Saves create and update them; the check cancels the ones no longer wanted (alternative
# removed or moved to another date, Termin confirmed, cancelled), since only its listing shows which
# exist. Never deleted, nobody invited.

ALT_INFIX = "-alternativ-"
ALT_PREFIX = "Geplant (Alternativdatum): "


def alt_uid(uid: str, a: AlternativeDate) -> str:
    return f"{uid}{ALT_INFIX}{a.date:%Y%m%d}-{a.id}"


def legacy_alt_uid(uid: str, day: dt.date) -> str:
    """The UID of an alternative's blocker before migration 0022 (one alternative per date)."""
    return f"{uid}{ALT_INFIX}{day:%Y%m%d}"


def _alt_event(
    t: Appointment, base: str, a: AlternativeDate, uid: str, previous: Event | None
) -> Event | None:
    main = expected_event(t, base, None, previous=None, uid=uid, blocker=True)
    if main is None:
        return None
    begins, ends = a.times(t)
    timed = bool(begins and ends)  # otherwise all-day (WM-167)
    if timed:
        start, end = dt.datetime.combine(a.date, begins), dt.datetime.combine(a.date, ends)
    else:
        start, end = _whole_day(a.date)
    event = replace(
        main,
        summary=ALT_PREFIX + main.summary.removeprefix(BLOCKER_PREFIX),
        start=start,
        end=end,
        all_day=not timed,
        description="\n".join(
            [f"Alternativdatum zu {t.date:%d.%m.%Y}; noch nicht entschieden.", *main.description.splitlines()]
        ),
    )
    if previous is not None:
        event.sequence = previous.sequence + (1 if changes(event, previous) else 0)
    return event


def _wanted_alternatives(t: Appointment, today: dt.date | None) -> dict[str, AlternativeDate]:
    if not (t.calendar_uid and wants_blocker(t)):
        return {}
    main = (t.date, t.start_time, t.end_time)
    return {
        alt_uid(t.calendar_uid, a): a
        for a in t.alternatives
        if a.slot(t) != main and (today is None or a.date >= today)
    }


def sync_alternatives(
    session: Session,
    calendar: CalDavCalendar,
    t: Appointment,
    base: str,
    by: str,
    listed: dict[str, Event] | None = None,
    today: dt.date | None = None,
) -> str | None:
    """Create or update the blockers of the Termin's alternative dates. With `listed` (the check's
    listing) also cancel the ones of this Termin no longer wanted. Returns what happened."""
    if not t.calendar_uid:
        return None
    session.flush()  # alternatives just saved need their ids for the UIDs
    wanted = _wanted_alternatives(t, today)
    entered = updated = cancelled = 0
    for uid, a in wanted.items():
        day = a.date
        current = calendar.get(uid)  # not from `listed`: a push of this run may have just written it
        actual, etag = current if current else (None, None)
        expected = _alt_event(t, base, a, uid, actual)
        if actual is None:
            calendar.put(expected, create=True)
            _log(
                session,
                t,
                by,
                f"Alternativdatum {day:%d.%m.%Y} als „Geplant“ in den Kalender eingetragen",
                uid,
            )
            entered += 1
        elif changes(expected, actual):
            calendar.put(expected, etag=etag)
            _log(session, t, by, f"Alternativdatum {day:%d.%m.%Y} im Kalender aktualisiert", uid)
            updated += 1
    if listed is not None:
        prefix = f"{t.calendar_uid}{ALT_INFIX}"
        for uid, event in listed.items():
            if uid.startswith(prefix) and uid not in wanted and event.status != "CANCELLED":
                found = calendar.get(uid)
                if found is None:
                    continue
                actual, etag = found
                calendar.put(replace(actual, status="CANCELLED", sequence=actual.sequence + 1), etag=etag)
                _log(session, t, by, f"Alternativdatum {actual.start:%d.%m.%Y} im Kalender abgesagt", uid)
                cancelled += 1
    parts = []
    if entered:
        parts.append(f"{entered} Alternativdaten als „Geplant“ im Kalender eingetragen.")
    if updated:
        parts.append(f"{updated} Alternativdaten im Kalender aktualisiert.")
    if cancelled:
        parts.append(f"{cancelled} Alternativdaten im Kalender abgesagt.")
    return " ".join(parts) or None


def _delete_alternatives(calendar: CalDavCalendar, t: Appointment) -> int:
    """Delete the blockers of the Termin's alternative dates (before it is deleted; they invite
    nobody, WM-192), also ones still under the UID of v0.10.0 and ones already cancelled."""
    if not t.calendar_uid:
        return 0
    n = 0
    uids = (
        u
        for a in t.alternatives
        for u in (alt_uid(t.calendar_uid, a), legacy_alt_uid(t.calendar_uid, a.date))
    )
    for uid in dict.fromkeys(uids):
        found = calendar.get(uid)
        if found and is_blocker(found[0]):
            n += calendar.delete(uid)
    return n


def block(
    session: Session,
    calendar: CalDavCalendar,
    t: Appointment,
    base: str,
    by: str,
    today: dt.date | None = None,
) -> str | None:
    """Create the blocker of a Geplant Termin that has none (WM-136): no attendees, nobody mailed."""
    if t.calendar_uid or t.excluded or not wants_blocker(t, today):
        return None
    uid = new_uid(t)
    calendar.put(expected_event(t, base, None, uid=uid, blocker=True), create=True)
    t.calendar_uid, t.calendar_state = uid, CAL_OK
    _log(session, t, by, "als „Geplant“ in den Kalender eingetragen (ohne Einladungen)", uid)
    hints.refresh(session, [t.id])
    return BLOCKED_NOTE


def _cancel(calendar: CalDavCalendar, t: Appointment, note: str) -> bool:
    """Set the Termin's event to `STATUS:CANCELLED` with a note; False if there is none to cancel."""
    if not t.calendar_uid or (current := calendar.get(t.calendar_uid)) is None:
        return False
    actual, etag = current
    if actual.status == "CANCELLED":
        return False
    cancelled = replace(actual, status="CANCELLED", sequence=actual.sequence + 1)
    cancelled.description = "\n".join([note, *_description_lines(actual.description)])
    calendar.put(cancelled, etag=etag)
    return True


def remove_events(
    session: Session, calendar: CalDavCalendar, t: Appointment, base: str, by: str
) -> str | None:
    """Before a Termin is deleted (a Geplant one, or any app Termin when an admin deletes Termine or a
    course, WM-187). WM-192 (Alex, 2026-12-07): events that invite nobody are deleted, so a deleted
    Termin leaves nothing struck through behind: its blocker (cancelled or not), its alternatives'
    blockers and its mirror events. An event with attendees is cancelled instead, so they get the
    cancellation; one already cancelled stays as it is."""
    mirrored = _mirrors(session, t, by, gone=True)
    if _delete_alternatives(calendar, t):
        _log(session, t, by, "Alternativdaten aus dem Kalender gelöscht (Termin gelöscht)", t.calendar_uid)
    if not t.calendar_uid or (current := calendar.get(t.calendar_uid)) is None:
        return mirrored
    if is_blocker(current[0]):
        calendar.delete(t.calendar_uid)
        _log(session, t, by, "aus dem Kalender gelöscht (Termin gelöscht)", t.calendar_uid)
        note = "Kalendereintrag gelöscht."
    elif _cancel(calendar, t, "Termin gelöscht."):
        _log(session, t, by, "im Kalender abgesagt (Termin gelöscht)", t.calendar_uid)
        note = "Kalendereintrag abgesagt."
    else:
        return mirrored
    return " ".join(x for x in (note, mirrored) if x)


def withdraw(
    session: Session, calendar: CalDavCalendar, t: Appointment, by: str, base: str = ""
) -> str | None:
    """A Termin back in Geplant: its event is cancelled with a note (attendees get the cancellation)
    and unlinked; a new blocker under a new UID takes its place, so a later confirmation invites
    under a UID nobody saw cancelled."""
    uid = t.calendar_uid
    mirrored = _mirrors(session, t, by)  # Geplant, still linked: the mirror events are cancelled too
    cancelled = _cancel(calendar, t, "Termin wieder in Planung (nicht bestätigt).")
    lists._log(
        session,
        "appointments",
        t.id,
        "calendar_uid",
        uid,
        None,
        by,
        "im Kalender abgesagt (zurück auf „Geplant“)"
        if cancelled
        else "Kalendereintrag gelöst (zurück auf „Geplant“)",
    )
    t.calendar_uid, t.calendar_state = None, None
    t.calendar_responses = []
    try:
        blocked = block(session, calendar, t, base, by)
    except CalendarError:
        blocked = None  # the check creates it later
    hints.refresh(session, [t.id])
    note = "Kalendereintrag abgesagt (wieder geplant)." if cancelled else None
    return " ".join(x for x in (note, blocked, mirrored) if x) or None


def preview(calendar: CalDavCalendar, t: Appointment, base: str) -> list[tuple[str, str, str]] | None:
    """What "Kalender aktualisieren" would change; None if there is no event to compare."""
    if not t.calendar_uid or (current := calendar.get(t.calendar_uid)) is None:
        return None
    expected = _expected(t, base, calendar.organizer, current[0])
    return changes(expected, current[0]) if expected else None


# --- The check ------------------------------------------------------------------------------------


def _store_responses(session: Session, t: Appointment, event: Event) -> bool:
    """Keep the answers of the attendees as the event has them; True if anything changed."""
    team = {p.email.lower(): p for p, _ in _team(t) if p.email}
    seen = {a.email.lower(): a for a in event.attendees}
    changed = False
    for row in list(t.calendar_responses):
        if row.email not in seen:
            t.calendar_responses.remove(row)  # no longer invited: bookkeeping of the check
            changed = True
    existing = {r.email: r for r in t.calendar_responses}
    for email, a in seen.items():
        person = team.get(email)
        row = existing.get(email)
        if row is None:
            t.calendar_responses.append(
                CalendarResponse(email=email, person_id=person.id if person else None, partstat=a.partstat)
            )
            changed = True
        elif row.partstat != a.partstat or row.person_id != (person.id if person else None):
            row.partstat, row.person_id = a.partstat, person.id if person else None
            row.seen_at = dt.datetime.now(dt.UTC)
            changed = True
    return changed


AUTOMATIC = "Kalenderabgleich (automatisch)"  # who the check's own updates are by, in the Verlauf


@dataclass
class CheckResult:
    checked: int = 0
    missing: int = 0
    outdated: int = 0
    responses: int = 0
    orphans: int = 0
    pushed: list[str] = field(default_factory=list)  # "Termin 12: Kalender aktualisiert: Termin."
    failed: list[str] = field(default_factory=list)
    public: list[str] = field(default_factory=list)  # changes in the public calendar
    makerspace: list[str] = field(default_factory=list)  # in the internal Oberlab calendar (WM-163)
    entered: list[str] = field(default_factory=list)  # new blockers and automatic entries (WM-136)

    def summary(self) -> str:
        text = (
            f"{self.checked} events checked: {self.missing} missing, {self.outdated} outdated, "
            f"{self.responses} with new responses; {self.orphans} future events without a Termin"
        )
        if self.pushed:
            text += f"; pushed {len(self.pushed)}: " + " | ".join(self.pushed)
        if self.failed:
            text += f"; push failed {len(self.failed)}: " + " | ".join(self.failed)
        if self.entered:
            text += f"; entered {len(self.entered)}: " + " | ".join(self.entered)
        if self.public:
            text += f"; public calendar {len(self.public)}: " + " | ".join(self.public)
        if self.makerspace:
            text += f"; makerspace calendar {len(self.makerspace)}: " + " | ".join(self.makerspace)
        return text


def check(session: Session, calendar: CalDavCalendar, today: dt.date, base: str = "") -> CheckResult:
    """Compare the events with their Termine, read the responses, list events without a Termin, and
    push the pending changes: every Termin whose event is outdated gets it updated (`push`)."""
    result = CheckResult()
    now = dt.datetime.now(dt.UTC)
    events = {
        e.uid: e
        for e in calendar.events(today - dt.timedelta(days=1), today + dt.timedelta(days=LOOKAHEAD_DAYS))
    }
    linked = set(
        session.scalars(select(Appointment.calendar_uid).where(Appointment.calendar_uid.is_not(None)))
    )
    termine = session.scalars(
        select(Appointment)
        .where(
            Appointment.calendar_uid.is_not(None),
            Appointment.stage.in_((GEPLANT, *IN_CALENDAR, ABGESAGT)),
            (Appointment.date >= today) | Appointment.date.is_(None),
            ~Appointment.excluded,
        )
        .options(
            selectinload(Appointment.course).selectinload(Course.place),
            selectinload(Appointment.course).selectinload(Course.context),
            selectinload(Appointment.course).selectinload(Course.format),
            selectinload(Appointment.lead),
            selectinload(Appointment.support),
            selectinload(Appointment.calendar_responses),
        )
    ).all()
    changed_ids = []
    for t in termine:
        actual = events.get(t.calendar_uid)
        if actual is None:
            found = calendar.get(t.calendar_uid)  # moved out of the window, or gone
            actual = found[0] if found else None
        before = (t.calendar_state, [(r.email, r.partstat) for r in t.calendar_responses])
        result.checked += 1
        if t.stage == GEPLANT and actual is not None and not is_blocker(actual):
            # An event with attendees: outdated = back in Geplant, still to be cancelled
            # (`withdraw`); otherwise it stays as it is until the Termin is confirmed.
            result.outdated += t.calendar_state == CAL_OUTDATED
        elif t.stage == GEPLANT:
            # The blocker: created again when missing, updated when it differs (nobody is mailed).
            expected = expected_event(t, base, None, previous=actual, blocker=True)
            outdated = expected is not None and (actual is None or bool(changes(expected, actual)))
            t.calendar_state = CAL_OUTDATED if outdated else CAL_OK
            result.outdated += outdated
        elif actual is None:
            t.calendar_state = CAL_MISSING if t.stage != ABGESAGT else None
            result.missing += t.stage != ABGESAGT
        else:
            expected = _expected(t, base, calendar.organizer, actual)
            outdated = expected is None or bool(changes(expected, actual))
            t.calendar_state = CAL_OUTDATED if outdated else CAL_OK
            result.outdated += outdated
            if _store_responses(session, t, actual):
                result.responses += 1
        t.calendar_checked_at = now
        if before != (t.calendar_state, [(r.email, r.partstat) for r in t.calendar_responses]):
            changed_ids.append(t.id)

    pushed_ids = set()
    for t in termine:
        if t.calendar_state != CAL_OUTDATED:
            continue
        pushed_ids.add(t.id)  # `push` also brings its mirror events in line
        try:
            note = push(session, calendar, t, base, AUTOMATIC)
        except CalendarError as error:
            result.failed.append(f"Termin {t.id}: {error}")
            continue
        if note and t.calendar_state != CAL_OUTDATED:  # outdated: no times, nothing was written
            result.pushed.append(f"Termin {t.id}: {note}")

    for mirror in MIRRORS:
        _check_mirror(mirror, session, [t for t in termine if t.id not in pushed_ids], today, result)
    for t in termine:
        try:
            note = sync_alternatives(session, calendar, t, base, AUTOMATIC, listed=events, today=today)
        except CalendarError as error:
            result.failed.append(f"Termin {t.id} (Alternativdaten): {error}")
            continue
        if note:
            result.pushed.append(f"Termin {t.id}: {note}")
    _enter_new(session, calendar, today, base, result)

    seen = {
        uid: e
        for uid, e in events.items()
        if uid.split(ALT_INFIX)[0] not in linked and e.start.date() >= today and e.status != "CANCELLED"
    }
    for orphan in session.scalars(select(CalendarOrphan)):
        if orphan.uid not in seen and orphan.ignored_by is None:
            session.delete(orphan)  # bookkeeping of the check, not a record
    for uid, e in seen.items():
        row = session.get(CalendarOrphan, uid) or CalendarOrphan(uid=uid)
        row.summary, row.starts_at, row.ends_at, row.location, row.seen_at = (
            e.summary,
            e.start,
            e.end,
            e.location,
            now,
        )
        session.add(row)
    result.orphans = len(seen)
    session.flush()
    hints.refresh(session, changed_ids)
    return result


def _enter_new(
    session: Session, calendar: CalDavCalendar, today: dt.date, base: str, result: CheckResult
) -> None:
    """The check's entries: a blocker for each Geplant Termin with a date and without an event
    (WM-136; all-day without times, WM-167), and the event with invitations for each Bestätigt
    Termin with date, start and end that has none, however it got there (WM-167; until then only
    Termine confirmed in the app). Today or later only."""
    termine = session.scalars(
        select(Appointment)
        .where(
            Appointment.calendar_uid.is_(None),
            Appointment.date >= today,
            ~Appointment.excluded,
            (Appointment.stage == GEPLANT)
            | (
                (Appointment.stage == BESTAETIGT)
                & Appointment.start_time.is_not(None)
                & Appointment.end_time.is_not(None)
            ),
        )
        .order_by(Appointment.date, Appointment.start_time, Appointment.id)
    ).all()
    for t in termine:
        try:
            if t.stage == GEPLANT:
                note = block(session, calendar, t, base, AUTOMATIC, today)
                alternatives = sync_alternatives(session, calendar, t, base, AUTOMATIC, today=today)
                note = " ".join(x for x in (note, alternatives) if x) or None
            else:
                note = enter(session, calendar, t, base, AUTOMATIC)
        except CalendarError as error:
            result.failed.append(f"Termin {t.id}: {error}")
            continue
        if note:
            result.entered.append(f"Termin {t.id}: {note}")


def _check_mirror(
    mirror: Mirror, session: Session, termine: list[Appointment], today: dt.date, result: CheckResult
) -> None:
    """A mirror calendar's part of the check: one listing, then `sync_mirror` per Termin (e.g. a
    context or place newly marked, or unmarked, or a change the mirror missed while it was down)."""
    calendar = mirror.calendar()
    if calendar is None:
        return
    try:
        listed = calendar.events(today - dt.timedelta(days=1), today + dt.timedelta(days=LOOKAHEAD_DAYS))
    except CalendarError as error:
        result.failed.append(f"{mirror.name}: {error}")
        return
    found = {e.uid: e for e in listed}
    for t in termine:
        uid = mirror.uid(t)
        if uid is None:
            continue
        try:
            # Not listed: none, unless the Termin wants one (then ask, it may lie outside the window).
            wanted = mirror.wanted(t)
            current = (found[uid], None) if uid in found else (calendar.get(uid) if wanted else None)
            note = sync_mirror(mirror, session, t, AUTOMATIC, current=current)
        except CalendarError as error:
            result.failed.append(f"Termin {t.id} ({mirror.label}): {error}")
            continue
        if note:
            getattr(result, mirror.key).append(f"Termin {t.id}: {note}")


def responses(t: Appointment) -> list[tuple[str, str, str]]:
    """(name, e-mail, German answer) of the invited people, for the course page."""
    return [
        (r.person.short_name if r.person else r.email, r.email, PARTSTATS.get(r.partstat, r.partstat))
        for r in t.calendar_responses
    ]
