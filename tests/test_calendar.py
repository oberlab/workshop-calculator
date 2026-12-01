"""The course calendar over CalDAV with invitations (WM-110), against the fake calendar in
`metrics.caldav_fake` (a real HTTP server on localhost; no real calendar, nobody is mailed)."""

import datetime as dt
import urllib.request
from dataclasses import replace

import pytest
import sqlalchemy as sa

from metrics import caldav_fake, hints, scheduler
from metrics.config import get_settings
from metrics.db import (
    CAL_MISSING,
    CAL_OK,
    CAL_OUTDATED,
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


def test_geplant_is_not_in_the_calendar_and_going_back_cancels_the_event(world, fake, monkeypatch):
    """Only Bestätigt Termine are in the calendar (Alex, 2026-11-13). Back to Geplant cancels the event
    with a note and unlinks it; confirmed again, a new event under a new UID invites afresh."""
    from tests.test_lists import _team

    db = world.db
    calendar = caldav.get_calendar()
    planned = workflow.create(db, world.basics(), "Kim")
    with pytest.raises(caldav.CalendarError, match="Nur bestätigte Termine"):
        caldav.enter(db, calendar, planned, "", "Kim")
    t = _confirmed(world, start_time="13:00", end_time="14:00")
    caldav.enter(db, calendar, t, "", "Kim")
    uid = t.calendar_uid
    db.commit()
    _outbox(fake)
    client = _team(monkeypatch)
    page = client.get(f"/planung/{planned.course_id}").text
    assert "Geplante Termine stehen nicht im Kalender" in page and "In Kalender eintragen" not in page
    response = client.post(
        f"/planung/{t.course_id}/aktion", data={"action": "back", "termin": t.id}, follow_redirects=False
    )
    assert "Kalendereintrag%20abgesagt%20%28wieder%20geplant%29" in response.headers["location"]
    event = fake.event(uid)
    assert event.status == "CANCELLED" and event.description.startswith("Termin wieder in Planung")
    assert _outbox(fake) == [("CANCEL", "kim@example.org", "Absage"), ("CANCEL", "lea@example.org", "Absage")]
    db.expire_all()
    t = db.get(type(t), t.id)
    assert (t.calendar_uid, t.calendar_state, t.calendar_responses) == (None, None, [])
    reasons = db.scalars(
        sa.select(HistoryEntry.reason).where(
            HistoryEntry.row_id == t.id, HistoryEntry.field == "calendar_uid"
        )
    ).all()
    assert "im Kalender abgesagt (zurück auf „Geplant“)" in reasons
    # Confirmed again: a new event, a new invitation; the cancelled one stays.
    workflow.confirm(db, t, None, "Kim")
    caldav.enter(db, calendar, t, "", "Kim")
    assert t.calendar_uid != uid and fake.event(uid).status == "CANCELLED"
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
    # A Geplant Termin linked to an event otherwise keeps it untouched.
    other = workflow.create(db, world.basics(start_time="13:00", end_time="14:00"), "Kim")
    other.calendar_uid, other.calendar_state = t.calendar_uid + "-x", CAL_OK
    assert caldav.push(db, calendar, other, "", "Kim") is None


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
    scheduler job updates it once, writes a Verlauf row and names it in job_runs. Nothing is
    created for Termine never entered, nothing deleted, events without a Termin untouched."""
    from metrics.db import JobRun
    from tests.test_lists import _team

    db = world.db
    calendar = caldav.get_calendar()
    t = _confirmed(world)
    caldav.enter(db, calendar, t, "", "Kim")
    never = _confirmed(world, start_time="15:00", end_time="16:00", lead=world.sam.id)  # not entered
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
    ]
    event = fake.event(db.get(type(t), t.id).calendar_uid)
    assert (event.start.hour, event.sequence) == (10, 1)
    assert db.get(type(never), never.id).calendar_uid is None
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
        "Kalendereintrag abgesagt (wieder geplant). Im öffentlichen Kalender abgesagt."
    )
    assert public.event(uid).status == "CANCELLED" and t.calendar_uid is None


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
