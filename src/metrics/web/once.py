"""Every form acts once (WM-186): a second POST of the same rendered form does not act again.

Every form carries a one-time token next to the CSRF token (`form_fields` in the templates, a new
token for each rendered form). The first POST with a token claims it by inserting a `form_tokens`
row on a connection of its own and keeps that transaction open while the route runs; the row is
committed with the route's result (status and redirect), or rolled back when the route refuses or
fails. A second POST with the same token, whatever its other fields, waits on the row's unique key
until the first ends, then answers with the first one's result (the same redirect) instead of
running the route; after a refusal or a failure it runs normally.

Why not the route's own transaction: the routes open and commit their own sessions, sometimes more
than one, and write the calendar after their commit. Claiming the token before the route runs stops
the repeat before it does anything, calendar included; the claim is committed after the route's
commit, so the window where both could act is a crash between the two commits.

Pieces: `claim_form` (an app-wide dependency after the access rule and the CSRF check, so refused
requests never claim) and `FormOnce` (middleware that commits or rolls back the claim when the
response starts). POSTs without a token (login, logout) are not guarded.
"""

import json
import re
import secrets
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import anyio.to_thread
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from markupsafe import Markup, escape
from sqlalchemy import Connection, create_engine, insert, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError

from metrics.config import get_settings
from metrics.db import WEB_THREADS, FormToken
from metrics.web.common import templates
from metrics.web.security import CSRF_FIELD, SAFE_METHODS

FIELD = "form_token"
SCOPE_KEY = "metrics.form_claim"
TOKEN = re.compile(r"[A-Za-z0-9_-]{20,64}")
# How long a repeat waits for the first request (a series with calendar blockers took ~19 s).
WAIT = "120s"
AGAIN = "Schon gesendet, nicht noch einmal ausgeführt."
BUSY = "Dieses Formular wird noch bearbeitet. Bitte kurz warten und die Seite neu laden."
TABLE = FormToken.__table__


# --- in the templates --------------------------------------------------------------------------


def form_token() -> Markup:
    """The hidden one-time token field; a new token on every call, so one per rendered form."""
    return Markup('<input type="hidden" name="{}" value="{}">').format(FIELD, secrets.token_urlsafe(24))


def form_fields(csrf_token: str) -> Markup:
    """The hidden fields every form carries: the CSRF token and the one-time form token."""
    csrf = Markup('<input type="hidden" name="{}" value="{}">').format(CSRF_FIELD, escape(csrf_token))
    return csrf + form_token()


templates.env.globals["form_fields"] = form_fields
templates.env.globals["form_token"] = form_token


# --- claiming a token --------------------------------------------------------------------------


@lru_cache
def _engine(url: str) -> Engine:
    # A pool of its own: a repeat waiting on a claim never takes a connection the routes need.
    return create_engine(
        url, pool_pre_ping=True, pool_size=2, max_overflow=WEB_THREADS, connect_args={"connect_timeout": 10}
    )


@dataclass
class Claim:
    """A claimed token: the open transaction that holds its row until `finish`."""

    connection: Connection
    token: str

    def finish(self, status: int | None, location: str | None) -> None:
        """Commit the result if the request acted (below 400), otherwise drop the claim."""
        try:
            if status is not None and status < 400:
                self.connection.execute(
                    update(TABLE).where(TABLE.c.token == self.token).values(status=status, location=location)
                )
                self.connection.commit()
            else:
                self.connection.rollback()
        finally:
            self.connection.close()


@dataclass
class Done:
    """The token was used by a request that has finished: its result."""

    status: int
    location: str | None


def claim(token: str, path: str, holder: list[Claim]) -> Done | None:
    """Claim `token`, waiting while another request holds it. The claim goes into `holder` from
    this thread, so a cancelled request cannot lose it; a finished first request gives its result."""
    connection = _engine(get_settings().database_url).connect()
    try:
        connection.execute(text(f"SET LOCAL lock_timeout = '{WAIT}'"))
        connection.execute(insert(TABLE).values(token=token, path=path[:500]))
        holder.append(Claim(connection, token))
        return None
    except IntegrityError:
        connection.rollback()
        row = connection.execute(select(TABLE.c.status, TABLE.c.location).where(TABLE.c.token == token)).one()
        connection.close()
        return Done(row.status, row.location)
    except OperationalError:  # lock_timeout: the first request is still running
        connection.close()
        raise HTTPException(409, BUSY) from None
    except BaseException:
        connection.close()
        raise


def _token(body: bytes) -> str | None:
    """The form's token: the first one, the form's own (a nested panel may carry a second)."""
    sent = parse_qs(body.decode(errors="replace")).get(FIELD) or [""]
    return sent[0] if TOKEN.fullmatch(sent[0]) else None


class AlreadySent(Exception):  # noqa: N818 (a signal, not an error)
    """Raised by `claim_form` for a repeat: the app answers with the first request's result."""

    def __init__(self, done: Done):
        self.done = done


async def claim_form(request: Request) -> None:
    """App-wide dependency, after the access rule and the CSRF check: claim the form's token."""
    if request.method in SAFE_METHODS or request.headers.get("content-type", "").startswith("multipart/"):
        return
    token = _token(await request.body())
    holder = request.scope.get(SCOPE_KEY)
    if token is None or holder is None:
        return
    done = await anyio.to_thread.run_sync(claim, token, request.url.path, holder)
    if done is not None:
        raise AlreadySent(done)


def _with_note(location: str) -> str:
    """The first request's redirect, with a note that this one did nothing."""
    parts = urlsplit(location)
    query = parse_qsl(parts.query, keep_blank_values=True)
    first = next((value for key, value in query if key == "hinweis"), "")
    query = [(k, v) for k, v in query if k != "hinweis"]
    query.append(("hinweis", f"{AGAIN} {first}".strip()))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _same_site_path(value: str | None) -> str | None:
    if not value:
        return None
    parts = urlsplit(value)
    if not parts.path.startswith("/") or parts.path.startswith("//"):
        return None
    return urlunsplit(("", "", parts.path, parts.query, ""))


def answer_again(request: Request, sent: AlreadySent) -> Response:
    """The answer to a repeat: the first request's redirect; for a first answer that was a page
    (htmx panels), a short note for htmx or the page the form was sent from."""
    done = sent.done
    if 300 <= done.status < 400 and done.location:
        return RedirectResponse(_with_note(done.location), status_code=303)
    if request.headers.get("hx-request"):
        return Response(status_code=204, headers={"HX-Trigger": json.dumps({"toast": AGAIN})})
    back = _same_site_path(request.headers.get("referer")) or "/mein-bereich"
    return RedirectResponse(_with_note(back), status_code=303)


class FormOnce:
    """ASGI middleware: commit or roll back the request's claim when its response starts, so a
    repeat waiting on the token gets the result before this response leaves."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        holder: list[Claim] = []
        scope[SCOPE_KEY] = holder

        async def finish(status: int | None, location: str | None) -> None:
            # Shielded: a client that went away must not leave the claim's transaction open.
            with anyio.CancelScope(shield=True):
                while holder:
                    await anyio.to_thread.run_sync(holder.pop().finish, status, location)

        async def send_after_claim(message):
            if message["type"] == "http.response.start" and holder:
                headers = dict(message.get("headers", []))
                location = headers.get(b"location")
                await finish(message["status"], location.decode("latin-1") if location else None)
            await send(message)

        try:
            await self.app(scope, receive, send_after_claim)
        finally:
            await finish(None, None)  # no response: the request failed, the claim goes
