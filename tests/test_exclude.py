"""WM-182: excluding Kontexte, Orte and Formate. PostgreSQL, demo data only.

A Termin whose effective Kontext, Ort or Format is excluded counts nowhere and is shown nowhere to the
team; nothing is deleted. Admins exclude an entry with a reason on the Stammdaten pages (with the
proposal of Formate and Orte used only by excluded Termine) and take it back in the same way.
"""

import datetime as dt

import pytest
import sqlalchemy as sa

from metrics import auth, hints, lists, logins, messages, metrics
from metrics.db import (
    ABGESCHLOSSEN,
    CAL_OK,
    CONFIRMED,
    Appointment,
    CalendarOrphan,
    Context,
    Course,
    Format,
    HistoryEntry,
    Place,
    StoredHint,
)
from metrics.planning import caldav, mine, series, workflow
from metrics.web import public
from metrics.web.common import today
from tests.test_calendar import fake  # noqa: F401 (fixture)
from tests.test_lists import _admin, _team
from tests.test_web import _client
from tests.test_workflow import World

TODAY = today()
ALL = metrics.Filters()
WHY = "Partnerkurse, nicht unsere"


class Partner(World):
    """The demo world plus a partner Kontext, Ort and Format used only by the partner's courses."""

    def __init__(self, db):
        super().__init__(db)
        self.partner = Context(name="Partnerprojekt", status=CONFIRMED)
        self.house = Place(
            name="Partnerhaus",
            is_school=False,
            address="Am Weg 1, 12345 Musterstadt",
            municipality="Musterstadt",
            status=CONFIRMED,
        )
        self.robots = Format(name="Roboterbau", category="Engineering", duration_hours=2, status=CONFIRMED)
        db.add_all([self.partner, self.house, self.robots])
        self.kim.login_subject = "kc-kim"
        self.kim.slack_id = "U0KIM00001"
        db.flush()

    def partner_values(self) -> dict:
        return {"context_id": self.partner.id, "place_id": self.house.id, "format_id": self.robots.id}


@pytest.fixture
def world(db, instance):
    from metrics.ingest import store

    store.seed_reference(db, instance)
    w = Partner(db)
    db.commit()
    return w


def _planned(w: World, day: dt.date, **values) -> Appointment:
    return series.create(w.db, w.basics(date=day.isoformat(), **values), "Kim")


def _held(w: World, day: dt.date, **values) -> Appointment:
    """A Termin at `day` (in the past) through to Abgeschlossen, with 11 participants."""
    t = _planned(w, day, **values)
    workflow.confirm(w.db, t, None, "Kim")
    workflow.mark_done(w.db, t, "Kim")
    workflow.save(
        w.db, t, w.basics(date=day.isoformat(), participants_female=6, participants_male=5, **values), "Kim"
    )
    workflow.finalize(w.db, t, "Kim", checked=True, today=TODAY)
    assert t.stage == ABGESCHLOSSEN
    return t


def _exclude(w: World, kind: lists.Kind, entry, excluded: bool = True) -> None:
    lists.set_excluded(w.db, kind, entry, excluded, "Alex", WHY)
    w.db.commit()


def _excluded_ids(db) -> set[int]:
    return set(db.scalars(sa.select(Appointment.id).where(Appointment.excluded)))


def _as_kim(monkeypatch):
    client = _client(monkeypatch)
    client.cookies.set(auth.COOKIE_NAME, logins.start(auth.Login("Kim", subject="kc-kim")))
    return client


# --- The rule --------------------------------------------------------------------------------------


def test_a_termin_is_excluded_by_its_effective_context_place_or_format(world):
    w = world
    day = TODAY + dt.timedelta(days=10)
    by_context = _planned(w, day, context_id=w.partner.id)
    by_place = _planned(w, day, place_id=w.house.id)
    by_format = _planned(w, day, format_id=w.robots.id)
    ours = _planned(w, day)
    w.db.commit()
    assert _excluded_ids(w.db) == set() and not any(t.excluded for t in (by_context, by_place, by_format))

    _exclude(w, lists.CONTEXTS, w.partner)
    _exclude(w, lists.PLACES, w.house)
    _exclude(w, lists.FORMATS, w.robots)
    gone = {by_context.id, by_place.id, by_format.id}
    assert _excluded_ids(w.db) == gone
    assert [t.excluded for t in (by_context, by_place, by_format, ours)] == [True, True, True, False]
    assert {c.id for c in w.db.scalars(sa.select(Course).where(Course.excluded))} == {
        t.course_id for t in (by_context, by_place, by_format)
    }
    # Taken back in: the Ort's Termin counts again.
    _exclude(w, lists.PLACES, w.house, excluded=False)
    assert _excluded_ids(w.db) == {by_context.id, by_format.id}


def test_kept_values_decide_for_their_termin(world):
    """WM-135: a Termin that kept its values follows them, not its course's."""
    w = world
    first = _held(w, TODAY - dt.timedelta(days=14), reihe_rhythmus="woechentlich", reihe_anzahl=2)
    second = next(t for t in first.course.appointments if t.id != first.id)
    # The course moves to the partner's Kontext: the Abgeschlossen Termin keeps Projekt A.
    workflow.save(w.db, second, w.basics(date=second.date.isoformat(), context_id=w.partner.id), "Kim")
    w.db.commit()
    assert first.has_frozen_values and first.context is w.context and second.context is w.partner
    _exclude(w, lists.CONTEXTS, w.partner)
    assert _excluded_ids(w.db) == {second.id}
    assert (first.excluded, second.excluded, first.course.excluded) == (False, True, True)
    # The other way round: excluding the kept Kontext excludes only the kept Termin.
    _exclude(w, lists.CONTEXTS, w.partner, excluded=False)
    _exclude(w, lists.CONTEXTS, w.context)
    assert _excluded_ids(w.db) == {first.id}


# --- Figures and pages -----------------------------------------------------------------------------


def test_figures_front_page_table_and_lists_leave_excluded_termine_out(world, monkeypatch):
    w = world
    day = TODAY - dt.timedelta(days=7)
    ours = _held(w, day)
    theirs = _held(w, day - dt.timedelta(days=1), **w.partner_values())
    planned = _planned(w, TODAY + dt.timedelta(days=3), lead=w.kim.id, **w.partner_values())
    w.db.commit()
    team = _team(monkeypatch)
    before = metrics.key_figures(w.db, ALL, TODAY, 9)
    assert (before.sessions, before.participants, before.places) == (2, 22, 2)
    csv_before = team.get("/tabelle.csv?period=all").text

    _exclude(w, lists.CONTEXTS, w.partner)
    public.clear_cache()
    after = metrics.key_figures(w.db, ALL, TODAY, 9)
    assert (after.sessions, after.participants, after.places) == (1, 11, 1)
    assert metrics.totals(w.db, ALL, TODAY, 9) == metrics.Totals(1, 11, 1)
    front = team.get("/api/sessions-over-time?period=all").json()
    assert front["meta"]["totals"] == {"sessions": 1, "participants": 11, "locations": 1}
    csv = team.get("/tabelle.csv?period=all").text
    assert len(csv.splitlines()) == len(csv_before.splitlines()) - 1 and "Partnerhaus" not in csv
    assert "Partnerhaus" not in team.get("/tabelle?period=all").text
    by_context = team.get("/api/analyse/by/kontext?period=all").text
    assert "Partnerprojekt" not in by_context and "Projekt A" in by_context

    # The course list, the calendar, the Team page and Mein Bereich.
    closed = team.get("/planung?phase=Abgeschlossen").text
    assert f"termin={ours.id}" in closed and f"termin={theirs.id}" not in closed
    assert f"termin={planned.id}" not in team.get("/planung?phase=alle").text
    week = f"/kalender?datum={planned.date.isoformat()}"
    assert f"termin/{planned.id}" not in team.get(week).text
    assert team.get(f"/kalender/termin/{planned.id}", headers={"HX-Request": "true"}).status_code == 404
    assert f"termin={planned.id}" not in team.get(f"/team?datum={planned.date.isoformat()}").text
    kim = w.kim
    assert planned.id not in {t.id for t in mine.upcoming(w.db, kim, TODAY)}
    assert planned.id not in {task.t.id for task in mine.tasks(w.db, kim, TODAY)}

    # The pickers and filters no longer offer the entry; a course that has it still shows it.
    assert w.partner not in lists.choices(w.db, lists.CONTEXTS)
    assert w.partner in lists.choices(w.db, lists.CONTEXTS, selected_id=w.partner.id)
    picker = team.get("/stammdaten/kontexte/auswahl?feld=context_id").text
    assert "Partnerprojekt" not in picker and "Projekt A" in picker
    assert "Partnerprojekt" not in team.get("/planung").text
    # Last: a new client replaces the logins of the earlier ones.
    assert "Partnerprojekt" not in _as_kim(monkeypatch).get("/mein-bereich").text


def test_the_team_gets_404_on_an_excluded_course_and_admins_a_banner_without_actions(world, monkeypatch):
    w = world
    t = _planned(w, TODAY + dt.timedelta(days=3), **w.partner_values())
    w.db.commit()
    _exclude(w, lists.PLACES, w.house)
    team = _team(monkeypatch)
    assert team.get(f"/planung/{t.course_id}").status_code == 404
    assert team.get(f"/planung/termin/{t.id}", follow_redirects=False).status_code == 404
    admin = _admin(monkeypatch)  # from here on every client is an admin (AUTH_MODE=off)
    page = admin.get(f"/planung/{t.course_id}")
    assert page.status_code == 200 and "Ausgeschlossen: zählt nirgends." in page.text
    assert (
        'id="course-form"' not in page.text
        and f"/stammdaten/orte?status=ausgeschlossen&amp;id={w.house.id}" in page.text
    )
    # No action works on it, not even for an admin.
    data = {"termin": str(t.id), "action": "cancel", "cancel_reason": "x"}
    assert admin.post(f"/planung/{t.course_id}/aktion", data=data).status_code == 404
    assert admin.post(f"/planung/{t.course_id}", data={"termin": str(t.id)}).status_code == 404


# --- Hints, Slack and the calendar -----------------------------------------------------------------


def test_excluded_termine_get_no_hints(world, monkeypatch):
    w = world
    t = _planned(w, TODAY - dt.timedelta(days=2), **w.partner_values())  # Geplant, date passed
    hints.refresh(w.db, [t.id])
    w.db.commit()
    assert w.db.scalars(sa.select(StoredHint).where(StoredHint.appointment_id == t.id)).all()
    admin = _admin(monkeypatch)
    response = admin.post(
        f"/stammdaten/kontexte/{w.partner.id}/ausschliessen", data={"reason": WHY}, follow_redirects=False
    )
    assert response.status_code == 303
    w.db.expire_all()
    assert w.db.scalars(sa.select(StoredHint).where(StoredHint.appointment_id == t.id)).all() == []
    assert hints.compute(w.db, [w.db.get(Appointment, t.id)]) == []
    assert all(f.appointment_id != t.id for f in hints.refresh_all(w.db))


def test_slack_messages_skip_excluded_termine(world):
    w = world
    tomorrow = TODAY + dt.timedelta(days=1)
    ours = _planned(w, tomorrow, lead=w.kim.id)
    theirs = _planned(w, tomorrow, lead=w.kim.id, start_time="13:00", end_time="14:00", **w.partner_values())
    for t in (ours, theirs):
        workflow.confirm(w.db, t, None, "Kim")
    w.db.commit()
    assert {t.id for t, _ in messages.reminders_due(w.db, TODAY)} == {ours.id, theirs.id}
    _exclude(w, lists.FORMATS, w.robots)
    assert {t.id for t, _ in messages.reminders_due(w.db, TODAY)} == {ours.id}
    assert theirs.id not in {t.id for t in messages.weekly_figures(w.db, TODAY).termine}
    due = {t.id for t, *_ in messages.after_course_due(w.db, tomorrow + dt.timedelta(days=1))}
    assert ours.id in due and theirs.id not in due


def test_the_calendar_check_leaves_excluded_termine_alone(world, fake):  # noqa: F811
    w = world
    calendar = caldav.get_calendar()
    day = TODAY + dt.timedelta(days=7)
    entered = _planned(w, day, **w.partner_values())
    workflow.confirm(w.db, entered, None, "Kim")
    caldav.enter(w.db, calendar, entered, "", "Kim")
    new = _planned(w, day, start_time="13:00", end_time="14:00", **w.partner_values())
    workflow.confirm(w.db, new, None, "Kim")
    w.db.commit()
    event = fake.event(entered.calendar_uid)
    _exclude(w, lists.CONTEXTS, w.partner)
    # The entered Termin changes after the exclusion: nothing is written, cancelled or deleted.
    workflow.save(
        w.db,
        entered,
        w.basics(date=day.isoformat(), start_time="10:00", end_time="12:00", **w.partner_values()),
        "Kim",
    )
    assert caldav.push(w.db, calendar, entered, "", "Kim") is None
    result = caldav.check(w.db, calendar, TODAY)
    assert (result.checked, result.entered, result.pushed, result.orphans) == (0, [], [], 0)
    assert fake.event(entered.calendar_uid) == event and fake.deletes == 0
    assert new.calendar_uid is None and entered.calendar_state == CAL_OK
    assert w.db.scalars(sa.select(CalendarOrphan)).all() == []
    with pytest.raises(caldav.CalendarError):
        caldav.enter(w.db, calendar, new, "", "Kim")
    # Taken back in, the check enters the new one and updates the old one.
    _exclude(w, lists.CONTEXTS, w.partner, excluded=False)
    result = caldav.check(w.db, calendar, TODAY)
    assert [x.split(":")[0] for x in result.entered] == [f"Termin {new.id}"]
    assert fake.event(entered.calendar_uid).start.hour == 10


# --- The admin's toggle and the proposal -----------------------------------------------------------


def test_the_proposal_offers_formate_and_orte_used_only_by_excluded_termine(world):
    w = world
    day = TODAY + dt.timedelta(days=5)
    _planned(w, day, **w.partner_values())
    shared = _planned(w, day, context_id=w.partner.id)  # Löten and the school: used by our courses too
    _planned(w, day, start_time="13:00", end_time="14:00")
    w.db.commit()
    proposal = lists.exclusion_proposal(w.db, lists.CONTEXTS, w.partner)
    assert [(k, e) for k, e in proposal] == [(lists.FORMATS, w.robots), (lists.PLACES, w.house)]
    # Once the school's other Termin is excluded too (by its own Kontext), the school is offered.
    _exclude(w, lists.CONTEXTS, w.context)
    names = [lists.label(e) for _, e in lists.exclusion_proposal(w.db, lists.CONTEXTS, w.partner)]
    assert w.school.name in names and shared.excluded is False
    # An Ort: its Formate only.
    _exclude(w, lists.CONTEXTS, w.context, excluded=False)
    assert lists.exclusion_proposal(w.db, lists.PLACES, w.house) == [(lists.FORMATS, w.robots)]


def test_admin_excludes_with_reason_and_proposal_and_takes_it_back(world, monkeypatch):
    w = world
    _planned(w, TODAY + dt.timedelta(days=5), **w.partner_values())
    w.db.commit()
    admin = _admin(monkeypatch)
    detail = admin.get(f"/stammdaten/kontexte?id={w.partner.id}").text
    assert f'action="/stammdaten/kontexte/{w.partner.id}/ausschliessen"' in detail
    assert f'value="formate:{w.robots.id}"' in detail and f'value="orte:{w.house.id}"' in detail
    url = f"/stammdaten/kontexte/{w.partner.id}/ausschliessen"
    refused = admin.post(url, data={"reason": " "})
    assert refused.status_code == 422 and "Bitte einen Grund angeben." in refused.text
    done = admin.post(
        url, data={"reason": WHY, "mit": [f"formate:{w.robots.id}", "orte:99999"]}, follow_redirects=False
    )
    assert done.status_code == 303 and "status=ausgeschlossen" in done.headers["location"]
    w.db.expire_all()
    assert (w.partner.excluded, w.robots.excluded, w.house.excluded) == (True, True, False)
    rows = w.db.scalars(
        sa.select(HistoryEntry).where(HistoryEntry.field == "excluded").order_by(HistoryEntry.id)
    ).all()
    assert [(r.table_name, r.row_id, r.old_value, r.new_value, r.changed_by) for r in rows] == [
        ("contexts", w.partner.id, "nein", "ja", auth.OFF_USER),
        ("formats", w.robots.id, "nein", "ja", auth.OFF_USER),
    ]
    assert rows[0].reason == WHY and rows[1].reason == f"{WHY} (zusammen mit Kontext „Partnerprojekt“)"

    # Hidden from the default list, shown with the filter, with "Wieder aufnehmen …".
    assert "Partnerprojekt" not in admin.get("/stammdaten/kontexte").text
    shown = admin.get(f"/stammdaten/kontexte?status=ausgeschlossen&id={w.partner.id}").text
    assert "Partnerprojekt" in shown and f'action="/stammdaten/kontexte/{w.partner.id}/aufnehmen"' in shown
    assert "Ausgeschlossen: zählt nirgends." in shown
    back = admin.post(f"/stammdaten/kontexte/{w.partner.id}/aufnehmen", data={"reason": "doch unsere"})
    assert back.status_code == 200
    w.db.expire_all()
    assert (w.partner.excluded, w.robots.excluded) == (
        False,
        True,
    )  # the Format stays until taken back itself
    assert "Partnerprojekt" in admin.get("/stammdaten/kontexte").text


def test_the_team_cannot_exclude_nor_see_excluded_entries(world, monkeypatch):
    w = world
    team = _team(monkeypatch)
    for action in ("ausschliessen", "aufnehmen"):
        response = team.post(f"/stammdaten/kontexte/{w.partner.id}/{action}", data={"reason": WHY})
        assert response.status_code == 403
    assert "ausschliessen" not in team.get(f"/stammdaten/kontexte?id={w.partner.id}").text
    _exclude(w, lists.CONTEXTS, w.partner)
    page = team.get(f"/stammdaten/kontexte?status=ausgeschlossen&id={w.partner.id}").text
    assert "Partnerprojekt" not in page and 'value="ausgeschlossen"' not in page
    # Lists without the flag have no such route.
    admin = _admin(monkeypatch)
    assert admin.post("/stammdaten/material/1/ausschliessen", data={"reason": WHY}).status_code == 404
