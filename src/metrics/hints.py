"""Hints on Termine: the planning rules and the data-quality checks (WM-113, PROPOSAL.md 4.9).

Every rule is a plain function registered with `@rule`: an ID, a level (Kritisch, Wichtig, Info),
a German title, the stages it applies to and whether it blocks the final confirmation. It gets one
Termin and the `Facts` of the run (today, the other Termine on the same day, the confirmed list
names) and returns the German texts of its findings (or `Finding`s naming another Termin), nothing
when all is well. The rules and their cases are listed in `PLANUNG_REGELN.md`.

Adding a rule (see "abwesend" of WM-142, "material-knapp" of WM-140, "ueber-kapazitaet" of WM-131):

    @rule("abwesend", KRITISCH, "Person laut Kimai abwesend", stages=PLANNED)
    def person_absent(t: Appointment, facts: Facts):
        ...  # return [] or ["Mia ist am 17.11.2026 abwesend (Kimai)"]

plus one test in `tests/test_hints.py`. If the rule needs more than the Termin and its same-day
neighbours, add the data to `Facts` (loaded once per run in `facts_for`). Nothing else changes:
the queue, the filters, the counts and the final confirmation read `RULES`.

Levels and stages:
- A blocking rule keeps a Termin from "Final bestätigen" (`courses.finally_confirm`); its hint
  cannot be accepted. Any other hint can be accepted with a reason (`accept`, by team members on
  the course page and admins on "Prüfen"): it then no longer counts but stays visible as accepted.
  A decision covers the one finding it was taken on (`finding_key`: the other Termin of a
  conflict, else the text), so a new finding of the same rule on the Termin is open again.
- Abgesagt Termine get no hints, and neither do excluded ones (WM-182, `Appointment.excluded`): their
  stored hints go with the next `refresh` (`lists.set_excluded` refreshes them at once), and they are
  nobody's same-day neighbour. Abgeschlossen Termine (the legacy data and finally confirmed
  ones) are locked and already counted: only the value checks apply to them, never the
  required-field, planning or list rules, and every finding there is Info and never blocking: a
  data-quality note to fix through a correction (WM-132) or to accept.

Stored, not computed per request: the findings are written to `hints` (`refresh`), so the sidebar
counts, the "Prüfen" queue and later Mein Bereich are plain queries instead of running every rule
over every Termin on each page. `refresh(session, ids)` recomputes the given Termine and their
same-day neighbours after a change (WM-110 calls it after saving); the scheduler job `hints`
recomputes everything nightly, since some rules depend on the date ("Geplant, Datum vorbei",
"Geplant, Termin bald").
"""

import datetime as dt
import difflib
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.orm import Session, selectinload

from metrics import absences, lists
from metrics.config import get_settings
from metrics.db import (
    ABGESAGT,
    ABGESCHLOSSEN,
    BESTAETIGT,
    CAL_MISSING,
    CAL_OUTDATED,
    CONFIRMED,
    DURCHGEFUEHRT,
    GEPLANT,
    PROPOSED,
    AlternativeDate,
    Appointment,
    AppointmentEquipment,
    Course,
    HintDecision,
    StoredHint,
    appointment_support,
)
from metrics.ingest.records import ADULT_MIN_AGE, TEACHERS, parse_class_age
from metrics.instance import clean_name

LOCAL = ZoneInfo("Europe/Berlin")

KRITISCH = "Kritisch"
WICHTIG = "Wichtig"
INFO = "Info"
LEVELS = (KRITISCH, WICHTIG, INFO)
# Accepting a hint of these levels needs a reason; for Info it is optional (WM-180).
REASON_REQUIRED = (KRITISCH, WICHTIG)
# The `hint_badge` macro's names for the levels.
BADGE = {KRITISCH: "high", WICHTIG: "medium", INFO: "low"}

ACCEPTED = "akzeptiert"  # hint_decisions.decision

# Stage sets for `@rule(stages=...)`. Abgesagt never gets hints.
PLANNED = (GEPLANT, BESTAETIGT)
ACTIVE = (GEPLANT, BESTAETIGT, DURCHGEFUEHRT)  # not yet finally confirmed
HELD = (DURCHGEFUEHRT, ABGESCHLOSSEN)
ALL = (GEPLANT, BESTAETIGT, DURCHGEFUEHRT, ABGESCHLOSSEN)

# Sources whose records never had start and end times (only a duration): the Slack Lists.
WITHOUT_TIMES = ("slack",)
# Sources reviewed for duplicates before they were frozen (WM-10, WM-12).
REVIEWED = ("baseline",)

MIN_HOURS, MAX_HOURS = Decimal("0.25"), Decimal("12")
MANY_PARTICIPANTS = 50  # more is allowed, but worth a look (the legacy data's maximum is below 40)


def today() -> dt.date:
    return dt.datetime.now(LOCAL).date()


@dataclass(frozen=True)
class Finding:
    """What a rule found; `other_id` names the other Termin of a conflict or duplicate.

    `key` overrides the `finding_key` when the shown text is not a stable name for the finding
    (it names Termine by their Terminnummer, which can change): see "material-knapp".
    """

    text: str
    other_id: int | None = None
    key: str | None = None


@dataclass(frozen=True)
class Rule:
    id: str
    level: str
    title: str  # short German name for filters and docs
    stages: tuple[str, ...]
    blocking: bool
    check: Callable[["Appointment", "Facts"], Iterable["Finding | str"]]


RULES: dict[str, Rule] = {}


def rule(rule_id: str, level: str, title: str, *, stages: tuple[str, ...], blocking: bool = False):
    """Register a rule function (see the module docstring)."""
    if level not in LEVELS:
        raise ValueError(level)

    def register(check):
        if rule_id in RULES:
            raise ValueError(f"rule {rule_id} registered twice")
        RULES[rule_id] = Rule(rule_id, level, title, stages, blocking, check)
        return check

    return register


@dataclass
class Facts:
    """What the rules may look at besides the Termin itself, loaded once per run."""

    today: dt.date
    same_day: dict[dt.date, list[Appointment]] = field(default_factory=dict)  # not Abgesagt
    confirmed_names: dict[str, set[str]] = field(default_factory=dict)  # list slug -> names
    calendar: bool = False  # a course calendar is configured (CALDAV_URL)
    # course ID -> (Terminnummer, Termin ID, date) of its numbered Termine that are not Abgesagt
    numbers: dict[int, list[tuple[int, int, dt.date | None]]] = field(default_factory=dict)
    # (person ID, Monday) -> estimated working hours that week (`metrics.planning.workload`), for
    # the people of the Termine evaluated
    week_hours: dict[tuple[int, dt.date], Decimal] = field(default_factory=dict)
    # person ID -> day -> absence from Kimai (`metrics.absences`, WM-142), for the people and days
    # of the Termine evaluated
    absent: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Found:
    """One hint of a computed run: the rule's finding with its effective level."""

    appointment_id: int
    rule: str
    level: str
    blocking: bool
    text: str
    other_id: int | None = None
    fixed_key: str | None = None  # `Finding.key`

    @property
    def key(self) -> str:
        return self.fixed_key or finding_key(self.text, self.other_id)


def finding_key(text: str, other_id: int | None) -> str:
    """What an accepted warning is tied to: the other Termin of a conflict, else the finding's text.

    A decision covers only the finding it was taken on (Alex, 2026-11-13): when the same rule later
    finds something else on the Termin (another Termin, another missing value), it is open again.
    """
    return f"termin:{other_id}" if other_id is not None else text


# --- Small readers --------------------------------------------------------------------------


def duration(t: Appointment) -> Decimal | None:
    """Dauer: Ende minus Beginn when both are set, else the recorded duration."""
    if t.start_time and t.end_time:
        start = dt.datetime.combine(dt.date.min, t.start_time)
        end = dt.datetime.combine(dt.date.min, t.end_time)
        return Decimal((end - start).total_seconds()) / 3600
    return t.duration_hours


def participants(t: Appointment) -> int | None:
    """Teilnehmende: the sum of the counts that are entered, else the recorded total."""
    counts = [
        t.participants_female,
        t.participants_male,
        t.participants_diverse,
        t.participants_unspecified,
    ]
    if any(c is not None for c in counts):
        return sum(c or 0 for c in counts)
    return t.participants_total


def _has_class_age(t: Appointment) -> bool:
    return bool(clean_name(t.class_age_text) or t.class_level is not None or t.age is not None or t.age_band)


def _team(t: Appointment) -> dict[int, str]:
    people = ([t.lead] if t.lead else []) + list(t.support)
    return {p.id: p.short_name for p in people}


def _title(t: Appointment, *, by_id: bool = False) -> str:
    """The course name for a hint text; `by_id`: the fallback of the older keys ("Termin <ID>")."""
    if t.format and t.format.name:
        return t.format.name
    if t.context:
        return t.context.name
    return f"Termin {t.id}" if by_id else "Kurs ohne Namen"


def _named(t: Appointment) -> str:
    """Another Termin as people know it: the course name and its Terminnummer, never the ID."""
    return f"„{_title(t)}“" + (f" (Termin {t.number})" if t.number is not None else "")


# --- Required fields (PLANUNG_REGELN.md, "Pflichtfelder je Phase") --------------------------

CONFIRM_FIELDS: dict[str, Callable[[Appointment], bool]] = {
    "Datum": lambda t: t.date is not None,
    "Beginn": lambda t: t.start_time is not None,
    "Ende": lambda t: t.end_time is not None,
    "Kontext": lambda t: t.context is not None,
    "Klasse/Alter": lambda t: _has_class_age(t),
    "Ort": lambda t: t.place is not None,
}
FINAL_FIELDS: dict[str, Callable[[Appointment], bool]] = {
    **CONFIRM_FIELDS,
    "Kursname": lambda t: bool(t.format and t.format.name),
    "Kurskategorie": lambda t: bool(t.format and t.format.category),
    "Dauer": lambda t: duration(t) is not None,
    "Terminnummer": lambda t: t.number is not None,
    "TN weiblich": lambda t: t.participants_female is not None,
    "TN männlich": lambda t: t.participants_male is not None,
    "Kursleitung": lambda t: t.lead is not None,
    "Herkunft": lambda t: not (t.context and t.context.asks_municipalities) or bool(t.origins),
}


def missing(t: Appointment, fields: dict[str, Callable[[Appointment], bool]]) -> list[str]:
    absent = [label for label, filled in fields.items() if not filled(t)]
    if t.source in WITHOUT_TIMES and t.duration_hours is not None:
        # The Slack Lists recorded a duration but never times: the duration stands in for them.
        absent = [label for label in absent if label not in ("Beginn", "Ende")]
    return absent


@rule("pflicht-bestaetigt", WICHTIG, "Bestätigt, Pflichtangaben fehlen", stages=(BESTAETIGT,))
def confirmed_fields(t: Appointment, facts: Facts):
    if absent := missing(t, CONFIRM_FIELDS):
        return [f"Bestätigt, aber es fehlt: {', '.join(absent)}"]
    return []


@rule(
    "pflicht-abschluss",
    KRITISCH,
    "Durchgeführt, Pflichtangaben fehlen",
    stages=(DURCHGEFUEHRT,),
    blocking=True,
)
def final_fields(t: Appointment, facts: Facts):
    if absent := missing(t, FINAL_FIELDS):
        return [f"Fehlt für den Abschluss: {', '.join(absent)}"]
    return []


# --- Blocking value rules (PLANUNG_REGELN.md, "Blockierende Regeln") ------------------------


@rule("ende-vor-beginn", KRITISCH, "Ende nicht nach dem Beginn", stages=ALL, blocking=True)
def end_before_start(t: Appointment, facts: Facts):
    if t.start_time and t.end_time and t.end_time <= t.start_time:
        return [f"Ende ({t.end_time:%H:%M}) liegt nicht nach dem Beginn ({t.start_time:%H:%M})"]
    return []


@rule("dauer", KRITISCH, "Dauer nicht zwischen 0,25 und 12 Stunden", stages=ALL, blocking=True)
def duration_range(t: Appointment, facts: Facts):
    hours = duration(t)
    if hours is None or (t.start_time and t.end_time and t.end_time <= t.start_time):
        return []  # an end before the start is its own rule
    if not MIN_HOURS <= hours <= MAX_HOURS:
        shown = f"{hours:.2f}".replace(".", ",")
        return [f"Dauer {shown} h liegt nicht zwischen 0,25 und 12 Stunden"]
    return []


@rule("keine-teilnehmenden", KRITISCH, "Keine Teilnehmenden", stages=HELD, blocking=True)
def no_participants(t: Appointment, facts: Facts):
    n = participants(t)
    return ["Keine Teilnehmenden eingetragen (0)"] if n is not None and n <= 0 else []


@rule("terminnummer", KRITISCH, "Terminnummer kleiner als 1", stages=ALL, blocking=True)
def session_number(t: Appointment, facts: Facts):
    return [f"Terminnummer {t.number} ist kleiner als 1"] if t.number is not None and t.number < 1 else []


@rule("terminnummer-doppelt", KRITISCH, "Terminnummer im Kurs doppelt", stages=ALL, blocking=True)
def duplicate_number(t: Appointment, facts: Facts):
    """Two Termine of a course with the same number would both count (WM-111): this happens only
    when a Termin is dated before one that is already counted, whose number is frozen. A course of
    a continuous format counts every Termin anyway (WM-114), so a shared number does no harm."""
    if t.number is None or t.course is None or (t.format is not None and t.format.continuous):
        return []
    return [
        Finding(
            f"Terminnummer {t.number} hat auch der Termin am {day:%d.%m.%Y}"
            if day
            else f"Terminnummer {t.number} hat auch ein Termin ohne Datum",
            other,
        )
        for number, other, day in facts.numbers.get(t.course.id, [])
        if number == t.number and other != t.id
    ]


@rule("klasse-unlesbar", KRITISCH, "Klasse/Alter nicht lesbar", stages=ALL, blocking=True)
def class_age_unreadable(t: Appointment, facts: Facts):
    text = clean_name(t.class_age_text)
    if text and not parse_class_age(text).parsed and t.class_level is None and t.age is None:
        return [f"Klasse/Alter „{text}“ ist weder Klassenstufe, Alter, Altersgruppe noch Lehrkräfte"]
    return []


@rule("alter-erwachsen", KRITISCH, "Durchschnittsalter 19 oder mehr", stages=ALL, blocking=True)
def adult_average_age(t: Appointment, facts: Facts):
    if t.age is not None and t.age >= ADULT_MIN_AGE and t.class_level is None:
        return [f"Durchschnittsalter (Kinder) {t.age} Jahre: für Erwachsene eine Altersgruppe wählen"]
    return []


@rule("herkunft-summe", KRITISCH, "Herkunft passt nicht zu den Teilnehmenden", stages=HELD, blocking=True)
def origins_sum(t: Appointment, facts: Facts):
    if not t.origins:
        return []
    total, n = sum(o.participants for o in t.origins), participants(t) or 0
    return [f"Herkunft ergibt {total}, eingetragen sind {n} Teilnehmende"] if total != n else []


@rule("datum-zukunft", KRITISCH, "Durchgeführt mit Datum in der Zukunft", stages=HELD, blocking=True)
def held_in_future(t: Appointment, facts: Facts):
    if t.date and t.date > facts.today:
        return [f"{t.stage}, aber das Datum {t.date:%d.%m.%Y} liegt in der Zukunft"]
    return []


# --- Warnings on values ---------------------------------------------------------------------


@rule("schule-mit-alter", INFO, "Schule, aber Alter statt Klasse", stages=ALL)
def school_with_age(t: Appointment, facts: Facts):
    teachers = clean_name(t.class_age_text) == TEACHERS
    if (
        t.place
        and t.place.is_school
        and t.class_level is None
        and not teachers
        and (t.age is not None or t.age_band)
    ):
        return [f"„{t.place.name}“ ist eine Schule: Schulklasse oder Lehrkräfte wählen"]
    return []


@rule("viele-teilnehmende", INFO, "Ungewöhnlich viele Teilnehmende", stages=HELD)
def many_participants(t: Appointment, facts: Facts):
    n = participants(t)
    return [f"{n} Teilnehmende: bitte prüfen"] if n is not None and n > MANY_PARTICIPANTS else []


# --- Planning (PLANUNG_REGELN.md, "Hinweise an Kursen") -------------------------------------


@rule("geplant-vorbei", KRITISCH, "Geplant, Datum vorbei", stages=(GEPLANT,))
def planned_in_past(t: Appointment, facts: Facts):
    if t.date and t.date < facts.today:
        return ["Datum vorbei, nie bestätigt: durchgeführt oder löschen?"]
    return []


# "Geplant, Termin bald" warns this many days ahead (WM-165); the Slack DM `confirm_reminder` uses
# the same earliest date (`earliest_option`).
SOON_DAYS = 7


@dataclass(frozen=True)
class Option:
    """A date a Geplant Termin may take place on: its own or an alternative's, with the times then."""

    date: dt.date
    start: dt.time | None
    end: dt.time | None
    alternative: bool


def earliest_option(t: Appointment, day: dt.date) -> Option | None:
    """The earliest date from `day` on that a Geplant Termin may still take place: its own date or
    one of its alternatives (WM-139), whichever comes first; alternatives already past do not count.
    None once its own date is past ("geplant-vorbei" takes over) or when it has no date at all."""
    if t.date is not None and t.date < day:
        return None
    options = [Option(t.date, t.start_time, t.end_time, False)] if t.date else []
    options += [Option(a.date, *a.times(t), True) for a in t.alternatives if a.date >= day]
    return min(options, key=lambda o: (o.date, o.alternative), default=None)


@rule("geplant-bald", WICHTIG, "Geplant, Termin bald", stages=(GEPLANT,))
def planned_soon(t: Appointment, facts: Facts):
    """Still Geplant and its earliest date (its own or an alternative's, `earliest_option`) is today
    or within SOON_DAYS. From the day after its own date on, "geplant-vorbei" shows instead. The key
    is the date, so an accepted hint stays accepted while the days count down."""
    option = earliest_option(t, facts.today)
    if option is None:
        return []
    days = (option.date - facts.today).days
    if days > SOON_DAYS:
        return []
    when = "heute" if days == 0 else "morgen" if days == 1 else f"in {days} Tagen"
    what = "Alternativdatum" if option.alternative else "Termin"
    return [Finding(f"Noch geplant, {what} {when}: bestätigen oder absagen?", key=f"datum:{option.date}")]


def _in_planning(t: Appointment, today: dt.date) -> bool:
    """Conflicts matter from today on, and for a held Termin only on its own day."""
    if t.date is None or t.date < today:
        return False
    return t.stage in PLANNED or (t.stage == DURCHGEFUEHRT and t.date == today)


def _overlap(a: Appointment, b: Appointment) -> bool | None:
    """True/False if both have start and end, None if a time is missing."""
    if not (a.start_time and a.end_time and b.start_time and b.end_time):
        return None
    return a.start_time < b.end_time and b.start_time < a.end_time


def _conflicts(t: Appointment, facts: Facts) -> Iterable[tuple[str, Finding]]:
    """(rule ID, finding) for every other Termin in planning on the same day."""
    if not _in_planning(t, facts.today):
        return
    team = _team(t)
    for other in facts.same_day.get(t.date, []):
        if other.id == t.id or not _in_planning(other, facts.today):
            continue
        shared = ", ".join(sorted(name for pid, name in _team(other).items() if pid in team))
        overlap = _overlap(t, other)
        title = _named(other)
        if shared and overlap:
            yield "person-doppelt", Finding(f"{shared} gleichzeitig eingeplant mit {title}", other.id)
        elif shared and overlap is None:
            yield "person-uhrzeit", Finding(f"{shared} am selben Tag mit {title}, Uhrzeit fehlt", other.id)
        elif overlap and t.place_id and t.place_id == other.place_id:
            yield "gleichzeitig", Finding(f"Gleichzeitig am selben Ort mit {title}", other.id)
        elif overlap:
            yield "gleichzeitig", Finding(f"Zur selben Zeit wie {title}", other.id)
        elif shared:
            yield "selber-tag", Finding(f"{shared} am selben Tag mit {title}, ohne Überschneidung", other.id)
        else:
            yield "selber-tag", Finding(f"Anderer Kurs am selben Tag: {title}", other.id)


def _conflict_rule(rule_id: str):
    def check(t: Appointment, facts: Facts):
        return [finding for found, finding in _conflicts(t, facts) if found == rule_id]

    return check


rule("person-doppelt", KRITISCH, "Person gleichzeitig in zwei Kursen", stages=ACTIVE)(
    _conflict_rule("person-doppelt")
)
rule("person-uhrzeit", WICHTIG, "Person zweimal am Tag, Uhrzeit fehlt", stages=ACTIVE)(
    _conflict_rule("person-uhrzeit")
)
rule("gleichzeitig", WICHTIG, "Zeiten überschneiden sich", stages=ACTIVE)(_conflict_rule("gleichzeitig"))
rule("selber-tag", INFO, "Anderer Kurs am selben Tag", stages=ACTIVE)(_conflict_rule("selber-tag"))


@rule("alternativdatum", INFO, "Überschneidung an einem Alternativdatum", stages=(GEPLANT,))
def alternative_date_conflicts(t: Appointment, facts: Facts):
    """A Geplant Termin's alternative dates: who or what else is planned then (main dates only), at
    the alternative's own times or else the Termin's (WM-139). An alternative on the Termin's own
    date is just another option of it, never a conflict with it."""
    found = []
    team = _team(t)
    for alternative in t.alternatives:
        day = alternative.date
        if day < facts.today:
            continue
        start, end = alternative.times(t)
        label = f"{day:%d.%m.%Y}"
        if alternative.own_times(t):  # several may share a date
            label += " " + "–".join(f"{x:%H:%M}" if x else "?" for x in (start, end))
        for other in facts.same_day.get(day, []):
            if other.id == t.id or not _in_planning(other, facts.today):
                continue
            shared = ", ".join(sorted(name for pid, name in _team(other).items() if pid in team))
            title = _named(other)
            known = start and end and other.start_time and other.end_time
            overlap = known and start < other.end_time and other.start_time < end
            if shared and overlap:
                what = f"{shared} gleichzeitig eingeplant bei {title}"
            elif shared and known:
                what = f"{shared} am selben Tag bei {title}, ohne Überschneidung"
            elif shared:
                what = f"{shared} eingeplant bei {title}"
            elif overlap:
                what = f"zur selben Zeit wie {title}"
            else:
                what = f"anderer Kurs: {title}"
            found.append(Finding(f"Alternativdatum {label}: {what}", other.id))
    return found


# --- Workload (WM-131) -------------------------------------------------------------------------


def _hours(value: Decimal) -> str:
    return f"{float(value):.1f}".replace(".", ",").removesuffix(",0")


@rule("ueber-kapazitaet", WICHTIG, "Person über ihren Wochenstunden", stages=PLANNED)
def above_capacity(t: Appointment, facts: Facts):
    """A person of the team has more estimated hours that week than their weekly hours (Team page).
    Only from this week on; people without weekly hours have no capacity to exceed."""
    if t.date is None:
        return []
    monday = t.date - dt.timedelta(days=t.date.weekday())
    if monday < facts.today - dt.timedelta(days=facts.today.weekday()):
        return []
    found = []
    people = ([t.lead] if t.lead else []) + list(t.support)
    for person in sorted({p.id: p for p in people}.values(), key=lambda p: p.short_name.casefold()):
        hours = facts.week_hours.get((person.id, monday))
        if person.weekly_hours and hours is not None and hours > person.weekly_hours:
            found.append(
                f"{person.short_name}: in KW {monday.isocalendar().week} {_hours(hours)} Std. geschätzt, "
                f"Wochenstunden {_hours(person.weekly_hours)}"
            )
    return found


# --- Absences (WM-142) ------------------------------------------------------------------------


@rule("abwesend", KRITISCH, "Person laut Kimai abwesend", stages=PLANNED)
def person_absent(t: Appointment, facts: Facts):
    """A person of the team is away that day in Kimai. The text never names the kind of absence
    (every team member sees the hint) but a public holiday (WM-183); a half day says so, and the
    hint can be accepted."""
    if t.date is None:
        return []
    found = []
    people = ([t.lead] if t.lead else []) + list(t.support)
    for person in sorted({p.id: p for p in people}.values(), key=lambda p: p.short_name.casefold()):
        away = facts.absent.get(person.id, {}).get(t.date)
        if away is not None:
            half = "halbtags " if away.half_day else ""
            why = absences.HOLIDAY if away.kind == absences.HOLIDAY else "Kimai"
            found.append(f"{person.short_name} ist am {t.date:%d.%m.%Y} {half}abwesend ({why})")
    return found


# --- Equipment (WM-140) ------------------------------------------------------------------------


@rule("material-knapp", KRITISCH, "Material reicht am Tag nicht", stages=ACTIVE)
def equipment_short(t: Appointment, facts: Facts):
    """The Termine in planning on the same day need more of a piece of equipment than there is. A kit
    blocks the whole day (decided 2026-11-13), so the times do not matter. Equipment whose number is
    not known yet (a proposal without it) cannot be short."""
    if not t.equipment or not _in_planning(t, facts.today):
        return []
    others = [
        o
        for o in facts.same_day.get(t.date, [])
        if o.id != t.id and _in_planning(o, facts.today) and o.equipment
    ]
    found = []
    for row in sorted(t.equipment, key=lambda r: r.equipment.name.casefold()):
        item = row.equipment
        if item.quantity is None:
            continue
        sharing = [(o, need.quantity) for o in others for need in o.equipment if need.equipment_id == item.id]
        total = row.quantity + sum(n for _, n in sharing)
        if total <= item.quantity:
            continue
        sharing.sort(key=lambda x: x[0].id)
        head = f"{item.name}: {total} benötigt, {item.quantity} vorhanden"
        shown = ", ".join(f"{_named(o)} {n}" for o, n in sharing)
        # The key keeps the text this rule had when it named Termine by ID, so warnings accepted
        # then stay accepted; the shown text names them by Terminnummer (WM-113).
        by_id = ", ".join(f"„{_title(o, by_id=True)}“ (Termin {o.id}) {n}" for o, n in sharing)
        found.append(
            Finding(
                head + (f"; am selben Tag auch {shown}" if shown else ""),
                key=head + (f"; am selben Tag auch {by_id}" if by_id else ""),
            )
        )
    return found


# --- Places and list entries ----------------------------------------------------------------


@rule("ort-angaben", WICHTIG, "Ort ohne Adresse oder Schulangabe", stages=ACTIVE)
def place_details(t: Appointment, facts: Facts):
    place = t.place
    if place is None:
        return []
    if place.address is None:  # "" is a deliberate "no address" (online, private places)
        return [f"Ort „{place.name}“: Adresse fehlt (Straße, PLZ, Ort)"]
    if place.address and place.is_school is None:
        return [f"Ort „{place.name}“: Schule ja/nein fehlt (Zielgruppe unbekannt)"]
    return []


def similar_name(value: str, known: set[str]) -> str | None:
    """The most similar known name (or the same name written in other case), None if none is close."""
    close = difflib.get_close_matches(value, sorted(known), n=1, cutoff=0.75)
    if close:
        return close[0]
    return {k.casefold(): k for k in known}.get(value.casefold())


@rule("eintrag-wartet", INFO, "Listeneintrag nicht bestätigt", stages=ACTIVE)
def entries_waiting(t: Appointment, facts: Facts):
    found = []
    for pending in lists.pending_entries(t):
        text = pending.text
        if pending.entry.status == PROPOSED:
            # Names only: a format's category in its label would make every name look alike.
            name, known = pending.entry.name, facts.confirmed_names.get(pending.kind.slug, set())
            similar = similar_name(name, known) if name and known else None
            if similar and similar != name:
                text += f", ähnlich: „{similar}“"
        found.append(text)
    return found


# --- Calendar and invitations (WM-110) -------------------------------------------------------


@rule("kalender", WICHTIG, "Kalendereintrag fehlt oder weicht ab", stages=PLANNED)
def calendar_event(t: Appointment, facts: Facts):
    """A Geplant one with an outdated event that invited people (it has responses) went back to
    Geplant while the calendar could not be written: the event is still to be cancelled. A Geplant
    Termin's blocker (WM-136) invites nobody; the check keeps it up to date, so no hint for it."""
    if t.stage == GEPLANT:
        if t.calendar_uid and t.calendar_state == CAL_OUTDATED and t.calendar_responses:
            return ["Kalendereintrag noch nicht abgesagt (Termin wieder geplant)"]
        return []
    if t.calendar_uid and t.calendar_state == CAL_MISSING:
        return ["Kalendereintrag fehlt (war eingetragen)"]
    if t.calendar_uid and t.calendar_state == CAL_OUTDATED:
        return ["Kalendereintrag weicht vom Termin ab: „Kalender aktualisieren“"]
    return []


@rule("nicht-im-kalender", INFO, "Bestätigt, aber nicht im Kalender", stages=(BESTAETIGT,))
def not_in_calendar(t: Appointment, facts: Facts):
    return ["Bestätigt, aber noch nicht im Kalender"] if facts.calendar and not t.calendar_uid else []


@rule("einladung-abgelehnt", WICHTIG, "Einladung abgelehnt", stages=PLANNED)
def invitation_declined(t: Appointment, facts: Facts):
    """A person of the team declined the calendar invitation (PARTSTAT=DECLINED, read by the check)."""
    team = {p.id: p.short_name for p in ([t.lead] if t.lead else []) + list(t.support)}
    emails = {
        (p.email or "").lower(): p.short_name
        for p in ([t.lead] if t.lead else []) + list(t.support)
        if p.email
    }
    found = []
    for r in t.calendar_responses:
        if r.partstat != "DECLINED":
            continue
        name = team.get(r.person_id) or emails.get(r.email.lower())
        if name:  # still in the team
            found.append(f"{name} hat die Kalendereinladung abgelehnt")
    return found


# --- Likely duplicates ----------------------------------------------------------------------


def _same_record(a: Appointment, b: Appointment) -> bool:
    same_course = (a.format_id, a.context_id, a.place_id) == (b.format_id, b.context_id, b.place_id)
    same_class = (a.class_level, a.age, a.age_band, clean_name(a.class_age_text)) == (
        b.class_level,
        b.age,
        b.age_band,
        clean_name(b.class_age_text),
    )
    na, nb = participants(a), participants(b)
    return (
        same_course
        and same_class
        and a.start_time == b.start_time
        and a.lead_id == b.lead_id
        and (na is None or nb is None or na == nb)
    )


@rule("doppelt", WICHTIG, "Möglicherweise doppelt erfasst", stages=ALL)
def likely_duplicate(t: Appointment, facts: Facts):
    if t.date is None:
        return []
    found = []
    for other in facts.same_day.get(t.date, []):
        if other.id == t.id or (t.source in REVIEWED and other.source in REVIEWED):
            continue
        if _same_record(t, other):
            found.append(Finding(f"Gleiche Angaben wie {_named(other)} am selben Tag", other.id))
    return found


# --- Running the rules ----------------------------------------------------------------------


def evaluate(t: Appointment, facts: Facts) -> list[Found]:
    """Every rule that applies to the Termin's stage, with the levels of PLANUNG_REGELN.md. Abgesagt
    and excluded Termine (WM-182) get none."""
    if t.stage == ABGESAGT or t.excluded:
        return []
    locked = t.stage == ABGESCHLOSSEN
    found = []
    for r in RULES.values():
        if t.stage not in r.stages:
            continue
        for item in r.check(t, facts):
            finding = Finding(item) if isinstance(item, str) else item
            found.append(
                Found(
                    t.id,
                    r.id,
                    INFO if locked else r.level,
                    r.blocking and not locked,
                    finding.text,
                    finding.other_id,
                    finding.key,
                )
            )
    return found


def _load(session: Session, where) -> list[Appointment]:
    stmt = (
        select(Appointment)
        .where(where)
        .options(
            selectinload(Appointment.course).selectinload(Course.format),
            selectinload(Appointment.course).selectinload(Course.context),
            selectinload(Appointment.course).selectinload(Course.place),
            selectinload(Appointment.frozen_format),
            selectinload(Appointment.frozen_context),
            selectinload(Appointment.frozen_place),
            selectinload(Appointment.lead),
            selectinload(Appointment.support),
            selectinload(Appointment.origins),
            selectinload(Appointment.alternatives),
            selectinload(Appointment.calendar_responses),
            selectinload(Appointment.equipment).selectinload(AppointmentEquipment.equipment),
        )
        .order_by(Appointment.id)
    )
    return list(session.scalars(stmt))


def _confirmed_names(session: Session) -> dict[str, set[str]]:
    return {
        kind.slug: set(
            session.scalars(
                select(kind.model.name).where(kind.model.status == CONFIRMED, kind.model.name.is_not(None))
            )
        )
        for kind in lists.KINDS.values()
    }


def _calendar_on() -> bool:
    return bool(get_settings().caldav_url)


def facts_for(session: Session, appointments: list[Appointment], day: dt.date) -> Facts:
    """The facts the rules need for these Termine: their same-day neighbours and the list names."""
    dates = {t.date for t in appointments if t.date} | {a.date for t in appointments for a in t.alternatives}
    same_day: dict[dt.date, list[Appointment]] = defaultdict(list)
    if dates:
        neighbours = Appointment.date.in_(dates) & (Appointment.stage != ABGESAGT) & ~Appointment.excluded
        for t in _load(session, neighbours):
            same_day[t.date].append(t)
    numbers: dict[int, list[tuple[int, int, dt.date | None]]] = defaultdict(list)
    course_ids = {t.course_id for t in appointments}
    if course_ids:
        rows = session.execute(
            select(Appointment.course_id, Appointment.number, Appointment.id, Appointment.date).where(
                Appointment.course_id.in_(course_ids),
                Appointment.number.is_not(None),
                Appointment.stage != ABGESAGT,
            )
        )
        for course_id, number, appointment_id, date in rows:
            numbers[course_id].append((number, appointment_id, date))
    facts = Facts(day, dict(same_day), _confirmed_names(session), _calendar_on(), dict(numbers))
    facts.week_hours = _week_hours(session, appointments)
    facts.absent = _absent(session, appointments)
    return facts


def _absent(session: Session, appointments: list[Appointment]) -> dict:
    """The absences of the people of these Termine on the days of these Termine."""
    people = team_of(appointments)
    dates = [t.date for t in appointments if t.date]
    if not people or not dates:
        return {}
    return absences.by_person(session, min(dates), max(dates), people)


def _week_hours(session: Session, appointments: list[Appointment]) -> dict[tuple[int, dt.date], Decimal]:
    """The estimated hours of the people of these Termine in the weeks of these Termine."""
    from metrics.planning import workload  # it reads `duration` from this module

    people = {p.id for t in appointments for p in ([t.lead] if t.lead else []) + list(t.support)}
    mondays = {workload.monday_of(t.date) for t in appointments if t.date}
    if not people or not mondays:
        return {}
    weeks = or_(*(Appointment.date.between(m, m + dt.timedelta(days=6)) for m in mondays))
    found = _load(
        session, weeks & (Appointment.stage != ABGESAGT) & ~Appointment.excluded & _involving(people)
    )
    return {key: cell.total for key, cell in workload.loads(found).items() if key[0] in people}


def _involving(people: Iterable[int]):
    """SQL: the Termin has one of these people as lead or support."""
    people = list(people)
    support = select(appointment_support.c.appointment_id).where(appointment_support.c.person_id.in_(people))
    return Appointment.lead_id.in_(people) | Appointment.id.in_(support)


def compute(session: Session, appointments: list[Appointment], day: dt.date | None = None) -> list[Found]:
    """The hints of these Termine, computed now (nothing is stored)."""
    facts = facts_for(session, appointments, day or today())
    return [f for t in appointments for f in evaluate(t, facts)]


def _store(session: Session, found: list[Found], ids: set[int]) -> None:
    session.execute(delete(StoredHint).where(StoredHint.appointment_id.in_(ids)))
    now = dt.datetime.now(dt.UTC)
    session.add_all(
        StoredHint(
            appointment_id=f.appointment_id,
            rule=f.rule,
            level=f.level,
            blocking=f.blocking,
            text=f.text,
            other_appointment_id=f.other_id,
            key=f.key,
            computed_at=now,
        )
        for f in found
    )
    session.flush()


def refresh(
    session: Session,
    appointment_ids: Iterable[int],
    day: dt.date | None = None,
    extra_people: Iterable[int] = (),
) -> int:
    """Recompute and store the hints of these Termine after a change (WM-110 calls it after saving).

    Also recomputes their same-day neighbours and every Termin whose stored hints name one of them
    (a conflict on the old date after a move). `extra_people` are people who were on the team of
    one of these Termine before the change (`team_of` before saving): their other Termine with a
    capacity hint are recomputed too, as the week may now be within their weekly hours. Returns the
    number of Termine recomputed.
    """
    ids = set(appointment_ids)
    extra = {p for p in extra_people if p is not None}
    if not ids and not extra:
        return 0
    session.flush()
    linked = session.scalars(
        select(StoredHint.appointment_id).where(StoredHint.other_appointment_id.in_(ids))
    )
    ids |= set(linked)
    dates = set(
        session.scalars(
            select(Appointment.date).where(Appointment.id.in_(ids), Appointment.date.is_not(None))
        )
    )
    if dates:
        ids |= set(session.scalars(select(Appointment.id).where(Appointment.date.in_(dates))))
        # Geplant Termine with one of these days as an alternative date (rule "alternativdatum").
        ids |= set(
            session.scalars(select(AlternativeDate.appointment_id).where(AlternativeDate.date.in_(dates)))
        )
    ids |= _same_week_team(session, ids, dates, extra)
    ids |= _short_with(session, ids)
    appointments = _load(session, Appointment.id.in_(ids))
    _store(session, compute(session, appointments, day), ids)
    return len(ids)


def team_of(appointments: Iterable[Appointment]) -> set[int]:
    """The IDs of the leads and support of these Termine (for `refresh(extra_people=...)`)."""
    return {p.id for t in appointments for p in ([t.lead] if t.lead else []) + list(t.support)}


def _same_week_team(
    session: Session, ids: set[int], dates: set[dt.date], extra_people: set[int] = frozenset()
) -> set[int]:
    """For "ueber-kapazitaet": the Termine in planning that share a person with these Termine in
    their weeks (the week's sum changed), and those of these people with a capacity hint (a Termin
    that moved away, or that a person was taken off, may have taken the week below the weekly
    hours). `extra_people` were on these Termine before the change."""
    people = set(extra_people) | set(
        session.scalars(
            select(Appointment.lead_id).where(Appointment.id.in_(ids), Appointment.lead_id.is_not(None))
        )
    )
    people |= set(
        session.scalars(
            select(appointment_support.c.person_id).where(appointment_support.c.appointment_id.in_(ids))
        )
    )
    if not people:
        return set()
    mondays = {d - dt.timedelta(days=d.weekday()) for d in dates}
    weeks = [Appointment.date.between(m, m + dt.timedelta(days=6)) for m in mondays]
    flagged = select(StoredHint.appointment_id).where(StoredHint.rule == "ueber-kapazitaet")
    stmt = select(Appointment.id).where(
        Appointment.stage.in_(PLANNED), _involving(people), or_(Appointment.id.in_(flagged), *weeks)
    )
    return set(session.scalars(stmt))


def _short_with(session: Session, ids: set[int]) -> set[int]:
    """For "material-knapp": the Termine with that hint that need equipment these Termine need. A
    Termin that moved to another day, was cancelled or needs less no longer adds up with them, and
    their old day is not among the dates `refresh` knows."""
    items = select(AppointmentEquipment.equipment_id).where(AppointmentEquipment.appointment_id.in_(ids))
    sharing = select(AppointmentEquipment.appointment_id).where(AppointmentEquipment.equipment_id.in_(items))
    stmt = select(StoredHint.appointment_id).where(
        StoredHint.rule == "material-knapp", StoredHint.appointment_id.in_(sharing)
    )
    return set(session.scalars(stmt))


def refresh_all(session: Session, day: dt.date | None = None) -> list[Found]:
    """Recompute and store the hints of every Termin (the nightly job and `metrics hints`)."""
    appointments = _load(session, Appointment.id.is_not(None))
    # Excluded Termine (WM-182) get no hints and are nobody's neighbour or hours.
    counted = [t for t in appointments if not t.excluded]
    numbers: dict[int, list[tuple[int, int, dt.date | None]]] = defaultdict(list)
    for t in appointments:
        if t.number is not None and t.stage != ABGESAGT:
            numbers[t.course_id].append((t.number, t.id, t.date))
    facts = Facts(day or today(), defaultdict(list), _confirmed_names(session), _calendar_on(), dict(numbers))
    for t in counted:
        if t.date and t.stage != ABGESAGT:
            facts.same_day[t.date].append(t)
    from metrics.planning import workload  # it reads `duration` from this module

    facts.week_hours = {key: cell.total for key, cell in workload.loads(counted).items()}
    dates = [t.date for t in appointments if t.date]
    if dates:
        facts.absent = absences.by_person(session, min(dates), max(dates))
    found = [f for t in appointments for f in evaluate(t, facts)]
    session.execute(delete(StoredHint))
    _store(session, found, set())
    return found


def appointments_using(session: Session, kind: lists.Kind, entry_ids: Iterable[int]) -> set[int]:
    """The Termine whose course or team uses one of these list entries (to refresh after a decision)."""
    ids = list(entry_ids)
    if kind is lists.EQUIPMENT:
        stmt = select(AppointmentEquipment.appointment_id).where(AppointmentEquipment.equipment_id.in_(ids))
        return set(session.scalars(stmt))
    if kind is lists.PEOPLE:
        lead = select(Appointment.id).where(Appointment.lead_id.in_(ids))
        support = select(appointment_support.c.appointment_id).where(appointment_support.c.person_id.in_(ids))
        return set(session.scalars(lead)) | set(session.scalars(support))
    column = {  # the Termin's effective entry (WM-135)
        lists.PLACES: Appointment.place_id,
        lists.CONTEXTS: Appointment.context_id,
        lists.FORMATS: Appointment.format_id,
    }[kind]
    return set(session.scalars(select(Appointment.id).join(Course).where(column.in_(ids))))


# --- Decisions and the final confirmation ---------------------------------------------------


class HintError(ValueError):
    """A request the rules do not allow; the message is shown to the person (German)."""


def _accepted(session: Session, appointment_id: int, rule_id: str, key: str | None) -> HintDecision | None:
    """The decision that accepted this finding (or, for decisions taken before findings had keys,
    the rule on this Termin)."""
    return session.scalars(
        select(HintDecision)
        .where(
            HintDecision.appointment_id == appointment_id,
            HintDecision.rule == rule_id,
            HintDecision.decision == ACCEPTED,
            HintDecision.finding_key.is_(None) | (HintDecision.finding_key == key),
        )
        .order_by(HintDecision.id.desc())
    ).first()


def is_accepted(session: Session, f: "Found | StoredHint") -> bool:
    """Whether a non-blocking finding is accepted (blocking ones never are)."""
    if f.blocking:
        return False
    return _accepted(session, f.appointment_id, f.rule, f.key) is not None


def accept(
    session: Session, appointment_id: int, rule_id: str, reason: str, by: str, key: str | None = None
) -> HintDecision:
    """Accept one warning on a Termin; `key` names the finding when the rule found more than one.
    Kritisch and Wichtig need a reason; for Info it is optional and stored empty without one (Alex,
    2026-12-02, WM-179/WM-180). Who and when are always recorded. Blocking hints cannot be accepted.
    Team members and admins may accept."""
    stored = list(
        session.scalars(
            select(StoredHint).where(StoredHint.appointment_id == appointment_id, StoredHint.rule == rule_id)
        )
    )
    if key is not None:
        stored = [h for h in stored if h.key == key]
    if not stored:
        raise HintError("Diesen Hinweis gibt es nicht (mehr).")
    if any(h.blocking for h in stored):
        raise HintError("Ein blockierender Hinweis kann nicht akzeptiert werden; die Angaben müssen stimmen.")
    if len({h.key for h in stored}) > 1:
        raise HintError("Bitte den Hinweis einzeln akzeptieren.")
    hint = stored[0]
    if hint.level in REASON_REQUIRED and not clean_name(reason):
        raise HintError("Bitte einen Grund angeben.")
    if _accepted(session, appointment_id, rule_id, hint.key):
        raise HintError("Schon akzeptiert.")
    decision = HintDecision(
        rule=rule_id,
        appointment_id=appointment_id,
        finding_key=hint.key,
        decision=ACCEPTED,
        reason=clean_name(reason),
        decided_by=by,
    )
    session.add(decision)
    session.flush()
    return decision


def open_blocking(session: Session, appointment: Appointment, day: dt.date | None = None) -> list[Found]:
    """The blocking hints of a Termin, computed now (for `courses.finally_confirm`)."""
    return [f for f in compute(session, [appointment], day) if f.blocking]


# --- Reading the stored hints ---------------------------------------------------------------


def _is_accepted():
    """SQL: the stored hint has a decision that accepted its finding (see `finding_key`)."""
    return (
        select(HintDecision.id)
        .where(
            HintDecision.appointment_id == StoredHint.appointment_id,
            HintDecision.rule == StoredHint.rule,
            HintDecision.decision == ACCEPTED,
            HintDecision.finding_key.is_(None) | (HintDecision.finding_key == StoredHint.key),
        )
        .exists()
    )


def sidebar_counts(session: Session) -> dict[str, int]:
    """Open (not accepted) Kritisch and Wichtig hints, for the "Prüfen" entry."""
    rows = session.execute(
        select(StoredHint.level, func.count())
        .where(~_is_accepted() | StoredHint.blocking)
        .group_by(StoredHint.level)
    ).all()
    by_level = dict(rows)
    return {"hints_high": by_level.get(KRITISCH, 0), "hints_medium": by_level.get(WICHTIG, 0)}


OPEN, ACCEPTED_ONLY, EVERY = "offen", "akzeptiert", "alle"


@dataclass(frozen=True)
class QueueFilter:
    level: str | None = None
    rule: str | None = None
    context_id: int | None = None
    date_from: dt.date | None = None
    date_to: dt.date | None = None
    status: str = OPEN


@dataclass(frozen=True)
class QueueRow:
    hint: StoredHint
    appointment: Appointment
    decision: HintDecision | None


def queue(session: Session, f: QueueFilter, limit: int = 200) -> tuple[list[QueueRow], int]:
    """Stored hints for the "Prüfen" page, most severe and newest first; also the total found."""
    stmt = select(StoredHint).join(Appointment, Appointment.id == StoredHint.appointment_id)
    if f.level:
        stmt = stmt.where(StoredHint.level == f.level)
    if f.rule:
        stmt = stmt.where(StoredHint.rule == f.rule)
    if f.context_id:
        stmt = stmt.join(Course, Course.id == Appointment.course_id).where(
            Appointment.context_id == f.context_id
        )
    if f.date_from:
        stmt = stmt.where(Appointment.date >= f.date_from)
    if f.date_to:
        stmt = stmt.where(Appointment.date <= f.date_to)
    accepted = _is_accepted() & ~StoredHint.blocking
    if f.status == OPEN:
        stmt = stmt.where(~accepted)
    elif f.status == ACCEPTED_ONLY:
        stmt = stmt.where(accepted)
    total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    order = [
        case({level: i for i, level in enumerate(LEVELS)}, value=StoredHint.level),
        Appointment.date.desc().nulls_last(),
        StoredHint.appointment_id,
        StoredHint.id,
    ]
    hints = list(session.scalars(stmt.order_by(*order).limit(limit)))
    ids = {h.appointment_id for h in hints}
    appointments = {t.id: t for t in _load(session, Appointment.id.in_(ids))} if ids else {}
    decisions = {}
    if ids:
        for d in session.scalars(
            select(HintDecision)
            .where(HintDecision.appointment_id.in_(ids), HintDecision.decision == ACCEPTED)
            .order_by(HintDecision.id)
        ):
            decisions[(d.appointment_id, d.rule, d.finding_key)] = d
    rows = [
        QueueRow(
            h,
            appointments[h.appointment_id],
            None
            if h.blocking
            else decisions.get((h.appointment_id, h.rule, h.key))
            or decisions.get((h.appointment_id, h.rule, None)),
        )
        for h in hints
    ]
    return rows, total


def counts_by_rule(session: Session) -> dict[str, tuple[int, int]]:
    """rule -> (open, accepted) stored hints, for the rule filter."""
    accepted = _is_accepted() & ~StoredHint.blocking
    rows = session.execute(
        select(StoredHint.rule, func.count().filter(~accepted), func.count().filter(accepted)).group_by(
            StoredHint.rule
        )
    ).all()
    return {rule_id: (n_open, n_accepted) for rule_id, n_open, n_accepted in rows}


def title(t: Appointment) -> str:
    """How a Termin is named in the queue: its course name, else its context."""
    return _title(t)
