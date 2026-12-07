"""WM-187 "Termine oder Kurs löschen" (admins): chosen Termine or a whole course go in one
transaction, the Verlauf keeps each Termin and the reason, calendar events are cancelled (never
deleted), imported Termine are refused, and the figures only change by Abgeschlossen Termine.
Demo data only."""

import datetime as dt
import re
from urllib.parse import unquote

import pytest
import sqlalchemy as sa

from metrics import caldav_fake, courses, metrics
from metrics.config import get_settings
from metrics.db import (
    ABGESCHLOSSEN,
    GEPLANT,
    REJECTED,
    Appointment,
    Course,
    HistoryEntry,
    Proposal,
    SlackMessage,
    StoredHint,
)
from metrics.planning import caldav, deletion, series, workflow
from metrics.planning.workflow import FormError
from tests.test_calendar import ORGANIZER
from tests.test_workflow import NEXT_WEEK, TODAY, World


@pytest.fixture
def world(db, instance):
    from metrics.ingest import store

    store.seed_reference(db, instance)
    db.flush()
    return World(db)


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
def public(fake, monkeypatch):
    server, calendar, url = caldav_fake.serve()
    monkeypatch.setenv("CALDAV_PUBLIC_URL", url)
    get_settings.cache_clear()
    yield calendar
    server.shutdown()
    get_settings.cache_clear()


def _series(world, n: int = 3, **extra) -> Course:
    """An app course of `n` weekly Geplant Termine from NEXT_WEEK."""
    db = world.db
    first = workflow.create(db, world.basics(support=[str(world.lea.id)], **extra), "Kim")
    if n > 1:
        series.add(db, first.course, [NEXT_WEEK + dt.timedelta(weeks=i) for i in range(1, n)], first, "Kim")
    db.flush()
    db.expire(first.course, ["appointments"])
    return first.course


def _figures(db):
    return metrics.key_figures(db, metrics.Filters(), TODAY, 9)


def _rows(db, table: str, row_id: int) -> list[HistoryEntry]:
    stmt = sa.select(HistoryEntry).where(HistoryEntry.table_name == table, HistoryEntry.row_id == row_id)
    return list(db.scalars(stmt.order_by(HistoryEntry.id)))


def test_done_when_an_admin_deletes_an_app_course(world, fake, public, monkeypatch):
    """Geplant, Bestätigt and Abgesagt Termine: the confirmation lists them, the deletion cancels the
    calendar events with attendees and deletes the public copies (WM-192), the Verlauf names each
    Termin and the reason, a team member gets 403, the old address a 404 note, and the figures stay
    the same."""
    from tests.test_lists import _admin, _team

    db = world.db
    world.context.public_calendar = True
    calendar = caldav.get_calendar()
    course = _series(world, 3)
    planned, confirmed, cancelled = courses.in_order(course.appointments)
    for t in (confirmed, cancelled):
        workflow.confirm(db, t, None, "Kim")
        caldav.enter(db, calendar, t, "", "Kim")
    workflow.cancel(db, cancelled, "Schule geschlossen", "Kim")
    caldav.push(db, calendar, cancelled, "", "Kim")
    db.add(
        SlackMessage(
            kind="reminder",
            key=f"test-{confirmed.id}",
            appointment_id=confirmed.id,
            channel="U1",
            status="sent",
        )
    )
    db.commit()
    uids = {t.id: t.calendar_uid for t in (confirmed, cancelled)}
    summaries = {t.id: workflow.summary(t) for t in (planned, confirmed, cancelled)}
    ids = [planned.id, confirmed.id, cancelled.id]
    before = _figures(db)
    fake.outbox.clear()

    team = _team(monkeypatch)
    assert "Termine oder Kurs löschen" not in team.get(f"/planung/{course.id}").text
    refused = team.post(f"/planung/{course.id}/loeschen", data={"alle": "1"}, follow_redirects=False)
    assert refused.status_code == 403

    admin = _admin(monkeypatch)
    page = admin.get(f"/planung/{course.id}").text
    assert 'id="loeschen"' in page and "Kurs löschen …" in page
    confirm = admin.post(f"/planung/{course.id}/loeschen", data={"alle": "1", "termin": confirmed.id})
    assert confirm.status_code == 200
    text = confirm.text
    assert f"Kurs {course.id} löschen" in text
    assert "1 Geplant, 1 Bestätigt, 1 Abgesagt" in text
    assert "die Einträge von 2 Terminen werden entfernt" in text
    assert "Die Kennzahlen gehen zurück" not in text
    assert all(f'name="loeschen" value="{i}"' in text for i in ids)
    assert db.get(Course, course.id) is not None  # nothing happens before the confirmation

    # Without a reason: the confirmation again, with the error; nothing deleted.
    data = {"alle": "1", "loeschen": ids, "really": "1", "termin": confirmed.id}
    again = admin.post(f"/planung/{course.id}/loeschen", data=data | {"reason": " "})
    assert again.status_code == 400 and "Bitte einen Grund" in again.text
    response = admin.post(
        f"/planung/{course.id}/loeschen", data=data | {"reason": "doppelt angelegt"}, follow_redirects=False
    )
    assert response.status_code == 303 and response.headers["location"].startswith("/planung?hinweis=")
    course_id = course.id
    assert f"Kurs {course_id} mit 3 Terminen gelöscht." in unquote(response.headers["location"])

    db.expire_all()
    assert db.get(Course, course_id) is None
    assert db.scalar(sa.select(sa.func.count()).where(Appointment.id.in_(ids))) == 0
    assert db.scalar(sa.select(sa.func.count()).where(StoredHint.appointment_id.in_(ids))) == 0
    assert db.scalars(sa.select(SlackMessage)).one().appointment_id is None  # kept, never sent again
    for i in ids:
        (gone,) = [h for h in _rows(db, "appointments", i) if h.reason == "Termin gelöscht: doppelt angelegt"]
        assert gone.old_value == summaries[i]
    (row,) = [h for h in _rows(db, "courses", course_id) if (h.reason or "").startswith("Kurs gelöscht")]
    assert row.reason == "Kurs gelöscht: doppelt angelegt" and "3 Termine" in row.old_value
    # Calendar: events with attendees cancelled (the team is told for the confirmed one; the
    # Abgesagt one stays as it is); the public copy invites nobody and is deleted (WM-192).
    event = fake.event(uids[ids[1]])
    assert event.status == "CANCELLED" and event.description.startswith("Termin gelöscht.")
    assert fake.event(uids[ids[2]]).status == "CANCELLED"
    assert public.event(f"{uids[ids[1]]}-oeffentlich") is None
    assert fake.deletes == 0 and public.deletes == 2  # the Abgesagt Termin's cancelled copy too
    assert ("CANCEL", "kim@example.org", "Absage") in [(m.method, m.to, m.kind) for m in fake.outbox]
    assert _figures(db) == before

    # The old address and a calendar link: 404 with a note, for the team too.
    for client in (team, admin):
        for address in (f"/planung/{course_id}", f"/planung/{course_id}?termin={ids[1]}"):
            old = client.get(address)
            assert old.status_code == 404 and "wurde am" in old.text and "Grund: doppelt angelegt" in old.text
    assert admin.get("/planung/999999").status_code == 404


def test_imported_termine_are_refused(world, monkeypatch):
    from tests.test_lists import _admin

    db = world.db
    course = _series(world, 2)
    imported = courses.in_order(course.appointments)[1]
    imported.source = "slack"
    db.commit()
    with pytest.raises(FormError, match="ausschließen"):
        deletion.delete(db, course, list(course.appointments), "Test", "Admin", True)
    db.rollback()

    admin = _admin(monkeypatch)
    page = admin.get(f"/planung/{course.id}").text
    assert 'name="alle"' not in page and "unter Stammdaten ausschließen" in page
    # Its own app Termin may still go on its own; the imported one has no checkbox.
    own = next(t for t in course.appointments if t.source == "app")
    assert (
        f'name="loeschen" value="{own.id}"' in page and f'name="loeschen" value="{imported.id}"' not in page
    )
    refused = admin.post(f"/planung/{course.id}/loeschen", data={"alle": "1"})
    assert refused.status_code == 400 and "nicht gelöscht" in refused.text
    refused = admin.post(f"/planung/{course.id}/loeschen", data={"loeschen": imported.id})
    assert refused.status_code == 400
    db.expire_all()
    assert db.get(Course, course.id) is not None and len(db.get(Course, course.id).appointments) == 2


def test_selected_termine_of_a_merged_duplicate(world, monkeypatch):
    """Alex's incident: a series sent twice and merged, two Termine on every day. "An doppelten Tagen
    die später angelegten" ticks one copy; deleting it leaves one series, renumbered, with a course
    row in the Verlauf; the figures stay the same."""
    from tests.test_lists import _admin

    db = world.db
    first = _series(world, 3)
    second = _series(world, 3)
    copies = {t.id for t in second.appointments}
    series.merge_into(db, [second], first, "Admin")
    db.commit()
    db.expire_all()
    course = db.get(Course, first.id)
    termine = courses.in_order(course.appointments)
    assert len(termine) == 6 and len(deletion.doubled(course)) == 6
    all_ids = {t.id for t in termine}
    # Created in one transaction here, so the same time: the ID decides, the copy came second.
    later = deletion.preset(course, deletion.LATER)
    assert later == copies
    assert deletion.preset(course, deletion.EARLIER) == all_ids - copies
    before = _figures(db)

    admin = _admin(monkeypatch)
    page = admin.get(f"/planung/{course.id}?auswahl=spaeter").text
    assert 'id="loeschen" open' in page and "doppelt 2" in page
    ticked = set(map(int, re.findall(r'name="loeschen" value="(\d+)" [^>]*checked', page)))
    assert ticked == later
    confirm = admin.post(f"/planung/{course.id}/loeschen", data={"loeschen": sorted(later)})
    assert (
        confirm.status_code == 200
        and "3 Termine löschen" in confirm.text
        and "3 von 6 Terminen" in confirm.text
    )
    response = admin.post(
        f"/planung/{course.id}/loeschen",
        data={"loeschen": sorted(later), "really": "1", "reason": "doppelt angelegt (Doppelklick)"},
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.headers["location"].startswith(f"/planung/{course.id}?")
    db.expire_all()
    course = db.get(Course, course.id)
    left = courses.in_order(course.appointments)
    assert {t.id for t in left} == all_ids - later
    assert [t.number for t in left] == [1, 2, 3] and deletion.doubled(course) == {}
    (row,) = [h for h in _rows(db, "courses", course.id) if (h.reason or "").startswith("Termine gelöscht")]
    assert row.reason == "Termine gelöscht: doppelt angelegt (Doppelklick)" and row.old_value.startswith(
        "3 Termine"
    )
    assert _figures(db) == before


def test_abgeschlossen_termine_lower_the_figures_and_corrections_close(world, monkeypatch):
    from tests.test_lists import _admin

    db = world.db
    course = _series(world, 2)
    closed, planned = courses.in_order(course.appointments)
    closed.date = TODAY - dt.timedelta(days=7)
    closed.stage, closed.participants_total = ABGESCHLOSSEN, 12
    db.add(
        Proposal(
            kind="korrektur",
            target_table="appointments",
            target_id=closed.id,
            proposed_values={},
            proposed_by="Kim",
        )
    )
    db.commit()
    before = _figures(db)

    admin = _admin(monkeypatch)
    confirm = admin.post(f"/planung/{course.id}/loeschen", data={"loeschen": [closed.id]})
    assert "1 Einsatz und 12 Teilnehmende weniger" in confirm.text
    overview = deletion.overview(db, course, [closed])
    assert (overview.sessions_lost, overview.participants_lost, overview.whole) == (1, 12, False)
    response = admin.post(
        f"/planung/{course.id}/loeschen",
        data={"loeschen": [closed.id], "really": "1", "reason": "Testeintrag"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    db.expire_all()
    after = _figures(db)
    assert (before.sessions - after.sessions, before.participants - after.participants) == (1, 12)
    proposal = db.scalars(sa.select(Proposal)).one()
    assert (
        proposal.decision == "abgelehnt" == REJECTED
        and proposal.decision_reason == "Termin gelöscht: Testeintrag"
    )
    left = db.get(Course, course.id).appointments
    assert [(t.id, t.number, t.stage) for t in left] == [(planned.id, 1, GEPLANT)]

    # Ticking every Termin deletes the course too, as `workflow.delete` does for the last one.
    course_id = course.id
    response = admin.post(
        f"/planung/{course_id}/loeschen",
        data={"loeschen": [planned.id], "really": "1", "reason": "Testeintrag"},
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.headers["location"].startswith("/planung?")
    db.expire_all()
    assert db.get(Course, course_id) is None


def test_stale_confirmation_and_excluded_courses(world, monkeypatch):
    from tests.test_lists import _admin

    db = world.db
    course = _series(world, 2)
    ids = [t.id for t in course.appointments]
    other = _series(world, 1, date=(NEXT_WEEK + dt.timedelta(days=1)).isoformat())
    db.commit()
    admin = _admin(monkeypatch)
    # The course got another Termin after the confirmation was shown: refused.
    series.add(db, course, [NEXT_WEEK + dt.timedelta(weeks=5)], course.appointments[0], "Kim")
    db.commit()
    data = {"alle": "1", "loeschen": ids, "really": "1", "reason": "x"}
    refused = admin.post(f"/planung/{course.id}/loeschen", data=data)
    assert refused.status_code == 400 and "inzwischen andere Termine" in refused.text
    # A Termin of another course is not taken.
    refused = admin.post(
        f"/planung/{course.id}/loeschen",
        data={"loeschen": [other.appointments[0].id], "really": "1", "reason": "x"},
    )
    assert refused.status_code == 400
    # Excluded courses (WM-182) are read only: 404.
    world.context.excluded = True
    db.commit()
    assert admin.post(f"/planung/{course.id}/loeschen", data={"alle": "1"}).status_code == 404
    db.expire_all()
    assert len(db.get(Course, course.id).appointments) == 3
