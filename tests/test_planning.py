"""Planning pages (WM-110): course list, course page, new course, actions, availability. PostgreSQL,
demo data only; the workflow rules themselves are tested in tests/test_workflow.py."""

import datetime as dt
import re

import pytest
import sqlalchemy as sa

from metrics import hints
from metrics.db import (
    ABGESCHLOSSEN,
    BESTAETIGT,
    DURCHGEFUEHRT,
    GEPLANT,
    Appointment,
    Course,
    HintDecision,
    HistoryEntry,
)
from metrics.planning import workflow
from metrics.web import planning
from metrics.web.common import MONTHS, today
from tests.test_lists import _admin, _team
from tests.test_mine import _as
from tests.test_workflow import World, form

DAY = today() + dt.timedelta(days=7)


@pytest.fixture
def world(db, instance):
    from metrics.ingest import store

    store.seed_reference(db, instance)
    w = World(db)
    db.commit()
    return w


def _basics(w: World, **extra) -> dict:
    values = dict(
        format_id=w.format.id,
        context_id=w.context.id,
        place_id=w.school.id,
        class_kind="klasse",
        class_level=3,
        date=DAY.isoformat(),
        start_time="09:00",
        end_time="11:00",
        lead=w.kim.id,
    )
    return values | extra


def _termin(db, course_id: int) -> Appointment:
    db.expire_all()
    return db.scalars(sa.select(Appointment).where(Appointment.course_id == course_id)).one()


def _create(client, w, **extra) -> int:
    response = client.post("/planung/neu", data=_basics(w, **extra), follow_redirects=False)
    assert response.status_code == 303, response.text
    return int(re.search(r"/planung/(\d+)", response.headers["location"]).group(1))


def test_a_course_from_geplant_to_abgeschlossen_in_the_pages(world, monkeypatch):
    client = _team(monkeypatch)
    db = world.db
    new = client.get(f"/planung/neu?date={DAY.isoformat()}")
    assert new.status_code == 200 and f'value="{DAY.isoformat()}"' in new.text
    assert 'id="picker-place_id"' in new.text and "Neu vorschlagen" in new.text
    # Geplant: a day without times is fine.
    response = client.post("/planung/neu", data={"date": DAY.isoformat()}, follow_redirects=False)
    assert response.status_code == 303
    day_only = int(re.search(r"/planung/(\d+)", response.headers["location"]).group(1))
    assert _termin(db, day_only).stage == GEPLANT

    yesterday = (today() - dt.timedelta(days=1)).isoformat()  # held, so it can be finally confirmed
    course_id = _create(client, world, date=yesterday)
    page = client.get(f"/planung/{course_id}").text
    assert "Löten" in page and 'value="confirm"' in page and "Was fehlt noch" in page
    t = _termin(db, course_id)
    # The stage bar's main button saves the form, then confirms.
    data = _basics(world, termin=t.id, dann="confirm", end_time="11:30", date=yesterday)
    assert client.post(f"/planung/{course_id}", data=data, follow_redirects=False).status_code == 303
    t = _termin(db, course_id)
    assert (t.stage, t.end_time) == (BESTAETIGT, dt.time(11, 30))
    data = _basics(
        world, termin=t.id, dann="done", participants_female=4, participants_male=3, date=yesterday
    )
    assert client.post(f"/planung/{course_id}", data=data, follow_redirects=False).status_code == 303
    t = _termin(db, course_id)
    assert (t.stage, t.participants_total) == (DURCHGEFUEHRT, 7)
    page = client.get(f"/planung/{course_id}").text
    assert 'value="final"' in page and "Abrechnung" in page
    data = _basics(
        world, termin=t.id, dann="final", participants_female=4, participants_male=3, date=yesterday
    )
    response = client.post(f"/planung/{course_id}", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text
    assert _termin(db, course_id).stage == ABGESCHLOSSEN
    page = client.get(f"/planung/{course_id}").text
    assert "Gesperrt bis auf „Abgerechnet“" in page and f'action="/planung/{course_id}/aktion"' in page
    billed = client.post(
        f"/planung/{course_id}/aktion",
        data={"action": "billed", "termin": t.id, "billed": "1"},
        follow_redirects=False,
    )
    assert billed.status_code == 303 and _termin(db, course_id).billed is True
    history = db.scalars(sa.select(HistoryEntry.field).where(HistoryEntry.row_id == t.id)).all()
    assert "billed" in history and "stage" in history


def test_errors_keep_the_entered_values(world, monkeypatch):
    client = _team(monkeypatch)
    course_id = _create(client, world)
    t = _termin(world.db, course_id)
    data = _basics(world, termin=t.id, dann="confirm", place_id="", note="Bitte Laptops")
    response = client.post(f"/planung/{course_id}", data=data)
    assert response.status_code == 400
    assert "Zum Bestätigen fehlt: Ort" in response.text and "Bitte Laptops" in response.text
    assert _termin(world.db, course_id).stage == GEPLANT
    # The kept values are still unsaved: the page marks them so (WM-168); a plain view does not.
    assert 'id="course-form"' in response.text and " data-unsaved " in response.text
    assert " data-unsaved " not in client.get(f"/planung/{course_id}").text


def test_cancel_and_delete_in_the_pages(world, monkeypatch):
    client = _team(monkeypatch)
    db = world.db
    course_id = _create(client, world)
    t = _termin(db, course_id)
    refused = client.post(f"/planung/{course_id}/aktion", data={"action": "delete", "termin": t.id})
    assert refused.status_code == 400 and "Bitte das Löschen bestätigen" in refused.text
    deleted = client.post(
        f"/planung/{course_id}/aktion",
        data={"action": "delete", "termin": t.id, "really": "1"},
        follow_redirects=False,
    )
    assert deleted.status_code == 303 and client.get(f"/planung/{course_id}").status_code == 404

    course_id = _create(client, world)
    t = _termin(db, course_id)
    client.post(f"/planung/{course_id}", data=_basics(world, termin=t.id, dann="confirm"))
    cancelled = client.post(
        f"/planung/{course_id}/aktion",
        data={"action": "cancel", "termin": t.id, "reason": "Schule zu"},
        follow_redirects=False,
    )
    assert cancelled.status_code == 303
    assert "Abgesagt: Schule zu" in client.get(f"/planung/{course_id}").text


def test_team_members_accept_a_warning_on_the_course_page(world, monkeypatch):
    client = _team(monkeypatch)
    db = world.db
    first = _create(client, world)
    second = _create(client, world, lead=world.lea.id, start_time="13:00", end_time="14:00")
    t = _termin(db, first)
    page = client.get(f"/planung/{first}").text
    assert "Anderer Kurs am selben Tag" in page and f'action="/planung/{first}/akzeptieren"' in page
    hint = db.scalars(
        sa.select(hints.StoredHint).where(
            hints.StoredHint.appointment_id == t.id, hints.StoredHint.rule == "selber-tag"
        )
    ).one()
    # An Info hint needs no reason (WM-179/WM-180): accepted, and shown without empty quotes.
    assert "Grund (optional)" in page
    response = client.post(
        f"/planung/{first}/akzeptieren",
        data={"termin": t.id, "regel": "selber-tag", "schluessel": hint.key, "grund": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303
    decision = db.scalars(sa.select(HintDecision)).one()
    assert (decision.decided_by, decision.finding_key) == ("Team", f"termin:{_termin(db, second).id}")
    assert decision.reason == "" and "„“" not in client.get(f"/planung/{first}").text
    assert "Akzeptiert von Team" in client.get(f"/planung/{first}").text


def test_course_list_groups_by_month_in_one_table_and_filters(world, monkeypatch):
    client = _team(monkeypatch)
    db = world.db
    a = _create(client, world)
    later = DAY + dt.timedelta(days=40)  # always another month
    b = _create(
        client,
        world,
        date=later.isoformat(),
        lead=world.lea.id,
        place_id=world.makerspace.id,
        class_kind="alter",
        child_age=10,
    )
    html = client.get("/planung").text
    # WM-137: no KW (Kalender and Team show weeks); both months sit in one table, so the columns line up.
    assert "KW " not in html
    months = [f"{MONTHS[d.month - 1]} {d.year}" for d in (DAY, later)]
    assert html.count('class="group-row"') == 2 and all(m in html for m in months)
    assert html.count("<table") == 1 and html.count("<thead>") == 1
    assert html.count('class="month"') == 2 and 'class="card stage-geplant"' in html  # phones
    assert f"/planung/{a}?termin=" in html and f"/planung/{b}?termin=" in html
    only_lea = client.get(f"/planung?person={world.lea.id}").text
    assert f"/planung/{b}?termin=" in only_lea and f"/planung/{a}?termin=" not in only_lea
    at_school = client.get(f"/planung?ort={world.school.id}").text
    assert f"/planung/{a}?termin=" in at_school and f"/planung/{b}?termin=" not in at_school
    assert "Keine Termine" in client.get("/planung?phase=Abgeschlossen").text
    assert "Keine Termine" in client.get("/planung?kategorie=Gibt-es-nicht").text
    assert "(Anmeldung nicht verknüpft)" in html  # the password login has no person
    assert client.get("/planung?phase=Unsinn").status_code == 400
    # "Alle" (WM-114): every stage but Abgesagt.
    _termin(db, b).stage = "Abgesagt"
    db.commit()
    everything = client.get("/planung?phase=alle").text
    assert ">Alle<" in everything or "Alle</" in everything
    assert f"/planung/{a}?termin=" in everything and f"/planung/{b}?termin=" not in everything
    assert f"/planung/{b}?termin=" in client.get("/planung?phase=Abgesagt").text
    # Meine Kurse: the person linked to the login (OIDC subject), nobody without a link.
    world.kim.login_subject = "off"
    db.commit()
    mine = _admin(monkeypatch).get("/planung?person=ich").text
    assert f"/planung/{a}?termin=" in mine and f"/planung/{b}?termin=" not in mine
    assert "Keine Termine" in client.get("/planung?hinweise=kritisch").text
    assert db.scalar(sa.select(sa.func.count()).select_from(Appointment)) == 2


def test_availability_endpoint(world, monkeypatch):
    client = _team(monkeypatch)
    course_id = _create(client, world, support=[str(world.lea.id)])
    t = _termin(world.db, course_id)
    busy = client.get(f"/api/planung/belegt?date={DAY.isoformat()}&start=10:00&end=12:00").json()
    assert busy == {str(world.kim.id): "Löten (09:00–11:00)", str(world.lea.id): "Löten (09:00–11:00)"}
    assert (
        client.get(f"/api/planung/belegt?date={DAY.isoformat()}&start=10:00&end=12:00&exclude={t.id}").json()
        == {}
    )
    assert client.get("/api/planung/belegt?date=kein-datum").json() == {}


def test_termin_link_and_sidebar_counts(world, monkeypatch):
    client = _team(monkeypatch)
    db = world.db
    course_id = _create(client, world, date=(today() - dt.timedelta(days=2)).isoformat())
    t = _termin(db, course_id)
    response = client.get(f"/planung/termin/{t.id}", follow_redirects=False)
    assert response.headers["location"] == f"/planung/{course_id}?termin={t.id}"
    assert workflow.sidebar_counts(db) == {"courses_high": 1, "courses_medium": 0}  # Geplant, Datum vorbei
    assert 'title="1 Kurse mit kritischem Hinweis"' in client.get("/planung").text
    assert client.get("/planung/termin/999999").status_code == 404


def test_participants_form_in_geplant(world, monkeypatch):
    client = _team(monkeypatch)
    course_id = _create(client, world, participants_female=12, participants_male=10, participants_diverse=1)
    t = _termin(world.db, course_id)
    assert (t.stage, t.participants_total) == (GEPLANT, 23)
    page = client.get(f"/planung/{course_id}").text
    assert 'name="participants_unspecified"' in page and "auch vorab eintragbar" in page


def test_form_helper():
    assert form(a=1, b=["x", "y"], c=None) == {"a": ["1"], "b": ["x", "y"]}


def test_a_new_course_records_who_created_it_unseen_and_unchangeable(world, monkeypatch):
    """WM-138: a course created in the app stores the person of the login; nothing shows or edits it."""
    db = world.db
    # A shared password login has no person: the course stays without one.
    shared = _create(_team(monkeypatch), world)
    assert db.get(Course, shared).created_by_id is None

    world.lea.login_subject = "kc-lea"
    db.commit()
    client = _as(monkeypatch, "Lea", "kc-lea")
    course_id = _create(client, world, created_by_id=world.kim.id)  # a posted value is ignored
    db.expire_all()
    assert db.get(Course, course_id).created_by_id == world.lea.id
    page = client.get(f"/planung/{course_id}").text
    assert "created_by" not in page
    t = _termin(db, course_id)
    data = _basics(world, termin=t.id, created_by_id=world.kim.id, note="geändert")
    assert client.post(f"/planung/{course_id}", data=data, follow_redirects=False).status_code == 303
    db.expire_all()
    assert db.get(Course, course_id).created_by_id == world.lea.id
    fields = db.scalars(sa.select(HistoryEntry.field).where(HistoryEntry.table_name == "courses")).all()
    assert "note" in fields and "created_by_id" not in fields


def test_course_list_remembers_its_tab_and_filters(world, monkeypatch):
    """WM-164 (Alex, 2026-12-01): back on "Kurse" without filters, the last tab and filters apply
    again; "Zurücksetzen" clears them; a message alone keeps them."""
    client = _team(monkeypatch)
    a = _create(client, world)
    b = _create(client, world, place_id=world.makerspace.id, lead=world.lea.id)
    filtered = client.get(f"/planung?phase=alle&ort={world.makerspace.id}")
    assert planning.FILTER_COOKIE in filtered.headers["set-cookie"]
    assert "Path=/planung" in filtered.headers["set-cookie"] and "HttpOnly" in filtered.headers["set-cookie"]
    back = client.get("/planung").text
    assert f"/planung/{b}?termin=" in back and f"/planung/{a}?termin=" not in back
    assert f'value="{world.makerspace.id}" selected' in back or "Filter (1 aktiv)" in back
    assert "Gespeichert." in client.get("/planung?hinweis=Gespeichert.").text
    assert f"/planung/{a}?termin=" not in client.get("/planung?hinweis=Gespeichert.").text
    # "Zurücksetzen" keeps only the tab.
    client.get("/planung?phase=alle")
    again = client.get("/planung").text
    assert f"/planung/{a}?termin=" in again and f"/planung/{b}?termin=" in again
    # A broken cookie is ignored.
    client.cookies.set(planning.FILTER_COOKIE, "%%%", path="/planung")
    assert client.get("/planung").status_code == 200


def test_same_day_alternatives_in_the_list_and_the_choice(world, monkeypatch):
    """WM-139 (Alex, 2026-12-01): the list shows one line per alternative under the date and time
    (table and phone cards); "An welchem Tag?" offers each option, also two on one date."""
    client = _team(monkeypatch)
    later = DAY + dt.timedelta(days=1)
    course_id = _create(
        client,
        world,
        alt_date=[DAY.isoformat(), later.isoformat()],
        alt_start=["13:00", ""],
        alt_end=["15:00", ""],
    )
    t = _termin(world.db, course_id)
    same, plain = t.alternatives
    html = client.get("/planung").text
    short = lambda d: f"{['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So'][d.weekday()]} {d:%d.%m.}"  # noqa: E731
    # On narrower screens the Zeit column folds into Datum, each time under its date (WM-194).
    stacked = '<span class="time-stacked">13:00–15:00</span>'
    stacked = f'<div class="alt-line muted small">oder {short(DAY)}{stacked}</div>'
    assert html.count(stacked) == 1
    assert html.count('<div class="alt-line muted small">13:00–15:00</div>') == 1
    assert html.count('<div class="alt-line muted small">09:00–11:00</div>') == 1  # the Termin's times
    assert f'<span class="alt-line">oder {short(DAY)} 13:00–15:00</span>' in html  # phones
    assert f'<span class="alt-line">oder {short(later)} 09:00–11:00</span>' in html
    assert "Alternativen" not in html and "eigene Zeit" not in html
    page = client.get(f"/planung/{course_id}?termin={t.id}").text
    assert 'name="chosen" value="main"' in page
    assert f'name="chosen" value="alt-{same.id}"' in page and f'name="chosen" value="alt-{plain.id}"' in page
    data = _basics(
        world,
        termin=t.id,
        dann="confirm",
        chosen=f"alt-{same.id}",
        alt_date=[DAY.isoformat(), later.isoformat()],
        alt_start=["13:00", ""],
        alt_end=["15:00", ""],
    )
    response = client.post(f"/planung/{course_id}", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text
    t = _termin(world.db, course_id)
    assert (t.stage, t.date, t.start_time, t.end_time) == (BESTAETIGT, DAY, dt.time(13), dt.time(15))
