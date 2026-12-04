"""Helpers shared by the routers: filters from the query string, login state, pages with the sidebar."""

import zlib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import QueryParams

from metrics import analytics, auth, charts, hints, lists, logins, metrics
from metrics.db import Person, Proposal, get_sessionmaker
from metrics.instance import get_instance
from metrics.planning import mine, workflow
from metrics.web import hosts, nav, security

HERE = Path(__file__).parent
TIMEZONE = ZoneInfo("Europe/Berlin")

templates = Jinja2Templates(directory=HERE / "templates")


async def form_body(request: Request) -> bytes:
    """The POST body, read on the event loop. Routes that take it (`body: FormBody`) are plain
    `def` and run in the thread pool, so their database and calendar work never blocks the event
    loop and the other requests (WM-190)."""
    return await request.body()


FormBody = Annotated[bytes, Depends(form_body)]

AVATAR_TONES = 5


def avatar_tone(name: str) -> int:
    """A stable colour slot (0-4) per name, so a person keeps the same avatar colour everywhere."""
    return zlib.crc32((name or "").encode()) % AVATAR_TONES


templates.env.filters["avatar_tone"] = avatar_tone

STAGE_KEYS = {
    "Geplant": "geplant",
    "Bestätigt": "bestaetigt",
    "Durchgeführt": "durchgefuehrt",
    "Abgeschlossen": "abgeschlossen",
    "Abgesagt": "abgesagt",
}
# The `stage_pill` macro's key for a stage, e.g. "Bestätigt" -> "bestaetigt".
templates.env.filters["stage_key"] = lambda stage: STAGE_KEYS.get(stage, "geplant")
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
MONTHS = [
    "Januar", "Februar", "März", "April", "Mai", "Juni",
    "Juli", "August", "September", "Oktober", "November", "Dezember",
]  # fmt: skip
# A date as "Di 17.11.2026".
templates.env.filters["day"] = lambda d: f"{WEEKDAYS[d.weekday()]} {d:%d.%m.%Y}" if d else "–"
# Without the year, as "Di 17.11." (an alternative under its Termin in the course list, WM-139).
templates.env.filters["short_day"] = lambda d: f"{WEEKDAYS[d.weekday()]} {d:%d.%m.}" if d else "–"


def _alt_day(a, t, always: bool = False) -> str:
    """An alternative date of Termin `t` as "Di 19.01.2027", with its times when they differ (WM-139)
    or, with `always`, whenever there are any (the "An welchem Tag?" choice shows every option's)."""
    shown = templates.env.filters["day"](a.date)
    start, end = a.times(t)
    if not (a.own_times(t) or (always and (start or end))):
        return shown
    start, end = (f"{x:%H:%M}" if x else "?" for x in (start, end))
    return f"{shown}, {start}–{end}"


templates.env.filters["alt_day"] = _alt_day


def today() -> date:
    return datetime.now(TIMEZONE).date()


def _date_param(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(400, f"Ungültiges Datum für {name}") from error


def parse_filters(params: QueryParams, detailed: bool = True) -> metrics.Filters:
    """Filters from the query string; the overview (detailed=False) only takes bin and period."""
    bin_name = params.get("bin") or "month"
    preset = params.get("period") or "all"
    if bin_name not in analytics.BINS:
        raise HTTPException(400, "Unbekanntes Zeitraster")
    if preset not in analytics.PRESETS:
        raise HTTPException(400, "Unbekannter Zeitraum")
    return metrics.Filters(
        bin=bin_name,
        preset=preset,
        date_from=_date_param(params.get("from"), "from") if preset == "custom" else None,
        date_to=_date_param(params.get("to"), "to") if preset == "custom" else None,
        categories=params.getlist("category") if detailed else [],
        contexts=params.getlist("context") if detailed else [],
        target_groups=params.getlist("target_group") if detailed else [],
        municipalities=params.getlist("municipality") if detailed else [],
    )


_NOT_LOOKED_UP = object()


def current_login(request: Request) -> auth.Login | None:
    """Who is logged in: the server-side session, looked up once per request."""
    login = getattr(request.state, "login", _NOT_LOOKED_UP)
    if login is _NOT_LOOKED_UP:
        if auth.mode() == "off":
            login = auth.Login(auth.OFF_USER, admin=True, subject="off")
        else:
            login = logins.lookup(request.cookies.get(auth.COOKIE_NAME))
        request.state.login = login
    return login


def page_context(filters: metrics.Filters, **extra) -> dict:
    return {"filters": filters, "bins": analytics.BINS, "presets": analytics.PRESETS, **extra}


def page(request: Request, template: str, context: dict, status_code: int = 200) -> HTMLResponse:
    """A page with the sidebar: login state and the links this person may open."""
    login = current_login(request)
    counts: dict[str, int] = {}
    projects: list = []
    photo = None
    if login:
        reference = list_state(login)
        counts |= reference.counts
        projects = reference.projects
        photo = reference.photo
    front = hosts.on_front_host(request)
    sidebar = {
        # The front address (FRONT_URL, WM-154) is a site of its own: no sidebar, full width, and the
        # team login in the footer. The login and "Abgemeldet" pages pass bare=True themselves.
        "bare": front,
        "wide": front,
        "team_login": front,
        "login": login,
        "login_photo": photo,
        "nav": nav.sidebar(login, request.url.path, counts, projects),
        "front_href": hosts.front_href(request),
        "brand": hosts.brand(request),
        "login_href": hosts.login_href(request),
        "auth_off": auth.mode() == "off",
        "path": request.url.path,
        "csrf_token": security.csrf_token(request),
    }
    response = templates.TemplateResponse(request, template, {**sidebar, **context}, status_code=status_code)
    security.remember_csrf_token(request, response)
    return response


@dataclass(frozen=True)
class ListState:
    projects: list  # project pages, from the contexts (WM-101)
    counts: dict[str, int]  # proposed entries per list, open hints and proposals for "Prüfen"
    photo: str | None = None  # the logged-in person's picture for the sidebar avatar


def list_state(login: auth.Login | None = None) -> ListState:
    """Project pages and the counters for the sidebar; empty if the database is unreachable. A
    login with a subject also gets its open tasks for Mein Bereich (`mine.task_count`)."""
    try:
        with get_sessionmaker()() as session:
            counts = lists.proposed_counts(session)
            found = hints.sidebar_counts(session)
            open_proposals = session.scalar(
                select(func.count()).select_from(Proposal).where(Proposal.decision.is_(None))
            )
            counts |= workflow.sidebar_counts(session)
            photo = None
            if login is not None and login.subject:
                counts["mine_open"] = mine.task_count(session, login.subject, today())
                me = session.scalars(select(Person).where(Person.login_subject == login.subject)).first()
                photo = me.photo if me else None
            counts |= {
                "hints_high": found["hints_high"],
                "pruefen_open": (open_proposals or 0) + found["hints_medium"],
            }
            return ListState(lists.projects(session), counts, photo)
    except SQLAlchemyError:
        return ListState([], {})


def public_base(request: Request) -> str:
    """The address people use to open the app (for links in calendar entries)."""
    return auth.get_settings().public_url or str(request.base_url).rstrip("/")


def sessions_over_time(filters: metrics.Filters) -> JSONResponse:
    """Chart and key figures for the overview and the analysis page."""
    instance = get_instance()
    with get_sessionmaker()() as session:
        rows, (period_from, period_to) = analytics.count_by_date_and_category(
            session, filters, today(), instance.school_year_start_month
        )
        totals = metrics.totals(session, filters, today(), instance.school_year_start_month)
    segments = analytics.aggregate(rows, filters.bin, instance.school_year_start_month)
    dates = [row[0] for row in rows]
    caption = analytics.period_caption(min(dates), max(dates)) if dates else ""
    return JSONResponse(
        {
            "spec": charts.sessions_over_time(segments, filters.bin, instance.theme, caption),
            "meta": {
                "count": sum(row[2] for row in rows),
                "first": min(dates).isoformat() if dates else None,
                "last": max(dates).isoformat() if dates else None,
                "period_from": period_from.isoformat() if period_from else None,
                "period_to": period_to.isoformat() if period_to else None,
                "totals": totals.__dict__,
            },
        }
    )
