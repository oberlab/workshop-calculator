"""WM-176 "Neue Gruppe ab diesem Termin": splitting a course moves the Termin and all later ones into
a copy of the course (`series.split`, `courses.move_termine`), numbered from 1 again. Demo data only."""

import datetime as dt
import re
from decimal import Decimal

import pytest
import sqlalchemy as sa

from metrics import courses, metrics
from metrics.db import (
    ABGESAGT,
    ABGESCHLOSSEN,
    DURCHGEFUEHRT,
    Appointment,
    Contact,
    Course,
    HistoryEntry,
)
from metrics.planning import series, workflow
from metrics.planning.workflow import FormError
from metrics.web.common import today
from tests.test_workflow import TODAY, World


@pytest.fixture
def world(db, instance):
    from metrics.ingest import store

    store.seed_reference(db, instance)
    db.flush()
    return World(db)


def _youth(world, first: dt.date, **extra):
    return world.basics(context_id=world.youth.id, date=first.isoformat(), **extra)


def _series(world, first: dt.date, n: int = 6) -> Course:
    t = series.create(world.db, _youth(world, first, reihe_rhythmus="woechentlich", reihe_anzahl=n), "Kim")
    return t.course


def _termine(course: Course) -> list[Appointment]:
    return courses.in_order(course.appointments)


def _numbers(course: Course) -> list[int | None]:
    return [t.number for t in _termine(course)]


def _course_rows(db, course: Course) -> list[str]:
    rows = db.scalars(
        sa.select(HistoryEntry)
        .where(HistoryEntry.table_name == "courses", HistoryEntry.row_id == course.id)
        .order_by(HistoryEntry.id)
    )
    return [f"{h.reason}: {h.new_value}" if h.new_value else h.reason for h in rows]


def _held(world, t: Appointment, female: int) -> None:
    """Durchgeführt with participants and origins, ready for Final bestätigen."""
    if t.stage != DURCHGEFUEHRT:
        workflow.mark_done(world.db, t, "Kim")
    total = female + 5
    data = _youth(
        world,
        t.date,
        participants_female=female,
        participants_male=5,
        origin_name=["Musterstadt"],
        origin_count=[str(total)],
    )
    workflow.save(world.db, t, data, "Kim")


def test_done_when_six_termine_split_at_four_count_anew(world):
    """A 6-Termin series split at Nr 4 gives two courses numbered 1-3 and 1-3, the new course copies
    the values, the Verlauf records it on both courses and the moved Termine, nothing is deleted, and
    the new Nr 1 counts after Final bestätigen."""
    db = world.db
    first = TODAY - dt.timedelta(weeks=8)  # all held by now
    before = metrics.totals(db, metrics.Filters(), TODAY, 9)
    old = _series(world, first)
    contact = Contact(place_id=world.school.id, name="Frau Muster")
    db.add(contact)
    db.flush()
    old.note, old.contact_id, old.lead_factor, old.travel_hours = "Raum 12", contact.id, Decimal("1.5"), None
    series.confirm_all(db, old, "Kim")
    termine = _termine(old)
    for i, t in enumerate(termine):
        _held(world, t, female=6 + i)
    ids = {t.id for t in termine}

    new = series.split(db, termine[3], "Lea", world.lea)
    assert (_numbers(old), _numbers(new)) == ([1, 2, 3], [1, 2, 3])
    assert [t.id for t in _termine(new)] == [t.id for t in termine[3:]]
    assert {t.stage for t in termine} == {DURCHGEFUEHRT}  # the Termine themselves are unchanged
    # Every course value is copied (Klasse/Alter too); created_by is the acting person.
    skip = {"id", "created_at", "created_by_id"}
    for column in Course.__table__.columns:
        if column.key not in skip:
            assert getattr(new, column.key) == getattr(old, column.key), column.key
    assert new.created_by_id == world.lea.id and new.contact_id == contact.id
    # Nothing is deleted.
    assert set(db.scalars(sa.select(Appointment.id).where(Appointment.id.in_(ids)))) == ids
    assert db.get(Course, old.id) is not None

    # Verlauf: both courses, and the field "Kurs" on each moved Termin.
    day = termine[3].date.strftime("%d.%m.%Y")
    assert f"3 Termine ab {day} in Kurs {new.id} verschoben: neue Gruppe" in _course_rows(db, old)
    assert _course_rows(db, new) == [
        f"Kurs angelegt: neue Gruppe aus Kurs {old.id}",
        f"3 Termine aus Kurs {old.id} übernommen: neue Gruppe",
    ]
    for t in termine[3:]:
        (row,) = db.scalars(
            sa.select(HistoryEntry).where(
                HistoryEntry.table_name == "appointments",
                HistoryEntry.row_id == t.id,
                HistoryEntry.field == courses.COURSE_FIELD,
            )
        )
        assert (row.old_value, row.new_value, row.changed_by, row.reason) == (
            str(old.id),
            str(new.id),
            "Lea",
            "neue Gruppe",
        )
    renumbered = db.scalars(
        sa.select(HistoryEntry).where(
            HistoryEntry.row_id == termine[3].id,
            HistoryEntry.field == "number",
            HistoryEntry.old_value == "4",
        )
    ).one()
    assert (renumbered.new_value, renumbered.reason) == ("1", "neu berechnet")
    # The moved Termine show in the Verlauf of the new course.
    assert {h.row_id for h in workflow.history(db, new) if h.table_name == "appointments"} == {
        t.id for t in termine[3:]
    }

    # Final bestätigen: both Nr 1 count (6 + 5 and 9 + 5), the others only as Einsätze.
    for t in termine:
        workflow.finalize(db, t, "Kim", checked=True, today=TODAY)
    assert {t.stage for t in termine} == {ABGESCHLOSSEN}
    after = metrics.totals(db, metrics.Filters(), TODAY, 9)
    assert (after.sessions - before.sessions, after.participants - before.participants) == (6, 11 + 14)


def test_cancelled_later_termine_move_along_and_undated_ones_too(world):
    db = world.db
    old = _series(world, TODAY + dt.timedelta(days=7), 5)
    series.confirm_all(db, old, "Kim")
    termine = _termine(old)
    workflow.cancel(db, termine[3], "Ferien", "Kim")
    new = series.split(db, termine[2], "Kim")
    assert _numbers(old) == [1, 2]
    assert [(t.stage, t.number) for t in _termine(new)] == [
        (termine[2].stage, 1),
        (ABGESAGT, None),
        (termine[4].stage, 2),
    ]


def test_the_rules_refuse_what_is_not_a_new_group(world):
    db = world.db
    first = TODAY - dt.timedelta(weeks=8)
    old = _series(world, first, 4)
    series.confirm_all(db, old, "Kim")
    termine = _termine(old)

    # Not the first Termin, also when an earlier one is cancelled (the first that takes place).
    with pytest.raises(FormError, match="erste Termin"):
        series.split(db, termine[0], "Kim")
    workflow.cancel(db, termine[0], "krank", "Kim")
    with pytest.raises(FormError, match="erste Termin"):
        series.split(db, termine[1], "Kim")
    with pytest.raises(FormError, match="geplanten, bestätigten oder durchgeführten"):
        series.split(db, termine[0], "Kim")  # Abgesagt itself

    # A later Termin Abgeschlossen: refused; the Abgeschlossen one itself too.
    _held(world, termine[3], female=4)
    workflow.finalize(db, termine[3], "Kim", checked=True, today=TODAY)
    with pytest.raises(FormError, match="abgeschlossen"):
        series.split(db, termine[2], "Kim")
    with pytest.raises(FormError, match="geplanten, bestätigten oder durchgeführten"):
        series.split(db, termine[3], "Kim")

    # Imported: the selected Termin or a later one.
    other = _series(world, TODAY + dt.timedelta(days=7), 3)
    later = _termine(other)
    later[2].source = "slack"
    db.flush()
    with pytest.raises(FormError, match="folgender Termin ist übernommen"):
        series.split(db, later[1], "Kim")
    with pytest.raises(FormError, match="Übernommene Termine"):
        series.split(db, later[2], "Kim")

    # Continuous formats: every Termin counts anyway.
    world.format.continuous = True
    third = _series(world, TODAY + dt.timedelta(days=7), 3)
    with pytest.raises(FormError, match="fortlaufenden"):
        series.split(db, _termine(third)[1], "Kim")
    assert series.split_refusal(_termine(third)[1]) is not None
    # Nothing moved by any refusal.
    assert [len(c.appointments) for c in (old, other, third)] == [4, 3, 3]


def test_move_termine_into_an_existing_course(world):
    """The general contract (WM-177 reuses it): an existing target with Termine, both renumbered."""
    db = world.db
    a = _series(world, TODAY + dt.timedelta(days=7), 2)
    b = _series(world, TODAY + dt.timedelta(days=21), 2)
    sources = courses.move_termine(db, list(b.appointments), a, "Kim", "zusammengeführt")
    assert [s.id for s in sources] == [b.id]
    assert _numbers(a) == [1, 2, 3, 4] and b.appointments == []
    assert db.get(Course, b.id) is not None  # the caller decides about the emptied course
    assert courses.move_termine(db, list(a.appointments), a, "Kim", "nichts") == []


# --- Page -------------------------------------------------------------------------------------------


def test_split_on_the_course_page_and_old_links(world, monkeypatch):
    from tests.test_lists import _team

    db = world.db
    old = _series(world, today() + dt.timedelta(days=7), 6)
    termine = _termine(old)
    old_id, first_id, fourth_id = old.id, termine[0].id, termine[3].id
    db.commit()
    client = _team(monkeypatch)

    page = client.get(f"/planung/{old_id}?termin={fourth_id}").text
    assert "Neue Gruppe ab diesem Termin" in page and "Dieser und alle folgenden Termine (3)" in page
    assert 'value="split"' in page
    page = client.get(f"/planung/{old_id}?termin={first_id}").text
    assert "Neue Gruppe ab diesem Termin" not in page  # not offered at the first Termin

    refused = client.post(f"/planung/{old_id}/aktion", data={"action": "split", "termin": first_id})
    assert refused.status_code == 400 and "erste Termin" in refused.text

    response = client.post(
        f"/planung/{old_id}/aktion", data={"action": "split", "termin": fourth_id}, follow_redirects=False
    )
    assert response.status_code == 303
    location = response.headers["location"]
    new_id = int(re.search(r"/planung/(\d+)\?termin=(\d+)", location).group(1))
    assert new_id != old_id and f"termin={fourth_id}" in location and "Neue%20Gruppe%20angelegt" in location
    page = client.get(location).text
    assert "Termin 1 von 3" in page and "Neue Gruppe angelegt: 3 Termine aus Kurs" in page

    # An old link (calendar event) to the moved Termin leads to its current course.
    moved = client.get(f"/planung/{old_id}?termin={fourth_id}", follow_redirects=False)
    assert moved.status_code == 303 and moved.headers["location"] == f"/planung/{new_id}?termin={fourth_id}"
    via = client.get(f"/planung/termin/{fourth_id}", follow_redirects=False)
    assert via.headers["location"] == f"/planung/{new_id}?termin={fourth_id}"
    assert client.get(f"/planung/{old_id}").status_code == 200
    page = client.get(f"/planung/{old_id}").text
    assert "Termin 1 von 3" in page and f"in Kurs {new_id} verschoben: neue Gruppe" in page
    assert client.get(f"/planung/{old_id}?termin=999999").status_code == 404
