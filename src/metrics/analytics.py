"""Time bins, period presets and the aggregations behind the charts.

What counts (held Termine, the filters, participants, places) is defined in `metrics.metrics`.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from metrics.db import Appointment, AppointmentOrigin, Format, Person, Place, SchoolType
from metrics.ingest.records import TEACHERS
from metrics.instance import Instance
from metrics.metrics import (
    AGE,
    AGE_BAND,
    CATEGORY,
    CLASS_LEVEL,
    CONTEXT,
    COUNTS_PARTICIPANTS,
    DATE,
    MUNICIPALITY,
    PLACE,
    TARGET_GROUP,
    Filters,
    add_months,
    held,
    school_year_start,
    select_held,
)

MONTHS = [
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
]

BINS = {
    "week": "Woche",
    "month": "Monat",
    "quarter": "Quartal",
    "year": "Kalenderjahr",
    "school_year": "Schuljahr",
}
BIN_PER = {
    "week": "Woche",
    "month": "Monat",
    "quarter": "Quartal",
    "year": "Jahr",
    "school_year": "Schuljahr",
}

PRESETS = {
    "all": "Gesamter Zeitraum",
    "this_school_year": "Dieses Schuljahr",
    "last_school_year": "Letztes Schuljahr",
    "this_year": "Dieses Kalenderjahr",
    "last_year": "Letztes Kalenderjahr",
    "last_12_months": "Letzte 12 Monate",
    "custom": "Eigener Zeitraum",
}

NO_CATEGORY = "Ohne Kategorie"


def bin_start(d: date, bin_name: str, school_year_start_month: int) -> date:
    if bin_name == "week":
        return d - timedelta(days=d.weekday())
    if bin_name == "month":
        return d.replace(day=1)
    if bin_name == "quarter":
        return date(d.year, (d.month - 1) // 3 * 3 + 1, 1)
    if bin_name == "year":
        return date(d.year, 1, 1)
    if bin_name == "school_year":
        return school_year_start(d, school_year_start_month)
    raise ValueError(f"Unknown bin: {bin_name}")


def bin_end(start: date, bin_name: str) -> date:
    """Exclusive end of the bin that starts at `start`."""
    if bin_name == "week":
        return start + timedelta(days=7)
    return add_months(start, {"month": 1, "quarter": 3, "year": 12, "school_year": 12}[bin_name])


def bin_label(start: date, bin_name: str) -> str:
    if bin_name == "week":
        year, week, _ = start.isocalendar()
        return f"KW {week}/{year}"
    if bin_name == "month":
        return f"{MONTHS[start.month - 1]} {start.year}"
    if bin_name == "quarter":
        return f"Q{(start.month - 1) // 3 + 1} {start.year}"
    if bin_name == "year":
        return str(start.year)
    return f"{start.year}/{str(start.year + 1)[-2:]}"


@dataclass
class Segment:
    start: date
    end: date
    label: str
    category: str
    count: int


@dataclass
class FilterOptions:
    categories: set[str]
    contexts: list[str]
    target_groups: set[str]


def filter_options(session: Session) -> FilterOptions:
    """Categories, contexts and target groups that occur in held Termine."""

    def distinct(column):
        return {v for (v,) in session.execute(held(select(column).distinct())) if v}

    return FilterOptions(
        categories=distinct(CATEGORY),
        contexts=sorted(distinct(CONTEXT), key=str.casefold),
        target_groups=distinct(TARGET_GROUP),
    )


def count_by_date_and_category(session: Session, filters: Filters, today: date, school_year_start_month: int):
    """Held Termine grouped by date and category, with all filters applied."""
    query, period = select_held(
        select(DATE, CATEGORY, func.count()).group_by(DATE, CATEGORY),
        filters,
        today,
        school_year_start_month,
    )
    return session.execute(query).all(), period


@dataclass
class PersonCount:
    key: str | None  # Slack user ID, else the recorded name; None for Termine without a lead
    name: str | None
    has_image: bool
    count: int


def count_by_lead(session: Session, filters: Filters, today: date, school_year_start_month: int):
    """Held Termine per lead, with all filters applied."""
    query, _ = select_held(
        select(
            Person.slack_id, Person.name, Person.short_name, Person.image.is_not(None), func.count()
        ).group_by(Person.id),
        filters,
        today,
        school_year_start_month,
    )
    query = query.outerjoin(Person, Appointment.lead_id == Person.id)
    return [
        PersonCount(slack_id or name, short, bool(has_image), count)
        for slack_id, name, short, has_image, count in session.execute(query)
    ]


class PlaceCount(NamedTuple):
    place: str | None
    is_school: bool | None
    school_type: str | None
    municipality: str | None
    category: str | None
    count: int


def count_by_place(session: Session, filters: Filters, today: date, school_year_start_month: int):
    """Held Termine per place and category, with the place's details; all filters applied."""
    query, _ = select_held(
        select(
            PLACE, Place.is_school, Place.school_type, Place.municipality, CATEGORY, func.count()
        ).group_by(Place.id, CATEGORY),
        filters,
        today,
        school_year_start_month,
    )
    return [PlaceCount(*row) for row in session.execute(query)]


def school_type_labels(session: Session) -> dict[str, str]:
    """code -> label, in chart order."""
    return dict(
        session.execute(select(SchoolType.code, SchoolType.label).order_by(SchoolType.position)).all()
    )


UNKNOWN_SCHOOL_TYPE = "Schulart unbekannt"


def by_school_type(
    rows: list[PlaceCount], labels: dict[str, str]
) -> tuple[list[tuple[str, str, int]], list[str]]:
    """Termine at schools per school type and category, and the order of the school types.

    Only places marked as schools count. A code without a label is shown as the code, a
    school without a type as "Schulart unbekannt" (last).
    """
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for row in rows:
        if row.is_school is not True:
            continue
        label = labels.get(row.school_type, row.school_type) if row.school_type else UNKNOWN_SCHOOL_TYPE
        counts[(label, row.category or NO_CATEGORY)] += row.count
    present = {label for label, _ in counts}
    configured = [label for label in labels.values() if label in present]
    others = sorted(present - set(configured) - {UNKNOWN_SCHOOL_TYPE})
    order = configured + others + ([UNKNOWN_SCHOOL_TYPE] if UNKNOWN_SCHOOL_TYPE in present else [])
    return [(label, category, count) for (label, category), count in counts.items()], order


class OriginCount(NamedTuple):
    municipality: str | None  # None: participants without a Herkunft
    count: int


@dataclass
class MunicipalityCounts:
    inside: dict[str, int]  # every municipality on the map, including those with 0
    outside: int  # a municipality is set but is not on the map
    unassigned: int  # no place, or no municipality set (e.g. "Online"); for Herkunft: none recorded


def by_municipality(rows: Iterable[PlaceCount | OriginCount], instance: Instance) -> MunicipalityCounts:
    names = [m.name for m in instance.map.municipalities] if instance.map else []
    inside = dict.fromkeys(names, 0)
    outside = unassigned = 0
    for row in rows:
        if row.municipality in inside:
            inside[row.municipality] += row.count
        elif row.municipality:
            outside += row.count
        else:
            unassigned += row.count
    return MunicipalityCounts(inside=inside, outside=outside, unassigned=unassigned)


def aggregate(rows, bin_name: str, school_year_start_month: int) -> list[Segment]:
    """Sum (date, category, count) rows into calendar bins."""
    counts: dict[tuple[date, str], int] = defaultdict(int)
    for session_date, category, count in rows:
        counts[(bin_start(session_date, bin_name, school_year_start_month), category or NO_CATEGORY)] += count
    return [
        Segment(
            start=start,
            end=bin_end(start, bin_name),
            label=bin_label(start, bin_name),
            category=category,
            count=count,
        )
        for (start, category), count in sorted(counts.items())
    ]


def period_caption(first: date, last: date) -> str:
    """'Dezember 2019 – September 2026' for the x axis title."""
    first_text = f"{MONTHS[first.month - 1]} {first.year}"
    last_text = f"{MONTHS[last.month - 1]} {last.year}"
    return first_text if first_text == last_text else f"{first_text} – {last_text}"


def count_participants_by_origin(
    session: Session, filters: Filters, today: date, school_year_start_month: int
) -> list[OriginCount]:
    """Participants per home municipality (Herkunft) on held Termine, with all filters applied.

    Termine and participants count as in the key figures (`metrics.metrics`): held Termine only, and
    only the Termine whose participants count (`COUNTS_PARTICIPANTS`). Participants of such a Termin that
    its Herkunft does not cover (no Herkunft recorded, or fewer than the total) come back as one
    row with municipality None; they are not assigned to any municipality.
    """
    by_origin, _ = select_held(
        select(AppointmentOrigin.municipality, func.sum(AppointmentOrigin.participants)).group_by(
            AppointmentOrigin.municipality
        ),
        filters,
        today,
        school_year_start_month,
    )
    by_origin = by_origin.join(AppointmentOrigin, AppointmentOrigin.appointment_id == Appointment.id).where(
        COUNTS_PARTICIPANTS
    )
    recorded = (
        select(
            AppointmentOrigin.appointment_id,
            func.sum(AppointmentOrigin.participants).label("participants"),
        )
        .group_by(AppointmentOrigin.appointment_id)
        .subquery()
    )
    missing = func.greatest(
        func.coalesce(Appointment.participants_total, 0) - func.coalesce(recorded.c.participants, 0), 0
    )
    without_origin, _ = select_held(
        select(func.coalesce(func.sum(missing), 0)), filters, today, school_year_start_month
    )
    without_origin = without_origin.outerjoin(recorded, recorded.c.appointment_id == Appointment.id).where(
        COUNTS_PARTICIPANTS
    )
    rows = [OriginCount(municipality, int(count)) for municipality, count in session.execute(by_origin)]
    unassigned = int(session.execute(without_origin).scalar_one())
    return [*rows, OriginCount(None, unassigned)] if unassigned else rows


# ---- Standard views (WM-151) -------------------------------------------------------------------

NO_CONTEXT = "Ohne Kontext"
NO_FORMAT = "Ohne Format"
NO_AGE = "Ohne Angabe"


def _by_group(session: Session, group, filters: Filters, today: date, school_year_start_month: int, *where):
    """Held Termine per (group value, category), with all filters applied."""
    query, _ = select_held(
        select(group, CATEGORY, func.count()).group_by(group, CATEGORY),
        filters,
        today,
        school_year_start_month,
    )
    return session.execute(query.where(*where)).all()


def _stacked_rows(rows, missing: str) -> tuple[list[tuple[str, str, int]], list[str]]:
    """(group, category, count) rows and the groups by total, largest first (then by name)."""
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for group, category, count in rows:
        counts[(group or missing, category or NO_CATEGORY)] += count
    totals: dict[str, int] = defaultdict(int)
    for (group, _), count in counts.items():
        totals[group] += count
    order = sorted(totals, key=lambda g: (-totals[g], g.casefold()))
    return [(g, c, n) for (g, c), n in counts.items()], order


def by_context(session: Session, filters: Filters, today: date, school_year_start_month: int):
    """Held Termine per context and category; contexts by total."""
    return _stacked_rows(_by_group(session, CONTEXT, filters, today, school_year_start_month), NO_CONTEXT)


def by_format(session: Session, filters: Filters, today: date, school_year_start_month: int):
    """Held Termine per format (the course name) and category; formats by total."""
    return _stacked_rows(_by_group(session, Format.name, filters, today, school_year_start_month), NO_FORMAT)


def by_school(session: Session, filters: Filters, today: date, school_year_start_month: int):
    """Held Termine per school (places marked as a school) and category; schools by total."""
    rows = _by_group(session, PLACE, filters, today, school_year_start_month, Place.is_school.is_(True))
    return _stacked_rows(rows, "")  # a place always has a name


def age_label(
    class_level: int | None, age: int | None, age_band: str | None, target_group: str | None
) -> str:
    """How a course's class or age is grouped: Lehrkräfte, "5. Klasse", "12 Jahre", the age band."""
    if target_group == TEACHERS:
        return TEACHERS
    if class_level is not None:
        return f"{class_level}. Klasse"
    if age is not None:
        return f"{age} Jahre"
    return age_band or NO_AGE


def _age_key(label: str) -> tuple:
    """Classes, then ages, then age bands, then teachers, then "Ohne Angabe"."""
    number = label.split(".")[0].split(" ")[0]
    if label.endswith(". Klasse"):
        return (0, int(number), label)
    if label.endswith(" Jahre") and number.isdigit():
        return (1, int(number), label)
    if label == TEACHERS:
        return (3, 0, label)
    if label == NO_AGE:
        return (4, 0, label)
    return (2, 0, label)


def by_age(session: Session, filters: Filters, today: date, school_year_start_month: int):
    """Held Termine per class level or age of the course (`age_label`) and category."""
    group = (CLASS_LEVEL, AGE, AGE_BAND, TARGET_GROUP)
    query, _ = select_held(
        select(*group, CATEGORY, func.count()).group_by(*group, CATEGORY),
        filters,
        today,
        school_year_start_month,
    )
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for class_level, age, age_band, target_group, category, count in session.execute(query):
        counts[(age_label(class_level, age, age_band, target_group), category or NO_CATEGORY)] += count
    order = sorted({label for label, _ in counts}, key=_age_key)
    return [(g, c, n) for (g, c), n in counts.items()], order


def cumulative(rows) -> list[tuple[date, int]]:
    """(date, held Termine up to and including that date) from (date, category, count) rows."""
    per_day: dict[date, int] = defaultdict(int)
    for day, _, count in rows:
        per_day[day] += count
    total, result = 0, []
    for day in sorted(per_day):
        total += per_day[day]
        result.append((day, total))
    return result


class PlacePoint(NamedTuple):
    place: str | None  # None: Termine without a place
    lat: float | None
    lon: float | None
    municipality: str | None
    count: int


def count_by_place_point(
    session: Session, filters: Filters, today: date, school_year_start_month: int
) -> list[PlacePoint]:
    """Held Termine per place with its coordinates, all filters applied; most Termine first."""
    query, _ = select_held(
        select(PLACE, Place.lat, Place.lon, MUNICIPALITY, func.count()).group_by(Place.id),
        filters,
        today,
        school_year_start_month,
    )
    rows = [PlacePoint(*row) for row in session.execute(query)]
    return sorted(rows, key=lambda r: (-r.count, (r.place or "").casefold()))
