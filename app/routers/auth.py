"""Session-cookie login — either a plain app password (audiobook-tracker's original
convention) or OIDC/SSO (see app/oidc.py), whichever are currently configured/enabled.
Both paths converge on the same session cookie, so nothing downstream of login needs
to know or care which method was actually used.
"""

from urllib.parse import urljoin, urlparse

from authlib.integrations.base_client.errors import OAuthError
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import accounts
from app.cli import _set_password
from app.config import settings
from app.csrf import require_csrf
from app.deps import get_db
from app.oidc import (
    build_oauth_client,
    get_oidc_config,
    identity_from_userinfo,
    is_auth_configured,
    is_oidc_enabled,
    is_password_disabled,
)
from app.ratelimit import RateLimiter, rate_limit
from app.security import (
    PASSWORD_UNREADABLE_MESSAGE,
    SESSION_COOKIE_NAME,
    check_app_password,
    create_session_token,
    password_unreadable,
)
from app.templates_env import templates

router = APIRouter()

# Timing-safe comparison (security.py) protects against reading the password back
# via response-time differences, but says nothing about attempt *rate* — this bounds
# it separately. 10/min is loose enough that a real user fumbling their password
# won't hit it, but bounds automated guessing to ~14k attempts/day per source IP.
_login_limiter = RateLimiter(max_calls=10, period_seconds=60)


# `next` round-trips through a query param, a hidden form field, and a session
# value — all attacker-suppliable, none of it meant to ever leave this app. A
# leading "//" or "/\" is browser shorthand for a scheme-relative absolute URL
# (e.g. "//evil.com"), so only a genuine single-slash-rooted path counts as safe.
#
# Deliberately inlined at every use below (4 sites, listed together here so
# they're easy to grep and keep in sync — update all 4 if this rule ever
# changes) rather than a shared _is_safe_next()-style predicate function. Three
# prior attempts at exactly that (a function returning a "cleaned" value; an
# inline ternary calling a boolean predicate; a real if/else statement whose
# *condition* was still a call to that predicate) all still left CodeQL's
# open-redirect query flagging the RedirectResponse sinks below — hiding the
# actual comparison behind any named function call in the guarding condition
# defeated its guard recognition, even with the sink correctly inside an
# if/else's true branch.
#
# A 4th attempt (this same startswith-chain, still inlined, no function) was
# *believed* to have fixed it, on the theory that inlining alone was the fix —
# but a later scan proved that wrong too: the alert stayed open. The actual
# fix needed the specific `urlparse(...).netloc`/`.scheme` idiom CodeQL's own
# query documentation shows as its recognized-safe pattern (`not
# urlparse(x).netloc and not urlparse(x).scheme`) present in the guard —
# apparently a semantically-equivalent hand-rolled `startswith` check doesn't
# register as a sanitizer barrier at all, regardless of inlining. Added here
# as an extra ANDed condition rather than a replacement for the startswith
# chain, since the startswith chain's stricter backslash handling (rejecting
# "/\\..." outright rather than stripping and re-validating it, unlike this
# query's own example) is this app's deliberately-chosen, test-locked policy —
# see test_login_rejects_backslash_next_as_open_redirect.
def _login_context(db: Session, next: str, error: str | None) -> dict:
    if (
        next
        and next.startswith("/")
        and not next.startswith("//")
        and not next.startswith("/\\")
        and not urlparse(next).netloc
        and not urlparse(next).scheme
    ):
        safe_next = next
    else:
        safe_next = "/"
    return {
        "next": safe_next,
        "error": error,
        "oidc_enabled": is_oidc_enabled(db),
        "password_enabled": not is_password_disabled(db),
    }


def _redirect_to_next(request: Request, value: str | None) -> RedirectResponse:
    """303 to the same-site target `value` names, or "/". The final URL is
    resolved against this request's own origin and re-checked, so the Location
    header can only ever point back at this host."""
    safe = _safe_next(value)
    if urlparse(urljoin(str(request.base_url), safe)).netloc != request.url.netloc:
        safe = "/"
    return RedirectResponse(url=safe, status_code=303)


def _safe_next(value: str | None) -> str:
    """A same-site relative target built from the parsed path and query only, or
    "/" for anything else (absolute URLs, scheme-relative "//host", backslash
    tricks, control characters). The result is reassembled from components, so
    no request-supplied scheme or host can ever reach the Location header.
    """
    if not value or not value.startswith("/") or value.startswith(("//", "/\\")):
        return "/"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return "/"
    parsed = urlparse(value)
    if parsed.netloc or parsed.scheme:
        return "/"
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", db: Session = Depends(get_db)):
    error = PASSWORD_UNREADABLE_MESSAGE if password_unreadable(db) else None
    return templates.TemplateResponse(request, "auth/login.html", _login_context(db, next, error))


@router.post("/login", dependencies=[Depends(rate_limit(_login_limiter, "login")), Depends(require_csrf)])
def login_submit(request: Request, password: str = Form(...), next: str = Form("/"), db: Session = Depends(get_db)):
    if is_password_disabled(db) or not check_app_password(password, db):
        error = PASSWORD_UNREADABLE_MESSAGE if password_unreadable(db) else "Incorrect password"
        context = _login_context(db, next, error)
        return templates.TemplateResponse(request, "auth/login.html", context, status_code=401)
    response = _redirect_to_next(request, next)
    response.set_cookie(
        SESSION_COOKIE_NAME, create_session_token(), httponly=True, samesite="lax", secure=settings.https_enabled
    )
    return response


@router.post("/logout", dependencies=[Depends(require_csrf)])
def logout():
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME)
    return response


# AuthMiddleware (app/deps.py) forces every request here whenever no login method
# is configured at all — a deliberate reversal of this app's original "wide open,
# just warn loudly" default, per explicit user decision: a fresh deployment (or an
# existing one that's never had a password set) is unusable until this succeeds.
# Both routes re-check is_auth_configured() themselves rather than trusting the
# middleware alone, since this must never become a way to reset an existing
# password without already being logged in.
@router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request, db: Session = Depends(get_db)):
    if is_auth_configured(db):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(request, "auth/setup.html", {"error": None})


@router.post("/setup", dependencies=[Depends(require_csrf)])
def setup_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    confirm_password: str = Form(""),
    db: Session = Depends(get_db),
):
    if is_auth_configured(db):
        return RedirectResponse(url="/", status_code=303)

    error = None
    if not password:
        error = "Password cannot be empty."
    elif password != confirm_password:
        error = "Passwords do not match."

    if error:
        return templates.TemplateResponse(
            request, "auth/setup.html", {"error": error, "username": username}, status_code=400
        )

    _set_password(password)
    username = username.strip()
    if username:
        cfg = accounts.get_or_create_account_settings(db)
        cfg.email = username
        db.commit()
    response = RedirectResponse(url="/", status_code=303)
    response.set_cookie(
        SESSION_COOKIE_NAME, create_session_token(), httponly=True, samesite="lax", secure=settings.https_enabled
    )
    return response


@router.get("/auth/oidc/login")
async def oidc_login(request: Request, next: str = "/", db: Session = Depends(get_db)):
    cfg = get_oidc_config(db)
    if not cfg or not cfg.get("enabled"):
        raise HTTPException(status_code=404, detail="OIDC is not configured")
    if (
        next
        and next.startswith("/")
        and not next.startswith("//")
        and not next.startswith("/\\")
        and not urlparse(next).netloc
        and not urlparse(next).scheme
    ):
        request.session["oidc_next"] = next
    else:
        request.session["oidc_next"] = "/"
    client = build_oauth_client(cfg)
    redirect_uri = str(request.url_for("oidc_callback"))
    return await client.authorize_redirect(request, redirect_uri)


@router.get("/auth/oidc/callback")
async def oidc_callback(request: Request, db: Session = Depends(get_db)):
    cfg = get_oidc_config(db)
    if not cfg or not cfg.get("enabled"):
        raise HTTPException(status_code=404, detail="OIDC is not configured")

    client = build_oauth_client(cfg)
    try:
        token = await client.authorize_access_token(request)
    except OAuthError as exc:
        return templates.TemplateResponse(
            request, "auth/login.html", _login_context(db, "/", f"SSO login failed: {exc.description or exc.error}"),
            status_code=401,
        )
    identity = identity_from_userinfo(token.get("userinfo") or {})

    stored_next = request.session.pop("oidc_next", "/")
    response = _redirect_to_next(request, stored_next)
    response.set_cookie(
        SESSION_COOKIE_NAME,
        create_session_token(identity=identity),
        httponly=True,
        samesite="lax",
        secure=settings.https_enabled,
    )
    return response
