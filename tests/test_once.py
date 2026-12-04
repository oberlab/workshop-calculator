"""Every form acts once (WM-186): a second POST with the same one-time form token, whatever its other
fields, does not act again but answers with the first one's result. PostgreSQL, demo data only.

Incident: a JugendLab series was created three times by clicking "Anlegen" again while the first
request still wrote the calendar blockers; the second click came with a changed first date."""

import datetime as dt
import re
import secrets
import threading
import time
from html import unescape

import sqlalchemy as sa

from metrics import contacts
from metrics.db import BESTAETIGT, Appointment, Contact, Course, FormToken, HistoryEntry
from metrics.planning import series
from metrics.web import once
from metrics.web.common import today
from tests.test_contacts import NEW
from tests.test_merge import _fablab
from tests.test_mine import _as, _held, _termin, world  # noqa: F401 (fixture)
from tests.test_web import _client

DAY = today() + dt.timedelta(days=7)


def _token() -> str:
    return secrets.token_urlsafe(24)


def _kim(monkeypatch):
    return _as(monkeypatch, "Kim", "kc-kim")


def _series(w, first: dt.date, n: int, **extra) -> dict:
    data = w.basics(context_id=w.youth.id, date=first.isoformat(), **extra)
    return data | {"reihe_rhythmus": ["woechentlich"], "reihe_anzahl": [str(n)]}


def _courses(db) -> int:
    db.expire_all()
    return db.scalar(sa.select(sa.func.count()).select_from(Course))


def _post(client, url, data, token, **kwargs):
    return client.post(url, data={**data, once.FIELD: token}, follow_redirects=False, **kwargs)


def _again(first, second) -> None:
    """The second answer is the first one's redirect, with the note that nothing happened again."""
    assert first.status_code == second.status_code == 303
    assert "Schon%20gesendet" not in first.headers["location"]
    assert second.headers["location"].split("?")[0] == first.headers["location"].split("?")[0]
    assert "Schon+gesendet" in second.headers["location"]


def _page_forms(html: str) -> list[str]:
    return re.findall(r'<form\b[^>]*method="post"[^>]*>.*?</form>', html, flags=re.S)


def test_every_form_has_its_own_token(world, monkeypatch):  # noqa: F811
    w = world
    course = series.create(w.db, _series(w, DAY, 3), "Kim").course
    w.db.commit()
    kim = _kim(monkeypatch)
    for url in ("/planung/neu", f"/planung/{course.id}", f"/stammdaten/orte?id={w.school.id}"):
        html = kim.get(url).text
        forms = [f for f in _page_forms(html) if 'action="/logout"' not in f]
        assert forms, url
        tokens = [re.search(r'name="form_token" value="([^"]+)"', f).group(1) for f in forms]
        assert len(set(tokens)) == len(tokens)  # one per rendered form
    assert once.form_token() != once.form_token()
    assert 'name="csrf_token" value="a&lt;b"' in once.form_fields("a<b")


def test_a_series_sent_twice_is_created_once_even_with_another_first_date(world, monkeypatch):  # noqa: F811
    """WM-186 done when: two identical submissions of "Kurs anlegen" with a series create one course;
    the incident's second one even had another first date."""
    w = world
    kim = _kim(monkeypatch)
    html = kim.get("/planung/neu").text
    token = unescape(re.search(r'id="course-form".*?name="form_token" value="([^"]+)"', html, re.S).group(1))

    first = _post(kim, "/planung/neu", _series(w, DAY + dt.timedelta(days=7), 4), token)
    assert "Kurs%20mit%204%20Terminen%20angelegt" in first.headers["location"]
    second = _post(kim, "/planung/neu", _series(w, DAY, 5), token)
    _again(first, second)
    assert "Kurs+mit+4+Terminen+angelegt" in second.headers["location"]
    assert _courses(w.db) == 1
    assert w.db.scalar(sa.select(sa.func.count()).select_from(Appointment)) == 4
    row = w.db.get(FormToken, token)
    assert (row.path, row.status) == ("/planung/neu", 303)

    # A new token (the form rendered again) creates a new course.
    _post(kim, "/planung/neu", _series(w, DAY, 2), _token())
    assert _courses(w.db) == 2


def test_a_single_course_sent_twice_is_created_once(world, monkeypatch):  # noqa: F811
    w = world
    kim = _kim(monkeypatch)
    token = _token()
    first = _post(kim, "/planung/neu", w.basics(date=DAY.isoformat()), token)
    second = _post(kim, "/planung/neu", w.basics(date=DAY.isoformat()), token)
    _again(first, second)
    assert _courses(w.db) == 1


def test_a_refused_form_can_be_sent_again(world, monkeypatch):  # noqa: F811
    """A refusal (400) acted on nothing: the token stays free, and the corrected form acts."""
    w = world
    kim = _kim(monkeypatch)
    token = _token()
    refused = _post(kim, "/planung/neu", _series(w, DAY, 0), token)
    assert refused.status_code == 400 and w.db.get(FormToken, token) is None
    created = _post(kim, "/planung/neu", _series(w, DAY, 2), token)
    assert created.status_code == 303 and _courses(w.db) == 1


def test_without_a_token_nothing_changes(world, monkeypatch):  # noqa: F811
    """POSTs without a token (login, logout, older pages) act as before."""
    w = world
    kim = _kim(monkeypatch)
    for _ in range(2):
        response = kim.post("/planung/neu", data=w.basics(date=DAY.isoformat()), follow_redirects=False)
        assert response.status_code == 303
    assert _courses(w.db) == 2
    assert w.db.scalar(sa.select(sa.func.count()).select_from(FormToken)) == 0


def test_a_repeat_while_the_first_runs_waits_and_gets_its_result(world, monkeypatch):  # noqa: F811
    """The second click arrives while the first request still writes the calendar: it waits on the
    token and then answers with the first one's redirect, without creating anything."""
    w = world
    kim = _kim(monkeypatch)
    real_create, calls = series.create, []

    def slow_create(*args, **kwargs):
        calls.append(time.monotonic())
        time.sleep(1.0)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(series, "create", slow_create)
    token, answers = _token(), {}

    def send(name, first_day):
        answers[name] = _post(kim, "/planung/neu", _series(w, first_day, 3), token)

    first = threading.Thread(target=send, args=("first", DAY))
    second = threading.Thread(target=send, args=("second", DAY + dt.timedelta(days=1)))
    first.start()
    time.sleep(0.3)
    second.start()
    first.join(20)
    second.join(20)
    assert len(calls) == 1  # the second request never reached the route
    _again(answers["first"], answers["second"])
    assert _courses(w.db) == 1


def test_a_slow_creation_does_not_hold_up_other_requests(world, monkeypatch):  # noqa: F811
    """WM-190: while a series creation runs (here: held until released), other pages answer at
    once. The client is entered, so every request shares one event loop like the server's: a route
    blocking that loop would hold the GETs until the creation's timeout."""
    w = world
    kim = _kim(monkeypatch)
    real_create, started, release = series.create, threading.Event(), threading.Event()

    def held_create(*args, **kwargs):
        started.set()
        release.wait(10)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(series, "create", held_create)
    answers = {}
    with kim:
        creating = threading.Thread(
            target=lambda: answers.update(post=_post(kim, "/planung/neu", _series(w, DAY, 3), _token()))
        )
        creating.start()
        try:
            assert started.wait(10)
            begin = time.monotonic()
            health, page = kim.get("/healthz"), kim.get("/mein-bereich")
            elapsed = time.monotonic() - begin
            still_creating = creating.is_alive()
        finally:
            release.set()
            creating.join(20)
    assert health.status_code == 200 and page.status_code == 200
    assert still_creating and elapsed < 5
    assert answers["post"].status_code == 303
    assert _courses(w.db) == 1


def test_termine_added_once(world, monkeypatch):  # noqa: F811
    w = world
    course = series.create(w.db, _series(w, DAY, 2), "Kim").course
    w.db.commit()
    kim, token = _kim(monkeypatch), _token()
    url = f"/planung/{course.id}/termine"
    one = (DAY + dt.timedelta(weeks=5)).isoformat()
    other = (DAY + dt.timedelta(weeks=6)).isoformat()
    first = _post(kim, url, {"rhythmus": "daten", "datum": [one]}, token)
    second = _post(kim, url, {"rhythmus": "daten", "datum": [other]}, token)
    _again(first, second)
    w.db.expire_all()
    assert sorted(t.date.isoformat() for t in w.db.get(Course, course.id).appointments)[-1] == one
    assert len(w.db.get(Course, course.id).appointments) == 3


def test_a_new_group_split_once(world, monkeypatch):  # noqa: F811
    w = world
    course = series.create(w.db, _series(w, DAY, 6), "Kim").course
    fourth, fifth = sorted(course.appointments, key=lambda t: t.date)[3:5]
    w.db.commit()
    kim, token = _kim(monkeypatch), _token()
    url = f"/planung/{course.id}/aktion"
    first = _post(kim, url, {"action": "split", "termin": fourth.id}, token)
    second = _post(kim, url, {"action": "split", "termin": fifth.id}, token)
    _again(first, second)
    assert _courses(w.db) == 2


def test_a_merge_sent_twice_answers_like_the_first(world, monkeypatch):  # noqa: F811
    from tests.test_lists import _admin

    w = world
    split = _fablab(w)
    target, ids = split[0], [c.id for c in split]
    w.db.commit()
    admin, token = _admin(monkeypatch), _token()
    url = f"/planung/{target.id}/zusammenfuehren"
    first = _post(admin, url, {"kurs": ids[1:]}, token)
    second = _post(admin, url, {"kurs": ids[1:]}, token)  # without the guard: 400, the courses are gone
    _again(first, second)
    assert _courses(w.db) == 1


def test_a_new_contact_htmx_added_once(world, monkeypatch):  # noqa: F811
    w = world
    t = _termin(w, DAY, w.kim, place_id=w.school.id)
    w.db.commit()
    kim, token = _kim(monkeypatch), _token()
    url = f"/planung/{t.course_id}/kontakt/neu?termin={t.id}"
    data = {"place_id": w.school.id, "kontakt": "", **NEW}
    first = _post(kim, url, data, token, headers={"HX-Request": "true"})
    assert first.status_code == 200 and 'id="kontakt"' in first.text
    assert 'name="form_token"' in first.text  # the swapped-in panel brings a new token
    second = _post(
        kim, url, data | {"kontakt_neu_name": "Herr Anders"}, token, headers={"HX-Request": "true"}
    )
    assert second.status_code == 204 and "Schon gesendet" in second.headers["hx-trigger"].encode().decode(
        "unicode_escape"
    )
    w.db.expire_all()
    assert w.db.scalar(sa.select(sa.func.count()).select_from(Contact)) == 1


def test_a_contact_at_the_place_added_once(world, monkeypatch):  # noqa: F811
    from tests.test_lists import _admin

    w = world
    admin, token = _admin(monkeypatch), _token()
    url = f"/stammdaten/orte/{w.school.id}/kontakte"
    values = {k: v for k, v in NEW.items()}
    data = {k.removeprefix("kontakt_neu_"): v for k, v in values.items()}
    first = _post(admin, url, data, token)
    second = _post(admin, url, data, token)
    _again(first, second)
    w.db.expire_all()
    assert len(contacts.for_place(w.db, w.school)) == 1


def test_the_after_course_form_saves_once(world, monkeypatch):  # noqa: F811
    w = world
    t = _held(w, _termin(w, today() - dt.timedelta(days=1), w.kim, [w.lea]))
    w.db.commit()
    kim, token = _kim(monkeypatch), _token()
    url = f"/mein-bereich/nach-dem-kurs/{t.id}"
    counts = {"participants_female": "11", "participants_male": "11"}
    first = _post(kim, url, counts, token)
    second = _post(kim, url, counts | {"participants_female": "3"}, token)
    _again(first, second)
    w.db.expire_all()
    assert w.db.get(Appointment, t.id).participants_female == 11


def test_a_bulk_action_runs_once(world, monkeypatch):  # noqa: F811
    w = world
    course = series.create(w.db, _series(w, DAY, 3), "Kim").course
    w.db.commit()
    kim, token = _kim(monkeypatch), _token()
    url = f"/planung/{course.id}/alle"
    first = _post(kim, url, {"action": "confirm"}, token)
    history = w.db.scalar(sa.select(sa.func.count()).select_from(HistoryEntry))
    second = _post(kim, url, {"action": "cancel", "reason": "Doppelt"}, token)
    _again(first, second)
    w.db.expire_all()
    assert {t.stage for t in w.db.get(Course, course.id).appointments} == {BESTAETIGT}
    assert w.db.scalar(sa.select(sa.func.count()).select_from(HistoryEntry)) == history


def test_the_login_form_carries_no_token(monkeypatch):
    html = _client(monkeypatch).get("/login").text
    assert 'name="csrf_token"' in html and 'name="form_token"' not in html


def test_the_browser_sends_a_form_once():
    """The browser half (no browser in the tests): shell.js marks a sent form, disables its buttons
    with a busy text and undoes it from the back/forward cache and after htmx answers or errors."""
    from pathlib import Path

    js = (Path(once.__file__).parent / "static" / "shell.js").read_text()
    for part in ("data-sending", "Wird gespeichert …", "pageshow", "htmx:beforeRequest", "htmx:afterRequest"):
        assert part in js
