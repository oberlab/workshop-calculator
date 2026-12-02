"""Absences and weekly hours from Kimai (WM-142), against the fake Kimai (`metrics fake-kimai`) and
the demo data. No real Kimai: every field name the app assumes is in `metrics.kimai_map`.

The Done-when check of the ticket, as far as it goes without the real Kimai: a vacation entered in
Kimai appears in the app after one job run and flags a Termin planned on that day, and a changed
weekly-hours value changes the workload bars.
"""

import datetime as dt
import logging
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa

from metrics import demo, hints, kimai, kimai_fake, scheduler
from metrics import kimai_map as km
from metrics.config import get_settings
from metrics.db import BESTAETIGT, GEPLANT, Absence, Appointment, HistoryEntry, Person, StoredHint
from metrics.planning import workflow, workload

TODAY = dt.date(2026, 11, 16)  # a Monday
NOW = dt.datetime(2026, 11, 16, 12, 0, tzinfo=ZoneInfo("Europe/Berlin"))
NEXT_MONDAY = TODAY + dt.timedelta(days=7)


# --- The field mapping ---------------------------------------------------------------------------


def _user(*prefs: tuple[str, str], **fields) -> dict:
    return {"id": 1, "username": "x", "preferences": [{"name": n, "value": v} for n, v in prefs], **fields}


def test_weekly_hours_from_each_contract_type():
    assert km.weekly_hours(_user(("work_contract_type", "week"), ("hours_per_week", "144000"))) == 40
    days = [(name, "28800") for name in km.DAY_HOURS[:4]] + [("work_friday", "14400")]
    assert km.weekly_hours(_user(("work_contract_type", "day"), *days)) == 36
    # An older instance without a contract type: the day values count.
    assert km.weekly_hours(_user(*days)) == 36
    month = km.weekly_hours(_user(("work_contract_type", "month"), ("hours_per_month", "432000")))
    assert month == Decimal("27.69")  # 120 h × 12 / 52
    # No contract, an unknown or broken value: no weekly hours (the hand-entered value stays).
    assert km.weekly_hours(_user(("timezone", "Europe/Berlin"))) is None
    assert km.weekly_hours(_user(("work_contract_type", "week"))) is None
    assert km.weekly_hours(_user(("work_contract_type", "week"), ("hours_per_week", "viel"))) is None
    assert km.weekly_hours(_user(("work_contract_type", "none"), ("hours_per_week", "144000"))) is None
    assert km.weekly_hours({"id": 1}) is None


def test_absence_fields():
    a = {
        "id": 7,
        "date": "2026-11-20T00:00:00+0100",
        "type": "sickness",
        "status": "approved",
        "halfDay": True,
    }
    assert (km.day_of(a), km.kind_of(a), km.half_day(a), km.counts(a)) == (
        dt.date(2026, 11, 20),
        "Krank",
        True,
        True,
    )
    assert km.key_of(a, 3, dt.date(2026, 11, 20)) == "7"
    other = {"date": "2026-11-20", "type": "something_new"}
    assert (km.kind_of(other), km.half_day(other), km.counts(other)) == ("Abwesend", False, True)
    assert km.key_of(other, 3, dt.date(2026, 11, 20)) == "3:2026-11-20:something_new"
    assert not km.counts({**a, "status": "requested"}) and not km.counts({**a, "status": "rejected"})
    assert km.day_of({"date": "kaputt"}) is None
    assert km.day_param(TODAY) == "2026-11-16T00:00:00"


def test_matching_by_hand_first_then_by_email():
    kim = Person(id=1, name="Kim", email="Kim@Example.org ", active=True)
    lea = Person(id=2, name="Lea", email="lea@example.org", kimai_user_id=12, active=True)
    sam = Person(id=3, name="Sam", email="sam@example.org", active=True)
    old = Person(id=4, name="Ute", email="ute@example.org", active=False)
    wrong = Person(id=5, name="Mo", kimai_user_id=99, active=True)
    users = [
        {"id": 11, "email": " kim@example.ORG"},
        {"id": 12, "email": "lea.privat@example.net"},
        {"id": 13, "email": "lea@example.org"},  # Lea is assigned by hand: this one stays unmatched
        {"id": 14, "email": "jemand@example.org"},
    ]
    m = kimai.match([kim, lea, sam, old, wrong], users)
    assert [(p.name, u["id"], how) for p, u, how in m.pairs] == [
        ("Lea", 12, kimai.MANUAL),
        ("Kim", 11, kimai.EMAIL),
    ]
    assert [u["id"] for u in m.users_without] == [13, 14]
    # Inactive people are not reported as missing; an unknown assigned ID is.
    assert [p.name for p in m.people_without] == ["Sam", "Mo"]
    assert [p.name for p in m.unknown_ids] == ["Mo"]


# --- Against the fake Kimai and the demo data ----------------------------------------------------


@pytest.fixture
def fake():
    server, state, url = kimai_fake.serve(today=TODAY)
    yield state, url
    server.shutdown()


@pytest.fixture
def team(db, instance, fake, monkeypatch):
    """The demo data with Kimai switched on at the fake."""
    demo.generate(db, TODAY, 1, instance)
    db.commit()
    _, url = fake
    monkeypatch.setenv("KIMAI_URL", url)
    monkeypatch.setenv("KIMAI_TOKEN", kimai_fake.DEFAULT_TOKEN)
    get_settings.cache_clear()
    yield db
    get_settings.cache_clear()


def _people(db) -> dict[str, Person]:
    db.expire_all()
    return {p.name: p for p in db.scalars(sa.select(Person))}


def _run() -> str:
    job = next(j for j in scheduler.JOBS if j.name == "kimai")
    assert scheduler.run_job(job, NOW)
    with scheduler.get_sessionmaker()() as session:
        return session.scalars(
            sa.select(scheduler.JobRun.message)
            .where(scheduler.JobRun.job == "kimai")
            .order_by(scheduler.JobRun.id.desc())
        ).first()


def _absences(db, name: str | None = None) -> list[Absence]:
    db.expire_all()
    stmt = sa.select(Absence).order_by(Absence.day, Absence.id)
    if name:
        stmt = stmt.join(Person).where(Person.name == name)
    return list(db.scalars(stmt))


def test_job_is_off_without_url_and_token(db, monkeypatch, caplog):
    monkeypatch.delenv("KIMAI_URL", raising=False)
    monkeypatch.delenv("KIMAI_TOKEN", raising=False)
    get_settings.cache_clear()
    with caplog.at_level(logging.INFO):
        assert scheduler.sync_kimai(NOW) == kimai.OFF
    assert "Kimai is off" in caplog.text
    assert db.scalar(sa.select(sa.func.count(Absence.id))) == 0


def test_one_run_reads_absences_and_weekly_hours(team, fake, caplog):
    state, _ = fake
    db = team
    with caplog.at_level(logging.DEBUG):
        message = _run()
    # Kim, Lea, Sam, Jo and Ben by e-mail (Lea's has other case and spaces in Kimai). Mira's
    # e-mail differs, so she and her Kimai user stay unmatched, as do the Kimai user "Buchhaltung"
    # and the proposed Tom (not in Kimai); Ute is disabled in Kimai and inactive in the app.
    assert message.startswith(
        "5 people matched (0 by hand, 5 by e-mail), 2 Kimai users and 2 active people without a match; "
        "absences: 5 new, 0 changed, 0 withdrawn, 0 back; public holidays: 4 in the window, "
        "days 20 new, 0 changed, 0 withdrawn, 0 back; weekly hours changed for 0"
    )
    # Logs carry counts only: no names, e-mails or the token.
    for secret in ("Mira", "Buchhaltung", "example.org", "example.net", kimai_fake.DEFAULT_TOKEN):
        assert secret not in caplog.text
    lea = [a for a in _absences(db, "Lea Muster") if a.kind != "Feiertag"]
    assert [(a.day, a.kind) for a in lea] == [
        (NEXT_MONDAY + dt.timedelta(days=i), "Urlaub") for i in range(3)
    ]
    assert [(a.day, a.kind, a.half_day) for a in _absences(db, "Sam Demo") if a.kind != "Feiertag"] == [
        (TODAY + dt.timedelta(days=1), "Krank", False)
    ]
    assert [(a.kind, a.half_day) for a in _absences(db, "Kim Beispiel") if a.kind != "Feiertag"] == [
        ("Urlaub", True)
    ]
    # Jo's vacation is only requested, not approved: only the public holidays.
    assert {a.kind for a in _absences(db, "Jo Probe")} == {"Feiertag"}
    # The weekly hours of the demo are what Kimai's contracts say (month and day contracts too).
    people = _people(db)
    assert {n: people[n].weekly_hours for n in ("Kim Beispiel", "Lea Muster", "Jo Probe")} == {
        "Kim Beispiel": 20,
        "Lea Muster": 30,
        "Jo Probe": 20,
    }
    assert people["Ben Vorlage"].weekly_hours is None  # no contract in Kimai
    # The app never wrote to Kimai and asked only GET.
    assert state.writes == [] and all(r.startswith("GET ") for r in state.requests)
    # A second run changes nothing.
    assert (
        "absences: 0 new, 0 changed, 0 withdrawn, 0 back; public holidays: 4 in the window, "
        "days 0 new, 0 changed, 0 withdrawn, 0 back; weekly hours changed for 0"
    ) in _run()


def _planned_termin(db, person: Person) -> Appointment:
    """A Termin of the demo in planning after today, led by `person`."""
    return db.scalars(
        sa.select(Appointment)
        .where(
            Appointment.lead_id == person.id,
            Appointment.stage.in_((GEPLANT, BESTAETIGT)),
            Appointment.date > TODAY + dt.timedelta(days=1),
        )
        .order_by(Appointment.date, Appointment.id)
    ).first()


def test_done_when_a_vacation_flags_the_termin_and_a_withdrawal_clears_it(team, fake):
    """A vacation entered in Kimai appears after one run and flags the Termin planned that day;
    when it is cancelled in Kimai the row stays, marked withdrawn, and the hint goes."""
    state, _ = fake
    db = team
    _run()
    jo = _people(db)["Jo Probe"]
    t = _planned_termin(db, jo)
    assert t is not None
    hint = sa.select(StoredHint).where(StoredHint.appointment_id == t.id, StoredHint.rule == "abwesend")
    assert db.scalars(hint).first() is None
    (absence_id,) = state.add(4, t.date, "holiday")  # Jo is Kimai user 4

    assert "absences: 1 new" in _run()
    db.expire_all()
    (row,) = [a for a in _absences(db, "Jo Probe") if a.day == t.date]
    assert (row.kind, row.withdrawn_at) == ("Urlaub", None)
    stored = db.scalars(hint).one()
    assert (stored.level, stored.text) == (
        hints.KRITISCH,
        f"Jo ist am {t.date:%d.%m.%Y} abwesend (Kimai)",
    )
    # The team pickers mark Jo that day; "Wer ist frei?" agrees.
    assert workflow.busy_people(db, t.date, None, None)[jo.id] == "abwesend (Kimai)"
    assert jo.id in {p.id for p, _ in workload.who_is_free(db, t.date, None, None).absent}

    # Cancelled in Kimai: marked withdrawn, never deleted; the hint goes.
    state.absences.pop(absence_id)
    assert "1 withdrawn" in _run()
    db.expire_all()
    (row,) = [a for a in _absences(db, "Jo Probe") if a.day == t.date]
    assert row.withdrawn_at is not None
    assert db.scalars(hint).first() is None
    assert workflow.busy_people(db, t.date, None, None).get(jo.id) != "abwesend (Kimai)"
    # Back in Kimai (same ID): the mark goes, the same row counts again.
    state.absences[absence_id] = {
        "id": absence_id,
        "user": 4,
        "date": t.date.isoformat(),
        "type": "holiday",
        "status": "approved",
        "halfDay": False,
    }
    assert "1 back" in _run()
    db.expire_all()
    assert [a.withdrawn_at for a in _absences(db, "Jo Probe") if a.day == t.date] == [None]
    assert db.scalars(hint).first() is not None


def test_done_when_changed_weekly_hours_change_the_workload_bars(team, fake):
    state, _ = fake
    db = team
    _run()
    kim = _people(db)["Kim Beispiel"]
    rows = {r.person.id: r for r in workload.table(db, [kim], TODAY, 6)}
    busy = [c for c in rows[kim.id].cells if c.total > 0]
    assert busy and rows[kim.id].capacity == 20
    lowest = min(c.total for c in busy)
    assert lowest > Decimal("0.5")
    hours = Decimal(int(lowest) - 1) if lowest >= 2 else Decimal("0.5")
    state.set_hours(1, float(hours))

    assert "weekly hours changed for 1" in _run()
    kim = _people(db)["Kim Beispiel"]
    assert kim.weekly_hours == hours
    (row,) = [r for r in workload.table(db, [kim], TODAY, 6) if r.person.id == kim.id]
    assert row.capacity == hours and all(row.above(c) for c in busy)
    (entry,) = db.scalars(
        sa.select(HistoryEntry).where(
            HistoryEntry.table_name == "people",
            HistoryEntry.row_id == kim.id,
            HistoryEntry.field == "weekly_hours",
        )
    )
    assert (entry.old_value, Decimal(entry.new_value), entry.changed_by) == ("20.00", hours, "kimai")
    # The capacity hint follows at once for Kim's Termine in planning that week.
    flagged = db.scalars(sa.select(StoredHint.text).where(StoredHint.rule == "ueber-kapazitaet")).all()
    assert any(text.startswith("Kim:") for text in flagged)


def test_manual_assignment_before_email(team, fake):
    db = team
    _run()
    mira = _people(db)["Mira Testfeld"]
    assert _absences(db, "Mira Testfeld") == []
    mira.kimai_user_id = 5  # "mira@privat.example.net" in Kimai
    db.commit()
    message = _run()
    assert message.startswith("6 people matched (1 by hand, 5 by e-mail), 1 Kimai users and 1 active people")
    assert _people(db)["Mira Testfeld"].email == "mira.testfeld@example.org"  # never changed
    assert _people(db)["Mira Testfeld"].weekly_hours == 15


def test_done_when_weekly_hours_set_by_hand_are_kept(team, fake, monkeypatch):
    """WM-184: with "Wochenstunden von Hand" a Kimai run with another contract leaves the value and
    writes no Verlauf row; without it, Kimai sets the value as before. The Team page and Mein
    Bereich show where the hours come from."""
    from tests.test_mine import _as

    state, _ = fake
    db = team
    _run()
    kim = _people(db)["Kim Beispiel"]
    kim.weekly_hours, kim.weekly_hours_manual = Decimal(12), True
    db.commit()
    state.set_hours(1, 30.0)  # Kim is Kimai user 1

    assert "weekly hours changed for 0, kept by hand 1;" in _run()
    kim = _people(db)["Kim Beispiel"]
    assert kim.weekly_hours == 12
    by_kimai = sa.select(HistoryEntry).where(
        HistoryEntry.table_name == "people",
        HistoryEntry.row_id == kim.id,
        HistoryEntry.field == "weekly_hours",
        HistoryEntry.changed_by == kimai.ACTOR,
    )
    assert db.scalars(by_kimai).all() == []
    (row,) = [r for r in workload.table(db, [kim], TODAY, 1) if r.person.id == kim.id]
    assert (row.capacity, row.source) == (12, workload.BY_HAND)
    client = _as(monkeypatch, "Kim", demo.LOGIN_SUBJECT)
    assert "12 Std./Woche (von Hand)" in client.get(f"/team?datum={TODAY}").text
    assert "Gemessen an deinen 12 Std. pro Woche (von Hand)" in client.get("/mein-bereich").text

    # Without the flag the next run sets the contract value again, recorded by "kimai".
    kim.weekly_hours_manual = False
    db.commit()
    assert "weekly hours changed for 1, kept by hand 0;" in _run()
    kim = _people(db)["Kim Beispiel"]
    assert kim.weekly_hours == 30
    assert [(e.old_value, e.new_value) for e in db.scalars(by_kimai)] == [("12.00", "30.00")]
    (row,) = [r for r in workload.table(db, [kim], TODAY, 1) if r.person.id == kim.id]
    assert row.source == workload.FROM_KIMAI
    assert "30 Std./Woche (aus Kimai)" in client.get(f"/team?datum={TODAY}").text
    # Hours entered by hand without the flag (and never set by Kimai) show no source.
    lea = _people(db)["Lea Muster"]
    assert workload.hours_sources(db, [lea]) == {}


def test_kimai_check_shows_the_weekly_hours_set_by_hand(team, fake, capsys, monkeypatch):
    from metrics import cli

    db = team
    lea = _people(db)["Lea Muster"]
    lea.weekly_hours, lea.weekly_hours_manual = Decimal(20), True
    db.commit()
    monkeypatch.setattr("sys.argv", ["metrics", "kimai-check", "--today", TODAY.isoformat()])
    cli.main()
    out = capsys.readouterr().out
    assert "Wochenstunden von Hand (Kimai überschreibt sie nicht): 1" in out
    assert "  Lea Muster: von Hand 20.00 Std./Woche, Kimai 30.00 Std./Woche" in out
    assert _people(db)["Lea Muster"].weekly_hours == 20


def test_a_failing_kimai_changes_nothing(team, fake, monkeypatch):
    db = team
    _run()
    before = [(a.id, a.withdrawn_at) for a in _absences(db)]
    monkeypatch.setenv("KIMAI_TOKEN", "falsch")
    get_settings.cache_clear()
    job = next(j for j in scheduler.JOBS if j.name == "kimai")
    assert scheduler.run_job(job, NOW) is False
    message = db.scalars(
        sa.select(scheduler.JobRun.message)
        .where(scheduler.JobRun.job == "kimai")
        .order_by(scheduler.JobRun.id.desc())
    ).first()
    assert message == "KimaiError: GET /users: HTTP 401" and "falsch" not in message
    assert [(a.id, a.withdrawn_at) for a in _absences(db)] == before


def test_absences_on_the_team_page_and_calendar_show_the_kind_only_to_the_person(team, fake, monkeypatch):
    from tests.test_mine import _as

    db = team
    _run()
    people = _people(db)
    people["Lea Muster"].login_subject = "kc-lea"
    db.commit()
    sam_day = TODAY + dt.timedelta(days=1)
    # Kim is the demo login (AUTH_MODE=off); Sam's sick day shows as "abwesend" to Kim and Lea.
    kim = _as(monkeypatch, "Kim", demo.LOGIN_SUBJECT)
    team_page = kim.get(f"/team?datum={TODAY}&frei={sam_day}").text
    assert "Krank" not in team_page and "abwesend" in team_page
    assert "Urlaub (halbtags)" in team_page  # Kim's own half day, with its kind
    calendar = kim.get(f"/kalender?datum={TODAY}").text
    assert "Krank" not in calendar
    lea = _as(monkeypatch, "Lea", "kc-lea", first=False)
    lea_page = lea.get(f"/team?datum={TODAY}").text
    assert "Krank" not in lea_page and "Urlaub (halbtags)" not in lea_page
    assert "abwesend (halbtags)" in lea_page
    next_week = lea.get(f"/team?datum={NEXT_MONDAY}").text
    assert "Urlaub" in next_week  # Lea's own vacation


def test_kimai_check_reads_only_and_prints_the_matching(team, fake, capsys, monkeypatch):
    from metrics import cli

    state, _ = fake
    db = team
    counts = {
        t: db.scalar(sa.select(sa.func.count()).select_from(sa.table(t))) for t in ("absences", "history")
    }
    monkeypatch.setattr("sys.argv", ["metrics", "kimai-check", "--today", TODAY.isoformat()])
    cli.main()
    out = capsys.readouterr().out
    assert "Zugeordnet: 5 (0 von Hand, 5 per E-Mail)" in out
    assert "Mira Testfeld (mira.testfeld@example.org)" in out  # app person without a Kimai user
    assert "Mira Testfeld (Kimai-ID 5, mira@privat.example.net)" in out  # Kimai user without a person
    assert "Buchhaltung (Kimai-ID 7" in out
    assert "Lea Muster = Lea Muster (Kimai-ID 2" in out and "30.00 Std./Woche" in out
    assert "GET /absences" in out and "halfDay" in out and "approved (5×)" in out
    assert "requested (1×)" in out and "hours_per_week" in out
    assert kimai_fake.DEFAULT_TOKEN not in out
    assert state.writes == [] and all(r.startswith("GET ") for r in state.requests)
    db.expire_all()
    assert {t: db.scalar(sa.select(sa.func.count()).select_from(sa.table(t))) for t in counts} == counts
    # A name suggestion for Mira, whose e-mail differs; never applied.
    assert (
        "Vorschlag: Mira Testfeld → Mira Testfeld (Kimai-ID 5, mira@privat.example.net) [gleicher Name]"
        in out
    )
    assert _people(db)["Mira Testfeld"].kimai_user_id is None
    # Preference names with the number of users, never their values.
    assert (
        "Einstellungen (Namen, Anzahl Nutzer): hours_per_month (1), hours_per_week (4), timezone (7)" in out
    )
    assert "Europe/Berlin" not in out and "108000" not in out
    assert "Token-Nutzer: Kimai-ID 7, Rollen: ROLE_TEAMLEAD, ROLE_USER" in out
    assert "nur beim Token-Nutzer" not in out
    # Absences per Kimai user, then the three other tries: status, count and field names only.
    assert (
        "  Kimai-ID 2: HTTP 200, 3 Einträge; Felder: date, duration, halfDay, id, status, type, user" in out
    )
    assert "  Kimai-ID 7: HTTP 200, 0 Einträge" in out
    assert "Ohne user (eigene des Tokens): HTTP 200, 0 Einträge" in out
    assert "Ohne user, Datum ohne Uhrzeit (JJJJ-MM-TT): HTTP 200, 0 Einträge" in out
    assert "GET /absences/calendar: HTTP 200, 0 Einträge" in out
    assert "2026-11-2" not in out and "Urlaub" not in out  # no dates of absences


def test_kimai_check_explains_a_token_with_too_few_permissions(team, fake, capsys, monkeypatch):
    from metrics import cli

    state, _ = fake
    state.others_without_contract = state.absences_own_only = True
    state.add(kimai_fake.ME, TODAY, "holiday")
    monkeypatch.setattr("sys.argv", ["metrics", "kimai-check", "--today", TODAY.isoformat()])
    cli.main()
    out = capsys.readouterr().out
    assert (
        "Arbeitsvertrag in den Einstellungen: work_contract_type (1), hours_per_week (1), work_days_week (1)"
        in out
    )
    assert "nur beim Token-Nutzer sichtbar: hours_per_week, work_contract_type, work_days_week" in out
    assert "vermutlich fehlt eine Berechtigung" in out
    assert "  Kimai-ID 2: HTTP 403 (Zugriff verweigert: dem Token fehlt die Berechtigung" in out
    assert "  Kimai-ID 7: HTTP 200, 1 Einträge" in out
    fields = "date, duration, halfDay, id, status, type, user"
    assert f"Ohne user (eigene des Tokens): HTTP 200, 1 Einträge; Felder: {fields}" in out
    assert f"Ohne user, Datum ohne Uhrzeit (JJJJ-MM-TT): HTTP 200, 1 Einträge; Felder: {fields}" in out
    assert (
        "GET /absences/calendar: HTTP 200, 1 Einträge; Felder: allDay, color, end, start, textColor, title"
        in out
    )
    assert TODAY.isoformat() not in out
    assert state.writes == []


def test_name_suggestions_are_unique_and_only_for_unmatched_people():
    sarah = Person(id=1, name="Sarah", active=True)
    jo = Person(id=2, name="Jo", active=True)
    mira = Person(id=3, name="  mira   TESTFELD ", active=True)
    users = [
        {"id": 11, "alias": "Sarah Kühn", "email": "s@example.net"},
        {"id": 12, "alias": "Jonas Alt", "email": "j@example.net"},
        {"id": 13, "alias": "Johanna Berg", "email": "jb@example.net"},
        {"id": 14, "alias": "Mira Testfeld", "email": "m@example.net"},
    ]
    m = kimai.match([sarah, jo, mira], users)
    found = [(p.id, u["id"], why) for p, u, why in kimai.suggestions(m)]
    assert found == [(1, 11, "Vorname"), (3, 14, "gleicher Name")]  # "Jo" fits two: no suggestion


def test_the_sync_reads_emails_from_the_list(team, fake):
    """The list carries the e-mail (Kimai 2.72): only matched users are read singly, for their
    contract; a list without e-mails still works, reading every user singly."""
    state, _ = fake
    _run()
    singles = [r for r in state.requests if r.startswith("GET /api/users/")]
    assert len(singles) == 5  # the five matched people
    state.requests.clear()
    state.list_email = False
    assert "5 people matched" in _run()
    assert len([r for r in state.requests if r.startswith("GET /api/users/")]) == 7  # every enabled user


def test_kimai_check_without_configuration(db, monkeypatch):
    from metrics import cli

    monkeypatch.delenv("KIMAI_URL", raising=False)
    monkeypatch.delenv("KIMAI_TOKEN", raising=False)
    get_settings.cache_clear()
    monkeypatch.setattr("sys.argv", ["metrics", "kimai-check"])
    with pytest.raises(SystemExit, match="KIMAI_URL und KIMAI_TOKEN fehlen"):
        cli.main()


def test_admin_assigns_a_kimai_user_on_the_personen_page(team, monkeypatch):
    from tests.test_lists import _admin

    db = team
    people = _people(db)
    mira, kim = people["Mira Testfeld"], people["Kim Beispiel"]
    kim.kimai_user_id = 1
    db.commit()
    from metrics import lists

    form = {**lists.form_values(lists.PEOPLE, mira)}
    admin = _admin(monkeypatch)
    url = f"/stammdaten/personen/{mira.id}"
    taken = admin.post(url, data={**form, "kimai_user_id": "1"})
    assert taken.status_code == 422 and "Die Kimai-Nutzer-ID gehört schon zu „Kim Beispiel“." in taken.text
    assert admin.post(url, data={**form, "kimai_user_id": "fünf"}).status_code == 422
    saved = admin.post(url, data={**form, "kimai_user_id": "5"}, follow_redirects=False)
    assert saved.status_code == 303
    assert _people(db)["Mira Testfeld"].kimai_user_id == 5
    (entry,) = db.scalars(
        sa.select(HistoryEntry).where(
            HistoryEntry.table_name == "people",
            HistoryEntry.row_id == mira.id,
            HistoryEntry.field == "kimai_user_id",
        )
    )
    assert (entry.old_value, entry.new_value) == (None, "5")
    # Team members cannot open the page at all (admin route).
    from tests.test_lists import _team

    assert _team(monkeypatch).post(url, data={**form, "kimai_user_id": "6"}).status_code == 403


def test_the_token_never_follows_a_redirect():
    """urllib would send the Authorization header on to wherever a redirect points."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = []

    class Elsewhere(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization"))
            target = getattr(self.server, "target", None)
            self.send_response(302 if target else 200)
            if target:
                self.send_header("Location", target)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

    other = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    first = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    first.target = f"http://127.0.0.1:{other.server_address[1]}/stolen"
    for server in (other, first):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = kimai.Client(f"http://127.0.0.1:{first.server_address[1]}", "geheim")
        with pytest.raises(kimai.KimaiError, match="HTTP 302"):
            client.user_list()
        assert seen == ["Bearer geheim"]  # only the first server got it
        assert "geheim" not in repr(client)
    finally:
        other.shutdown()
        first.shutdown()


def test_kimai_check_lists_the_absence_types_plainly(team, fake, capsys, monkeypatch):
    from metrics import cli

    monkeypatch.setattr("sys.argv", ["metrics", "kimai-check", "--today", TODAY.isoformat()])
    cli.main()
    out = capsys.readouterr().out
    assert (
        "GET /absences/types: holiday, other, parental, sickness, sickness_child, time_off, unpaid_vacation\n"
        in out
    )


# --- Public holidays (WM-183) --------------------------------------------------------------------

CHRISTMAS = dt.date(2026, 12, 25)


def test_public_holiday_fields():
    """As Kimai 2.72 answers them (checked 2026-12-02); the group path is assumed."""
    h = {"id": 9, "date": "2026-12-25T00:00:00+0100", "name": "1. Weihnachtsfeiertag", "halfDay": False}
    assert (km.holiday_day(h), km.holiday_half_day(h), km.holiday_group(h)) == (CHRISTMAS, False, None)
    for text in ("2026-12-25T00:00:00Z", "2026-12-25T00:00:00", "2026-12-25", "2026-12-25T00:00:00+01:00"):
        assert km.holiday_day({"date": text}) == CHRISTMAS
    assert km.holiday_day({"date": "kaputt"}) is None and km.holiday_day({}) is None
    assert km.holiday_half_day({**h, "halfDay": True})
    assert km.holiday_key(h, 3, CHRISTMAS) == "feiertag:9:3"
    assert km.holiday_key({"date": "2026-12-25"}, 3, CHRISTMAS) == "feiertag:2026-12-25:3"
    # No group: everyone, whatever the user's (empty) preference says.
    empty = _user((km.HOLIDAY_GROUP_PREFERENCE, ""))
    assert km.holiday_applies(h, empty) and km.holiday_applies({**h, "publicHolidayGroup": None}, _user())
    # With a group (an ID or an object with one): only users whose preference names it.
    bavaria = _user((km.HOLIDAY_GROUP_PREFERENCE, "3"))
    for group in (3, "3", {"id": 3, "name": "Bayern"}):
        held = {**h, "publicHolidayGroup": group}
        assert km.holiday_group(held) == "3"
        assert km.holiday_applies(held, bavaria)
        assert not km.holiday_applies(held, empty) and not km.holiday_applies(held, _user())
        assert not km.holiday_applies(held, _user((km.HOLIDAY_GROUP_PREFERENCE, "4")))


def test_done_when_a_public_holiday_is_an_absence_day_for_everyone(team, fake, monkeypatch):
    """A public holiday in Kimai becomes an absence day of every matched person, shows as "Feiertag"
    to everyone on the Team page, marks them busy in the pickers, flags a Termin that day and is
    withdrawn when it goes from Kimai (and back when it returns)."""
    from tests.test_mine import _as

    state, _ = fake
    db = team
    people = _people(db)
    jo = people["Jo Probe"]
    t = _planned_termin(db, jo)
    t.date = CHRISTMAS
    db.commit()
    assert "public holidays: 4 in the window, days 20 new" in _run()

    rows = [a for a in _absences(db) if a.kind == "Feiertag"]
    matched = {people[n].id for n in ("Kim Beispiel", "Lea Muster", "Sam Demo", "Jo Probe", "Ben Vorlage")}
    # Heiligabend (half day), both Christmas days (the 26th is a Saturday) and New Year 2027; New
    # Year 2026 lies before the window.
    days = [dt.date(2026, 12, 24), CHRISTMAS, dt.date(2026, 12, 26), dt.date(2027, 1, 1)]
    for person_id in matched:
        mine = [(a.day, a.half_day) for a in rows if a.person_id == person_id]
        assert mine == [(d, d.day == 24) for d in days]
    assert {a.person_id for a in rows} == matched  # nobody unmatched (Mira, Tom)
    assert all(a.kimai_key.startswith("feiertag:") and a.withdrawn_at is None for a in rows)

    # The hint names the holiday (it is not private).
    hint = sa.select(StoredHint).where(StoredHint.appointment_id == t.id, StoredHint.rule == "abwesend")
    assert f"Jo ist am {CHRISTMAS:%d.%m.%Y} abwesend (Feiertag)" in db.scalars(hint).one().text
    # The team pickers mark everyone matched that day.
    kim = _as(monkeypatch, "Kim", demo.LOGIN_SUBJECT)
    busy = kim.get(f"/api/planung/belegt?date={CHRISTMAS}").json()
    assert {int(k) for k, v in busy.items() if v == "Feiertag (Kimai)"} == matched
    # Everyone sees "Feiertag" for everyone, and the half day.
    page = kim.get(f"/team?datum={CHRISTMAS}&frei={CHRISTMAS}").text
    assert "Feiertag (halbtags)" in page
    assert f"{jo.short_name}: Feiertag" in page  # "Wer ist frei?"
    assert workload.absences(db, CHRISTMAS, CHRISTMAS, own=None)[jo.id] == {CHRISTMAS: "Feiertag"}

    # Removed in Kimai: withdrawn for everyone, never deleted; the hint goes. Back: the mark goes.
    (christmas_id,) = [i for i, h in state.holidays.items() if km.holiday_day(h) == CHRISTMAS]
    removed = state.holidays.pop(christmas_id)
    assert "public holidays: 3 in the window, days 0 new, 0 changed, 5 withdrawn, 0 back" in _run()
    db.expire_all()
    gone = [a for a in _absences(db) if a.kimai_key.startswith(f"feiertag:{christmas_id}:")]
    assert len(gone) == 5 and all(a.withdrawn_at is not None for a in gone)
    assert db.scalars(hint).first() is None
    assert "Feiertag (Kimai)" not in workflow.busy_people(db, CHRISTMAS, None, None).values()
    state.holidays[christmas_id] = removed
    assert "days 0 new, 0 changed, 0 withdrawn, 5 back" in _run()
    db.expire_all()
    assert db.scalars(hint).first() is not None


def test_public_holidays_follow_the_group(team, fake):
    """[assumed] A holiday of a group applies only to the users whose preference names it."""
    state, _ = fake
    db = team
    state.holidays.clear()
    state.add_holiday(CHRISTMAS, "Nur Gruppe 3", group={"id": 3})
    state.users[2]["preferences"].append({"name": km.HOLIDAY_GROUP_PREFERENCE, "value": "3"})  # Lea
    assert "public holidays: 1 in the window, days 1 new" in _run()
    (row,) = [a for a in _absences(db) if a.kind == "Feiertag"]
    assert row.person_id == _people(db)["Lea Muster"].id


def test_a_failing_holiday_request_changes_nothing(team, fake, monkeypatch):
    state, _ = fake
    db = team
    _run()
    before = [(a.id, a.withdrawn_at) for a in _absences(db)]
    state.holidays.clear()  # would withdraw every holiday
    state.add(4, NEXT_MONDAY, "sickness")  # would be a new absence
    answer = state.answer

    def failing(path, query):
        return (500, None) if path.endswith(km.PUBLIC_HOLIDAYS) else answer(path, query)

    monkeypatch.setattr(state, "answer", failing)
    job = next(j for j in scheduler.JOBS if j.name == "kimai")
    assert scheduler.run_job(job, NOW) is False
    message = db.scalars(
        sa.select(scheduler.JobRun.message)
        .where(scheduler.JobRun.job == "kimai")
        .order_by(scheduler.JobRun.id.desc())
    ).first()
    assert message == "KimaiError: GET /public-holidays: HTTP 500"
    assert [(a.id, a.withdrawn_at) for a in _absences(db)] == before


def test_kimai_check_prints_the_public_holidays(team, fake, capsys, monkeypatch):
    from metrics import cli

    state, _ = fake
    monkeypatch.setattr("sys.argv", ["metrics", "kimai-check", "--today", TODAY.isoformat()])
    cli.main()
    out = capsys.readouterr().out
    assert "GET /public-holidays: 5 Feiertage, Jahre: 2026, 2027; keine Gruppen, gelten für alle\n" in out
    state.add_holiday(CHRISTMAS, "Nur Gruppe 3", group=3)
    state.users[2]["preferences"].append({"name": km.HOLIDAY_GROUP_PREFERENCE, "value": "3"})
    cli.main()
    out = capsys.readouterr().out
    assert (
        "GET /public-holidays: 6 Feiertage, Jahre: 2026, 2027; Gruppen: 3 (Nutzer mit einer Gruppe: 1)" in out
    )
