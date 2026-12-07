"""The course calendar over CalDAV with invitations (WM-110), against the fake calendar in
`metrics.caldav_fake` (a real HTTP server on localhost; no real calendar, nobody is mailed)."""

import datetime as dt
import os
import urllib.request
from dataclasses import replace
from urllib.parse import unquote

import pytest
import sqlalchemy as sa

from metrics import caldav_fake, hints, scheduler
from metrics.config import get_settings
from metrics.db import (
    CAL_MISSING,
    CAL_OK,
    CAL_OUTDATED,
    CAL_PENDING,
    Appointment,
    CalendarOrphan,
    CalendarResponse,
    HistoryEntry,
    StoredHint,
)
from metrics.planning import caldav, workflow
from metrics.planning.caldav import Attendee, Event
from tests.test_workflow import NEXT_WEEK, TODAY, World

# The tests plan their Termine relative to the fixed TODAY, so the jobs run on that day too.
NOW = dt.datetime.combine(TODAY, dt.time(8), tzinfo=dt.UTC)

ORGANIZER = "planung@example.org"


# --- iCalendar --------------------------------------------------------------------------------


def test_ics_round_trip_with_organizer_attendees_and_long_lines():
    event = Event(
        uid="zahlen-termin-7-ab12",
        summary="Löten; Teil 1, für Kinder · Grundschule",
        start=dt.datetime(2026, 11, 20, 9, 0),
        end=dt.datetime(2026, 11, 20, 11, 15),
        location="Grundschule Musterstadt",
        description="Kontext: Projekt A\\nKursleitung: Kim\n" + "x" * 200,
        status="TENTATIVE",
        organizer=ORGANIZER,
        attendees=[
            Attendee("kim@example.org", "Kim, K.", "ACCEPTED", "CHAIR"),
            Attendee("lea@example.org", "Lea"),
        ],
        sequence=3,
    )
    text = caldav.to_ics(event)
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    # Local time with its zone (Nextcloud's e-mails then show 09:00, not 08:00 UTC), and the zone's rules.
    assert "DTSTART;TZID=Europe/Berlin:20261120T090000" in text and "Z" not in text.split("DTSTART")[1][:30]
    assert text.index("BEGIN:VTIMEZONE") < text.index("BEGIN:VEVENT") and "TZID:Europe/Berlin" in text
    summer = caldav.to_ics(replace(event, start=dt.datetime(2026, 7, 1, 9), end=dt.datetime(2026, 7, 1, 11)))
    assert "DTSTART;TZID=Europe/Berlin:20260701T090000" in summer
    assert caldav.parse_ics(summer)[0].start == dt.datetime(2026, 7, 1, 9)  # read back as the same local time
    assert (
        'ATTENDEE;CN="Kim, K.";ROLE=CHAIR;PARTSTAT=ACCEPTED;RSVP=TRUE:mailto:kim@example.org'
        in text.replace("\r\n ", "")
    )
    (back,) = caldav.parse_ics(text)
    assert back == event


def test_ics_reads_tzid_folded_lines_and_alarms():
    text = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:extern-1\r\nDTSTART;TZID=Europe/Berlin:20261120T090000\r\n"
        "DTEND;TZID=Europe/Berlin:20261120T100000\r\nSUMMARY:Laser\r\n cutter\r\n"
        "ATTENDEE;PARTSTAT=DECLINED:MAILTO:kim@example.org\r\n"
        "BEGIN:VALARM\r\nDESCRIPTION:Erinnerung\r\nEND:VALARM\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    (event,) = caldav.parse_ics(text)
    assert (event.summary, event.start, event.description) == (
        "Lasercutter",
        dt.datetime(2026, 11, 20, 9),
        None,
    )
    assert [(a.email, a.partstat) for a in event.attendees] == [("kim@example.org", "DECLINED")]


# --- Against the fake calendar ----------------------------------------------------------------


@pytest.fixture
def fake(monkeypatch):
    server, calendar, url = caldav_fake.serve()
    monkeypatch.setenv("CALDAV_URL", url)
    monkeypatch.setenv("CALDAV_ORGANIZER", ORGANIZER)
    get_settings.cache_clear()
    yield calendar
    server.shutdown()
    get_settings.cache_clear()


@pytest.fixture
def world(db, instance):
    from metrics.ingest import store

    store.seed_reference(db, instance)
    return World(db)


def _confirmed(world, **extra):
    db = world.db
    t = workflow.create(db, world.basics(support=[str(world.lea.id)], **extra), "Kim")
    workflow.confirm(db, t, None, "Kim")
    return t


def _outbox(fake) -> list[tuple[str, str, str]]:
    sent = [(m.method, m.to, m.kind) for m in fake.outbox]
    fake.outbox.clear()
    return sent


def test_invitations_updates_removal_and_cancellation(world, fake):
    db = world.db
    calendar = caldav.get_calendar()
    t = _confirmed(world)
    message = caldav.enter(db, calendar, t, "https://zahlen.example", "Kim")
    assert message == "In den Kalender eingetragen. Eingeladen: Kim, Lea."
    assert t.calendar_state == CAL_OK and t.calendar_uid.startswith(f"zahlen-termin-{t.id}-")
    event = fake.event(t.calendar_uid)
    assert (event.organizer, event.status, event.sequence) == (ORGANIZER, "CONFIRMED", 0)
    assert [(a.email, a.role) for a in event.attendees] == [
        ("kim@example.org", "CHAIR"),
        ("lea@example.org", "REQ-PARTICIPANT"),
    ]
    assert (
        f"Termin-ID: {t.id}" in event.description
        and f"/planung/{t.course_id}?termin={t.id}" in event.description
    )
    assert _outbox(fake) == [
        ("REQUEST", "kim@example.org", "Einladung"),
        ("REQUEST", "lea@example.org", "Einladung"),
    ]
    with pytest.raises(caldav.CalendarError):
        calendar.put(event, create=True)  # never overwrites an existing event by accident

    # A save without calendar changes sends nothing.
    workflow.save(db, t, world.basics(support=[str(world.lea.id)], note="Laptops mitbringen"), "Kim")
    assert caldav.push(db, calendar, t, "https://zahlen.example", "Kim") is None and _outbox(fake) == []

    # Kim accepts; then the time changes: an update to both, answers start again.
    urllib.request.urlopen(
        urllib.request.Request(
            f"{calendar.url.removesuffix('/cal/')}/_antwort?uid={t.calendar_uid}&email=kim@example.org&partstat=ACCEPTED",
            method="POST",
        )
    )
    workflow.save(
        db, t, world.basics(support=[str(world.lea.id)], start_time="10:00", end_time="12:00"), "Kim"
    )
    note = caldav.push(db, calendar, t, "https://zahlen.example", "Kim")
    assert note == "Kalender aktualisiert: Termin."
    event = fake.event(t.calendar_uid)
    assert (event.start.hour, event.sequence) == (10, 1)
    assert {a.partstat for a in event.attendees} == {"NEEDS-ACTION"}
    assert _outbox(fake) == [
        ("REQUEST", "kim@example.org", "Aktualisierung"),
        ("REQUEST", "lea@example.org", "Aktualisierung"),
    ]

    # Lea leaves the team: she gets a cancellation, Kim nothing (only the attendee list changed).
    workflow.save(db, t, world.basics(start_time="10:00", end_time="12:00"), "Kim")
    assert caldav.push(db, calendar, t, "", "Kim") == "Kalender aktualisiert: Eingeladen, Beschreibung."
    assert _outbox(fake) == [("CANCEL", "lea@example.org", "Absage")]

    # Cancelling the Termin cancels the event; nothing is deleted.
    workflow.cancel(db, t, "Schule geschlossen", "Kim")
    assert caldav.push(db, calendar, t, "", "Kim") == "Kalendereintrag abgesagt."
    event = fake.event(t.calendar_uid)
    assert event.status == "CANCELLED" and "Abgesagt: Schule geschlossen" in event.description
    assert _outbox(fake) == [("CANCEL", "kim@example.org", "Absage")]
    assert fake.deletes == 0 and not any(r.startswith("DELETE") for r in fake.requests)
    reasons = db.scalars(sa.select(HistoryEntry.reason).where(HistoryEntry.field == "calendar_uid")).all()
    assert (
        reasons[0].startswith("in den Kalender eingetragen, eingeladen: Kim, Lea")
        and "im Kalender abgesagt" in reasons
    )


def test_check_finds_missing_outdated_answers_and_events_without_termin(world, fake):
    db = world.db
    calendar = caldav.get_calendar()
    t = _confirmed(world)
    caldav.enter(db, calendar, t, "", "Kim")
    other = _confirmed(world, start_time="13:00", end_time="14:00", lead=world.sam.id)
    caldav.enter(db, calendar, other, "", "Kim")
    # Someone moves one event in the calendar, Lea declines, and a foreign event appears.
    moved = fake.event(other.calendar_uid)
    moved.start += dt.timedelta(hours=1)
    moved.end += dt.timedelta(hours=1)
    fake.store(f"{other.calendar_uid}.ics", caldav.to_ics(moved))
    fake.answer(t.calendar_uid, "lea@example.org", "DECLINED")
    foreign = Event(
        "extern-laser",
        "Lasercutter-Wartung · Makerspace",
        dt.datetime.combine(NEXT_WEEK, dt.time(15)),
        dt.datetime.combine(NEXT_WEEK, dt.time(16)),
        "Makerspace",
    )
    fake.store("extern-laser.ics", caldav.to_ics(foreign))
    # The check finds the moved event and puts the Termin's time back itself (2026-11-13).
    _outbox(fake)
    result = caldav.check(db, calendar, TODAY)
    counts = (result.checked, result.missing, result.outdated, result.responses, result.orphans)
    assert counts == (2, 0, 1, 1, 1)
    assert result.pushed == [f"Termin {other.id}: Kalender aktualisiert: Termin."] and not result.failed
    assert (t.calendar_state, other.calendar_state) == (CAL_OK, CAL_OK)
    assert fake.event(other.calendar_uid).start.hour == 13
    assert _outbox(fake) == [
        ("REQUEST", "lea@example.org", "Aktualisierung"),
        ("REQUEST", "sam@example.org", "Aktualisierung"),
    ]
    assert "pushed 1: Termin" in result.summary()
    rows = db.scalars(sa.select(CalendarResponse).where(CalendarResponse.appointment_id == t.id)).all()
    assert {(r.email, r.partstat, r.person_id) for r in rows} == {
        ("kim@example.org", "NEEDS-ACTION", world.kim.id),
        ("lea@example.org", "DECLINED", world.lea.id),
    }
    stored = {(h.appointment_id, h.rule) for h in db.scalars(sa.select(StoredHint))}
    assert (t.id, "einladung-abgelehnt") in stored and (other.id, "kalender") not in stored
    by = db.scalars(
        sa.select(HistoryEntry.changed_by).where(
            HistoryEntry.row_id == other.id, HistoryEntry.field == "calendar_uid"
        )
    ).all()
    assert by[-1] == caldav.AUTOMATIC
    # What "Kalender aktualisieren" would change, shown on the course page.
    moved = fake.event(other.calendar_uid)
    moved.start += dt.timedelta(hours=1)
    moved.end += dt.timedelta(hours=1)
    fake.store(f"{other.calendar_uid}.ics", caldav.to_ics(moved))
    assert caldav.preview(calendar, other, "") == [
        ("Termin", f"{NEXT_WEEK:%d.%m.%Y} 14:00–15:00", f"{NEXT_WEEK:%d.%m.%Y} 13:00–14:00")
    ]
    orphan = db.get(CalendarOrphan, "extern-laser")
    assert (orphan.summary, orphan.starts_at.hour) == ("Lasercutter-Wartung · Makerspace", 15)

    # "Kalender aktualisieren" puts the Termin's time back; a deleted event is missing.
    caldav.push(db, calendar, other, "", "Kim")
    del fake.objects[f"{t.calendar_uid}.ics"]
    result = caldav.check(db, calendar, TODAY)
    assert (t.calendar_state, other.calendar_state, result.missing) == (CAL_MISSING, CAL_OK, 1)
    assert hints.RULES["kalender"].check(t, None) == ["Kalendereintrag fehlt (war eingetragen)"]
    # Entering it again recreates it under the same UID.
    uid = t.calendar_uid
    caldav.enter(db, calendar, t, "", "Kim")
    assert t.calendar_uid == uid and fake.event(uid) is not None and t.calendar_state == CAL_OK


def _post(client, t, **data):
    """Save the course page of `t`; returns the decoded flash message of the redirect."""
    response = client.post(f"/planung/{t.course_id}", data={**data, "termin": t.id}, follow_redirects=False)
    assert response.status_code == 303, response.text
    return unquote(response.headers["location"])


def test_a_geplant_termin_has_a_blocker_that_becomes_the_invitation(world, fake, monkeypatch):
    """WM-136 (Alex, 2026-12-01): a Geplant Termin with times stands in the calendar as "Geplant: …"
    without anyone invited; confirmed, the same event becomes the invitation with the next check."""
    from tests.test_lists import _team

    monkeypatch.setattr("metrics.web.planning.today", lambda: TODAY)
    db = world.db
    calendar = caldav.get_calendar()
    planned = workflow.create(db, world.basics(support=[str(world.lea.id)]), "Kim")
    with pytest.raises(caldav.CalendarError, match="Nur bestätigte Termine"):
        caldav.enter(db, calendar, planned, "", "Kim")
    db.commit()
    client = _team(monkeypatch)
    data = {**{k: v[0] for k, v in world.basics().items()}, "support": [str(world.lea.id)]}
    assert "Als „Geplant“ im Kalender eingetragen (ohne Einladungen)." in _post(client, planned, **data)
    db.expire_all()
    t = db.get(Appointment, planned.id)
    uid = t.calendar_uid
    blocker = fake.event(uid)
    assert blocker.summary.startswith(caldav.BLOCKER_PREFIX) and blocker.status == "TENTATIVE"
    assert (blocker.organizer, blocker.attendees) == (None, [])
    assert _outbox(fake) == []
    assert "Steht als „Geplant“ im Kalender, ohne Einladungen" in client.get(f"/planung/{t.course_id}").text

    # A change moves the blocker; still nobody is mailed.
    assert "Kalender aktualisiert: Termin" in _post(client, t, **(data | {"start_time": "10:00"}))
    assert fake.event(uid).start.hour == 10 and _outbox(fake) == []

    # Confirmed: no invitation yet (time for corrections); the page says when it comes.
    message = _post(client, t, **(data | {"start_time": "10:00", "dann": "confirm"}))
    assert caldav.PENDING_NOTE in message
    db.expire_all()
    t = db.get(Appointment, planned.id)
    assert t.calendar_state == CAL_PENDING and fake.event(uid).status == "TENTATIVE" and _outbox(fake) == []
    page = client.get(f"/planung/{t.course_id}").text
    assert "Steht noch als „Geplant“ im Kalender" in page and "In Kalender eintragen" in page
    assert not db.scalars(sa.select(StoredHint).where(StoredHint.appointment_id == t.id)).all()

    # The check turns the same event into the invitation.
    result = caldav.check(db, calendar, TODAY)
    assert result.pushed == [f"Termin {t.id}: Im Kalender bestätigt. Eingeladen: Kim, Lea."]
    event = fake.event(uid)
    assert (event.status, event.organizer, event.summary) == ("CONFIRMED", ORGANIZER, blocker.summary[9:])
    assert _outbox(fake) == [
        ("REQUEST", "kim@example.org", "Einladung"),
        ("REQUEST", "lea@example.org", "Einladung"),
    ]
    assert t.calendar_state == CAL_OK and t.calendar_uid == uid
    assert caldav.check(db, calendar, TODAY).pushed == [] and _outbox(fake) == []


def test_going_back_to_geplant_cancels_the_invitation_and_leaves_a_new_blocker(world, fake, monkeypatch):
    """Back to Geplant cancels the event with a note and unlinks it; a new blocker under a new UID
    takes its place, so confirming again never re-sends a UID the attendees saw cancelled."""
    from tests.test_lists import _team

    monkeypatch.setattr("metrics.web.planning.today", lambda: TODAY)
    db = world.db
    calendar = caldav.get_calendar()
    t = _confirmed(world, start_time="13:00", end_time="14:00")
    caldav.enter(db, calendar, t, "", "Kim")
    uid = t.calendar_uid
    db.commit()
    _outbox(fake)
    client = _team(monkeypatch)
    response = client.post(
        f"/planung/{t.course_id}/aktion", data={"action": "back", "termin": t.id}, follow_redirects=False
    )
    assert "Kalendereintrag abgesagt (wieder geplant). Als „Geplant“ im Kalender eingetragen" in unquote(
        response.headers["location"]
    )
    event = fake.event(uid)
    assert event.status == "CANCELLED" and event.description.startswith("Termin wieder in Planung")
    assert _outbox(fake) == [("CANCEL", "kim@example.org", "Absage"), ("CANCEL", "lea@example.org", "Absage")]
    db.expire_all()
    t = db.get(Appointment, t.id)
    assert t.calendar_uid not in (None, uid) and t.calendar_responses == []
    blocker = fake.event(t.calendar_uid)
    assert (blocker.status, blocker.attendees) == ("TENTATIVE", [])
    reasons = db.scalars(
        sa.select(HistoryEntry.reason).where(
            HistoryEntry.row_id == t.id, HistoryEntry.field == "calendar_uid"
        )
    ).all()
    assert "im Kalender abgesagt (zurück auf „Geplant“)" in reasons
    # Confirmed again: the new blocker becomes the invitation; the cancelled event stays.
    workflow.confirm(db, t, None, "Kim")
    assert caldav.enter(db, calendar, t, "", "Kim") == "Im Kalender bestätigt. Eingeladen: Kim, Lea."
    assert fake.event(uid).status == "CANCELLED"
    assert [m[2] for m in _outbox(fake)] == ["Einladung", "Einladung"] and fake.deletes == 0


def test_back_to_geplant_while_the_calendar_is_down_is_pending(world, fake):
    db = world.db
    calendar = caldav.get_calendar()
    t = _confirmed(world)
    caldav.enter(db, calendar, t, "", "Kim")
    workflow.back_to_planned(db, t, "Kim")
    assert t.calendar_state == CAL_OUTDATED
    stored = db.scalars(sa.select(StoredHint.text).where(StoredHint.appointment_id == t.id)).all()
    assert "Kalendereintrag noch nicht abgesagt (Termin wieder geplant)" in stored


def test_linked_events_of_geplant_termine(world, fake):
    """A Geplant Termin linked to an event with attendees (entered before 2026-11-13) keeps it
    untouched; one linked to an event without attendees (from "Prüfen") makes it its blocker; a
    missing blocker is created again."""
    db = world.db
    calendar = caldav.get_calendar()
    start = dt.datetime.combine(NEXT_WEEK, dt.time(13))
    invited = Event(
        "alt-1",
        "Alter Eintrag",
        start,
        start + dt.timedelta(hours=1),
        organizer=ORGANIZER,
        attendees=[Attendee("kim@example.org", "Kim")],
    )
    fake.store("alt-1.ics", caldav.to_ics(invited))
    fake.store("extern-1.ics", caldav.to_ics(Event("extern-1", "Ferienkurs", start, invited.end)))
    old = workflow.create(db, world.basics(start_time="13:00", end_time="14:00"), "Kim")
    linked = workflow.create(db, world.basics(start_time="13:00", end_time="14:00"), "Kim")
    gone = workflow.create(db, world.basics(start_time="15:00", end_time="16:00"), "Kim")
    old.calendar_uid, linked.calendar_uid, gone.calendar_uid = "alt-1", "extern-1", "weg-1"
    for t in (old, linked, gone):
        t.calendar_state = CAL_OK
    db.flush()
    _outbox(fake)
    assert caldav.push(db, calendar, old, "", "Kim") is None
    assert fake.event("alt-1") == invited
    assert caldav.push(db, calendar, linked, "", "Kim").startswith("Kalender aktualisiert: ")
    assert fake.event("extern-1").summary.startswith(caldav.BLOCKER_PREFIX)
    assert caldav.push(db, calendar, gone, "", "Kim") == caldav.BLOCKED_NOTE
    assert fake.event("weg-1").status == "TENTATIVE"
    assert _outbox(fake) == [] and fake.deletes == 0
    # The check finds nothing more to do.
    result = caldav.check(db, calendar, TODAY)
    assert (result.outdated, result.pushed, result.entered) == (0, [], [])


def test_the_check_enters_every_bestaetigt_termin_also_the_transferred_ones(world, fake):
    """WM-167 (Alex, 2026-12-01): the check enters every Bestätigt Termin from today on with date,
    start and end and no event, with invitations, also one transferred from Slack (no Verlauf row
    of a stage change; until WM-167 a person had to enter those)."""
    db = world.db
    calendar = caldav.get_calendar()
    confirmed = _confirmed(world)
    transferred = workflow.create(
        db, world.basics(start_time="15:00", end_time="16:00", lead=world.sam.id), "Kim"
    )
    transferred.stage = workflow.BESTAETIGT  # as the Slack transfer stores it: no stage change
    planned = workflow.create(db, world.basics(start_time="17:00", end_time="18:00"), "Kim")
    db.flush()
    result = caldav.check(db, calendar, TODAY)
    assert result.entered == [
        f"Termin {confirmed.id}: In den Kalender eingetragen. Eingeladen: Kim, Lea.",
        f"Termin {transferred.id}: In den Kalender eingetragen. Eingeladen: Sam.",
        f"Termin {planned.id}: {caldav.BLOCKED_NOTE}",
    ]
    assert "entered 3: Termin" in result.summary()
    event = fake.event(transferred.calendar_uid)
    assert (event.status, event.organizer, event.all_day) == ("CONFIRMED", ORGANIZER, False)
    assert _outbox(fake) == [
        ("REQUEST", "kim@example.org", "Einladung"),
        ("REQUEST", "lea@example.org", "Einladung"),
        ("REQUEST", "sam@example.org", "Einladung"),
    ]
    by = db.scalars(
        sa.select(HistoryEntry.changed_by).where(
            HistoryEntry.row_id == confirmed.id, HistoryEntry.field == "calendar_uid"
        )
    ).all()
    assert by == [caldav.AUTOMATIC]
    again = caldav.check(db, calendar, TODAY)
    assert (again.entered, again.pushed) == ([], []) and _outbox(fake) == []


def test_a_cancelled_termin_cancels_its_blocker_and_a_deleted_one_deletes_it(world, fake):
    """Confirmed but cancelled before the check invited anyone: the blocker is cancelled, nobody
    mailed. A deleted Geplant Termin deletes its blocker (WM-192): it invites nobody, and a
    struck-through entry of a Termin that no longer exists only misleads."""
    db = world.db
    calendar = caldav.get_calendar()
    t = workflow.create(db, world.basics(support=[str(world.lea.id)]), "Kim")
    assert caldav.push(db, calendar, t, "", "Kim") == caldav.BLOCKED_NOTE
    workflow.confirm(db, t, None, "Kim")
    assert caldav.push(db, calendar, t, "", "Kim", defer=True) == caldav.PENDING_NOTE
    workflow.cancel(db, t, "Schule geschlossen", "Kim")
    assert caldav.push(db, calendar, t, "", "Kim") == "Kalendereintrag abgesagt."
    event = fake.event(t.calendar_uid)
    assert event.status == "CANCELLED" and event.summary.startswith(caldav.BLOCKER_PREFIX)
    assert event.attendees == [] and "Abgesagt: Schule geschlossen" in event.description
    other = workflow.create(db, world.basics(start_time="13:00", end_time="14:00"), "Kim")
    caldav.push(db, calendar, other, "", "Kim")
    assert caldav.remove_events(db, calendar, other, "", "Kim") == "Kalendereintrag gelöscht."
    assert fake.event(other.calendar_uid) is None
    assert _outbox(fake) == [] and fake.deletes == 1
    # No blocker once cancelled, nor for a day in the past.
    assert not caldav.wants_blocker(t) and caldav.wants_blocker(other, NEXT_WEEK)
    assert not caldav.wants_blocker(other, NEXT_WEEK + dt.timedelta(days=1))


def test_deleting_a_planned_termin_cancels_its_event(world, fake, monkeypatch):
    from tests.test_lists import _team

    db = world.db
    t = _confirmed(world)
    caldav.enter(db, caldav.get_calendar(), t, "", "Kim")
    t.stage = workflow.GEPLANT  # entered before Geplant Termine stopped going into the calendar
    db.commit()
    _outbox(fake)
    client = _team(monkeypatch)
    response = client.post(
        f"/planung/{t.course_id}/aktion",
        data={"action": "delete", "termin": t.id, "really": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303 and "Kalendereintrag%20abgesagt" in response.headers["location"]
    event = fake.event(t.calendar_uid)
    assert event.status == "CANCELLED" and event.description.startswith("Termin gelöscht.")
    assert _outbox(fake) == [("CANCEL", "kim@example.org", "Absage"), ("CANCEL", "lea@example.org", "Absage")]
    assert fake.deletes == 0


def test_course_page_enters_and_updates_the_calendar(world, fake, monkeypatch):
    from tests.test_lists import _team

    db = world.db
    t = _confirmed(world)
    db.commit()
    client = _team(monkeypatch)
    page = client.get(f"/planung/{t.course_id}").text
    assert "In Kalender eintragen" in page and "Kursleitung und Unterstützung werden" in page
    response = client.post(
        f"/planung/{t.course_id}/aktion", data={"action": "calendar", "termin": t.id}, follow_redirects=False
    )
    assert "Eingeladen%3A%20Kim%2C%20Lea" in response.headers["location"]
    page = client.get(f"/planung/{t.course_id}").text
    assert "Im Kalender eingetragen" in page and "Kim: <span" in page and "noch keine Antwort" in page
    _outbox(fake)
    # Saving a new time updates the event and tells the attendees.
    data = {
        **{k: v[0] for k, v in world.basics(support=[str(world.lea.id)], start_time="08:00").items()},
        "support": [str(world.lea.id)],
        "termin": t.id,
    }
    response = client.post(f"/planung/{t.course_id}", data=data, follow_redirects=False)
    assert "Kalender%20aktualisiert%3A%20Termin" in response.headers["location"]
    assert [m[2] for m in _outbox(fake)] == ["Aktualisierung", "Aktualisierung"]
    # An event changed in the calendar: the page shows what the update would change.
    db.expire_all()
    uid = db.get(type(t), t.id).calendar_uid
    changed = fake.event(uid)
    changed.location = "Turnhalle"
    fake.store(f"{uid}.ics", caldav.to_ics(changed))
    db.get(type(t), t.id).calendar_state = CAL_OUTDATED  # as the check finds it, before it pushes
    db.commit()
    page = client.get(f"/planung/{t.course_id}").text
    assert "Kalender aktualisieren" in page and "<del>Turnhalle</del>" in page
    # The next check run puts the place back itself.
    assert scheduler.check_calendar(NOW).startswith(
        "1 events checked: 0 missing, 1 outdated, 0 with new responses; "
        f"0 future events without a Termin; pushed 1: Termin {t.id}"
    )
    assert fake.event(uid).location == "Grundschule Musterstadt, Schulweg 1"  # with the address


def test_calendar_job_pushes_what_failed_while_the_calendar_was_down(world, fake, monkeypatch):
    """Calendar down: the change is saved and the event marked outdated; calendar back: the
    scheduler job updates it once, writes a Verlauf row and names it in job_runs. A transferred
    Bestätigt Termin is entered too (WM-167); nothing deleted, events without a Termin untouched."""
    from metrics.db import JobRun
    from tests.test_lists import _team

    db = world.db
    calendar = caldav.get_calendar()
    t = _confirmed(world)
    caldav.enter(db, calendar, t, "", "Kim")
    transferred = workflow.create(
        db, world.basics(start_time="15:00", end_time="16:00", lead=world.sam.id), "Kim"
    )
    transferred.stage = workflow.BESTAETIGT  # as transferred from Slack: no stage change in the Verlauf
    cancelled = _confirmed(world, start_time="17:00", end_time="18:00", lead=world.sam.id)
    caldav.enter(db, calendar, cancelled, "", "Kim")
    foreign = Event(
        "extern-1",
        "Laser",
        dt.datetime.combine(NEXT_WEEK, dt.time(7)),
        dt.datetime.combine(NEXT_WEEK, dt.time(8)),
    )
    fake.store("extern-1.ics", caldav.to_ics(foreign))
    db.commit()
    _outbox(fake)

    def down(self, *args, **kwargs):
        raise caldav.CalendarError("Der Kalender ist nicht erreichbar.")

    client = _team(monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(caldav.CalDavCalendar, "_request", down)
        data = {
            **{k: v[0] for k, v in world.basics(start_time="10:00", end_time="12:15").items()},
            "support": [str(world.lea.id)],
            "termin": t.id,
        }
        response = client.post(f"/planung/{t.course_id}", data=data, follow_redirects=False)
        assert "Kalender%20nicht%20aktualisiert" in response.headers["location"]
        response = client.post(
            f"/planung/{cancelled.course_id}/aktion",
            data={"action": "cancel", "termin": cancelled.id, "reason": "Krank"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        # The job fails while the calendar is down, and says so in job_runs.
        assert scheduler.run_job(scheduler.JOBS[-1], NOW) is False
    db.expire_all()
    assert {db.get(type(t), i).calendar_state for i in (t.id, cancelled.id)} == {CAL_OUTDATED}
    assert _outbox(fake) == []

    # Back: one run pushes both, once each.
    assert scheduler.run_job(scheduler.JOBS[-1], NOW) is True
    message = db.scalars(
        sa.select(JobRun.message).where(JobRun.job == "calendar").order_by(JobRun.id.desc())
    ).first()
    assert f"pushed 2: Termin {t.id}: Kalender aktualisiert: Termin." in message
    assert f"Termin {cancelled.id}: Kalendereintrag abgesagt." in message
    assert sorted(_outbox(fake)) == [
        ("CANCEL", "lea@example.org", "Absage"),
        ("CANCEL", "sam@example.org", "Absage"),
        ("REQUEST", "kim@example.org", "Aktualisierung"),
        ("REQUEST", "lea@example.org", "Aktualisierung"),
        ("REQUEST", "sam@example.org", "Einladung"),  # the transferred Termin, entered (WM-167)
    ]
    event = fake.event(db.get(type(t), t.id).calendar_uid)
    assert (event.start.hour, event.sequence) == (10, 1)
    assert db.get(type(transferred), transferred.id).calendar_uid is not None
    assert fake.event("extern-1").summary == "Laser" and fake.deletes == 0
    # Nothing left to push: the next run sends nothing.
    scheduler.run_job(scheduler.JOBS[-1], NOW)
    assert _outbox(fake) == []


def test_calendar_job_without_a_calendar(db):
    assert scheduler.check_calendar(dt.datetime.now(dt.UTC)) == "no calendar configured (CALDAV_URL)"
    assert "calendar" in [job.name for job in scheduler.JOBS]


def test_pruefen_lists_events_without_termin(world, fake, monkeypatch):
    from tests.test_lists import _admin

    monkeypatch.setattr("metrics.web.pruefen.today", lambda: TODAY)
    db = world.db
    foreign = Event(
        "extern-1",
        "Ferienkurs · Makerspace",
        dt.datetime.combine(NEXT_WEEK, dt.time(9)),
        dt.datetime.combine(NEXT_WEEK, dt.time(12)),
        "Makerspace",
    )
    fake.store("extern-1.ics", caldav.to_ics(foreign))
    fake.store("extern-2.ics", caldav.to_ics(Event("extern-2", "Teamtreffen", foreign.start, foreign.end)))
    world.kim.login_subject = "off"  # the login of AUTH_MODE=off is Kim's
    db.commit()
    client = _admin(monkeypatch)
    checked = client.post("/pruefen/kalender/pruefen", follow_redirects=False)
    assert "Kalender%20gepr%C3%BCft" in checked.headers["location"]
    html = client.get("/pruefen").text
    assert "Ferienkurs · Makerspace" in html and "Teamtreffen" in html
    client.post("/pruefen/kalender/ignorieren", data={"uid": "extern-2"})
    response = client.post("/pruefen/kalender/kurs", data={"uid": "extern-1"}, follow_redirects=False)
    assert response.status_code == 303
    db.expire_all()
    t = db.scalars(sa.select(caldav.Appointment).where(caldav.Appointment.calendar_uid == "extern-1")).one()
    assert (t.date, t.start_time, t.course.place, t.course.note) == (
        NEXT_WEEK,
        dt.time(9),
        world.makerspace,
        "Ferienkurs",
    )
    assert t.course.created_by_id == world.kim.id  # who created the course (WM-138)
    html = client.get("/pruefen").text
    assert "Nicht mehr gemeldet: Teamtreffen" in html and "Ferienkurs · Makerspace" not in html
    assert fake.event("extern-1").summary == "Ferienkurs · Makerspace"  # the event itself is untouched


# --- The public calendar (option a, Alex 2026-11-19) -------------------------------------------


@pytest.fixture
def public(fake, monkeypatch):
    """A second fake calendar as the public one (same login, its own address)."""
    server, calendar, url = caldav_fake.serve()
    monkeypatch.setenv("CALDAV_PUBLIC_URL", url)
    get_settings.cache_clear()
    yield calendar
    server.shutdown()
    get_settings.cache_clear()


def test_public_calendar_follows_the_internal_event_without_names(world, fake, public):
    db = world.db
    calendar = caldav.get_calendar()
    world.context.public_calendar = True  # e.g. Ferienprogramm
    t = _confirmed(world)
    note = caldav.enter(db, calendar, t, "https://kurse.example", "Kim")
    assert note.endswith("Im öffentlichen Kalender eingetragen.")
    from metrics.web import planning as planning_web

    assert planning_web.calendar_context(None, t)["public"]  # the course page says so
    uid = f"{t.calendar_uid}-oeffentlich"
    shown = public.event(uid)
    assert (shown.summary, shown.location, shown.description) == (
        "Löten",
        "Grundschule Musterstadt, Schulweg 1",
        "Projekt A",
    )
    # Nothing about people or the planning: no organizer, no attendees, no link, no IDs.
    text = public.objects[f"{uid}.ics"][0]
    for private in ("Kim", "Lea", "example.org", "ORGANIZER", "ATTENDEE", "Termin-ID", "kurse.example"):
        assert private not in text, private
    assert public.outbox == []  # nobody is mailed from the public calendar
    assert [m.to for m in fake.outbox] == ["kim@example.org", "lea@example.org"]  # the team, as before

    # A new time: both events follow; the public one only once.
    later = world.basics(support=[str(world.lea.id)], start_time="10:00", end_time="12:00")
    workflow.save(db, t, later, "Kim")
    note = caldav.push(db, calendar, t, "", "Kim")
    assert note == "Kalender aktualisiert: Termin. Öffentlicher Kalender aktualisiert."
    assert (public.event(uid).start.hour, public.event(uid).sequence) == (10, 1)
    assert caldav.push(db, calendar, t, "", "Kim") is None

    # The context no longer asks for it: the check cancels the public event (never deletes it).
    world.context.public_calendar = False
    result = caldav.check(db, calendar, TODAY)
    assert result.public == [f"Termin {t.id}: Im öffentlichen Kalender abgesagt."]
    assert public.event(uid).status == "CANCELLED"
    # Marked again: it comes back; a second check changes nothing.
    world.context.public_calendar = True
    assert caldav.check(db, calendar, TODAY).public == [f"Termin {t.id}: Öffentlicher Kalender aktualisiert."]
    assert public.event(uid).status == "CONFIRMED" and caldav.check(db, calendar, TODAY).public == []

    # Cancelling the Termin cancels both events; nothing is deleted anywhere.
    workflow.cancel(db, t, "Schule geschlossen", "Kim")
    note = caldav.push(db, calendar, t, "", "Kim")
    assert note == "Kalendereintrag abgesagt. Im öffentlichen Kalender abgesagt."
    assert public.event(uid).status == "CANCELLED"
    assert public.deletes == fake.deletes == 0
    reasons = db.scalars(sa.select(HistoryEntry.reason).where(HistoryEntry.new_value == uid)).all()
    assert "in den öffentlichen Kalender eingetragen" in reasons
    assert "im öffentlichen Kalender abgesagt" in reasons


def test_public_event_goes_when_the_termin_goes_back_to_geplant(world, fake, public):
    db = world.db
    calendar = caldav.get_calendar()
    world.context.public_calendar = True
    t = _confirmed(world)
    caldav.enter(db, calendar, t, "", "Kim")
    uid = f"{t.calendar_uid}-oeffentlich"
    workflow.back_to_planned(db, t, "Kim")
    assert caldav.push(db, calendar, t, "", "Kim") == (
        f"Kalendereintrag abgesagt (wieder geplant). {caldav.BLOCKED_NOTE} Im öffentlichen Kalender abgesagt."
    )
    assert public.event(uid).status == "CANCELLED"
    # The new blocker is never public.
    assert t.calendar_uid is not None and public.event(f"{t.calendar_uid}-oeffentlich") is None


def test_only_marked_contexts_and_a_down_public_calendar_never_stops_the_internal_one(world, fake, public):
    db = world.db
    calendar = caldav.get_calendar()
    t = _confirmed(world)  # "Projekt A", not marked
    assert caldav.enter(db, calendar, t, "", "Kim") == "In den Kalender eingetragen. Eingeladen: Kim, Lea."
    assert public.objects == {}
    world.context.public_calendar = True
    get_settings.cache_clear()
    with pytest.MonkeyPatch.context() as down:
        down.setenv("CALDAV_PUBLIC_URL", "http://127.0.0.1:9/cal/")  # nothing listens there
        get_settings.cache_clear()
        workflow.save(db, t, world.basics(support=[str(world.lea.id)], start_time="10:00"), "Kim")
        note = caldav.push(db, calendar, t, "", "Kim")
        assert note.startswith("Kalender aktualisiert: Termin.") and "nicht erreichbar" in note
        assert fake.event(t.calendar_uid).start.hour == 10  # the internal event was updated
    get_settings.cache_clear()
    # Back up: the check catches up.
    caught_up = caldav.check(db, calendar, TODAY).public
    assert caught_up == [f"Termin {t.id}: Im öffentlichen Kalender eingetragen."]


def test_public_calendar_must_be_another_calendar(monkeypatch):
    monkeypatch.setenv("CALDAV_URL", "https://cloud.example/cal/kurse/")
    monkeypatch.setenv("CALDAV_PUBLIC_URL", "https://cloud.example/cal/kurse")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="another calendar"):
            get_settings()
    finally:
        get_settings.cache_clear()


# --- The internal Oberlab calendar (WM-163) -----------------------------------------------------


@pytest.fixture
def makerspace(fake, monkeypatch):
    """A further fake calendar as the internal Oberlab (makerspace) one (same login, its own address)."""
    server, calendar, url = caldav_fake.serve()
    monkeypatch.setenv("CALDAV_INTERNAL_URL", url)
    get_settings.cache_clear()
    yield calendar
    server.shutdown()
    get_settings.cache_clear()


def _in_the_oberlab(world, **extra):
    return world.basics(support=[str(world.lea.id)], place_id=world.makerspace.id, **extra)


def test_makerspace_calendar_follows_termine_at_a_marked_place(world, fake, makerspace):
    db = world.db
    calendar = caldav.get_calendar()
    world.makerspace.makerspace_calendar = True
    t = workflow.create(db, _in_the_oberlab(world), "Kim")
    caldav.push(db, calendar, t, "", "Kim")  # the Geplant blocker: never in the mirror
    assert t.calendar_uid and makerspace.objects == {}
    workflow.confirm(db, t, None, "Kim")
    note = caldav.enter(db, calendar, t, "https://kurse.example", "Kim")
    assert note.endswith("Im internen Oberlab-Kalender eingetragen.")
    from metrics.web import planning as planning_web

    shown_on_page = planning_web.calendar_context(None, t)
    assert shown_on_page["makerspace"] and not shown_on_page["public"]
    uid = f"{t.calendar_uid}-makerspace"
    shown = makerspace.event(uid)
    assert (shown.summary, shown.status, shown.location.split(",")[0]) == ("Löten", "CONFIRMED", "Makerspace")
    assert shown.description == "Projekt A\nKursleitung: Kim · Unterstützung: Lea"  # short names, internal
    text = makerspace.objects[f"{uid}.ics"][0]
    for private in ("example.org", "ORGANIZER", "ATTENDEE", "Termin-ID", "kurse.example"):
        assert private not in text, private
    assert makerspace.outbox == []

    # A change follows, once.
    workflow.save(db, t, _in_the_oberlab(world, start_time="10:00", end_time="12:00"), "Kim")
    assert caldav.push(db, calendar, t, "", "Kim") == (
        "Kalender aktualisiert: Termin. Interner Oberlab-Kalender aktualisiert."
    )
    assert (makerspace.event(uid).start.hour, makerspace.event(uid).sequence) == (10, 1)
    assert caldav.push(db, calendar, t, "", "Kim") is None

    # Back to Geplant: cancelled (never deleted), and the new blocker stays out.
    workflow.back_to_planned(db, t, "Kim")
    assert caldav.push(db, calendar, t, "", "Kim").endswith("Im internen Oberlab-Kalender abgesagt.")
    assert makerspace.event(uid).status == "CANCELLED" and makerspace.deletes == 0
    assert makerspace.event(f"{t.calendar_uid}-makerspace") is None
    reasons = db.scalars(sa.select(HistoryEntry.reason).where(HistoryEntry.new_value == uid)).all()
    assert {
        "in den internen Oberlab-Kalender eingetragen",
        "interner Oberlab-Kalender aktualisiert",
        "im internen Oberlab-Kalender abgesagt",
    } <= set(reasons)


def test_makerspace_calendar_only_for_marked_places(world, fake, makerspace):
    db = world.db
    calendar = caldav.get_calendar()
    world.makerspace.makerspace_calendar = True
    t = _confirmed(world)  # at the school, not marked
    caldav.enter(db, calendar, t, "", "Kim")
    assert makerspace.objects == {} and caldav.check(db, calendar, TODAY).makerspace == []

    # Moved into the Oberlab: entered; moved to an unmarked place again: cancelled.
    workflow.save(db, t, _in_the_oberlab(world), "Kim")
    assert caldav.push(db, calendar, t, "", "Kim").endswith("Im internen Oberlab-Kalender eingetragen.")
    uid = f"{t.calendar_uid}-makerspace"
    workflow.save(db, t, world.basics(support=[str(world.lea.id)]), "Kim")
    assert caldav.push(db, calendar, t, "", "Kim").endswith("Im internen Oberlab-Kalender abgesagt.")
    assert makerspace.event(uid).status == "CANCELLED"

    # The place no longer marked: the check cancels the entry of a Termin still there.
    workflow.save(db, t, _in_the_oberlab(world), "Kim")
    caldav.push(db, calendar, t, "", "Kim")
    assert makerspace.event(uid).status == "CONFIRMED"
    world.makerspace.makerspace_calendar = False
    result = caldav.check(db, calendar, TODAY)
    assert result.makerspace == [f"Termin {t.id}: Im internen Oberlab-Kalender abgesagt."]
    assert "makerspace calendar 1" in result.summary()
    assert makerspace.event(uid).status == "CANCELLED" and makerspace.deletes == 0


def test_public_and_makerspace_calendars_are_independent(world, fake, public, makerspace):
    db = world.db
    calendar = caldav.get_calendar()
    world.context.public_calendar = True  # context marked, place (the school) not
    t = _confirmed(world)
    assert caldav.enter(db, calendar, t, "", "Kim").endswith("Im öffentlichen Kalender eingetragen.")
    assert public.event(f"{t.calendar_uid}-oeffentlich") is not None and makerspace.objects == {}

    world.context.public_calendar = False  # and the other way round: place marked, context not
    world.makerspace.makerspace_calendar = True
    other = workflow.create(db, _in_the_oberlab(world), "Kim")
    workflow.confirm(db, other, None, "Kim")
    note = caldav.enter(db, calendar, other, "", "Kim")
    assert note.endswith("Im internen Oberlab-Kalender eingetragen.") and "öffentlich" not in note
    assert makerspace.event(f"{other.calendar_uid}-makerspace") is not None
    assert public.event(f"{other.calendar_uid}-oeffentlich") is None

    # One down never stops the other or the internal one; the check catches up.
    with pytest.MonkeyPatch.context() as down:
        down.setenv("CALDAV_INTERNAL_URL", "http://127.0.0.1:9/cal/")  # nothing listens there
        get_settings.cache_clear()
        workflow.save(db, other, _in_the_oberlab(world, start_time="10:00"), "Kim")
        note = caldav.push(db, calendar, other, "", "Kim")
        assert note.startswith("Kalender aktualisiert: Termin.")
        assert "Der interne Oberlab-Kalender ist nicht erreichbar" in note
        failed = caldav.check(db, calendar, TODAY).failed
        assert any(f.startswith("interner Oberlab-Kalender: ") for f in failed)
    get_settings.cache_clear()
    caught_up = caldav.check(db, calendar, TODAY)
    assert caught_up.makerspace == [f"Termin {other.id}: Interner Oberlab-Kalender aktualisiert."]
    assert caught_up.public == []  # the public calendar was never touched by it
    assert public.event(f"{t.calendar_uid}-oeffentlich").status == "CANCELLED"  # context unmarked above


@pytest.mark.parametrize("other", ["CALDAV_URL", "CALDAV_PUBLIC_URL"])
def test_makerspace_calendar_must_be_another_calendar(monkeypatch, other):
    monkeypatch.setenv("CALDAV_URL", "https://cloud.example/cal/kurse/")
    monkeypatch.setenv("CALDAV_PUBLIC_URL", "https://cloud.example/cal/oeffentlich/")
    monkeypatch.setenv("CALDAV_INTERNAL_URL", "https://cloud.example/cal/oberlab/")
    get_settings.cache_clear()
    try:
        assert get_settings().caldav_internal_url == "https://cloud.example/cal/oberlab/"
        get_settings.cache_clear()
        monkeypatch.setenv("CALDAV_INTERNAL_URL", os.environ[other].rstrip("/"))
        with pytest.raises(ValueError, match=f"another calendar than {other}$"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_a_new_course_and_added_termine_get_their_blockers_at_once(world, fake, monkeypatch):
    from tests.test_lists import _team

    monkeypatch.setattr("metrics.web.planning.today", lambda: TODAY)
    db = world.db
    db.commit()
    client = _team(monkeypatch)
    data = {k: v[0] for k, v in world.basics().items()}
    response = client.post("/planung/neu", data=data, follow_redirects=False)
    assert "Kurs angelegt. " + caldav.BLOCKED_NOTE in unquote(response.headers["location"])
    t = db.scalars(sa.select(Appointment)).one()
    assert fake.event(t.calendar_uid).summary.startswith(caldav.BLOCKER_PREFIX)
    later = NEXT_WEEK + dt.timedelta(days=7)
    response = client.post(
        f"/planung/{t.course_id}/termine",
        data={"termin": t.id, "rhythmus": "daten", "datum": later.isoformat()},
        follow_redirects=False,
    )
    assert "Kalender: 1 als „Geplant“ eingetragen" in unquote(response.headers["location"])
    db.expire_all()
    added = db.scalars(sa.select(Appointment).where(Appointment.date == later)).one()
    assert fake.event(added.calendar_uid).status == "TENTATIVE" and _outbox(fake) == []


def test_alternative_dates_get_blockers_until_one_date_is_chosen(world, fake, monkeypatch):
    """WM-136 (Alex, 2026-12-01): each alternative date of a Geplant Termin stands in the calendar
    too, at the Termin's times and without invitations; once a date is chosen the others are
    cancelled by the check (never deleted). They never show up as events without a Termin."""
    from tests.test_lists import _team

    monkeypatch.setattr("metrics.web.planning.today", lambda: TODAY)
    db = world.db
    calendar = caldav.get_calendar()
    db.commit()
    client = _team(monkeypatch)
    first, second = NEXT_WEEK + dt.timedelta(days=1), NEXT_WEEK + dt.timedelta(days=2)
    data = {k: v[0] for k, v in world.basics().items()} | {
        "alt_date": [first.isoformat(), second.isoformat()]
    }
    response = client.post("/planung/neu", data=data, follow_redirects=False)
    assert "2 Alternativdaten als „Geplant“ im Kalender eingetragen." in unquote(response.headers["location"])
    t = db.scalars(sa.select(Appointment)).one()
    uids = [caldav.alt_uid(t.calendar_uid, a) for a in t.alternatives]
    for uid, day in zip(uids, (first, second), strict=True):
        event = fake.event(uid)
        assert event.summary.startswith(caldav.ALT_PREFIX) and event.status == "TENTATIVE"
        assert (event.start, event.attendees) == (dt.datetime.combine(day, dt.time(9)), [])
    # A new time moves them along.
    response = _post(client, t, **(data | {"start_time": "10:00"}))
    assert "2 Alternativdaten im Kalender aktualisiert." in response
    assert fake.event(uids[0]).start.hour == 10
    # Not "Kalender ohne Termin".
    db.expire_all()
    result = caldav.check(db, calendar, TODAY)
    assert result.orphans == 0 and result.pushed == []

    # The second alternative is chosen: the check cancels both alternative blockers (the main one
    # moved to that day) and invites nobody until then.
    db.expire_all()
    t = db.get(Appointment, t.id)
    workflow.confirm(db, t, second, "Kim")
    caldav.push(db, calendar, t, "", "Kim", defer=True)
    result = caldav.check(db, calendar, TODAY)
    assert {fake.event(uid).status for uid in uids} == {"CANCELLED"}
    assert any("2 Alternativdaten im Kalender abgesagt." in line for line in result.pushed)
    assert fake.event(t.calendar_uid).start.date() == second and fake.deletes == 0
    assert _outbox(fake) == [("REQUEST", "kim@example.org", "Einladung")]


def test_an_alternative_with_its_own_times_blocks_those_times(world, fake):
    """WM-139 (Alex, 2026-12-01): an alternative date with its own start and end stands in the
    calendar at those times; one without keeps the Termin's (and follows them). Chosen, the Termin
    takes that date and those times, and the check moves the real event there."""
    db = world.db
    calendar = caldav.get_calendar()
    own, plain = NEXT_WEEK + dt.timedelta(days=1), NEXT_WEEK + dt.timedelta(days=2)
    form = world.basics(
        alt_date=[own.isoformat(), plain.isoformat()], alt_start=["14:00", ""], alt_end=["17:00", ""]
    )
    t = workflow.create(db, form, "Kim")
    caldav.push(db, calendar, t, "", "Kim")
    own_uid, plain_uid = (caldav.alt_uid(t.calendar_uid, a) for a in t.alternatives)
    at = lambda uid: (fake.event(uid).start, fake.event(uid).end)  # noqa: E731
    assert at(own_uid) == (dt.datetime.combine(own, dt.time(14)), dt.datetime.combine(own, dt.time(17)))
    assert at(plain_uid) == (
        dt.datetime.combine(plain, dt.time(9)),
        dt.datetime.combine(plain, dt.time(11, 15)),
    )
    # A new time of the Termin moves only the alternative without times of its own.
    workflow.save(db, t, form | {"start_time": ["10:00"]}, "Kim")
    caldav.push(db, calendar, t, "", "Kim")
    assert at(own_uid)[0].hour == 14 and at(plain_uid)[0].hour == 10
    # Its own times changed: the blocker follows.
    workflow.save(db, t, form | {"alt_start": ["15:00", ""]}, "Kim")
    caldav.push(db, calendar, t, "", "Kim")
    assert at(own_uid)[0].hour == 15 and fake.event(own_uid).attendees == []

    workflow.confirm(db, t, own, "Kim")
    assert (t.date, t.start_time, t.end_time) == (own, dt.time(15), dt.time(17))
    caldav.push(db, calendar, t, "", "Kim", defer=True)
    caldav.check(db, calendar, TODAY)
    assert at(t.calendar_uid) == (
        dt.datetime.combine(own, dt.time(15)),
        dt.datetime.combine(own, dt.time(17)),
    )
    assert {fake.event(own_uid).status, fake.event(plain_uid).status} == {"CANCELLED"} and fake.deletes == 0


def test_deleting_a_geplant_termin_deletes_its_alternative_blockers(world, fake):
    db = world.db
    calendar = caldav.get_calendar()
    later = NEXT_WEEK + dt.timedelta(days=3)
    t = workflow.create(db, world.basics(alt_date=later.isoformat()), "Kim")
    caldav.push(db, calendar, t, "", "Kim")
    uid = caldav.alt_uid(t.calendar_uid, t.alternatives[0])
    assert fake.event(uid).status == "TENTATIVE"
    caldav.remove_events(db, calendar, t, "", "Kim")
    assert fake.event(uid) is None and fake.event(t.calendar_uid) is None
    assert fake.deletes == 2 and _outbox(fake) == []


def test_a_same_day_alternative_gets_its_own_blocker_and_old_uids_are_cancelled(world, fake):
    """WM-139 (Alex, 2026-12-01): an alternative on the Termin's own date at other times blocks those
    times next to the main blocker, under a UID of its own ("<uid>-alternativ-YYYYMMDD-<id>"). A
    blocker under the UID of v0.10.0 ("<uid>-alternativ-YYYYMMDD") is cancelled by the check, not
    deleted, and not written twice. Chosen, the Termin takes the alternative's times."""
    db = world.db
    calendar = caldav.get_calendar()
    day = NEXT_WEEK.isoformat()
    form = world.basics(alt_date=[day, day], alt_start=["13:00", "15:30"], alt_end=["15:00", "17:00"])
    t = workflow.create(db, form, "Kim")
    caldav.push(db, calendar, t, "", "Kim")
    afternoon, late = t.alternatives
    uids = [caldav.alt_uid(t.calendar_uid, a) for a in (afternoon, late)]
    assert uids[0] == f"{t.calendar_uid}-alternativ-{NEXT_WEEK:%Y%m%d}-{afternoon.id}" and len(set(uids)) == 2
    at = lambda uid: (fake.event(uid).start.time(), fake.event(uid).end.time())  # noqa: E731
    assert at(t.calendar_uid) == (dt.time(9), dt.time(11, 15))
    assert [at(uid) for uid in uids] == [(dt.time(13), dt.time(15)), (dt.time(15, 30), dt.time(17))]
    assert {fake.event(uid).status for uid in uids} == {"TENTATIVE"}

    # A blocker as v0.10.0 wrote it for this date: the check cancels it and keeps the new ones.
    legacy = caldav.legacy_alt_uid(t.calendar_uid, NEXT_WEEK)
    calendar.put(replace(fake.event(uids[0]), uid=legacy), create=True)
    db.commit()
    before = set(fake.objects)
    result = caldav.check(db, calendar, TODAY)
    assert fake.event(legacy).status == "CANCELLED" and set(fake.objects) == before
    assert any("1 Alternativdaten im Kalender abgesagt." in line for line in result.pushed)
    assert {fake.event(uid).status for uid in uids} == {"TENTATIVE"} and result.orphans == 0
    assert caldav.check(db, calendar, TODAY).pushed == []  # nothing more to do

    # Confirmed with the afternoon chosen: same date, its times; the other blocker is cancelled.
    t = db.get(Appointment, t.id)
    workflow.confirm(db, t, workflow.choice_value(t.alternatives[0]), "Kim")
    assert (t.date, t.start_time, t.end_time) == (NEXT_WEEK, dt.time(13), dt.time(15))
    caldav.push(db, calendar, t, "", "Kim", defer=True)
    caldav.check(db, calendar, TODAY)
    assert at(t.calendar_uid) == (dt.time(13), dt.time(15))
    assert {fake.event(uid).status for uid in uids} == {"CANCELLED"} and fake.deletes == 0


# --- All-day blockers for Geplant Termine without times (WM-167) ------------------------------


def test_ics_round_trip_all_day():
    event = Event(
        uid="zahlen-termin-8-cd34",
        summary="Geplant: Löten",
        start=dt.datetime(2026, 12, 31),
        end=dt.datetime(2027, 1, 1),
        status="TENTATIVE",
        all_day=True,
    )
    text = caldav.to_ics(event)
    assert "DTSTART;VALUE=DATE:20261231\r\n" in text and "DTEND;VALUE=DATE:20270101\r\n" in text
    assert "TZID=" not in text.split("BEGIN:VEVENT")[1]
    (back,) = caldav.parse_ics(text)
    assert back == event
    # Without DTEND an all-day event lasts the day; a timed one stays timed.
    (bare,) = caldav.parse_ics(text.replace("DTEND;VALUE=DATE:20270101\r\n", ""))
    assert (bare.all_day, bare.end) == (True, dt.datetime(2027, 1, 1))
    timed = replace(
        event, start=dt.datetime(2026, 12, 31, 9), end=dt.datetime(2026, 12, 31, 11), all_day=False
    )
    assert not caldav.parse_ics(caldav.to_ics(timed))[0].all_day
    # All-day and timed differ as a "Termin" change, also at the same start and end.
    midnight = replace(timed, start=event.start, end=event.end)
    assert caldav.changes(event, midnight) == [
        ("Termin", "31.12.2026 00:00–00:00", "31.12.2026 ganztägig"),
    ]


def _without_times(world, **extra):
    return world.basics(support=[str(world.lea.id)], start_time="", end_time="", **extra)


def _with_times(world):
    return _without_times(world) | {"start_time": ["09:00"], "end_time": ["11:15"]}


def test_a_geplant_termin_without_times_gets_an_all_day_blocker(world, fake):
    """WM-167 (Alex, 2026-12-01): a Geplant Termin with a date but no times stands in the calendar
    all day as "Geplant: …", tentative, nobody invited. Times added: the same event (UID) takes them;
    removed: all-day again. Confirmed with times: the invitations go out."""
    db = world.db
    calendar = caldav.get_calendar()
    t = workflow.create(db, _without_times(world), "Kim")
    assert caldav.wants_blocker(t, TODAY)
    assert caldav.push(db, calendar, t, "", "Kim") == caldav.BLOCKED_NOTE
    uid = t.calendar_uid
    text = fake.objects[f"{uid}.ics"][0]
    assert f"DTSTART;VALUE=DATE:{NEXT_WEEK:%Y%m%d}" in text
    assert f"DTEND;VALUE=DATE:{NEXT_WEEK + dt.timedelta(days=1):%Y%m%d}" in text
    event = fake.event(uid)
    assert event.all_day and event.start == dt.datetime.combine(NEXT_WEEK, dt.time())
    assert event.summary.startswith(caldav.BLOCKER_PREFIX) and event.status == "TENTATIVE"
    assert (event.organizer, event.attendees) == (None, [])
    db.commit()
    result = caldav.check(db, calendar, TODAY)  # nothing more to do
    assert (result.outdated, result.pushed, result.entered) == (0, [], [])

    # Times added: the same UID becomes a timed blocker.
    workflow.save(db, t, _with_times(world), "Kim")
    assert caldav.push(db, calendar, t, "", "Kim") == "Kalender aktualisiert: Termin."
    event = fake.event(uid)
    assert t.calendar_uid == uid and not event.all_day
    assert (event.start, event.end) == (
        dt.datetime.combine(NEXT_WEEK, dt.time(9)),
        dt.datetime.combine(NEXT_WEEK, dt.time(11, 15)),
    )
    # Times removed: all-day again.
    workflow.save(db, t, _without_times(world), "Kim")
    assert caldav.push(db, calendar, t, "", "Kim") == "Kalender aktualisiert: Termin."
    assert fake.event(uid).all_day and _outbox(fake) == []

    # Confirming needs times; then the all-day blocker becomes the timed, real event.
    workflow.save(db, t, _with_times(world), "Kim")
    workflow.confirm(db, t, None, "Kim")
    caldav.push(db, calendar, t, "", "Kim", defer=True)
    assert t.calendar_state == CAL_PENDING and _outbox(fake) == []
    caldav.check(db, calendar, TODAY)
    event = fake.event(uid)
    assert not event.all_day and event.status == "CONFIRMED" and event.start.hour == 9
    assert not event.summary.startswith(caldav.BLOCKER_PREFIX)
    assert _outbox(fake) == [
        ("REQUEST", "kim@example.org", "Einladung"),
        ("REQUEST", "lea@example.org", "Einladung"),
    ]


def test_an_all_day_blocker_confirmed_at_once_becomes_the_timed_event(world, fake):
    """Times and confirmation in one go: "In Kalender eintragen" turns the all-day blocker into the
    timed, real event under the same UID and invites."""
    db = world.db
    calendar = caldav.get_calendar()
    t = workflow.create(db, _without_times(world), "Kim")
    caldav.push(db, calendar, t, "", "Kim")
    uid = t.calendar_uid
    workflow.save(db, t, _with_times(world), "Kim")
    workflow.confirm(db, t, None, "Kim")
    assert caldav.enter(db, calendar, t, "", "Kim") == "Im Kalender bestätigt. Eingeladen: Kim, Lea."
    event = fake.event(uid)
    assert (event.all_day, event.status, event.start.hour) == (False, "CONFIRMED", 9)
    assert len(_outbox(fake)) == 2


def test_the_check_gives_geplant_termine_without_times_their_all_day_blockers(world, fake):
    """Transferred Geplant Termine without times (WM-167): the next check run enters an all-day
    blocker for each from today on, and mails nobody. One in the past or without a date gets none."""
    db = world.db
    calendar = caldav.get_calendar()
    t = workflow.create(db, _without_times(world), "Kim")
    past = workflow.create(db, _without_times(world), "Kim")
    past.date = TODAY - dt.timedelta(days=1)
    undated = workflow.create(db, _without_times(world), "Kim")
    undated.date = None
    db.flush()
    result = caldav.check(db, calendar, TODAY)
    assert result.entered == [f"Termin {t.id}: {caldav.BLOCKED_NOTE}"]
    assert fake.event(t.calendar_uid).all_day
    assert past.calendar_uid is None and undated.calendar_uid is None
    assert _outbox(fake) == [] and caldav.check(db, calendar, TODAY).entered == []


def test_alternatives_of_a_termin_without_times_get_all_day_or_their_own_times(world, fake):
    """WM-167: an alternative without times of its own on a Termin without times blocks its whole
    day; one with its own start and end blocks those times. Same UID scheme."""
    db = world.db
    calendar = caldav.get_calendar()
    plain, own = NEXT_WEEK + dt.timedelta(days=1), NEXT_WEEK + dt.timedelta(days=2)
    form = _without_times(
        world, alt_date=[plain.isoformat(), own.isoformat()], alt_start=["", "14:00"], alt_end=["", "17:00"]
    )
    t = workflow.create(db, form, "Kim")
    note = caldav.push(db, calendar, t, "", "Kim")
    assert "2 Alternativdaten als „Geplant“ im Kalender eingetragen." in note
    plain_uid, own_uid = (caldav.alt_uid(t.calendar_uid, a) for a in t.alternatives)
    assert plain_uid == f"{t.calendar_uid}-alternativ-{plain:%Y%m%d}-{t.alternatives[0].id}"
    whole, timed = fake.event(plain_uid), fake.event(own_uid)
    assert whole.all_day and whole.start == dt.datetime.combine(plain, dt.time())
    assert whole.summary.startswith(caldav.ALT_PREFIX) and whole.status == "TENTATIVE"
    assert not timed.all_day and (timed.start, timed.end) == (
        dt.datetime.combine(own, dt.time(14)),
        dt.datetime.combine(own, dt.time(17)),
    )
    assert fake.event(t.calendar_uid).all_day and _outbox(fake) == []
    db.commit()
    assert caldav.check(db, calendar, TODAY).pushed == []  # nothing more to do


def test_a_mirror_never_gets_an_all_day_blocker(world, fake, public, makerspace):
    db = world.db
    calendar = caldav.get_calendar()
    world.context.public_calendar = True
    world.makerspace.makerspace_calendar = True
    t = workflow.create(db, _without_times(world, place_id=world.makerspace.id), "Kim")
    caldav.push(db, calendar, t, "", "Kim")
    assert fake.event(t.calendar_uid).all_day
    caldav.check(db, calendar, TODAY)
    assert public.objects == {} and makerspace.objects == {}
