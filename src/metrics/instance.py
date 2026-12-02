"""Organisation-specific configuration from the instance directory.

The instance directory is private (never in the public repository). Everything in
it is optional: without it the app runs with the neutral defaults in this package.

    instance/
    ├── config.toml          calendar, target groups, Slack column mapping, workload estimate, Slack messages,
    │                        privacy notice and imprint
    ├── theme/tokens.toml    colours and inks, fonts, category colours, chart palette, map gradient
    ├── theme/fonts/         font files referenced by tokens.toml
    ├── seeds/locations.csv  lookup per location: school?, school type, address, coordinates, municipality
    ├── seeds/school_types.csv  school type codes and labels, in chart order
    ├── geo/                 municipality boundaries for the map (GeoJSON, see [map])
    ├── seeds/instructors.csv  legacy first names -> Slack user IDs (same person)
    └── mappings/            name aliases, suggestions only (kontext, kontext_inferred, kursname, ort)
"""

import csv
import datetime as dt
import re
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

from metrics.config import get_settings
from metrics.geo import Municipality, load_municipalities

DEFAULT_THEME = Path(__file__).parent / "theme_default" / "tokens.toml"

DEFAULT_SLACK_COLUMNS = {
    "date": "Datum",
    "course_name": "Kursname",
    "duration_hours": "Dauer (h)",
    "location": "Ort",
    "class_age": "Klassenstufe/\nDurchschnittsalter",
    "participants_female": "TN :female_sign:",
    "participants_male": "TN :male_sign:",
    "category": "Kurskategorie",
    "context": "Kontext",
    "session_number": "Terminnummer",
    "status": "Status",
    "instructor": "Kursleiter",
}


# Fields a List column can be mapped to besides those above: further team members (user column)
# and billed (checkbox; every column with that name counts, so duplicate columns are fused).
OPTIONAL_SLACK_FIELDS = ("support", "billed")


def clean_name(value: str | None) -> str:
    """Collapse whitespace; used for every name lookup."""
    return re.sub(r"\s+", " ", value or "").strip()


@dataclass(frozen=True)
class Theme:
    heading_font: str
    body_font: str
    font_files: list[dict]
    colors: dict[str, str]
    bar_opacity: float
    category_order: list[str]
    category_colors: dict[str, str]
    palette: list[str]
    base_dir: Path
    map_gradient: list[str] = field(default_factory=lambda: ["#c6dbef", "#6baed6", "#2171b5", "#08306b"])
    # True when the theme sets [palette] categorical itself (not the built-in fallback list).
    palette_configured: bool = False

    def color_for(self, category: str, index: int) -> str:
        return self.category_colors.get(category) or self.palette[index % len(self.palette)]

    def colors_for(self, categories: list[str]) -> list[str]:
        """One colour per series, in legend order.

        A category with a configured colour keeps it. With a configured palette, every other series
        takes the next palette colour in order, skipping colours that belong to a category, so a new
        series never repeats a category's colour. Without one, the palette is indexed by position.
        """
        if not self.palette_configured:
            return [self.color_for(category, i) for i, category in enumerate(categories)]
        taken = {c.lower() for c in self.category_colors.values()}
        free = [c for c in self.palette if c.lower() not in taken] or self.palette
        colors, n = [], 0
        for category in categories:
            if category in self.category_colors:
                colors.append(self.category_colors[category])
            else:
                colors.append(free[n % len(free)])
                n += 1
        return colors

    def chart_colors(self) -> list[str]:
        """Every colour a chart series can take, once each: the palette, then category colours outside
        it. theme.css numbers them (`.chart-color-<i>`), so a page can show a category in its chart colour."""
        colors: list[str] = []
        for color in [*self.palette, *self.category_colors.values()]:
            if color.lower() not in (c.lower() for c in colors):
                colors.append(color)
        return colors

    def chart_color_slots(self, categories: list[str]) -> dict[str, int]:
        """The `chart_colors` index of each category, as `colors_for` colours it in the charts."""
        lowered = [c.lower() for c in self.chart_colors()]
        return {
            c: lowered.index(color.lower())
            for c, color in zip(categories, self.colors_for(categories), strict=True)
        }


@dataclass(frozen=True)
class NameMappings:
    context_aliases: dict[str, str] = field(default_factory=dict)
    context_from_course: dict[str, str] = field(default_factory=dict)
    course_aliases: dict[str, str] = field(default_factory=dict)
    location_aliases: dict[str, str] = field(default_factory=dict)

    def location(self, name: str | None) -> str | None:
        cleaned = clean_name(name)
        return self.location_aliases.get(cleaned, cleaned) or None

    def course(self, name: str | None) -> str | None:
        cleaned = clean_name(name)
        return self.course_aliases.get(cleaned, cleaned) or None

    def context(self, name: str | None, course: str | None) -> str | None:
        cleaned = clean_name(name)
        cleaned = self.context_aliases.get(cleaned, cleaned)
        if not cleaned and course:
            cleaned = self.context_from_course.get(course, "")
        return cleaned or None


@dataclass(frozen=True)
class MapConfig:
    """The municipality map on the analysis page ([map] in config.toml)."""

    title: str
    attribution: str
    municipalities: list[Municipality]
    outside_label: str = "Außerhalb des Kartengebiets"
    labels: dict[str, str] = field(default_factory=dict)  # shorter names written on the map

    def label(self, name: str) -> str:
        return self.labels.get(name, name)


# Order and labels of school types when an instance does not configure them.
DEFAULT_SCHOOL_TYPES = {
    "GS": "Grundschule",
    "MS": "Mittelschule",
    "RS": "Realschule",
    "GYM": "Gymnasium",
    "MOS": "MOS",
    "FS": "Förderschule",
}


@dataclass(frozen=True)
class Project:
    """A selected project with its own page: the analysis, limited to its contexts."""

    slug: str
    title: str
    contexts: tuple[str, ...]
    # Planning: courses of this project record their participants per home municipality.
    participant_municipalities: bool = False


def load_projects(config: dict) -> list[Project]:
    projects = []
    for entry in config.get("projects", []):
        title = str(entry["title"]).strip()
        slug = str(entry.get("slug") or title).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
            raise ValueError(f"[[projects]] {title!r}: slug must be lowercase letters, digits and dashes")
        contexts = tuple(entry.get("contexts") or [title])
        projects.append(Project(slug, title, contexts, bool(entry.get("participant_municipalities", False))))
    if len({p.slug for p in projects}) != len(projects):
        raise ValueError("[[projects]]: every project needs its own slug")
    return projects


@dataclass(frozen=True)
class Messages:
    """`[messages]`: which Slack messages of the bot are sent (WM-130). All off by default; nothing
    is sent without SLACK_BOT_TOKEN either. `channel` is the team channel of the weekly status."""

    after_course: bool = False
    reminder: bool = False
    weekly_status: bool = False
    confirm_reminder: bool = False
    channel: str | None = None


def load_messages(config: dict) -> Messages:
    entry = config.get("messages") or {}
    channel = str(entry.get("channel") or "").strip() or None
    return Messages(
        after_course=bool(entry.get("after_course", False)),
        reminder=bool(entry.get("reminder", False)),
        weekly_status=bool(entry.get("weekly_status", False)),
        confirm_reminder=bool(entry.get("confirm_reminder", False)),
        channel=channel,
    )


def _text(entry: dict, key: str, section: str) -> str | None:
    """A text value of a config section, stripped; None when missing or empty. Keeps line breaks."""
    value = entry.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"[{section}] {key}: must be text")
    lines = [line.strip() for line in value.strip().splitlines()]
    return "\n".join(lines) or None


def _check_keys(entry: dict, allowed: tuple[str, ...], section: str) -> None:
    unknown = sorted(set(entry) - set(allowed))
    if unknown:
        raise ValueError(f"[{section}]: unknown setting(s) {', '.join(unknown)}")


@dataclass(frozen=True)
class Privacy:
    """`[privacy]`: the organisation's part of the privacy notice (WM-153): the short public part at
    `/datenschutz` and the team part at `/datenschutz/team`.

    Everything the app itself does (what it stores, how long, where data goes) is described from the
    code (`metrics.web.privacy`); only who is responsible and the legal wording come from here. A
    missing value shows a marked placeholder on the page and a notice for admins; without `updated`
    the pages are marked as a draft.
    """

    responsible: str | None = None  # name and address, several lines
    contact_email: str | None = None
    hosting: str | None = None  # who runs the server and where
    legal_basis: str | None = None  # the legal basis wording, checked by the organisation (team part)
    legal_basis_visitors: str | None = None  # optional: for visitors of the public pages, else legal_basis
    supervisory_authority: str | None = None  # name and address, several lines
    dpo: str | None = None  # data protection officer (optional), several lines
    updated: dt.date | None = None

    REQUIRED = ("responsible", "contact_email", "hosting", "legal_basis", "supervisory_authority")

    @property
    def missing(self) -> list[str]:
        return [key for key in self.REQUIRED if getattr(self, key) is None]

    @property
    def draft(self) -> bool:
        return self.updated is None

    @property
    def visitors_legal_basis(self) -> str | None:
        """The legal basis shown in the public part: its own wording if set, else the common one."""
        return self.legal_basis_visitors or self.legal_basis


PRIVACY_TEXT_KEYS = (
    "responsible",
    "contact_email",
    "hosting",
    "legal_basis",
    "legal_basis_visitors",
    "supervisory_authority",
    "dpo",
)


def load_privacy(config: dict) -> Privacy:
    entry = config.get("privacy") or {}
    _check_keys(entry, (*PRIVACY_TEXT_KEYS, "updated"), "privacy")
    updated = entry.get("updated")
    if isinstance(updated, str):
        try:
            updated = dt.date.fromisoformat(updated.strip()) if updated.strip() else None
        except ValueError as error:
            raise ValueError("[privacy] updated: a date such as 2026-12-01") from error
    elif isinstance(updated, dt.datetime):
        updated = updated.date()
    elif updated is not None and not isinstance(updated, dt.date):
        raise ValueError("[privacy] updated: a date such as 2026-12-01")
    return Privacy(**{key: _text(entry, key, "privacy") for key in PRIVACY_TEXT_KEYS}, updated=updated)


@dataclass(frozen=True)
class Imprint:
    """`[imprint]`: the Impressum (`/impressum`, § 5 DDG). Missing required values show a marked
    placeholder on the page and a notice for admins."""

    name: str | None = None  # legal name and form
    address: str | None = None  # several lines
    represented_by: str | None = None  # several lines
    register: str | None = None  # register court and number
    email: str | None = None
    phone: str | None = None
    vat_id: str | None = None
    responsible_content: str | None = None  # several lines
    extra: str | None = None  # any further text the organisation wants

    REQUIRED = ("name", "address", "represented_by", "register", "email")

    @property
    def missing(self) -> list[str]:
        return [key for key in self.REQUIRED if getattr(self, key) is None]


IMPRINT_KEYS = (
    "name",
    "address",
    "represented_by",
    "register",
    "email",
    "phone",
    "vat_id",
    "responsible_content",
    "extra",
)


def load_imprint(config: dict) -> Imprint:
    entry = config.get("imprint") or {}
    _check_keys(entry, IMPRINT_KEYS, "imprint")
    return Imprint(**{key: _text(entry, key, "imprint") for key in IMPRINT_KEYS})


@dataclass(frozen=True)
class ProjectList:
    """A project's own Slack List (e.g. JugendLab), transferred once with `metrics transfer-slack`.

    One item per session. `columns` maps fields (as in `[slack.columns]`) to the List's column
    names; `defaults` gives the value of a field the List has no column for (the same for every
    item, e.g. the context); `origins` maps a municipality to the column(s) holding its number of
    participants (Herkunft).
    """

    label: str
    columns: dict[str, str]
    defaults: dict[str, str] = field(default_factory=dict)
    origins: dict[str, tuple[str, ...]] = field(default_factory=dict)
    ignored_columns: frozenset[str] = frozenset()


def load_project_list(slack: dict) -> ProjectList | None:
    entry = slack.get("project_list")
    if not entry:
        return None
    fields = set(DEFAULT_SLACK_COLUMNS) | set(OPTIONAL_SLACK_FIELDS)
    columns = {str(k): str(v) for k, v in (entry.get("columns") or {}).items()}
    defaults = {str(k): str(v) for k, v in (entry.get("defaults") or {}).items()}
    unknown = sorted((set(columns) | set(defaults)) - fields)
    if unknown:
        raise ValueError(f"[slack.project_list]: unknown field(s) {', '.join(unknown)}")
    if "date" not in columns:
        raise ValueError("[slack.project_list.columns]: the List needs a date column")
    if "context" not in columns and "context" not in defaults:
        raise ValueError("[slack.project_list]: set a context column or a default context")
    both = sorted(set(columns) & set(defaults))
    if both:
        raise ValueError(f"[slack.project_list]: {', '.join(both)} has a column and a default")
    origins = {
        clean_name(municipality): tuple([names] if isinstance(names, str) else names)
        for municipality, names in (entry.get("origins") or {}).items()
    }
    return ProjectList(
        label=str(entry.get("label") or "Projekt-Liste"),
        columns=columns,
        defaults=defaults,
        origins=origins,
        ignored_columns=frozenset(entry.get("ignored_columns", [])),
    )


@dataclass(frozen=True)
class WorkloadRule:
    """How the Team page estimates the working hours of a Termin (`PROPOSAL.md` 4.3, WM-131).

    Per person on the Termin, lead and support apart:

        lead:    course hours × lead factor + preparation (factor × course hours) + fixed hours + travel
        support: course hours × support factor                                    + fixed hours + travel

    These are the defaults (Alex, 2026-11-16: preparation 0.5 × the course hours, +1 h for the lead,
    +0.5 h for support). A course may override each value; a Format's own fixed
    hours replace the lead's default, a place's travel time is added for everyone on the Termin
    (`metrics.planning.workload`).
    """

    lead_factor: Decimal = Decimal("1.0")
    lead_overhead: Decimal = Decimal("1.0")
    support_factor: Decimal = Decimal("1.0")
    support_overhead: Decimal = Decimal("0.5")
    preparation_factor: Decimal = Decimal("0.5")


WORKLOAD_KEYS = {
    "lead_factor": "lead_factor",
    "lead_overhead_hours": "lead_overhead",
    "support_factor": "support_factor",
    "support_overhead_hours": "support_overhead",
    "preparation_factor": "preparation_factor",
}


def load_workload(config: dict) -> WorkloadRule:
    entry = config.get("workload") or {}
    unknown = sorted(set(entry) - set(WORKLOAD_KEYS))
    if unknown:
        raise ValueError(f"[workload]: unknown setting(s) {', '.join(unknown)}")
    values = {}
    for key, name in WORKLOAD_KEYS.items():
        if key not in entry:
            continue
        try:
            value = Decimal(str(entry[key]))
        except InvalidOperation as error:
            raise ValueError(f"[workload] {key}: not a number") from error
        if not value.is_finite() or not 0 <= value <= 100:
            raise ValueError(f"[workload] {key}: must be between 0 and 100")
        values[name] = value
    return WorkloadRule(**values)


@dataclass(frozen=True)
class Instance:
    path: Path
    school_year_start_month: int
    teacher_contexts: frozenset[str]
    slack_columns: dict[str, str]
    slack_ignored_columns: frozenset[str]
    locations: dict[str, bool]
    names: NameMappings
    theme: Theme
    instructor_aliases: dict[str, str] = field(default_factory=dict)
    instructor_ranking: bool = False
    course_workload: bool = False  # the Arbeitszeit panel on the course page (WM-172)
    location_school_types: dict[str, str] = field(default_factory=dict)
    location_municipalities: dict[str, str] = field(default_factory=dict)
    location_coordinates: dict[str, tuple[float, float]] = field(default_factory=dict)  # (lat, lon)
    # Every place of the location list with its address ("" where none is kept on purpose).
    location_addresses: dict[str, str] = field(default_factory=dict)
    school_types: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SCHOOL_TYPES))
    map: MapConfig | None = None
    projects: list[Project] = field(default_factory=list)
    # Transfer from Slack: a project's own List, and List status -> stage beyond the defaults.
    slack_project_list: ProjectList | None = None
    slack_stages: dict[str, str] = field(default_factory=dict)
    workload: WorkloadRule = field(default_factory=WorkloadRule)
    messages: Messages = field(default_factory=Messages)
    privacy: Privacy = field(default_factory=Privacy)
    imprint: Imprint = field(default_factory=Imprint)

    def project(self, slug: str) -> Project | None:
        return next((p for p in self.projects if p.slug == slug), None)

    def instructor_key(self, recorded: str | None) -> str | None:
        """The person behind a recorded instructor value (first name or Slack user ID)."""
        cleaned = clean_name(recorded)
        return self.instructor_aliases.get(cleaned, cleaned) or None

    def location_is_school(self, location: str | None) -> bool | None:
        """True/False if the location is listed, None if unknown or empty."""
        return self.locations.get(clean_name(location))

    def school_type(self, location: str | None) -> str | None:
        """School type code of a listed school (e.g. "GS"), None if not set."""
        return self.location_school_types.get(clean_name(location))

    def municipality(self, location: str | None) -> str | None:
        """Municipality of a listed location, None if not set (e.g. "Online")."""
        return self.location_municipalities.get(clean_name(location))


def _read_toml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("rb") as f:
        return tomllib.load(f)


def _read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_theme(instance_dir: Path) -> Theme:
    path = instance_dir / "theme" / "tokens.toml"
    if not path.exists():
        path = DEFAULT_THEME
    tokens = _read_toml(path)
    fonts = tokens.get("font", {})
    categories = tokens.get("categories", {})
    palette = list(tokens.get("palette", {}).get("categorical") or [])
    return Theme(
        heading_font=fonts.get("heading", "monospace"),
        body_font=fonts.get("body", "sans-serif"),
        font_files=fonts.get("files", []),
        colors=tokens.get("color", {}),
        bar_opacity=float(tokens.get("chart", {}).get("bar_opacity", 0.9)),
        category_order=categories.get("order", []),
        category_colors=categories.get("colors", {}),
        palette=palette or ["#4477aa", "#ee6677", "#ccbb44", "#228833"],
        palette_configured=bool(palette),
        base_dir=path.parent,
        **({"map_gradient": tokens["map"]["gradient"]} if tokens.get("map", {}).get("gradient") else {}),
    )


def load_map(instance_dir: Path, config: dict) -> MapConfig | None:
    settings = config.get("map", {})
    if not settings.get("geojson"):
        return None
    return MapConfig(
        title=settings.get("title", "Gemeinden"),
        attribution=settings.get("attribution", ""),
        municipalities=load_municipalities(instance_dir / settings["geojson"]),
        outside_label=settings.get("outside_label", "Außerhalb des Kartengebiets"),
        labels=dict(settings.get("labels") or {}),
    )


def load_instance(instance_dir: Path) -> Instance:
    config = _read_toml(instance_dir / "config.toml")
    slack = config.get("slack", {})
    location_rows = _read_csv(instance_dir / "seeds" / "locations.csv")
    locations = {
        clean_name(row["name"]): row["school"].strip().lower() in ("ja", "yes", "true", "1")
        for row in location_rows
    }
    # Optional columns: older seed files have only name and school.
    school_types = {
        clean_name(row["name"]): row["school_type"].strip()
        for row in location_rows
        if (row.get("school_type") or "").strip()
    }
    municipalities = {
        clean_name(row["name"]): clean_name(row["municipality"])
        for row in location_rows
        if clean_name(row.get("municipality"))
    }
    coordinates = {
        clean_name(row["name"]): (float(row["lat"]), float(row["lon"]))
        for row in location_rows
        if (row.get("lat") or "").strip() and (row.get("lon") or "").strip()
    }
    # School types: seeds/school_types.csv (row order = chart order), else the defaults.
    school_type_rows = _read_csv(instance_dir / "seeds" / "school_types.csv")
    school_type_labels = (
        {row["code"].strip(): row["label"].strip() for row in school_type_rows}
        if school_type_rows
        else dict(DEFAULT_SCHOOL_TYPES)
    )
    mappings = instance_dir / "mappings"
    names = NameMappings(
        context_aliases={clean_name(r["alias"]): r["canonical"] for r in _read_csv(mappings / "kontext.csv")},
        context_from_course={
            clean_name(r["kursname"]): r["canonical"] for r in _read_csv(mappings / "kontext_inferred.csv")
        },
        course_aliases={clean_name(r["alias"]): r["canonical"] for r in _read_csv(mappings / "kursname.csv")},
        location_aliases={clean_name(r["alias"]): r["canonical"] for r in _read_csv(mappings / "ort.csv")},
    )
    return Instance(
        path=instance_dir,
        school_year_start_month=int(config.get("calendar", {}).get("school_year_start_month", 8)),
        teacher_contexts=frozenset(config.get("target_groups", {}).get("teacher_contexts", [])),
        slack_columns={**DEFAULT_SLACK_COLUMNS, **slack.get("columns", {})},
        slack_ignored_columns=frozenset(slack.get("ignored_columns", [])),
        locations=locations,
        names=names,
        theme=load_theme(instance_dir),
        instructor_aliases={
            clean_name(r["alias"]): r["slack_id"].strip()
            for r in _read_csv(instance_dir / "seeds" / "instructors.csv")
        },
        # Internal view; keep it off for anything public.
        instructor_ranking=bool(config.get("features", {}).get("instructor_ranking", False)),
        course_workload=bool(config.get("features", {}).get("course_workload", False)),
        location_school_types=school_types,
        location_municipalities=municipalities,
        location_coordinates=coordinates,
        location_addresses={clean_name(row["name"]): clean_name(row.get("address")) for row in location_rows},
        school_types=school_type_labels,
        map=load_map(instance_dir, config),
        projects=load_projects(config),
        slack_project_list=load_project_list(slack),
        slack_stages={str(k): str(v) for k, v in (slack.get("stages") or {}).items()},
        workload=load_workload(config),
        messages=load_messages(config),
        privacy=load_privacy(config),
        imprint=load_imprint(config),
    )


@lru_cache
def get_instance() -> Instance:
    return load_instance(get_settings().instance_dir)
