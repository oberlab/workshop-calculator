"""Deleting Termine and whole courses (WM-187, admins): "Kurs löschen …" and "Ausgewählte Termine
löschen …" on the course page, for duplicates (a form sent twice, a duplicate merged in) and test
entries. Absagen is something else: an Abgesagt Termin stays and is listed as cancelled.

- One code path: `delete` removes the chosen Termine of a course; when they are all of its Termine,
  the course goes too (as `workflow.delete` does for its last Geplant Termin).
- Allowed for Termine made in the app (`source="app"`), whatever their stage; imported Termine
  (baseline, legacy, Slack) are refused with a hint to exclude (WM-182) or merge (WM-177) instead.
  Abgeschlossen Termine may go: the confirmation names what the figures lose (`metrics.held_figures`).
- The Verlauf keeps each Termin's summary (`workflow.summary`) with the reason, and a row on the
  course: "Kurs gelöscht: <reason>" (the old address then answers 404 with a note, `deleted_note`) or,
  for some of its Termine, "Termine gelöscht: <reason>".
- Linked rows: team, equipment, alternatives, participants by municipality, calendar responses,
  stored and accepted hints go with the Termin (`ON DELETE CASCADE` or ORM cascade); Slack message
  records keep their row without the Termin (`SET NULL`, so nothing is sent twice); kept values live
  on the Termin itself; open correction proposals are rejected with the reason; the course's contact
  stays a list entry. Afterwards the course is renumbered and the hints of the same-day neighbours
  and of the team's weeks are recomputed.
- The calendar is written by the web layer before the change (`caldav.remove_events`, WM-192): an
  event with attendees is cancelled (they are told); blockers and mirror events invite nobody and
  are deleted.

Excluded courses (WM-182) are read only and cannot be deleted (the routes answer 404 for them).
"""

import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from metrics import courses, hints, lists
from metrics.db import ABGESCHLOSSEN, REJECTED, STAGES, Appointment, Course, HistoryEntry
from metrics.instance import clean_name
from metrics.metrics import held_figures
from metrics.planning import corrections, workflow
from metrics.planning.workflow import FormError

APP = "app"
COURSE_DELETED = "Kurs gelöscht"
TERMINE_DELETED = "Termine gelöscht"
# Ticking presets of the selection (`?auswahl=`): on each day with more than one Termin.
LATER, EARLIER, ALL = "spaeter", "frueher", "alle"


def deletable(t: Appointment) -> bool:
    return t.source == APP


def refusal(course: Course, termine: list[Appointment]) -> str | None:
    """Why these Termine of `course` cannot be deleted (German, for the page), or None."""
    if not termine:
        return "Bitte mindestens einen Termin zum Löschen auswählen."
    if any(t.course_id != course.id for t in termine):
        return "Ein ausgewählter Termin gehört nicht (mehr) zu diesem Kurs; bitte die Auswahl prüfen."
    if not all(deletable(t) for t in termine):
        what = "Der Kurs hat" if len(termine) == len(course.appointments) else "Die Auswahl hat"
        return (
            f"{what} Termine aus den früheren Daten oder aus Slack; diese werden nicht gelöscht. "
            "Damit sie nirgends zählen: Kontext, Ort oder Format unter Stammdaten ausschließen; "
            "eine getrennte Reihe: mit dem richtigen Kurs zusammenführen."
        )
    return None


def doubled(course: Course) -> dict[int, int]:
    """Termine that share their day with another Termin of the course: ID -> their rank by creation
    on that day (1 = created first). Copies of a series sent twice show up here."""
    by_day: dict[dt.date, list[Appointment]] = defaultdict(list)
    for t in course.appointments:
        if t.date:
            by_day[t.date].append(t)
    ranks = {}
    for same in by_day.values():
        if len(same) > 1:
            for rank, t in enumerate(sorted(same, key=lambda a: (a.created_at, a.id)), start=1):
                ranks[t.id] = rank
    return ranks


def preset(course: Course, which: str | None) -> set[int]:
    """The Termine a preset ticks: every deletable one, or on each doubled day the ones created later
    (all but the first) or the first one."""
    ranks = doubled(course)
    chosen = set()
    for t in course.appointments:
        if not deletable(t):
            continue
        rank = ranks.get(t.id)
        if (
            which == ALL
            or (which == LATER and rank is not None and rank > 1)
            or (which == EARLIER and rank == 1)
        ):
            chosen.add(t.id)
    return chosen


@dataclass(frozen=True)
class Overview:
    """What a deletion removes, for the confirmation."""

    termine: list[Appointment]
    whole: bool  # all of the course's Termine: the course goes too
    by_stage: list[tuple[str, int]]
    participants: int  # recorded on the Termine (sum of the totals)
    calendar: int  # Termine with a calendar event (removed, or cancelled if it invites people)
    sessions_lost: int  # Einsätze the figures lose (Abgeschlossen Termine)
    participants_lost: int  # Teilnehmende the figures lose
    closed: int  # Abgeschlossen Termine among them


def overview(session: Session, course: Course, termine: list[Appointment]) -> Overview:
    termine = courses.in_order(termine)
    stages = Counter(t.stage for t in termine)
    sessions, participants = held_figures(session, [t.id for t in termine])
    return Overview(
        termine=termine,
        whole={t.id for t in termine} == {t.id for t in course.appointments},
        by_stage=[(s, stages[s]) for s in STAGES if stages[s]],
        participants=sum(t.participants_total or 0 for t in termine),
        calendar=sum(1 for t in termine if t.calendar_uid),
        sessions_lost=sessions,
        participants_lost=participants,
        closed=stages[ABGESCHLOSSEN],
    )


def check(course: Course, termine: list[Appointment], reason: str, really: bool) -> str:
    """Raise FormError unless the deletion may go ahead; returns the cleaned reason. Called before the
    calendar is written, so a refused deletion cancels no event."""
    if why := refusal(course, termine):
        raise FormError(why)
    reason = clean_name(reason)
    if not reason:
        raise FormError("Bitte einen Grund für das Löschen angeben.")
    if not really:
        raise FormError("Bitte das Löschen bestätigen.")
    return reason


def _dates(termine: list[Appointment]) -> str:
    return ", ".join(f"{t.date:%d.%m.%Y}" if t.date else "ohne Datum" for t in termine)


def delete(
    session: Session, course: Course, termine: list[Appointment], reason: str, by: str, really: bool
) -> bool:
    """Delete these Termine of `course` in the session's transaction (and the course when they are all
    of its Termine); returns whether the course was deleted. Raises FormError (see `check`)."""
    reason = check(course, termine, reason, really)
    termine = courses.in_order(termine)
    ids = [t.id for t in termine]
    whole = set(ids) == {t.id for t in course.appointments}
    team = hints.team_of(termine)
    dates = {t.date for t in termine if t.date}
    neighbours = (
        session.scalars(
            select(Appointment.id).where(Appointment.date.in_(dates), Appointment.id.not_in(ids))
        ).all()
        if dates
        else []
    )
    for t in termine:
        workflow.log(session, t, None, workflow.summary(t), None, by, f"Termin gelöscht: {reason}")
    for proposal in corrections.open_for(session, ids):
        proposal.decision = lists.DECIDED[REJECTED]
        proposal.decided_by = by
        proposal.decided_at = dt.datetime.now(dt.UTC)
        proposal.decision_reason = f"Termin gelöscht: {reason}"
    if whole:
        what = f"{workflow.title_of_course(course)}, {courses.termine_count(len(termine))}: {_dates(termine)}"
        lists._log(session, "courses", course.id, None, what, None, by, f"{COURSE_DELETED}: {reason}")
    else:
        what = f"{courses.termine_count(len(termine))}: {_dates(termine)}"
        lists._log(session, "courses", course.id, None, what, None, by, f"{TERMINE_DELETED}: {reason}")
    for t in termine:
        session.delete(t)
    session.flush()
    session.expire(course, ["appointments"])
    others = [t.id for t in course.appointments]
    if whole:
        session.delete(course)
        session.flush()
    else:
        courses.renumber(session, course, by)
    hints.refresh(session, [*others, *neighbours], extra_people=team)
    return whole


def deleted_note(session: Session, course_id: int) -> HistoryEntry | None:
    """The Verlauf row of a deleted course ("Kurs gelöscht", with or without a reason), or None.
    A merged course has its own row (`series.merged_into`) and is not found here."""
    rows = session.scalars(
        select(HistoryEntry)
        .where(
            HistoryEntry.table_name == "courses",
            HistoryEntry.row_id == course_id,
            HistoryEntry.field.is_(None),
            HistoryEntry.reason.startswith(COURSE_DELETED),
        )
        .order_by(HistoryEntry.id.desc())
        .limit(1)
    )
    return rows.first()


def reason_of(entry: HistoryEntry) -> str | None:
    """The reason given for a deleted course, without the "Kurs gelöscht" prefix."""
    rest = (entry.reason or "").removeprefix(COURSE_DELETED).removeprefix(":").strip()
    return rest or None
