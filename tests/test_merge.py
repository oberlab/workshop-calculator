"""WM-177 "Mit anderen Kursen zusammenführen": the Termine of other courses move into a course
(`series.merge_into`, `courses.move_termine`), the emptied courses are deleted with a Verlauf row,
and counted figures stay the same. Admins only. Demo data only."""

import datetime as dt
import re
from decimal import Decimal

import pytest
import sqlalchemy as sa

from metrics import courses, metrics
from metrics.db import (
    ABGESCHLOSSEN,
    BESTAETIGT,
    DURCHGEFUEHRT,
    GEPLANT,
    Appointment,
    Contact,
    Course,
    HistoryEntry,
)
from metrics.planning import series
from metrics.planning.workflow import FormError
from tests.test_workflow import TODAY, World

MONDAY = dt.date(2026, 9, 14)  # before TODAY: the Slack-like Termine are in the past


@pytest.fixture
def world(db, instance):
    from metrics.ingest import store

    store.seed_reference(db, instance)
    db.flush()
    return World(db)


def _slack(
    world,
    day: dt.date,
    number: int,
    stage: str,
    *,
    start: str = "09:00",
    class_age: str = "7. Klasse",
    participants: int | None = None,
    source: str = "slack",
    place=None,
    context=None,
    format_=None,
) -> Course:
    """A course of one imported Termin, as the Slack transfer made them (one course per Slack item)."""
    course = courses.create_course(
        world.db,
        by="Transfer",
        format_id=(format_ or world.format).id,
        context_id=(context or world.youth).id,
        place_id=(place or world.school).id,
        class_age_text=class_age,
    )
    begin = dt.time.fromisoformat(start)
    world.db.add(
        Appointment(
            course=course,
            number=number,
            date=day,
            start_time=begin,
            end_time=dt.time(begin.hour + 2, begin.minute),
            duration_hours=Decimal(2),
            stage=stage,
            participants_total=participants,
            billed=False,
            source=source,
            source_key=f"test-{course.id}",
        )
    )
    world.db.flush()
    world.db.expire(course, ["appointments"])
    return course


def _rows(db, table: str, row_id: int) -> list[HistoryEntry]:
    return list(
        db.scalars(
            sa.select(HistoryEntry)
            .where(HistoryEntry.table_name == table, HistoryEntry.row_id == row_id)
            .order_by(HistoryEntry.id)
        )
    )


def _figures(db, **filters):
    return metrics.key_figures(db, metrics.Filters(**filters), TODAY, 9)


def _fablab(world) -> list[Course]:
    """Slack Nr 2-6, weekly, one course each: Nr 2 Abgeschlossen with participants and another
    Klasse/Alter than the rest, Nr 3 and 4 Durchgeführt, Nr 5 Bestätigt, Nr 6 Geplant."""
    stages = [ABGESCHLOSSEN, DURCHGEFUEHRT, DURCHGEFUEHRT, BESTAETIGT, GEPLANT]
    return [
        _slack(
            world,
            MONDAY + dt.timedelta(weeks=i),
            i + 2,
            stage,
            class_age="Klasse 5" if i == 0 else "7. Klasse",
            participants=14 if stage in (ABGESCHLOSSEN, DURCHGEFUEHRT) else None,
        )
        for i, stage in enumerate(stages)
    ]


def test_done_when_the_fablab_courses_become_one_course(world):
    """Five Slack courses (Nr 2-6) into the course of Nr 4: one course numbered 2-6 in date order, the
    Abgeschlossen Termin keeps its values and counts as before, the four emptied courses are deleted
    with a Verlauf row, and the contact of a deleted course goes to the target."""
    db = world.db
    split = _fablab(world)
    target = split[2]
    contact = Contact(place_id=world.school.id, name="Frau Muster")
    db.add(contact)
    db.flush()
    split[0].contact_id = contact.id
    closed = split[0].appointments[0]
    group = closed.target_group
    before = (_figures(db), _figures(db, target_groups=[group]))
    assert before[1].sessions == 1

    sources = [c for c in split if c is not target]
    source_ids = [c.id for c in sources]
    assert [c.course.id for c in series.merge_candidates(db, target)] == source_ids
    deleted = series.merge_into(db, sources, target, "Alex")
    db.expire_all()

    assert deleted == source_ids
    assert all(db.get(Course, i) is None for i in source_ids)
    termine = courses.in_order(db.get(Course, target.id).appointments)
    assert [t.number for t in termine] == [2, 3, 4, 5, 6]
    assert [t.date for t in termine] == [MONDAY + dt.timedelta(weeks=i) for i in range(5)]
    # The Abgeschlossen Termin keeps its own Klasse/Alter (it differs from the target's), so the
    # figures stay byte for byte; the open ones follow the target.
    closed = db.get(Appointment, closed.id)
    assert closed.frozen_at is not None and closed.class_age_text == "Klasse 5"
    assert {t.class_age_text for t in termine if t.id != closed.id} == {"7. Klasse"}
    assert all(t.frozen_at is None for t in termine if t.id != closed.id)
    assert (_figures(db), _figures(db, target_groups=[group])) == before
    assert db.get(Course, target.id).contact_id == contact.id

    # Verlauf: a deleted course says where it went; the target and each moved Termin record the move.
    for course_id in source_ids:
        last = _rows(db, "courses", course_id)[-1]
        assert last.field == series.MERGED_FIELD and last.new_value == str(target.id)
        assert last.reason == f"Kurs gelöscht: zusammengeführt in Kurs {target.id}"
        assert last.changed_by == "Alex"
        assert series.merged_into(db, course_id) == target.id
    reasons = [h.reason for h in _rows(db, "courses", target.id)]
    assert all(f"1 Termin aus Kurs {i} übernommen" in reasons for i in source_ids)
    kept = [h for h in _rows(db, "appointments", closed.id) if h.field == courses.KEPT_FIELD]
    assert len(kept) == 1 and f"Zusammengeführt in Kurs {target.id}" in kept[0].reason


def test_parallel_groups_merge_the_earlier_termine_only(world):
    """Perspektivwerkstatt: two groups on the same days, A the earlier Termin, B the later. Each is
    merged by a person's choice; candidates list both groups with their times."""
    db = world.db
    days = [MONDAY + dt.timedelta(weeks=i) for i in range(3)]
    a = [_slack(world, d, i + 1, ABGESCHLOSSEN, start="09:00", participants=10) for i, d in enumerate(days)]
    b = [_slack(world, d, i + 1, ABGESCHLOSSEN, start="11:00", participants=12) for i, d in enumerate(days)]
    before = _figures(db)

    offered = series.merge_candidates(db, a[0])
    assert {c.course.id for c in offered} == {c.id for c in a[1:] + b}
    assert [c.termine[0].start_time for c in offered if c.course.id == b[0].id] == [dt.time(11)]

    series.merge_into(db, a[1:], a[0], "Alex")
    series.merge_into(db, b[1:], b[0], "Alex")
    db.expire_all()
    for group, start in ((a, dt.time(9)), (b, dt.time(11))):
        termine = courses.in_order(db.get(Course, group[0].id).appointments)
        assert [(t.number, t.date, t.start_time) for t in termine] == [
            (i + 1, d, start) for i, d in enumerate(days)
        ]
    assert _figures(db) == before
    assert (
        db.scalar(sa.select(sa.func.count()).select_from(Course).where(Course.id.in_([c.id for c in a + b])))
        == 2
    )


def test_refusals(world):
    db = world.db
    one = _slack(world, MONDAY, 2, DURCHGEFUEHRT)
    two = _slack(world, MONDAY + dt.timedelta(weeks=1), 3, DURCHGEFUEHRT)
    legacy = _slack(world, MONDAY + dt.timedelta(weeks=2), 4, ABGESCHLOSSEN, source="baseline")
    other_format = _slack(world, MONDAY + dt.timedelta(weeks=2), 4, DURCHGEFUEHRT, format_=world.format)
    other_format.format = None
    other_place = _slack(world, MONDAY + dt.timedelta(weeks=2), 4, DURCHGEFUEHRT, place=world.makerspace)
    other_context = _slack(world, MONDAY + dt.timedelta(weeks=2), 4, DURCHGEFUEHRT, context=world.context)
    far = _slack(world, MONDAY + dt.timedelta(weeks=12), 5, DURCHGEFUEHRT)
    db.flush()

    with pytest.raises(FormError, match="mindestens einen Kurs"):
        series.merge_into(db, [], one, "Alex")
    with pytest.raises(FormError, match="mit sich selbst"):
        series.merge_into(db, [one], one, "Alex")
    with pytest.raises(FormError, match="früheren Daten"):
        series.merge_into(db, [legacy], one, "Alex")
    with pytest.raises(FormError, match="früheren Daten"):
        series.merge_into(db, [one], legacy, "Alex")
    with pytest.raises(FormError, match="anderes Format"):
        series.merge_into(db, [other_format], one, "Alex")
    with pytest.raises(FormError, match="anderen Ort"):
        series.merge_into(db, [two, other_place], one, "Alex")
    with pytest.raises(FormError, match="anderen Kontext"):
        series.merge_into(db, [other_context], one, "Alex")
    # A Termin that kept another Format (WM-135) is another course, too.
    t = two.appointments[0]
    courses.keep(db, t, courses.course_values(two) | {"format": None}, "Alex")
    with pytest.raises(FormError, match="anderes Format"):
        series.merge_into(db, [two], one, "Alex")
    # Nothing moved; the candidates leave out legacy, other values and courses far away.
    assert [len(c.appointments) for c in (one, two, legacy, far)] == [1, 1, 1, 1]
    assert series.merge_candidates(db, one) == []
    assert series.merge_candidates(db, legacy) == []
    # A far course is merged only when a person asks for it (it is not offered).
    assert series.merge_into(db, [far], one, "Alex") == [far.id]


# --- Page -------------------------------------------------------------------------------------------


def test_merge_on_the_course_page_admins_only_and_old_links(world, monkeypatch):
    from tests.test_lists import _admin, _team

    db = world.db
    split = _fablab(world)
    target, ids = split[0], [c.id for c in split]
    moved = {c.id: c.appointments[0].id for c in split}
    db.commit()

    team = _team(monkeypatch)
    page = team.get(f"/planung/{target.id}").text
    assert "Mit anderen Kursen zusammenführen" not in page
    refused = team.post(
        f"/planung/{target.id}/zusammenfuehren", data={"kurs": ids[1]}, follow_redirects=False
    )
    assert refused.status_code == 403
    assert db.get(Course, ids[1]) is not None

    admin = _admin(monkeypatch)
    page = admin.get(f"/planung/{ids[2]}").text
    # The WM-175 note of an imported single Nr 4 links to the section, which then opens.
    assert "die anderen Termine der Reihe liegen in eigenen Kursen." in page
    link = re.search(r'href="(/planung/\d+\?termin=\d+&amp;zusammenfuehren=1#zusammenfuehren)"', page).group(
        1
    )
    opened = admin.get(link.replace("&amp;", "&").split("#")[0]).text
    assert 'id="zusammenfuehren" open' in opened
    page = admin.get(f"/planung/{target.id}").text
    assert 'id="zusammenfuehren"' in page and 'id="zusammenfuehren" open' not in page
    assert all(f'name="kurs" value="{i}"' in page for i in ids[1:])
    assert "in diesen Kurs übernehmen" in page

    refused = admin.post(f"/planung/{target.id}/zusammenfuehren", data={"kurs": target.id})
    assert refused.status_code == 400 and "mit sich selbst" in refused.text

    response = admin.post(
        f"/planung/{target.id}/zusammenfuehren", data={"kurs": ids[1:]}, follow_redirects=False
    )
    assert response.status_code == 303
    page = admin.get(response.headers["location"]).text
    assert "Zusammengeführt: Kurs" in page and "der Kurs hat jetzt 5 Termine" in page
    db.expire_all()
    assert [t.number for t in courses.in_order(db.get(Course, target.id).appointments)] == [2, 3, 4, 5, 6]

    # Old links (calendar events) to a Termin of a deleted course, and the course's own address.
    for course_id in ids[1:]:
        old = admin.get(f"/planung/{course_id}?termin={moved[course_id]}", follow_redirects=False)
        assert old.status_code == 303
        assert old.headers["location"] == f"/planung/{target.id}?termin={moved[course_id]}"
        bare = admin.get(f"/planung/{course_id}", follow_redirects=False)
        assert bare.status_code == 303 and bare.headers["location"] == f"/planung/{target.id}"
    assert admin.get("/planung/999999", follow_redirects=False).status_code == 404
