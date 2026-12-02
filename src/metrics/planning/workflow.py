"""Planning on the new model (WM-110): saving a course and its Termin with Verlauf, stage changes,
availability and what is still missing. Ported from the prototype's `service.py` (WM-90).

The stage lives on the Termin (`Appointment.stage`). The shared fields (format, context, place,
class/age, note) are on the course; date, times, alternatives, team, equipment, participants,
Herkunft and `billed` on the Termin. A new Termin copies the equipment its format needs, and the
needs follow a new format while nobody changed them (`metrics.equipment`, WM-140). Every function
here takes the Termin it acts on, so they work per Termin of a series; adding Termine, "dieser und
alle folgenden" and the bulk actions are in `metrics.planning.series` (WM-111). Saving, cancelling
and deleting recompute the Terminnummer of the course (`courses.renumber`: by date, cancelled
Termine have none).

Rules (decisions of WM-90, `PLANUNG_REGELN.md`):
- Geplant enforces nothing (a day without times is fine) and allows alternative dates, each with
  its own start and end or the Termin's (WM-139), also on the same date at other times;
  "Bestätigen" asks which option it is and takes its date and times along.
- Bestätigt requires date, start, end, context, class/age and place, also on every later save.
- Teilnehmende and Herkunft can be entered in every stage (Alex, 2026-11-13, replacing the WM-90
  rule "only from Durchgeführt"); they are required for the final confirmation only, and no hint
  looks at them before Durchgeführt. Abrechnung from Durchgeführt on.
- "Final bestätigen" (`finalize`) goes through `courses.finally_confirm` (confirmed list entries,
  no blocking hint); open warnings must be ticked as checked, which the Verlauf records.
- Abgeschlossen is locked except `billed` and the course's workload values (`WORKLOAD`: they
  change no chart, only the Team page's estimate). Changes to it are proposed as corrections and
  applied when an admin confirms them (`metrics.planning.corrections`, WM-132).
- The course's shared fields stay editable on the page of every open Termin, also when other
  Termine of the course are Abgeschlossen (Alex, 2026-11-17, WM-135): a change of format, context,
  place or class/age applies to the Termine that are not Abgeschlossen or Abgesagt; those keep the
  values they had (`courses.keep_values`), so the counted figures do not move.
- The Kontaktperson of a course (WM-141) is a field of this form since WM-169 (`CONTACT`, empty for
  none), chosen among the contacts of the course's place (`metrics.contacts`); a new place drops a
  contact of the old one.
- Only Bestätigt Termine can be cancelled (with a reason); only Geplant ones deleted, which the
  Verlauf keeps (the summary of the deleted Termin). Nothing else is ever deleted.

Every change is a Verlauf row (`history`, tables `courses` and `appointments`) and refreshes the
stored hints (`hints.refresh`). The calendar is updated by the web layer after a save
(`metrics.planning.caldav`), so a calendar that is down never loses a change.
"""

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from metrics import absences, contacts, courses, equipment, hints, lists
from metrics.db import (
    ABGESAGT,
    ABGESCHLOSSEN,
    ACTIVE_STATUSES,
    BESTAETIGT,
    CAL_OUTDATED,
    DURCHGEFUEHRT,
    GEPLANT,
    AlternativeDate,
    Appointment,
    AppointmentOrigin,
    Contact,
    Context,
    Course,
    Format,
    HistoryEntry,
    Person,
    Place,
    StoredHint,
)
from metrics.ingest.records import TEACHERS, parse_class_age
from metrics.instance import clean_name

SYSTEM = "System (automatisch)"
CLASS_KINDS = {
    "klasse": "Schulklasse",
    "lehrkraefte": "Lehrkräfte",
    "alter": "Durchschnittsalter (Kinder)",
    "band": "Altersgruppe (Erwachsene)",
}
AT_SCHOOL = ("klasse", "lehrkraefte")  # the only kinds offered when the place is a school
AGE_BANDS = ["19 - 24 Jahre", "25 - 34 Jahre", "35 - 49 Jahre", "50 - 64 Jahre", "über 65 Jahre"]
OPEN_STAGES = (GEPLANT, BESTAETIGT, DURCHGEFUEHRT)  # "Alle offenen"

# What each stage of a Termin may change: everything from Geplant on, participants and Herkunft too
# (Alex, 2026-11-13: the numbers often come from the teachers in advance; they are required only for
# the final confirmation); Abrechnung from Durchgeführt; Abgeschlossen only `billed`.
COURSE = "course"  # format, context, place, class/age, note
TIMES = "times"  # date, start, end
ALTERNATIVES = "alternatives"
TEAM = "team"
EQUIPMENT = "equipment"  # what the Termin needs of the Material list (WM-140)
HELD = "held"  # participants, Herkunft
BILLED = "billed"
WORKLOAD = "workload"  # the course's own values of the workload estimate (WM-131), never locked
EDITABLE = {
    GEPLANT: {COURSE, TIMES, ALTERNATIVES, TEAM, EQUIPMENT, HELD, WORKLOAD},
    BESTAETIGT: {COURSE, TIMES, TEAM, EQUIPMENT, HELD, WORKLOAD},
    DURCHGEFUEHRT: {COURSE, TIMES, TEAM, EQUIPMENT, HELD, BILLED, WORKLOAD},
    ABGESCHLOSSEN: {BILLED, WORKLOAD},
    ABGESAGT: set(),
}

# The course's own values of the workload estimate (`metrics.planning.workload.values`): column,
# German label, and the value of `workload.Values` it overrides. Empty means inherited.
WORKLOAD_FIELDS = (
    ("lead_factor", "Kursleitung (× Kurszeit)", "lead_factor"),
    ("preparation_factor", "Vorbereitung (× Kurszeit)", "preparation_factor"),
    ("lead_overhead_hours", "Zuschlag Kursleitung (Std.)", "lead_overhead"),
    ("support_factor", "Unterstützung (× Kurszeit)", "support_factor"),
    ("support_overhead_hours", "Zuschlag Unterstützung (Std.)", "support_overhead"),
    ("travel_hours", "Fahrtzeit (Std.)", "travel"),
)

# German names of the fields in the Verlauf.
LABELS = {
    "format": "Format",
    "context": "Kontext",
    "place": "Ort",
    "class_age_text": "Klasse/Alter",
    "note": "Notiz",
    "target_group": "Zielgruppe",
    "number": "Terminnummer",
    "date": "Datum",
    "start_time": "Beginn",
    "end_time": "Ende",
    "duration_hours": "Dauer",
    "alternatives": "Alternativdaten",
    "lead": "Kursleitung",
    "support": "Unterstützung",
    "equipment": "Material",
    "participants_female": "TN weiblich",
    "participants_male": "TN männlich",
    "participants_diverse": "TN divers",
    "participants_unspecified": "TN keine Angabe",
    "participants_total": "TN gesamt",
    "origins": "Herkunft",
    "billed": "Abgerechnet",
    "stage": "Phase",
    "cancel_reason": "Absagegrund",
    "calendar_uid": "Kalender",
    "status": "Status",
    courses.KEPT_FIELD: "Angaben des Termins",
    courses.COURSE_FIELD: "Kurs",
    **{name: f"Arbeitszeit: {label}" for name, label, _ in WORKLOAD_FIELDS},
}
PARTICIPANT_FIELDS = (
    ("participants_female", "weiblich"),
    ("participants_male", "männlich"),
    ("participants_diverse", "divers"),
    ("participants_unspecified", "keine Angabe"),
)


class FormError(Exception):
    """Input or a step the rules do not allow; the messages are shown to the person (German)."""

    def __init__(self, messages: list[str] | str):
        self.messages = [messages] if isinstance(messages, str) else list(messages)
        super().__init__("; ".join(self.messages))


# --- Reading -------------------------------------------------------------------------------------


def title(t: Appointment) -> str:
    return hints.title(t)


def class_kind(course: Course) -> str | None:
    """Which Klasse/Alter kind the stored values are (for the form)."""
    if clean_name(course.class_age_text) == TEACHERS:
        return "lehrkraefte"
    if course.class_level is not None:
        return "klasse"
    if course.age is not None:
        return "alter"
    if course.age_band:
        return "band"
    return None


def editable(t: Appointment) -> set[str]:
    """What the Termin's stage allows to change. The course's shared fields (`COURSE`) are open on
    every open Termin; Abgeschlossen and Abgesagt Termine keep their values (WM-135)."""
    return set(EDITABLE[t.stage])


def participants_total(t: Appointment) -> int | None:
    counts = [getattr(t, name) for name, _ in PARTICIPANT_FIELDS]
    return sum(c or 0 for c in counts) if any(c is not None for c in counts) else None


def asks_municipalities(t: Appointment) -> bool:
    return bool(t.context and t.context.asks_municipalities)


# --- Snapshots for the Verlauf -------------------------------------------------------------------


def _show(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "ja" if value else "nein"
    if isinstance(value, dt.time):
        return value.strftime("%H:%M")
    if isinstance(value, dt.date):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, Decimal):
        # 1.50 from the database and 1.5 computed are the same duration.
        return f"{value.normalize():f}".replace(".", ",")
    return str(value)


def _entry(entry) -> str:
    return lists.label(entry) if entry is not None else ""


def course_snapshot(course: Course) -> dict[str, str]:
    return {
        "format": _entry(course.format),
        "context": _entry(course.context),
        "place": _entry(course.place),
        "class_age_text": _show(course.class_age_text),
        "note": _show(course.note),
        "target_group": _show(course.target_group),
        **{name: _show(getattr(course, name)) for name, _, _ in WORKLOAD_FIELDS},
    }


def termin_values(t: Appointment) -> dict[str, str]:
    """The Termin's effective course values (WM-135), for the Verlauf of a change to what it keeps."""
    return {
        "format": _entry(t.format),
        "context": _entry(t.context),
        "place": _entry(t.place),
        "class_age_text": _show(t.class_age_text),
        "target_group": _show(t.target_group),
    }


def kept_differences(t: Appointment) -> list[tuple[str, str, str]]:
    """(label, the Termin's value, the course's) where a Termin that keeps its values differs from
    its course, for the course page."""
    if not t.has_frozen_values:
        return []
    own, course = termin_values(t), course_snapshot(t.course)
    return [(LABELS[name], own[name], course[name]) for name in own if own[name] != course[name]]


def alternative_label(a: AlternativeDate, t: Appointment) -> str:
    """An alternative date as the Verlauf shows it: with its times when they differ from the Termin's."""
    if not a.own_times(t):
        return _show(a.date)
    return f"{_show(a.date)} {_show(a.start_time) or '?'}–{_show(a.end_time) or '?'}"


def appointment_snapshot(t: Appointment) -> dict[str, str]:
    return {
        "date": _show(t.date),
        "start_time": _show(t.start_time),
        "end_time": _show(t.end_time),
        "duration_hours": _show(t.duration_hours),
        "alternatives": ", ".join(alternative_label(a, t) for a in t.alternatives),
        "lead": _entry(t.lead),
        "support": ", ".join(sorted(p.short_name for p in t.support)),
        "equipment": equipment.text(t.equipment),
        **{name: _show(getattr(t, name)) for name, _ in PARTICIPANT_FIELDS},
        "origins": "; ".join(f"{o.municipality} {o.participants}" for o in t.origins),
        "billed": _show(t.billed),
    }


def _record(
    session: Session, table: str, row_id: int, before: dict, after: dict, by: str, reason: str | None = None
) -> list[str]:
    changed = []
    for name, new in after.items():
        old = before.get(name, "")
        if old != new:
            lists._log(session, table, row_id, name, old or None, new or None, by, reason)
            changed.append(name)
    return changed


def log(session: Session, t: Appointment, field: str | None, old, new, by: str, reason=None) -> None:
    lists._log(session, "appointments", t.id, field, old, new, by, reason)


# --- Parsing the form ----------------------------------------------------------------------------

Form = dict[str, list[str]]


def one(form: Form, name: str) -> str:
    return clean_name((form.get(name) or [""])[0])


def parse_date(value: str, label: str, errors: list) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        errors.append(f"{label}: kein gültiges Datum")
        return None


def _time(value: str, label: str, errors: list) -> dt.time | None:
    if not value:
        return None
    try:
        return dt.time.fromisoformat(value)
    except ValueError:
        errors.append(f"{label}: keine gültige Uhrzeit")
        return None


def _count(value: str, label: str, errors: list) -> int | None:
    if not value:
        return None
    try:
        number = int(value)
    except ValueError:
        errors.append(f"{label}: keine ganze Zahl")
        return None
    if number < 0:
        errors.append(f"{label}: darf nicht negativ sein")
        return None
    return number


def _pick(session: Session, model, value: str, label: str, errors: list, current=None):
    """A list entry chosen in a picker: an active one, or the one already set (whatever its status)."""
    if not value:
        return None
    if not lists.is_whole(value):
        errors.append(f"{label}: ungültige Auswahl")
        return current
    entry = session.get(model, int(value))
    if entry is None or (entry is not current and entry.status not in ACTIVE_STATUSES):
        errors.append(f"{label}: nicht (mehr) auswählbar")
        return current
    return entry


def _hours(value: str, label: str, errors: list) -> Decimal | None:
    """A number of hours or a factor, with a decimal comma or point; empty is None."""
    if not value:
        return None
    try:
        number = Decimal(value.replace(",", "."))
    except ArithmeticError:
        number = None
    if number is None or not number.is_finite():
        errors.append(f"{label}: keine Zahl")
        return None
    if not 0 <= number <= 100:
        errors.append(f"{label}: zwischen 0 und 100")
        return None
    return round(number, 2)


def _apply_workload(course: Course, form: Form, errors: list) -> None:
    """The course's own workload values; a field the form does not send stays as it is."""
    for name, label, _ in WORKLOAD_FIELDS:
        if name in form:
            setattr(course, name, _hours(one(form, name), label, errors))


def _class_age(form: Form, errors: list) -> str | None:
    kind = one(form, "class_kind")
    if kind == "klasse":
        level = _count(one(form, "class_level"), "Klassenstufe", errors)
        if level is not None and not 1 <= level <= 13:
            errors.append("Klassenstufe: zwischen 1 und 13")
        return f"Kl. {level}" if level else None
    if kind == "alter":
        age = _count(one(form, "child_age"), "Durchschnittsalter", errors)
        return f"{age} Jahre" if age else None
    if kind == "band":
        band = one(form, "age_band")
        return band if band in AGE_BANDS else None
    if kind == "lehrkraefte":
        return TEACHERS
    return None


def _apply_course(session: Session, course: Course, form: Form, errors: list) -> None:
    course.format = _pick(session, Format, one(form, "format_id"), "Format", errors, course.format)
    course.context = _pick(session, Context, one(form, "context_id"), "Kontext", errors, course.context)
    course.place = _pick(session, Place, one(form, "place_id"), "Ort", errors, course.place)
    if "class_kind" in form:
        text = _class_age(form, errors)
        parsed = parse_class_age(text)
        course.class_age_text = text
        course.class_level, course.age, course.age_band = parsed.class_level, parsed.age, parsed.age_band
    course.note = (form.get("note") or [""])[0].strip() or None
    course.target_group = lists.course_target_group(course)


def _duration(t: Appointment) -> Decimal | None:
    """Dauer is always end minus start: breaks are not recorded (decided 2026-11-11)."""
    if t.start_time and t.end_time:
        start = dt.datetime.combine(dt.date.min, t.start_time)
        hours = (dt.datetime.combine(dt.date.min, t.end_time) - start).total_seconds() / 3600
        return Decimal(str(round(hours, 2))) if hours > 0 else None
    # The Slack Lists recorded a duration without times: keep it until times are entered.
    return t.duration_hours if t.source in hints.WITHOUT_TIMES else None


def parse_origins(form: Form, errors: list) -> dict[str, int]:
    """Herkunft from the form: one number per municipality (rows without a name or number dropped,
    a municipality named twice added up)."""
    origins: dict[str, int] = {}
    for name, value in zip(form.get("origin_name", []), form.get("origin_count", []), strict=False):
        name = clean_name(name)
        n = _count(clean_name(value), f"Herkunft {name}", errors)
        if name and n:
            origins[name] = origins.get(name, 0) + n
    return origins


def parse_alternatives(
    form: Form,
    main: dt.date | None,
    errors: list,
    start: dt.time | None = None,
    end: dt.time | None = None,
) -> list[AlternativeDate]:
    """The alternative dates of the form (`alt_date` with `alt_start` and `alt_end` per row, WM-139):
    empty times mean the Termin's own (`start`, `end`); otherwise both, the end after the start. An
    alternative may be on the main date or share a date with another one if the times differ (Alex,
    2026-12-01). Dropped: a row without a date, the main date at the main times (the Termin itself)
    and the same date and times given twice (the first row counts)."""
    dates, starts, ends = (form.get(name, []) for name in ("alt_date", "alt_start", "alt_end"))
    found: dict[tuple, AlternativeDate] = {}
    for i, value in enumerate(dates):
        day = parse_date(clean_name(value), "Alternativdatum", errors)
        if day is None:
            continue
        label, before = f"Alternativdatum {_show(day)}", len(errors)
        own_start = _time(clean_name(starts[i] if i < len(starts) else ""), f"{label}, Beginn", errors)
        own_end = _time(clean_name(ends[i] if i < len(ends) else ""), f"{label}, Ende", errors)
        if len(errors) > before:
            pass  # an invalid time is its own error
        elif bool(own_start) != bool(own_end):
            errors.append(f"{label}: Beginn und Ende angeben oder beide leer lassen")
        elif own_start and own_end and own_end <= own_start:
            errors.append(f"{label}, Ende: muss nach dem Beginn liegen")
        own = bool(own_start or own_end)
        slot = (day, own_start, own_end) if own else (day, start, end)
        if slot == (main, start, end) or slot in found:
            continue
        found[slot] = AlternativeDate(date=day, start_time=own_start, end_time=own_end)
    return [found[k] for k in sorted(found, key=lambda k: (k[0], k[1] or dt.time.min, k[2] or dt.time.min))]


def _keep_ids(current: list[AlternativeDate], parsed: list[AlternativeDate]) -> list[AlternativeDate]:
    """The parsed alternatives, reusing the Termin's rows so an alternative keeps its id (the
    "An welchem Tag?" choice and its calendar blocker refer to it): first a row with the same date
    and times, then one with the same date, which takes the new times."""
    free = list(current)
    result: list[AlternativeDate | None] = [None] * len(parsed)
    for same_times in (True, False):
        for i, new in enumerate(parsed):
            if result[i] is not None:
                continue
            for old in free:
                if old.date == new.date and (
                    not same_times or (old.start_time, old.end_time) == (new.start_time, new.end_time)
                ):
                    old.start_time, old.end_time = new.start_time, new.end_time
                    result[i] = old
                    free.remove(old)
                    break
    return [kept or new for kept, new in zip(result, parsed, strict=True)]


def _apply_appointment(session: Session, t: Appointment, form: Form, allowed: set, errors: list) -> None:
    if TIMES in allowed:
        t.date = parse_date(one(form, "date"), "Datum", errors)
        t.start_time = _time(one(form, "start_time"), "Beginn", errors)
        t.end_time = _time(one(form, "end_time"), "Ende", errors)
        t.duration_hours = _duration(t)
    if ALTERNATIVES in allowed:
        parsed = parse_alternatives(form, t.date, errors, t.start_time, t.end_time)
        t.alternatives = _keep_ids(t.alternatives, parsed)
    if TEAM in allowed:
        lead = _pick(session, Person, one(form, "lead"), "Kursleitung", errors, t.lead)
        t.lead = lead
        support: list[Person] = []
        current = {str(p.id): p for p in t.support}
        for value in dict.fromkeys(clean_name(v) for v in form.get("support", [])):
            person = _pick(session, Person, value, "Unterstützung", errors, current.get(value))
            if person is not None and person is not lead and person not in support:
                support.append(person)
        t.support = support
    if EQUIPMENT in allowed and "material" in form:  # forms without the fields leave it alone
        current = equipment.needs_of(t.equipment)
        needs = equipment.parse(session, form, current, errors)
        if needs != current:
            equipment.set_needs(session, t, needs)
    if HELD in allowed:
        for name, label in PARTICIPANT_FIELDS:
            if name in form:  # the phone form (WM-133) leaves out counts that are already entered
                setattr(t, name, _count(one(form, name), f"TN {label}", errors))
        t.participants_total = participants_total(t)
        if "origin_name" in form:
            origins = parse_origins(form, errors)
            existing = {o.municipality: o for o in t.origins}
            for m, n in origins.items():
                if m in existing:
                    existing[m].participants = n
            t.origins = [
                existing.get(m) or AppointmentOrigin(municipality=m, participants=n)
                for m, n in sorted(origins.items())
            ]
    if BILLED in allowed:
        t.billed = "billed" in form


def _required_for_stage(t: Appointment) -> None:
    if t.stage in (BESTAETIGT, DURCHGEFUEHRT) and (gaps := hints.missing(t, hints.CONFIRM_FIELDS)):
        raise FormError(f"Ab „Bestätigt“ sind Pflicht: {', '.join(gaps)}")


# --- Creating and saving -------------------------------------------------------------------------


def create(session: Session, form: Form, by: str, created_by: Person | None = None) -> Appointment:
    """A new course with one Termin in Geplant, from the course form; `created_by` is the person of
    the login (WM-138), never a form field."""
    errors: list[str] = []
    course = courses.create_course(session, by=by, created_by=created_by)
    _apply_course(session, course, form, errors)
    _apply_workload(course, form, errors)
    t = courses.add_appointment(session, course, by=by, date=None, stage=GEPLANT)
    equipment.copy_needs(session, t, course.format)
    _apply_appointment(session, t, form, EDITABLE[GEPLANT], errors)
    if errors:
        raise FormError(errors)
    session.flush()
    _record(session, "courses", course.id, {}, course_snapshot(course), by)
    _record(session, "appointments", t.id, {}, appointment_snapshot(t), by)
    hints.refresh(session, [t.id])
    return t


def save(session: Session, t: Appointment, form: Form, by: str, only: set[str] | None = None) -> list[str]:
    """Copy what the Termin's stage allows from the form; returns the names of the changed fields.
    `only` limits it to some parts (the phone form after the course saves `HELD` alone, WM-133)."""
    allowed = editable(t) if only is None else editable(t) & only
    if not allowed:
        raise FormError(f"Ein Termin in „{t.stage}“ kann nicht mehr geändert werden.")
    course = t.course
    before_course, before = course_snapshot(course), appointment_snapshot(t)
    before_values = courses.course_values(course)
    before_contact = course.contact_id
    old_format = course.format
    old_team = hints.team_of([t])  # someone taken off may lose a capacity hint elsewhere
    errors: list[str] = []
    if COURSE in allowed:
        _apply_course(session, course, form, errors)
    if WORKLOAD in allowed:
        _apply_workload(course, form, errors)
    _apply_appointment(session, t, form, allowed, errors)
    if errors:
        raise FormError(errors)
    _required_for_stage(t)
    courses.keep_values(session, course, before_values, by)
    changed = _record(session, "courses", course.id, before_course, course_snapshot(course), by)
    changed += _record(session, "appointments", t.id, before, appointment_snapshot(t), by)
    if "place" in changed:
        contacts.drop_if_elsewhere(session, course, by)
    if only is None and CONTACT in form:
        _apply_contact(session, course, form, before_contact, by)
    if course.format is not old_format:
        _follow_format(session, course, old_format, by)
    courses.renumber(session, course, by)
    hints.refresh(session, [a.id for a in course.appointments], extra_people=old_team)
    return changed


CONTACT = "kontakt"  # the Kontaktperson field of the course form (WM-169): a contact ID or empty


def _apply_contact(session: Session, course: Course, form: Form, before: int | None, by: str) -> None:
    """The Kontaktperson chosen in the course form; empty removes it. An unchanged choice changes
    nothing, so a contact the new place no longer fits stays dropped (`contacts.drop_if_elsewhere`).
    The Verlauf records the choice (`contacts.choose`), never the contact's values."""
    raw = one(form, CONTACT)
    wanted = int(raw) if raw.isdigit() else None
    if raw and wanted is None:
        raise FormError("Unbekannte Kontaktperson.")
    if wanted == before:
        return
    contact = session.get(Contact, wanted) if wanted is not None else None
    if wanted is not None and contact is None:
        raise FormError("Die gewählte Kontaktperson gibt es nicht mehr.")
    try:
        contacts.choose(session, course, contact, by)
    except contacts.ContactError as error:
        raise FormError(str(error)) from error


def _follow_format(session: Session, course: Course, old: Format | None, by: str) -> None:
    """The Termine in planning whose equipment was still the old format's take the new format's."""
    planning = [a for a in course.appointments if EQUIPMENT in EDITABLE[a.stage]]
    before = {a.id: equipment.text(a.equipment) for a in planning}
    for a in equipment.follow_format(session, planning, old, course.format):
        lists._log(
            session,
            "appointments",
            a.id,
            "equipment",
            before[a.id] or None,
            equipment.text(a.equipment) or None,
            by,
            "vom neuen Format übernommen",
        )


def set_billed(session: Session, t: Appointment, billed: bool, by: str) -> None:
    """Abgerechnet: the one field that stays editable when a Termin is Abgeschlossen."""
    if BILLED not in EDITABLE[t.stage]:
        raise FormError("Abgerechnet gibt es erst ab „Durchgeführt“.")
    if t.billed != billed:
        log(session, t, "billed", _show(t.billed), _show(billed), by)
        t.billed = billed


# --- Stage changes -------------------------------------------------------------------------------


def _move(session: Session, t: Appointment, stage: str, by: str, reason: str | None = None) -> None:
    log(session, t, "stage", t.stage, stage, by, reason)
    t.stage = stage
    session.flush()
    hints.refresh(session, [t.id])


MAIN_CHOICE = "main"  # the "An welchem Tag?" value of the Termin's own date and times


def choice_value(a: AlternativeDate) -> str:
    """The "An welchem Tag?" value of an alternative: its id (several may share a date)."""
    return f"alt-{a.id}"


def main_label(t: Appointment) -> str:
    """The Termin's own date as the Verlauf shows it among its alternatives: with its times when an
    alternative is on the same date."""
    if any(a.date == t.date for a in t.alternatives) and (t.start_time or t.end_time):
        return f"{_show(t.date)} {_show(t.start_time) or '?'}–{_show(t.end_time) or '?'}"
    return _show(t.date)


def confirm(session: Session, t: Appointment, chosen: dt.date | str | None, by: str) -> None:
    """Geplant -> Bestätigt; with alternatives, `chosen` says which option it is: `MAIN_CHOICE`, an
    alternative's `choice_value`, or a date that only one option has. A chosen alternative brings
    its date and its own times along (WM-139)."""
    if t.stage != GEPLANT:
        raise FormError("Nur geplante Termine können bestätigt werden.")
    if t.alternatives:
        session.flush()  # alternatives just saved need their ids
        options: dict[str, AlternativeDate | None] = {MAIN_CHOICE: None} if t.date else {}
        options |= {choice_value(a): a for a in t.alternatives}
        if chosen is None or chosen == "":
            chosen = MAIN_CHOICE
        elif isinstance(chosen, dt.date):
            on_day = [k for k, a in options.items() if (a.date if a else t.date) == chosen]
            chosen = on_day[0] if len(on_day) == 1 else None
        if chosen not in options:
            raise FormError("Bitte das Datum wählen, an dem der Termin stattfindet.")

        def order(key: str) -> tuple:
            day, start, end = options[key].slot(t) if options[key] else (t.date, t.start_time, t.end_time)
            return day, start or dt.time.min, end or dt.time.min

        labels = {MAIN_CHOICE: main_label(t)} | {
            choice_value(a): alternative_label(a, t) for a in t.alternatives
        }
        dropped = ", ".join(labels[k] for k in sorted(options, key=order) if k != chosen)
        if (picked := options[chosen]) is not None:
            before = appointment_snapshot(t)
            t.date = picked.date
            t.start_time, t.end_time = picked.times(t)
            t.duration_hours = _duration(t)
            after = appointment_snapshot(t)
            fields = ("date", "start_time", "end_time", "duration_hours")
            _record(
                session,
                "appointments",
                t.id,
                {k: before[k] for k in fields},
                {k: after[k] for k in fields},
                by,
            )
        log(session, t, "alternatives", dropped, None, by, "Alternativdaten verworfen")
        t.alternatives = []
    if gaps := hints.missing(t, hints.CONFIRM_FIELDS):
        raise FormError(f"Zum Bestätigen fehlt: {', '.join(gaps)}")
    _move(session, t, BESTAETIGT, by)


def back_to_planned(session: Session, t: Appointment, by: str) -> None:
    if t.stage != BESTAETIGT:
        raise FormError("Nur bestätigte Termine können zurück auf „Geplant“.")
    if t.calendar_uid:
        t.calendar_state = CAL_OUTDATED  # Geplant has no event: `caldav.withdraw` cancels it
    _move(session, t, GEPLANT, by)


def mark_done(session: Session, t: Appointment, by: str) -> None:
    if t.stage not in (GEPLANT, BESTAETIGT):
        raise FormError("Dieser Termin kann nicht als durchgeführt markiert werden.")
    _move(session, t, DURCHGEFUEHRT, by)


def back_to_confirmed(session: Session, t: Appointment, by: str, today: dt.date) -> None:
    if t.stage != DURCHGEFUEHRT or not t.date or t.date < today:
        raise FormError("Zurück auf „Bestätigt“ geht nur, solange das Datum nicht vorbei ist.")
    _move(session, t, BESTAETIGT, by)


def cancel(session: Session, t: Appointment, reason: str, by: str) -> None:
    """Bestätigt -> Abgesagt, with a reason; planned Termine are deleted instead."""
    if t.stage != BESTAETIGT:
        raise FormError("Nur bestätigte Termine können abgesagt werden; geplante werden gelöscht.")
    reason = clean_name(reason)
    if not reason:
        raise FormError("Bitte einen Grund für die Absage angeben.")
    t.cancel_reason = reason
    log(session, t, "cancel_reason", None, reason, by)
    _move(session, t, ABGESAGT, by, reason)
    if courses.renumber(session, t.course, by):
        hints.refresh(session, [a.id for a in t.course.appointments])


def summary(t: Appointment) -> str:
    """One line that describes a Termin, kept in the Verlauf when it is deleted."""
    parts = [
        title(t),
        _show(t.date) or "ohne Datum",
        f"{_show(t.start_time)}–{_show(t.end_time)}" if t.start_time else "",
        t.place.name if t.place else "ohne Ort",
        f"Kontext {t.context.name}" if t.context else "",
        f"Leitung {t.lead.short_name}" if t.lead else "",
        f"Unterstützung {', '.join(p.short_name for p in t.support)}" if t.support else "",
        f"Kalender {t.calendar_uid}" if t.calendar_uid else "",
    ]
    return ", ".join(p for p in parts if p)


def delete(session: Session, t: Appointment, by: str, really: bool) -> int:
    """Delete a Geplant Termin (and its course when it was the last Termin), after an extra
    confirmation. The Verlauf keeps what it was. Returns the course ID."""
    if t.stage != GEPLANT:
        raise FormError("Nur geplante Termine können gelöscht werden.")
    if not really:
        raise FormError("Bitte das Löschen bestätigen.")
    course = t.course
    log(session, t, None, summary(t), None, by, "Termin gelöscht")
    others = [a.id for a in course.appointments if a.id != t.id]
    team = hints.team_of([t])
    neighbours = (
        session.scalars(
            select(Appointment.id).where(Appointment.date == t.date, Appointment.id != t.id)
        ).all()
        if t.date
        else []
    )
    session.delete(t)
    session.flush()
    session.expire(course, ["appointments"])
    if not others:
        lists._log(session, "courses", course.id, None, title_of_course(course), None, by, "Kurs gelöscht")
        session.delete(course)
        session.flush()
    else:
        courses.renumber(session, course, by)
    hints.refresh(session, [*others, *neighbours], extra_people=team)
    return course.id


def title_of_course(course: Course) -> str:
    if course.format and course.format.name:
        return course.format.name
    return course.context.name if course.context else f"Kurs {course.id}"


def open_warnings(session: Session, t: Appointment, today: dt.date | None = None) -> list[hints.Found]:
    """The hints of a Termin that do not block but are not accepted either."""
    return [
        f for f in hints.compute(session, [t], today) if not f.blocking and not hints.is_accepted(session, f)
    ]


def finalize(session: Session, t: Appointment, by: str, checked: bool, today: dt.date | None = None) -> None:
    """Durchgeführt -> Abgeschlossen: what the charts count. Open warnings must be ticked as checked."""
    if t.stage != DURCHGEFUEHRT:
        raise FormError("Nur durchgeführte Termine können final bestätigt werden.")
    session.flush()
    pending = lists.pending_entries(t)
    blocking = hints.open_blocking(session, t, today)
    if pending or blocking:
        raise FormError([p.text for p in pending] + [h.text for h in blocking])
    warnings = open_warnings(session, t, today)
    if warnings and not checked:
        raise FormError("Bitte die Hinweise prüfen und „Hinweise geprüft“ ankreuzen.")
    if warnings:
        log(session, t, None, None, "; ".join(w.text for w in warnings), by, "Hinweise geprüft")
    try:
        courses.finally_confirm(session, t, by, today)
    except courses.NotReady as error:  # pragma: no cover - checked just above
        raise FormError([p.text for p in error.pending] + [h.text for h in error.blocking]) from error


# --- Availability --------------------------------------------------------------------------------


def busy_people(
    session: Session,
    day: dt.date,
    start: dt.time | None,
    end: dt.time | None,
    exclude: int | None = None,
) -> dict[int, str]:
    """person ID -> the Termin that keeps them busy at that time (for the team pickers).

    Termine in planning on that day (Geplant, Bestätigt, Durchgeführt); with times on both sides only
    the overlapping ones count, without a time every Termin of the day does. A person away that day
    in Kimai (WM-142) is "abwesend (Kimai)", whatever else is planned; never the kind of absence,
    but a public holiday says "Feiertag (Kimai)" (WM-183).
    """
    busy: dict[int, str] = {
        pid: f"{absences.public(days[day])} (Kimai)"
        for pid, days in absences.by_person(session, day, day).items()
    }
    stmt = (
        select(Appointment)
        .where(Appointment.date == day, Appointment.stage.in_(OPEN_STAGES), ~Appointment.excluded)
        .order_by(Appointment.start_time.nulls_last(), Appointment.id)
    )
    for other in session.scalars(stmt):
        if other.id == exclude:
            continue
        if start and end and other.start_time and other.end_time:
            if not (start < other.end_time and other.start_time < end):
                continue
        label = title(other)
        if other.start_time:
            label += f" ({other.start_time:%H:%M}" + (f"–{other.end_time:%H:%M})" if other.end_time else ")")
        for person in ([other.lead] if other.lead else []) + list(other.support):
            busy.setdefault(person.id, label)
    return busy


# --- What is still missing -----------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    """One line of "Was fehlt noch": done or not, and how severe an open item is."""

    done: bool
    text: str
    level: str | None = None  # hint level of an open item (Kritisch, Wichtig, Info)
    href: str | None = None


def what_is_missing(t: Appointment, stored: list, accepted: set[int]) -> list[Check]:
    """The checklist of a Termin: required fields of its next step, list entries, open hints.
    `stored`: its stored hints; `accepted`: the IDs of those that are accepted."""
    if t.stage in (ABGESAGT, ABGESCHLOSSEN):
        return []
    checks = []
    absent = set(hints.missing(t, hints.FINAL_FIELDS))
    groups = [
        ("Datum, Beginn, Ende", ["Datum", "Beginn", "Ende"]),
        ("Kontext, Ort, Klasse/Alter", ["Kontext", "Ort", "Klasse/Alter"]),
        ("Format (Kursname und Kategorie)", ["Kursname", "Kurskategorie"]),
        ("Kursleitung", ["Kursleitung"]),
    ]
    if t.stage == DURCHGEFUEHRT:
        groups.append(("Teilnehmende (weiblich, männlich)", ["TN weiblich", "TN männlich"]))
        if asks_municipalities(t):
            groups.append(("Herkunft der Teilnehmenden", ["Herkunft"]))
    needed_now = set(hints.CONFIRM_FIELDS) if t.stage in (BESTAETIGT, DURCHGEFUEHRT) else set()
    for text, labels in groups:
        gaps = [label for label in labels if label in absent]
        level = (
            hints.KRITISCH
            if t.stage == DURCHGEFUEHRT
            else (hints.WICHTIG if needed_now & set(gaps) else None)
        )
        checks.append(
            Check(
                not gaps,
                text + (f": fehlt {', '.join(gaps)}" if gaps and len(labels) > 1 else ""),
                None if not gaps else level,
            )
        )
    for pending in lists.pending_entries(t):
        checks.append(
            Check(False, pending.text, hints.INFO, f"/stammdaten/{pending.kind.slug}?id={pending.entry.id}")
        )
    seen = {p.text for p in lists.pending_entries(t)}
    for h in stored:
        if h.rule in ("pflicht-bestaetigt", "pflicht-abschluss", "eintrag-wartet") or h.text in seen:
            continue  # already a line above
        if h.id in accepted and not h.blocking:
            continue
        href = None
        if h.other_appointment_id:
            href = f"/planung/termin/{h.other_appointment_id}"
        checks.append(Check(False, h.text, h.level, href))
    if t.stage == GEPLANT:
        checks.append(Check(False, "Noch nicht bestätigt", None))
    return checks


# --- Verlauf -------------------------------------------------------------------------------------


def history(session: Session, course: Course) -> list[HistoryEntry]:
    """The Verlauf of a course and its Termine, newest first."""
    ids = [t.id for t in course.appointments]
    stmt = select(HistoryEntry).where(
        ((HistoryEntry.table_name == "courses") & (HistoryEntry.row_id == course.id))
        | ((HistoryEntry.table_name == "appointments") & HistoryEntry.row_id.in_(ids or [-1]))
    )
    return list(session.scalars(stmt.order_by(HistoryEntry.changed_at.desc(), HistoryEntry.id.desc())))


def sidebar_counts(session: Session) -> dict[str, int]:
    """Termine in planning with an open Kritisch or Wichtig hint, for the "Kurse" entry."""
    rows = session.execute(
        select(StoredHint.appointment_id, func.min(StoredHint.level))
        .join(Appointment, Appointment.id == StoredHint.appointment_id)
        .where(Appointment.stage.in_(OPEN_STAGES), StoredHint.blocking | ~hints._is_accepted())
        .where(StoredHint.level.in_((hints.KRITISCH, hints.WICHTIG)))
        .group_by(StoredHint.appointment_id)
    ).all()
    # "Kritisch" < "Wichtig" alphabetically: the minimum is the most severe level.
    levels = [level for _, level in rows]
    return {"courses_high": levels.count(hints.KRITISCH), "courses_medium": levels.count(hints.WICHTIG)}
