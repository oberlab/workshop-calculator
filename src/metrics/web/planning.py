"""Planning pages (WM-110): the course list, the course page and a new course.

- `GET /planung`: Termine grouped by week; stage tabs plus "Alle offenen" and "Alle" (every stage
  but Abgesagt, as the calendar's default) (`phase`), filters
  `person` (an ID or `ich` for the person linked to the login), `von`, `bis`, `kontext`, `ort`,
  `kategorie`, `hinweise` (`kritisch`, `wichtig`, `alle`) and `abrechnung` (`offen`, `ja`).
  A table on wide screens, cards on phones.
- `GET /planung/neu` and `POST /planung/neu`: a new course in Geplant, with one Termin or as a
  weekly series in one step (`reihe_rhythmus`, `reihe_anzahl`; WM-111).
- `GET /planung/{course_id}` (`?termin=` picks the Termin of a series; default the first open one):
  stage bar with the next action, the course form, the Termine, "Was fehlt noch", hints, calendar
  and Verlauf. `POST` saves the form (`umfang=folgende`: date, times, team and equipment for the
  following Termine too) and then, if `dann` names one, takes the next step (confirm, done, final);
  `POST .../aktion` the other actions (back, cancel, delete, billed, calendar, and `split`: "Neue
  Gruppe ab diesem Termin", WM-176). A `termin` of another course (a Termin moved by a split, e.g. a
  calendar link) redirects to its current course, also when that course was merged and deleted; the
  address of a merged course leads to the course it was merged into.
- `POST /planung/{course_id}/zusammenfuehren` (admins, WM-177): "Mit anderen Kursen zusammenführen":
  the Termine of the chosen courses (`kurs`, several) move into this one and the emptied courses are
  deleted (`series.merge_into`); the course page lists the candidates (`series.merge_candidates`).
- `POST /planung/{course_id}/loeschen` (admins, WM-187): "Termine oder Kurs löschen": the ticked
  Termine (`loeschen`) or the whole course (`alle`); first the confirmation page, then with `really`
  and a reason the deletion (`metrics.planning.deletion`). The address of a deleted course answers
  404 with a short note.
- `POST /planung/{course_id}/termine`: "Termine hinzufügen" (weekly, every two weeks, or dates).
- `POST /planung/{course_id}/alle`: bulk actions over the course's Termine (`action`: `confirm`,
  `calendar`, `cancel`); the calendar gets one update per changed Termin.
- Kontaktperson of the course (WM-141, `metrics.contacts`): in an open stage it is the field `kontakt`
  of the course form, saved with "Speichern" (WM-169). `GET /planung/{course_id}/kontakt` renders the
  Kontakt panel for htmx (`place_id`: the Ort now in the form, `kontakt`: the current choice);
  `POST .../kontakt/neu` adds a contact to that Ort (fields `kontakt_neu_<name>`) and answers with the
  panel that has it selected; the course takes it with the next save. `POST .../kontakt` saves the
  choice (`kontakt`, empty for none) where the course form is not shown (Abgeschlossen, Abgesagt).
  Contact data never goes into an address or the page message.
- `POST /planung/{course_id}/korrektur`: propose a correction of an Abgeschlossen Termin with a
  reason (WM-132, `metrics.planning.corrections`); it changes nothing until an admin confirms it.
- `GET /planung/termin/{id}`: the course page of a Termin (links from hints and the calendar).
- `GET /api/planung/belegt?date=&start=&end=&exclude=`: who is booked at that time, for the team
  pickers (`{person ID: Termin}`).

All but the merge and the deletion (admins) are Team routes (`access.py`); what a stage allows is checked in
`metrics.planning.workflow`.

Excluded Termine and courses (WM-182, `Appointment.excluded`, `Course.excluded`) are in no list and no
filter choice; their course page is 404 for the team and for every action, and shows admins a read-only
page with the reason ("Ausgeschlossen: zählt nirgends").
"""

import base64
import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from urllib.parse import parse_qs, parse_qsl, quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from metrics import contacts, courses, equipment, hints, lists
from metrics.db import (
    ABGESAGT,
    ABGESCHLOSSEN,
    ACTIVE_STATUSES,
    BESTAETIGT,
    CAL_OUTDATED,
    DURCHGEFUEHRT,
    GEPLANT,
    STAGES,
    Appointment,
    AppointmentOrigin,
    Contact,
    Context,
    Course,
    Equipment,
    Format,
    FormatEquipment,
    Person,
    Place,
    StoredHint,
    appointment_support,
    get_sessionmaker,
)
from metrics.instance import get_instance
from metrics.planning import caldav, corrections, deletion, series, workflow, workload
from metrics.planning.lanes import LEAD, SUPPORT
from metrics.planning.workflow import FormError
from metrics.web import security
from metrics.web.common import MONTHS, TIMEZONE, FormBody, current_login, page, public_base, templates, today
from metrics.web.lists import picker_context

router = APIRouter()

OPEN = "offen"
ALL = "alle"  # every stage but Abgesagt, like the calendar's default (WM-114)
NOT_CANCELLED = tuple(s for s in STAGES if s != ABGESAGT)
TABS = [(OPEN, "Alle offenen"), (ALL, "Alle"), *((s, s) for s in STAGES)]
FILTER_KEYS = ("person", "von", "bis", "kontext", "ort", "kategorie", "hinweise", "abrechnung")
HINT_FILTERS = {
    "kritisch": (hints.KRITISCH,),
    "wichtig": (hints.KRITISCH, hints.WICHTIG),
    "alle": hints.LEVELS,
}
LIMIT = 300
LEVEL_ORDER = {level: i for i, level in enumerate(hints.LEVELS)}


def _form(body: bytes) -> workflow.Form:
    return parse_qs(body.decode(errors="replace"), keep_blank_values=True)


def _int(value: str | None) -> int | None:
    return int(value) if value and lists.is_whole(value) else None


def _date(value: str | None) -> dt.date | None:
    try:
        return dt.date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _who(request: Request) -> str:
    return current_login(request).user


def _me(session: Session, request: Request) -> Person | None:
    login = current_login(request)
    return lists.person_for_login(session, login.subject) if login and login.subject else None


def _load_appointments(stmt):
    return stmt.options(
        selectinload(Appointment.course).selectinload(Course.format),
        selectinload(Appointment.course).selectinload(Course.context),
        selectinload(Appointment.course).selectinload(Course.place),
        selectinload(Appointment.frozen_format),
        selectinload(Appointment.frozen_context),
        selectinload(Appointment.frozen_place),
        selectinload(Appointment.lead),
        selectinload(Appointment.support),
        selectinload(Appointment.alternatives),
        selectinload(Appointment.equipment),
    )


@dataclass
class Row:
    """A Termin in the list with its open hints, most severe first."""

    t: Appointment
    hints: list[StoredHint] = field(default_factory=list)

    @property
    def top(self) -> StoredHint | None:
        return self.hints[0] if self.hints else None


def open_hints(session: Session, ids: list[int]) -> dict[int, list[StoredHint]]:
    """Stored hints of these Termine that still count (blocking, or not accepted), most severe first."""
    if not ids:
        return {}
    found: dict[int, list[StoredHint]] = defaultdict(list)
    stmt = (
        select(StoredHint)
        .where(StoredHint.appointment_id.in_(ids), StoredHint.blocking | ~hints._is_accepted())
        .order_by(StoredHint.id)
    )
    for h in session.scalars(stmt):
        found[h.appointment_id].append(h)
    for items in found.values():
        items.sort(key=lambda h: LEVEL_ORDER.get(h.level, 9))
    return found


# --- Course list ---------------------------------------------------------------------------------


def _filtered(session: Session, params, me: Person | None):
    """The list's filters as a select of Termine (without the stage); context, place and category are
    the Termin's own (WM-135: what it kept, else its course's). Excluded Termine (WM-182) never show."""
    stmt = select(Appointment).join(Course, Course.id == Appointment.course_id).where(~Appointment.excluded)
    person = params.get("person") or ""
    person_id = (me.id if me else -1) if person == "ich" else _int(person)
    if person_id is not None:
        support = select(appointment_support.c.appointment_id).where(
            appointment_support.c.person_id == person_id
        )
        stmt = stmt.where((Appointment.lead_id == person_id) | Appointment.id.in_(support))
    if day := _date(params.get("von")):
        stmt = stmt.where(Appointment.date >= day)
    if day := _date(params.get("bis")):
        stmt = stmt.where(Appointment.date <= day)
    if context_id := _int(params.get("kontext")):
        stmt = stmt.where(Appointment.context_id == context_id)
    if place_id := _int(params.get("ort")):
        stmt = stmt.where(Appointment.place_id == place_id)
    if category := params.get("kategorie"):
        stmt = stmt.where(Appointment.format_id.in_(select(Format.id).where(Format.category == category)))
    if levels := HINT_FILTERS.get(params.get("hinweise") or ""):
        with_hint = select(StoredHint.appointment_id).where(
            StoredHint.level.in_(levels), StoredHint.blocking | ~hints._is_accepted()
        )
        stmt = stmt.where(Appointment.id.in_(with_hint))
    billing = params.get("abrechnung")
    if billing == "offen":
        stmt = stmt.where(
            Appointment.billed.is_(False), Appointment.stage.in_((DURCHGEFUEHRT, ABGESCHLOSSEN))
        )
    elif billing == "ja":
        stmt = stmt.where(Appointment.billed.is_(True))
    return stmt


def _stages(tab: str) -> tuple[str, ...]:
    return {OPEN: workflow.OPEN_STAGES, ALL: NOT_CANCELLED}.get(tab, (tab,))


def month_label(day: dt.date | None) -> str:
    return f"{MONTHS[day.month - 1]} {day.year}" if day else "Ohne Datum"


def by_month(rows: list[Row]) -> list[tuple[str, list[Row]]]:
    """Rows in runs of the same month (the list is sorted by date); the week is left to Kalender and Team."""
    groups: list[tuple[str, list[Row]]] = []
    for row in rows:
        label = month_label(row.t.date)
        if groups and groups[-1][0] == label:
            groups[-1][1].append(row)
        else:
            groups.append((label, [row]))
    return groups


def _choices(session: Session):
    return {
        "contexts": list(
            session.scalars(
                select(Context)
                .where(Context.status.in_(ACTIVE_STATUSES), Context.excluded.is_(False))
                .order_by(Context.name)
            )
        ),
        "places": list(
            session.scalars(
                select(Place)
                .where(Place.status.in_(ACTIVE_STATUSES), Place.excluded.is_(False))
                .order_by(Place.name)
            )
        ),
        "categories": lists.categories(session),
        "people": lists.choices(session, lists.PEOPLE),
    }


# The list remembers its tab and filters (WM-164, Alex 2026-12-01): coming back to "/planung" without
# any shows the last ones; "Zurücksetzen" stores the empty filter. Only the filter values, in a cookie
# for this path (base64 of the query, so no cookie quoting).
FILTER_COOKIE = "kurse_filter"
FILTER_COOKIE_AGE = 30 * 24 * 3600


def _remembered(request: Request) -> dict[str, str] | None:
    """The stored tab and filters, when the request brings none (a `hinweis` alone does not count)."""
    if any(k in request.query_params for k in ("phase", *FILTER_KEYS)):
        return None
    try:
        saved = base64.urlsafe_b64decode(request.cookies.get(FILTER_COOKIE, "").encode()).decode()
    except ValueError:
        return None
    values = {k: v for k, v in parse_qsl(saved) if k in ("phase", *FILTER_KEYS)}
    if values.get("phase") not in (None, *dict(TABS)):
        values.pop("phase")
    return values | ({"hinweis": h} if (h := request.query_params.get("hinweis")) else {})


@router.get("/planung", response_class=HTMLResponse)
def course_list(request: Request):
    remembered = _remembered(request)
    params = remembered if remembered is not None else request.query_params
    tab = params.get("phase") or OPEN
    if tab not in dict(TABS):
        raise HTTPException(400, "Unbekannte Phase")
    with get_sessionmaker()() as session:
        me = _me(session, request)
        base = _filtered(session, params, me)
        filtered = base.subquery()
        counted = session.execute(select(filtered.c.stage, func.count()).group_by(filtered.c.stage)).all()
        counts = dict(counted)
        for key in (OPEN, ALL):
            counts[key] = sum(counts.get(s, 0) for s in _stages(key))
        stages = _stages(tab)
        upcoming = tab in (OPEN, GEPLANT, BESTAETIGT, DURCHGEFUEHRT)
        order = Appointment.date.asc().nulls_last() if upcoming else Appointment.date.desc().nulls_last()
        stmt = _load_appointments(base.where(Appointment.stage.in_(stages))).order_by(
            order, Appointment.start_time.nulls_last(), Appointment.id
        )
        appointments = list(session.scalars(stmt.limit(LIMIT)))
        found = open_hints(session, [t.id for t in appointments])
        rows = [Row(t, found.get(t.id, [])) for t in appointments]
        query = urlencode([(k, params[k]) for k in FILTER_KEYS if params.get(k)])
        tabs = [
            (key, label, f"/planung?phase={quote(key)}" + (f"&{query}" if query else ""), counts.get(key, 0))
            for key, label in TABS
        ]
        response = page(
            request,
            "planung_list.html",
            {
                "tab": tab,
                "tab_label": dict(TABS)[tab],
                "tabs": tabs,
                "groups": by_month(rows),
                "shown": len(rows),
                "total": counts.get(tab, 0),
                "limit": LIMIT,
                "params": {k: params.get(k, "") for k in FILTER_KEYS},
                "me": me,
                "badge": hints.BADGE,
                "titles": {t.id: workflow.title(t) for t in appointments},
                "message": params.get("hinweis"),
                **_choices(session),
            },
        )
    if remembered is None:  # this request names its tab or filters: remember them
        stored = urlencode([(k, params[k]) for k in ("phase", *FILTER_KEYS) if params.get(k)])
        security.set_cookie(
            request,
            response,
            FILTER_COOKIE,
            base64.urlsafe_b64encode(stored.encode()).decode(),
            FILTER_COOKIE_AGE,
            path="/planung",
        )
    return response


# --- Course page ---------------------------------------------------------------------------------


def _get_course(session: Session, course_id: int, request: Request | None = None) -> Course:
    """The course with its Termine, or 404. An excluded course (WM-182) is 404 for everyone, except
    that an admin may view it (`request` given: the GET of the course page) without any action."""
    course = session.scalars(
        select(Course)
        .where(Course.id == course_id)
        .options(
            selectinload(Course.appointments).selectinload(Appointment.support),
            selectinload(Course.appointments).selectinload(Appointment.origins),
            selectinload(Course.appointments).selectinload(Appointment.alternatives),
            selectinload(Course.appointments).selectinload(Appointment.calendar_responses),
            selectinload(Course.appointments).selectinload(Appointment.equipment),
        )
    ).first()
    if course is None or (course.excluded and not _admin_view(request)):
        raise HTTPException(404, "Kurs nicht gefunden")
    return course


def _admin_view(request: Request | None) -> bool:
    login = current_login(request) if request is not None else None
    return login is not None and login.admin


def _termine(course: Course) -> list[Appointment]:
    return courses.in_order(course.appointments)


def _selected(course: Course, wanted: int | None) -> Appointment:
    termine = _termine(course)
    if not termine:
        raise HTTPException(404, "Kurs ohne Termin")
    if wanted is not None:
        for t in termine:
            if t.id == wanted:
                return t
        raise HTTPException(404, "Termin nicht gefunden")
    return next((t for t in termine if t.stage in workflow.OPEN_STAGES), termine[0])


def _municipalities(session: Session) -> list[str]:
    instance = get_instance()
    names = {m.name for m in instance.map.municipalities} if instance.map else set()
    names |= set(session.scalars(select(AppointmentOrigin.municipality).distinct()))
    return sorted(names, key=str.casefold)


def _pickers(session: Session, course: Course) -> dict:
    types = lists.school_types(session)
    made = {}
    for kind, name, entry in (
        (lists.FORMATS, "format_id", course.format),
        (lists.CONTEXTS, "context_id", course.context),
        (lists.PLACES, "place_id", course.place),
    ):
        selected = entry.id if entry is not None else None
        made[name] = picker_context(kind, name, lists.choices(session, kind, selected), selected, types)
    return made


def _pickable(session: Session, t: Appointment) -> list[Person]:
    """Active team members, plus anyone already on the Termin who is no longer active."""
    people = {p.id: p for p in lists.choices(session, lists.PEOPLE)}
    for p in ([t.lead] if t.lead else []) + list(t.support):
        people.setdefault(p.id, p)
    return sorted(people.values(), key=lambda p: p.short_name.casefold())


@dataclass(frozen=True)
class Need:
    """One row of the Material section: an item, what this Termin needs, what the day needs."""

    item: Equipment
    quantity: int | None
    others: int  # what the other Termine of the day need

    @property
    def short(self) -> bool:
        total = (self.quantity or 0) + self.others
        return bool(self.quantity) and self.item.quantity is not None and total > self.item.quantity


def _equipment(session: Session, t: Appointment) -> list[Need]:
    """The Material section (WM-140): every active item, plus what the Termin needs already."""
    needs = equipment.needs_of(t.equipment)
    items = equipment.choices(session, needs)
    others = equipment.others_on(session, t.date, t.id) if t.date and items else {}
    return [Need(item, needs.get(item.id), others.get(item.id, 0)) for item in items]


def _format_needs(session: Session) -> dict[int, dict[int, int]]:
    """format ID -> equipment ID -> quantity, for the formats that need anything."""
    found: dict[int, dict[int, int]] = {}
    for row in session.scalars(select(FormatEquipment)):
        found.setdefault(row.format_id, {})[row.equipment_id] = row.quantity
    return found


STEPS = (GEPLANT, BESTAETIGT, DURCHGEFUEHRT, ABGESCHLOSSEN)
NEXT_ACTION = {
    GEPLANT: ("confirm", "Bestätigen"),
    BESTAETIGT: ("done", "Als durchgeführt markieren"),
    DURCHGEFUEHRT: ("final", "Final bestätigen"),
}


def course_context(
    request: Request,
    session: Session,
    course: Course,
    t: Appointment,
    *,
    new: bool = False,
    errors: list[str] | None = None,
) -> dict:
    termine = _termine(course) if not new else [t]
    ids = [a.id for a in termine if a.id]
    stored = open_hints(session, ids)
    all_stored = (
        list(session.scalars(select(StoredHint).where(StoredHint.appointment_id == t.id))) if t.id else []
    )
    decisions = {h.id: hints._accepted(session, t.id, h.rule, h.key) for h in all_stored if not h.blocking}
    accepted = {i for i, d in decisions.items() if d is not None}
    hint_rows = sorted(
        ((h, decisions.get(h.id)) for h in all_stored),
        key=lambda row: (row[1] is not None, LEVEL_ORDER[row[0].level]),
    )
    blocking, warnings = [], []
    if t.id and t.stage == DURCHGEFUEHRT:
        blocking = [p.text for p in lists.pending_entries(t)] + [
            f.text for f in hints.open_blocking(session, t)
        ]
        warnings = workflow.open_warnings(session, t)
    history = workflow.history(session, course) if not new else []
    editable = workflow.editable(t) if not new else workflow.EDITABLE[GEPLANT]
    later = series.following(t) if t.id and t.stage in series.PLANNING else []
    last = next((a for a in reversed(termine) if a.date), None)
    return {
        "course": course,
        "t": t,
        "new": new,
        "termine": termine,
        "numbered": max(
            (a.number for a in termine if a.number is not None and a.stage != ABGESAGT), default=0
        ),
        "later": later,
        # "Neue Gruppe ab diesem Termin" (WM-176): offered only where it is allowed.
        "split": series.split_part(t) if t.id and series.split_refusal(t) is None else [],
        "series": {
            "rhythms": [(key, text) for key, (text, _) in series.RHYTHMS.items()],
            "max": series.MAX_TERMINE,
            # "Erster neuer Termin" per rhythm: the last date plus one step (planning.js swaps them).
            "next": {
                key: (last.date + dt.timedelta(days=days)).isoformat()
                for key, (_, days) in series.RHYTHMS.items()
            }
            if last
            else {},
            "to_confirm": [a for a in termine if a.stage == GEPLANT],
            "to_enter": [
                a
                for a in termine
                if a.stage in caldav.IN_CALENDAR
                and a.date
                and a.start_time
                and a.end_time
                and (not a.calendar_uid or a.calendar_state == "missing")
            ],
            "remaining": series.remaining(course, today()) if not new else [],
            "form": {},
        },
        "title": workflow.title_of_course(course) if not new else "Neuer Kurs",
        "steps": STEPS,
        "next_action": NEXT_ACTION.get(t.stage),
        "editable": editable,
        # Whether the form has anything to save (Abgeschlossen: only "Abgerechnet", saved apart).
        "form_on": new or t.stage in workflow.OPEN_STAGES,
        # Kept course values (WM-135): a change of the course leaves Abgeschlossen Termine as they are.
        "closed_termine": courses.has_closed(course) if not new else False,
        "course_open": courses.has_open(course) if not new else False,
        "kept": workflow.kept_differences(t) if not new else [],
        "kept_by_termin": {a.id: workflow.kept_differences(a) for a in termine if a.id},
        "pickers": _pickers(session, course),
        "pickable": _pickable(session, t),
        "equipment": _equipment(session, t),
        # A new course: what each format needs, so choosing one ticks its material (planning.js).
        "format_needs": _format_needs(session) if new else {},
        "class_kind": workflow.class_kind(course if workflow.COURSE in editable else t),
        "class_kinds": workflow.CLASS_KINDS,
        "at_school": workflow.AT_SCHOOL,
        "age_bands": workflow.AGE_BANDS,
        "school_places": {
            p.id: p.is_school for p in session.scalars(select(Place).where(Place.is_school.is_not(None)))
        },
        "participant_fields": workflow.PARTICIPANT_FIELDS,
        "workload": workload_context(course, t, new),
        "workload_on": get_instance().course_workload,  # the Arbeitszeit panel (WM-172)
        "asks_municipalities": workflow.asks_municipalities(t),
        "municipalities": _municipalities(session),
        "hints_by_termin": stored,
        "hint_rows": hint_rows,
        "rules": hints.RULES,
        "checks": workflow.what_is_missing(t, all_stored, accepted) if t.id else [],
        "blocking": blocking,
        "warnings": warnings,
        "history": history,
        "contact": contact_context(session, course, t) if not new else None,
        "labels": workflow.LABELS,
        "badge": hints.BADGE,
        "today": today(),
        "timezone": TIMEZONE,
        "errors": errors or [],
        "message": request.query_params.get("hinweis"),
    }


SAVED = object()  # contact_context: the course's own place or contact


def contact_context(
    session: Session,
    course: Course,
    t: Appointment,
    *,
    place=SAVED,
    selected=SAVED,
    values: dict | None = None,
    errors: dict | None = None,
    error: str | None = None,
    message: str | None = None,
) -> dict:
    """The Kontakt panel: the contacts of the place (by default the course's, else the Ort now in the
    form), the selected one (by default the saved one) and the fields for a new one. A saved contact
    of another place stays selectable while it is selected, so saving does not drop it unasked."""
    own = contacts.place_of(session, course)
    place = own if place is SAVED else place
    choices = contacts.for_place(session, place)
    selected = course.contact_id if selected is SAVED else selected
    chosen = next((c for c in choices if c.id == selected), None)
    if chosen is None and selected is not None and selected == course.contact_id and place is own:
        chosen = course.contact
        choices = [*choices, chosen]
    base = f"/planung/{course.id}/kontakt"
    return {
        "place": place,
        "chosen": chosen,
        "elsewhere": chosen is not None and place is not None and chosen.place_id != place.id,
        "choices": choices,
        "fields": contacts.FIELDS,
        "prefix": NEW_CONTACT,
        "entered": values or {},
        "errors": errors or {},
        "error": error,
        "message": message,
        # Without the course form (Abgeschlossen, Abgesagt) the panel is a small form of its own.
        "own_form": t.stage not in workflow.OPEN_STAGES,
        "url": f"{base}?termin={t.id}",
        "new_url": f"{base}/neu?termin={t.id}",
        "save_url": base,
        "termin": t.id,
    }


@dataclass
class WorkloadField:
    """One of the course's own workload values on the course page."""

    name: str
    label: str
    own: str  # the course's value as entered, "" if inherited
    inherited: str  # what applies when empty, e.g. "1 Std. (Format „HackDays“)"
    placeholder: str  # the inherited number alone


def workload_context(course: Course, t: Appointment, new: bool) -> dict:
    """The "Arbeitszeit" panel: the course's own values, what it inherits, and this Termin's estimate."""
    inherited = workload.values(course, own_values=False)
    fields = []
    for name, label, key in workflow.WORKLOAD_FIELDS:
        value, own = getattr(inherited, key), getattr(course, name)
        fields.append(
            WorkloadField(
                name,
                label,
                workload.exact(own) if own is not None else "",
                f"{workload.show(key, value)} ({value.origin})",
                workload.exact(value.amount),
            )
        )
    estimate = {}
    if not new and t.stage != ABGESAGT:
        estimate = {
            "Kursleitung": workload.number(workload.estimate(t, LEAD).total),
            "Unterstützung": workload.number(workload.estimate(t, SUPPORT).total),
        }
    return {"fields": fields, "own": any(f.own for f in fields), "estimate": estimate}


def _course_page(request, session, course, t, *, new=False, errors=None, status_code=200, extra=None):
    context = course_context(request, session, course, t, new=new, errors=errors) | (extra or {})
    context["calendar"] = calendar_context(request, t)
    context["correction"] = correction_context(session, t) if not new else {"on": False}
    context["merge"] = None if new else merge_context(request, session, course)
    context["deletion"] = None if new else deletion_context(request, course)
    return page(request, "planung_course.html", context, status_code=status_code)


@dataclass
class DeleteRow:
    """A Termin in the "Termine löschen" selection (WM-187)."""

    t: Appointment
    deletable: bool
    rank: int | None  # on a day with several Termine: 1 = created first
    ticked: bool
    created: str


def _created(t: Appointment) -> str:
    return f"{t.created_at.astimezone(TIMEZONE):%d.%m.%Y %H:%M:%S}" if t.created_at else "–"


def deletion_context(request: Request, course: Course, chosen: set[int] | None = None) -> dict | None:
    """ "Termine oder Kurs löschen …" (WM-187): for admins. `?auswahl=` ticks a preset (`deletion.preset`)."""
    login = current_login(request)
    if login is None or not login.admin:
        return None
    which = request.query_params.get("auswahl")
    if chosen is None:
        chosen = deletion.preset(course, which)
    ranks = deletion.doubled(course)
    rows = [
        DeleteRow(t, deletion.deletable(t), ranks.get(t.id), t.id in chosen, _created(t))
        for t in _termine(course)
    ]
    return {
        "rows": rows,
        "refusal": deletion.refusal(course, list(course.appointments)),
        "any": any(r.deletable for r in rows),
        "doubled": bool(ranks),
        "open": which is not None or bool(chosen),
        "presets": [
            (deletion.LATER, "an doppelten Tagen die später angelegten"),
            (deletion.EARLIER, "an doppelten Tagen die zuerst angelegten"),
            (deletion.ALL, "alle"),
            ("keine", "keine"),
        ],
    }


def merge_context(request: Request, session: Session, course: Course) -> dict | None:
    """ "Mit anderen Kursen zusammenführen" (WM-177): for admins, on a course that may be merged."""
    login = current_login(request)
    if login is None or not login.admin or series.only_legacy(course):
        return None
    return {
        "candidates": series.merge_candidates(session, course),
        "weeks": series.MERGE_WEEKS,
        "open": request.query_params.get("zusammenfuehren") == "1",
    }


def _new_objects(day: dt.date | None = None) -> tuple[Course, Appointment]:
    course = Course(target_group="Unbekannt")
    t = Appointment(course=course, stage=GEPLANT, number=1, date=day, billed=False, source="app")
    return course, t


@router.get("/planung/neu", response_class=HTMLResponse)
def new_course(request: Request):
    with get_sessionmaker()() as session:
        course, t = _new_objects(_date(request.query_params.get("date")))
        return _course_page(request, session, course, t, new=True)


@router.post("/planung/neu", response_class=HTMLResponse)
def create_course(request: Request, body: FormBody):
    form = _form(body)
    with get_sessionmaker()() as session:
        try:
            t = series.create(session, form, _who(request), _me(session, request))
        except FormError as error:
            session.rollback()
            course, t = _new_objects()
            with session.no_autoflush:
                workflow._apply_course(session, course, form, [])
                workflow._apply_workload(course, form, [])
                workflow._apply_appointment(session, t, form, workflow.EDITABLE[GEPLANT], [])
                response = _course_page(
                    request,
                    session,
                    course,
                    t,
                    new=True,
                    errors=error.messages,
                    status_code=400,
                    extra={"repeat": {k: workflow.one(form, k) for k in ("reihe_rhythmus", "reihe_anzahl")}},
                )
            session.rollback()
            return response
        session.commit()
        termine = list(t.course.appointments)
        n = len(termine)
        done = "Kurs angelegt." if n == 1 else f"Kurs mit {n} Terminen angelegt."
        # The new Termine's blockers (WM-136).
        by = _who(request)
        note = (
            _calendar_after(request, session, t, by)
            if n == 1
            else _calendar_many(request, session, termine, by)
        )
        done = " ".join(x for x in (done, note) if x)
        return RedirectResponse(f"/planung/{t.course_id}?hinweis={quote(done)}", status_code=303)


@router.get("/planung/termin/{appointment_id:int}")
def show_appointment(appointment_id: int, request: Request):
    with get_sessionmaker()() as session:
        t = session.get(Appointment, appointment_id)
        if t is None or (t.excluded and not _admin_view(request)):
            raise HTTPException(404, "Termin nicht gefunden")
        return RedirectResponse(f"/planung/{t.course_id}?termin={t.id}", status_code=303)


@router.get("/planung/{course_id:int}", response_class=HTMLResponse)
def show_course(course_id: int, request: Request):
    wanted = _int(request.query_params.get("termin"))
    with get_sessionmaker()() as session:
        # A Termin moved to another course (WM-176): old links (calendar events) lead on to it.
        moved = session.get(Appointment, wanted) if wanted is not None else None
        if moved is not None and moved.course_id != course_id:
            query = urlencode({k: v for k, v in request.query_params.items() if k != "termin"})
            target = f"/planung/{moved.course_id}?termin={moved.id}" + (f"&{query}" if query else "")
            return RedirectResponse(target, status_code=303)
        # A course merged into another (WM-177) is deleted: its address leads to that course.
        if session.get(Course, course_id) is None and (into := series.merged_into(session, course_id)):
            return RedirectResponse(f"/planung/{into}", status_code=303)
        # A deleted course (WM-187, or its last Termin deleted): 404 with a short note.
        if session.get(Course, course_id) is None and (gone := deletion.deleted_note(session, course_id)):
            return page(
                request,
                "planung_deleted.html",
                {
                    "course_id": course_id,
                    "when": gone.changed_at.astimezone(TIMEZONE).date(),
                    "reason": deletion.reason_of(gone),
                },
                status_code=404,
            )
        course = _get_course(session, course_id, request)
        if course.excluded:
            return _excluded_page(request, course)
        t = _selected(course, wanted)
        return _course_page(request, session, course, t)


def _excluded_page(request: Request, course: Course) -> HTMLResponse:
    """An excluded course (WM-182), for admins only: what it is and why it counts nowhere, without
    any action. Undone on the Stammdaten page of the excluded entry ("Wieder aufnehmen …")."""
    reasons = [
        (kind, entry)
        for kind, entry in (
            (lists.FORMATS, course.format),
            (lists.CONTEXTS, course.context),
            (lists.PLACES, course.place),
        )
        if entry is not None and entry.excluded
    ]
    return page(
        request,
        "planung_excluded.html",
        {
            "course": course,
            "title": workflow.title_of_course(course),
            "termine": _termine(course),
            "reasons": [(kind, entry, lists.label(entry)) for kind, entry in reasons],
        },
    )


def _back(t: Appointment, message: str) -> RedirectResponse:
    return RedirectResponse(f"/planung/{t.course_id}?termin={t.id}&hinweis={quote(message)}", status_code=303)


def _refused(request, session, course_id: int, termin_id: int | None, error: FormError, form=None):
    """The course page again with the error; with `form`, the entered values stay in the fields."""
    session.rollback()
    course = _get_course(session, course_id)
    t = _selected(course, termin_id)
    with session.no_autoflush:
        if form is not None and (allowed := workflow.editable(t)):
            if workflow.COURSE in allowed:
                workflow._apply_course(session, course, form, [])
            if workflow.WORKLOAD in allowed:
                workflow._apply_workload(course, form, [])
            workflow._apply_appointment(session, t, form, allowed, [])
        extra = {"unsaved": form is not None}
        if form is not None and workflow.CONTACT in form:  # the entered choice, as the other fields
            wanted = _int(workflow.one(form, workflow.CONTACT))
            extra["contact"] = contact_context(session, course, t, selected=wanted)
        response = _course_page(
            request, session, course, t, errors=error.messages, status_code=400, extra=extra
        )
    session.rollback()
    return response


THEN = {
    "confirm": "Bestätigt.",
    "done": "Als durchgeführt markiert.",
    "final": "Final bestätigt: zählt jetzt in den Kennzahlen.",
}


def _choice(value: str) -> dt.date | str | None:
    """The "An welchem Tag?" value: "main", "alt-<id>" or (older forms) a date."""
    if value == workflow.MAIN_CHOICE or value.startswith("alt-"):
        return value
    return workflow.parse_date(value, "Datum", [])


@router.post("/planung/{course_id:int}", response_class=HTMLResponse)
def save_course(course_id: int, request: Request, body: FormBody):
    """Save the form; then the next step if `dann` asks for one (the stage bar's main button)."""
    form = _form(body)
    termin_id = _int(workflow.one(form, "termin"))
    then = workflow.one(form, "dann")
    by = _who(request)
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, termin_id)
        others: list[Appointment] = []
        try:
            if t.stage not in (ABGESCHLOSSEN, ABGESAGT):
                others = series.save(session, t, form, by, workflow.one(form, "umfang"))
            if then == "confirm":
                workflow.confirm(session, t, _choice(workflow.one(form, "chosen")), by)
            elif then == "done":
                workflow.mark_done(session, t, by)
            elif then == "final":
                workflow.finalize(session, t, by, "checked" in form, today())
            elif then:
                raise HTTPException(400, "Unbekannte Aktion")
        except FormError as error:
            return _refused(request, session, course_id, termin_id, error, form)
        session.commit()
        note = _calendar_after(request, session, t, by)
        others_note = _calendar_many(request, session, others, by)
        also = f"Auch {len(others)} folgende Termine geändert." if others else ""
        return _back(t, " ".join(x for x in (THEN.get(then, "Gespeichert."), also, note, others_note) if x))


@router.post("/planung/{course_id:int}/aktion", response_class=HTMLResponse)
def course_action(course_id: int, request: Request, body: FormBody):
    form = _form(body)
    action = workflow.one(form, "action")
    termin_id = _int(workflow.one(form, "termin"))
    by = _who(request)
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, termin_id)
        message = "Erledigt."
        try:
            if action == "back":
                workflow.back_to_planned(session, t, by)
                message = "Zurück auf „Geplant“."
            elif action == "undone":
                workflow.back_to_confirmed(session, t, by, today())
                message = "Zurück auf „Bestätigt“."
            elif action == "cancel":
                workflow.cancel(session, t, workflow.one(form, "reason"), by)
                message = "Abgesagt."
            elif action == "delete":
                if "really" in form and t.stage == GEPLANT:
                    message = _calendar_before_delete(request, session, t, by)
                workflow.delete(session, t, by, "really" in form)
                session.commit()
                done = " ".join(
                    x for x in ("Termin gelöscht.", message if message != "Erledigt." else "") if x
                )
                return RedirectResponse(f"/planung?hinweis={quote(done)}", status_code=303)
            elif action == "calendar":
                message = _enter_calendar(request, session, t, by)
            elif action == "billed":
                workflow.set_billed(session, t, "billed" in form, by)
                message = "Gespeichert."
            elif action == "workload":  # the "Arbeitszeit" panel of an Abgeschlossen Termin
                workflow.save(session, t, form, by, only={workflow.WORKLOAD})
                message = "Gespeichert."
            elif action == "split":  # "Neue Gruppe ab diesem Termin" (WM-176)
                new = series.split(session, t, by, _me(session, request))
                moved = courses.termine_count(len(new.appointments))
                message = (
                    f"Neue Gruppe angelegt: {moved} aus Kurs {course_id}, Terminnummern ab 1. "
                    "Klasse/Alter hier anpassen."
                )
            else:
                raise HTTPException(400, "Unbekannte Aktion")
        except FormError as error:
            return _refused(request, session, course_id, termin_id, error)
        session.commit()
        if action in ("back", "undone", "cancel"):
            note = _calendar_after(request, session, t, by)
            message = " ".join(x for x in (message, note) if x)
        return _back(t, message)


@router.post("/planung/{course_id:int}/zusammenfuehren", response_class=HTMLResponse)
def merge_courses(course_id: int, request: Request, body: FormBody):
    """ "Mit anderen Kursen zusammenführen" (WM-177, admins): the chosen courses (`kurs`) into this one."""
    form = _form(body)
    termin_id = _int(workflow.one(form, "termin"))
    chosen = {i for value in form.get("kurs", []) if (i := _int(value)) is not None}
    by = _who(request)
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, termin_id)
        sources = [c for i in sorted(chosen) if (c := session.get(Course, i)) is not None and not c.excluded]
        if len(sources) != len(chosen):
            raise HTTPException(404, "Kurs nicht gefunden")
        try:
            deleted = series.merge_into(session, sources, course, by)
        except FormError as error:
            return _refused(request, session, course_id, termin_id, error)
        session.commit()
        names = ", ".join(str(i) for i in deleted)
        moved = courses.termine_count(len(course.appointments))
        message = (
            f"Zusammengeführt: Kurs {names} in diesen Kurs übernommen und gelöscht; "
            f"der Kurs hat jetzt {moved}."
        )
        return _back(t, message)


@router.post("/planung/{course_id:int}/loeschen", response_class=HTMLResponse)
def delete_termine(course_id: int, request: Request, body: FormBody):
    """ "Termine oder Kurs löschen" (WM-187, admins): the ticked Termine (`loeschen`, several) or, with
    `alle`, every Termin and the course. Without `really` it answers with the confirmation page (what
    goes, figures, calendar, the reason field); with it, the calendar events are cancelled and the
    Termine deleted in one transaction (`deletion.delete`). `alle` with `loeschen` (the confirmation)
    is refused if the course has other Termine by now."""
    form = _form(body)
    termin_id = _int(workflow.one(form, "termin"))
    chosen = {i for value in form.get("loeschen", []) if (i := _int(value)) is not None}
    whole = workflow.one(form, "alle") == "1"
    by = _who(request)
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        mine = {t.id: t for t in course.appointments}
        try:
            if whole and chosen and chosen != set(mine):
                raise FormError("Der Kurs hat inzwischen andere Termine; bitte noch einmal prüfen.")
            if not whole and not chosen <= set(mine):
                raise FormError("Ein ausgewählter Termin gehört nicht (mehr) zu diesem Kurs.")
            termine = list(mine.values()) if whole else [mine[i] for i in chosen]
            if why := deletion.refusal(course, termine):
                raise FormError(why)
            if "really" not in form or not workflow.one(form, "reason"):
                errors = ["Bitte einen Grund für das Löschen angeben."] if "really" in form else []
                return _delete_page(request, session, course, termine, whole, termin_id, form, errors)
            reason = deletion.check(course, termine, workflow.one(form, "reason"), True)
        except FormError as error:
            return _refused(request, session, course_id, termin_id, error)
        notes = [_calendar_before_delete(request, session, t, by) for t in courses.in_order(termine)]
        n = len(termine)
        deleted_course = deletion.delete(session, course, termine, reason, by, True)
        session.commit()
        notes = " ".join(dict.fromkeys(x for x in notes if x))  # once each, not once per Termin
        if deleted_course:
            done = f"Kurs {course_id} mit {'1 Termin' if n == 1 else f'{n} Terminen'} gelöscht."
            return RedirectResponse(
                f"/planung?hinweis={quote(' '.join(x for x in (done, notes) if x))}", status_code=303
            )
        done = f"{courses.termine_count(n)} gelöscht."
        message = quote(" ".join(x for x in (done, notes) if x))
        keep = termin_id if termin_id in mine and termin_id not in chosen else None
        target = f"/planung/{course_id}?" + (f"termin={keep}&" if keep else "")
        return RedirectResponse(f"{target}hinweis={message}", status_code=303)


def _delete_page(request, session, course, termine, whole, termin_id, form, errors) -> HTMLResponse:
    """The confirmation of "Termine oder Kurs löschen" (WM-187): what goes, and the reason."""
    return page(
        request,
        "planung_delete.html",
        {
            "course": course,
            "title": workflow.title_of_course(course),
            "o": deletion.overview(session, course, termine),
            "whole": whole,
            "termin": termin_id,
            "reason": workflow.one(form, "reason"),
            "created": {t.id: _created(t) for t in termine},
            "ranks": deletion.doubled(course),
            "errors": errors,
        },
        status_code=400 if errors else 200,
    )


# --- Calendar ------------------------------------------------------------------------------------


def _calendar_after(request: Request, session: Session, t: Appointment, by: str) -> str | None:
    """After a committed change: bring the Termin's event up to date (only if it changes), or give a
    Geplant Termin its blocker. Invitations of a just-confirmed Termin wait for the next check
    (`defer`, WM-136). A calendar that is down never loses the change: the event is marked outdated
    and the hint says so (a missing blocker is simply created by the check)."""
    calendar = caldav.get_calendar()
    if calendar is None or not (t.calendar_uid or caldav.wants_blocker(t, today())):
        return None
    try:
        note = caldav.push(session, calendar, t, public_base(request), by, defer=True)
    except caldav.CalendarError as error:
        session.rollback()
        t = session.get(Appointment, t.id)
        if t.calendar_uid:
            t.calendar_state = CAL_OUTDATED
        hints.refresh(session, [t.id])
        note = f"Kalender nicht aktualisiert: {error}"
    session.commit()
    return note


def _calendar_many(request: Request, session: Session, termine: list[Appointment], by: str) -> str | None:
    """`_calendar_after` for several Termine: one update per Termin whose event changes."""
    updated, blocked, failed = 0, 0, []
    for t in termine:
        note = _calendar_after(request, session, t, by)
        if note and note.startswith("Kalender nicht aktualisiert"):
            failed.append(series.label(t))
        elif note == caldav.BLOCKED_NOTE:
            blocked += 1
        elif note:
            updated += 1
    parts = []
    if blocked:
        parts.append(f"Kalender: {blocked} als „Geplant“ eingetragen (ohne Einladungen).")
    if updated:
        parts.append(f"Kalender: {updated} Einträge aktualisiert.")
    if failed:
        parts.append(f"Kalender nicht aktualisiert für {', '.join(failed)} (erscheint als Hinweis).")
    return " ".join(parts) or None


def _enter_calendar(request: Request, session: Session, t: Appointment, by: str) -> str:
    calendar = caldav.get_calendar()
    if calendar is None:
        raise FormError("Es ist kein Kalender eingerichtet (CALDAV_URL).")
    try:
        return caldav.enter(session, calendar, t, public_base(request), by)
    except caldav.CalendarError as error:
        raise FormError(str(error)) from error


def _calendar_before_delete(request: Request, session: Session, t: Appointment, by: str) -> str:
    """A deleted Termin's events (WM-192): one with attendees is cancelled (they are told), the ones
    that invite nobody (blocker, mirrors) are deleted (`caldav.remove_events`)."""
    calendar = caldav.get_calendar()
    if calendar is None or not t.calendar_uid:
        return ""
    try:
        return caldav.remove_events(session, calendar, t, public_base(request), by) or ""
    except caldav.CalendarError as error:
        return f"Kalendereintrag nicht entfernt ({error}); er erscheint unter „Prüfen“."


@router.post("/planung/{course_id:int}/termine", response_class=HTMLResponse)
def add_termine(course_id: int, request: Request, body: FormBody):
    """ "Termine hinzufügen": weekly or every two weeks n times, or picked dates. The new Termine take
    the times and team of the Termin open on the page (`termin`)."""
    form = _form(body)
    termin_id = _int(workflow.one(form, "termin"))
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        template = _selected(course, termin_id)
        errors: list[str] = []
        dates = series.parse_dates(form, errors)
        try:
            if errors:
                raise FormError(errors)
            added = series.add(session, course, dates, template, _who(request))
        except FormError as error:
            session.rollback()
            course = _get_course(session, course_id)
            t = _selected(course, termin_id)
            extra = {"add_form": {k: form.get(k, []) for k in ("rhythmus", "erster", "anzahl", "datum")}}
            return _course_page(
                request, session, course, t, errors=error.messages, status_code=400, extra=extra
            )
        session.commit()
        message = f"{len(added)} Termine hinzugefügt." if len(added) > 1 else "Termin hinzugefügt."
        if len(added) < len(dates):
            message += f" {len(dates) - len(added)} Tage hatten schon einen Termin."
        note = _calendar_many(request, session, added, _who(request))  # their blockers (WM-136)
        return _back(added[0], " ".join(x for x in (message, note) if x))


def _bulk_message(done: str, result: series.Bulk) -> str:
    parts = [done] if result.done else []
    if result.deleted:
        parts.append(f"{len(result.deleted)} geplante Termine gelöscht.")
    if result.skipped:
        parts.append(
            "Nicht geändert: " + "; ".join(f"{series.label(t)} {why}" for t, why in result.skipped) + "."
        )
    return " ".join(parts) or "Nichts geändert."


@router.post("/planung/{course_id:int}/alle", response_class=HTMLResponse)
def bulk_action(course_id: int, request: Request, body: FormBody):
    """Bulk actions over the Termine of a course: `confirm` (alle bestätigen), `calendar` (alle in den
    Kalender eintragen), `cancel` (restliche absagen, with `reason`; `delete_planned` deletes the
    remaining Geplant ones). The calendar gets at most one write per Termin."""
    form = _form(body)
    action = workflow.one(form, "action")
    termin_id = _int(workflow.one(form, "termin"))
    by = _who(request)
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, termin_id)
        try:
            if action == "confirm":
                result = series.confirm_all(session, course, by)
                message = _bulk_message(f"{len(result.done)} Termine bestätigt.", result)
                changed = result.done
            elif action == "calendar":
                session.commit()
                message = _enter_all(request, session, course, by)
                return _back(t, message)
            elif action == "cancel":
                planned = [a for a in series.remaining(course, today()) if a.stage == GEPLANT]
                delete_planned = "delete_planned" in form
                if not workflow.one(form, "reason"):
                    raise FormError("Bitte einen Grund für die Absage angeben.")
                notes = (
                    [_calendar_before_delete(request, session, a, by) for a in planned]
                    if delete_planned
                    else []
                )
                result = series.cancel_remaining(
                    session, course, workflow.one(form, "reason"), by, today(), delete_planned
                )
                message = _bulk_message(f"{len(result.done)} Termine abgesagt.", result)
                message = " ".join([message, *(n for n in notes if n)])
                changed = result.done
            else:
                raise HTTPException(400, "Unbekannte Aktion")
        except FormError as error:
            return _refused(request, session, course_id, termin_id, error)
        session.commit()
        note = _calendar_many(request, session, changed, by)
        message = " ".join(x for x in (message, note) if x)
        if session.get(Course, course_id) is None:
            return RedirectResponse(f"/planung?hinweis={quote(message)}", status_code=303)
        keep = t if session.get(Appointment, t.id) is not None else None
        if keep is None:
            return RedirectResponse(f"/planung/{course_id}?hinweis={quote(message)}", status_code=303)
        return _back(keep, message)


def _enter_all(request: Request, session: Session, course: Course, by: str) -> str:
    """ "Alle in den Kalender eintragen": one event per Termin that can have one and has none yet."""
    calendar = caldav.get_calendar()
    if calendar is None:
        raise FormError("Es ist kein Kalender eingerichtet (CALDAV_URL).")
    entered, failed = 0, []
    for a in courses.in_order(course.appointments):
        if a.stage not in caldav.IN_CALENDAR or not (a.date and a.start_time and a.end_time):
            continue
        if a.calendar_uid and a.calendar_state not in ("missing", "pending"):
            continue  # pending: its blocker becomes the real event now (WM-136)
        try:
            caldav.enter(session, calendar, a, public_base(request), by)
            session.commit()  # each event that exists is linked at once
            entered += 1
        except caldav.CalendarError as error:
            session.rollback()
            failed.append(f"{series.label(a)}: {error}")
    parts = [f"{entered} Termine in den Kalender eingetragen."] if entered else []
    if failed:
        parts.append("Nicht eingetragen: " + "; ".join(failed) + ".")
    return " ".join(parts) or "Kein Termin zum Eintragen."


def calendar_context(request: Request, t: Appointment) -> dict:
    """The calendar box of the course page."""
    calendar = caldav.get_calendar()
    info = {
        "on": calendar is not None,
        "invitations": bool(calendar and calendar.organizer),
        "responses": caldav.responses(t) if t.id else [],
        "uninvited": [p.short_name for p in caldav.uninvited(t)] if t.id else [],
        "changes": None,
        "error": None,
        "has_date": t.date is not None,
        "has_times": bool(t.date and t.start_time and t.end_time),
        "stages": caldav.IN_CALENDAR,
        # Entered by the check within 15 minutes: a pending blocker (WM-136), or any Bestätigt
        # Termin from today on without an event (WM-167).
        "auto": bool(
            t.id
            and calendar
            and (
                t.calendar_state == "pending"
                or (not t.calendar_uid and t.stage == BESTAETIGT and t.date and t.date >= today())
            )
        ),
        # The public calendar (WM-110): only when it is set up and the context asks for it.
        "public": bool(calendar and caldav.get_public_calendar() and t.context and t.context.public_calendar),
        # The internal Oberlab calendar (WM-163): only when it is set up and the place asks for it.
        "makerspace": bool(
            calendar and caldav.get_makerspace_calendar() and t.place and t.place.makerspace_calendar
        ),
    }
    if calendar is not None and t.calendar_uid and t.calendar_state == CAL_OUTDATED:
        try:
            info["changes"] = caldav.preview(calendar, t, public_base(request))
        except caldav.CalendarError as error:
            info["error"] = str(error)
    return info


@router.post("/planung/{course_id:int}/akzeptieren", response_class=HTMLResponse)
def accept_hint(course_id: int, request: Request, body: FormBody):
    """Accept one warning of a Termin, with an optional reason (team members too; Alex, 2026-11-13;
    reason optional since WM-179)."""
    form = _form(body)
    termin_id = _int(workflow.one(form, "termin"))
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, termin_id)
        try:
            key = (form.get("schluessel") or [""])[0] or None
            reason = workflow.one(form, "grund")
            hints.accept(session, t.id, workflow.one(form, "regel"), reason, _who(request), key=key)
        except hints.HintError as error:
            return _refused(request, session, course_id, termin_id, FormError(str(error)))
        session.commit()
        return _back(t, "Hinweis akzeptiert.")


NEW_CONTACT = "kontakt_neu_"  # the fields of a new contact; saving the course form ignores them


def _contact_panel(request: Request, k: dict) -> HTMLResponse:
    """The Kontakt panel on its own, as htmx swaps it in."""
    context = {"contact": k, "csrf_token": security.csrf_token(request)}
    response = templates.TemplateResponse(request, "_kontakt.html", context)
    security.remember_csrf_token(request, response)
    return response


def _form_place(session: Session, course: Course, value: str | None) -> Place | None:
    """The Ort now in the course form (`place_id`, maybe not saved yet); without one the course's."""
    if value is None:
        return contacts.place_of(session, course)
    place_id = _int(value)
    return lists.resolve(session, session.get(Place, place_id)) if place_id else None


@router.get("/planung/{course_id:int}/kontakt", response_class=HTMLResponse)
def contact_panel(course_id: int, request: Request):
    """The Kontakt panel for the Ort now in the form (WM-169): after a new Ort the place's contacts,
    after a choice its card. Changes nothing."""
    params = request.query_params
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, _int(params.get("termin")))
        place = _form_place(session, course, params.get("place_id"))
        wanted = _int(params.get(workflow.CONTACT))
        ids = {c.id for c in contacts.for_place(session, place)}
        # The saved contact of another place stays selectable while the course's Ort is unchanged.
        if place is not None and place is contacts.place_of(session, course) and course.contact_id:
            ids.add(course.contact_id)
        selected = wanted if wanted in ids else None
        return _contact_panel(request, contact_context(session, course, t, place=place, selected=selected))


@router.post("/planung/{course_id:int}/kontakt/neu", response_class=HTMLResponse)
def add_course_contact(course_id: int, request: Request, body: FormBody):
    """Add a contact to the Ort now in the form (WM-169) and answer with the panel that has it
    selected; the course takes it with the next "Speichern". A refusal shows in the panel only, so
    it answers 200 for htmx to swap it in."""
    form = _form(body)
    by = _who(request)
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, _int(request.query_params.get("termin")))
        place = _form_place(session, course, form["place_id"][0] if "place_id" in form else None)
        entered = {name: workflow.one(form, NEW_CONTACT + name) for name, _ in contacts.FIELDS}
        values, errors = contacts.parse(entered)
        if place is None or errors:  # without an Ort the panel shows its hint instead of the fields
            k = contact_context(
                session,
                course,
                t,
                place=place,
                selected=_int(workflow.one(form, workflow.CONTACT)),
                values=entered,
                errors=errors,
                error="Bitte die markierten Angaben prüfen.",
            )
            return _contact_panel(request, k)
        contact = contacts.add(session, place, values, by)
        session.commit()
        message = "Angelegt und ausgewählt; mit „Speichern“ wird sie für den Kurs übernommen."
        return _contact_panel(
            request, contact_context(session, course, t, place=place, selected=contact.id, message=message)
        )


@router.post("/planung/{course_id:int}/kontakt", response_class=HTMLResponse)
def course_contact(course_id: int, request: Request, body: FormBody):
    """Save the Kontaktperson (`kontakt`, empty for none) where the course form is not shown
    (WM-141, WM-169). Works in every stage: the contact is planning data and never counted."""
    form = _form(body)
    termin_id = _int(workflow.one(form, "termin"))
    by = _who(request)
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, termin_id)
        contact_id = _int(workflow.one(form, workflow.CONTACT))
        contact = session.get(Contact, contact_id) if contact_id else None
        try:
            if contact_id and contact is None:
                raise contacts.ContactError("Die gewählte Kontaktperson gibt es nicht mehr.")
            changed = contacts.choose(session, course, contact, by)
        except contacts.ContactError as error:
            return _refused(request, session, course_id, termin_id, FormError(str(error)))
        session.commit()
        done = "Kontaktperson gewählt." if contact else "Kontaktperson entfernt."
        return _back(t, done if changed else "Nichts geändert.")


@router.post("/planung/{course_id:int}/korrektur", response_class=HTMLResponse)
def propose_correction(course_id: int, request: Request, body: FormBody):
    """Propose a correction of an Abgeschlossen Termin (WM-132); an admin decides in "Prüfen"."""
    form = _form(body)
    termin_id = _int(workflow.one(form, "termin"))
    with get_sessionmaker()() as session:
        course = _get_course(session, course_id)
        t = _selected(course, termin_id)
        try:
            corrections.propose(session, t, form, workflow.one(form, "grund"), _who(request))
        except FormError as error:
            return _refused(request, session, course_id, termin_id, error)
        session.commit()
        return _back(t, "Korrektur vorgeschlagen: sie gilt, sobald ein Admin sie bestätigt.")


def correction_context(session: Session, t: Appointment) -> dict:
    """The open corrections of a Termin and the choices of the correction form (Abgeschlossen)."""
    if not t.id or t.stage != ABGESCHLOSSEN:
        return {"on": False}
    course = t.course

    def options(kind, selected):
        return [(e.id, lists.label(e)) for e in lists.choices(session, kind, selected)]

    return {
        "on": True,
        "open": [(p, corrections.changes(p)) for p in corrections.open_for(session, [t.id])],
        "entries": [
            ("format", "Format", options(lists.FORMATS, t.format_id), t.format_id),
            ("context", "Kontext", options(lists.CONTEXTS, t.context_id), t.context_id),
            ("place", "Ort", options(lists.PLACES, t.place_id), t.place_id),
        ],
        "people": _pickable(session, t),
        "only_total": corrections.only_total(t),
        "shared": len(course.appointments) > 1,
        # Herkunft: shown when the context asks for it or the Termin has some; two empty rows for a
        # further municipality, so the form works without JS.
        "origins_on": workflow.asks_municipalities(t) or bool(t.origins),
        "origins": sorted(t.origins, key=lambda o: o.municipality),
        "free_rows": 2,
        "municipalities": _municipalities(session),
    }


@router.get("/api/planung/belegt")
def busy(request: Request) -> JSONResponse:
    """Who is already booked at that time: {person ID: Termin}."""
    params = request.query_params
    day = _date(params.get("date"))
    if day is None:
        return JSONResponse({})

    def time(name):
        try:
            return dt.time.fromisoformat(params.get(name) or "")
        except ValueError:
            return None

    with get_sessionmaker()() as session:
        found = workflow.busy_people(session, day, time("start"), time("end"), _int(params.get("exclude")))
    return JSONResponse({str(k): v for k, v in found.items()})
