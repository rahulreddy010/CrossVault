import re
import secrets
from collections import deque
from math import ceil
from threading import Lock
from time import monotonic

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.templating import Jinja2Templates

from crossvault.core.database import get_db
from crossvault.core.passwords import hash_password, verify_password
from crossvault.core.security import get_csrf_token, validate_csrf_token


EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 8
_LOGIN_FAILURES: dict[tuple[str, str], deque[float]] = {}
_LOGIN_LOCK = Lock()
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


def _login_bucket(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _check_login_limit(request: Request, scope: str) -> tuple[str, str]:
    bucket = (scope, _login_bucket(request))
    now = monotonic()
    with _LOGIN_LOCK:
        failures = _LOGIN_FAILURES.setdefault(bucket, deque())
        while failures and now - failures[0] >= LOGIN_WINDOW_SECONDS:
            failures.popleft()
        if len(failures) >= LOGIN_MAX_FAILURES:
            retry_after = max(1, ceil(LOGIN_WINDOW_SECONDS - (now - failures[0])))
            raise HTTPException(
                status_code=429,
                detail="Too many sign-in attempts. Wait before trying again.",
                headers={"Retry-After": str(retry_after)},
            )
    return bucket


def _record_failed_login(bucket: tuple[str, str]) -> None:
    now = monotonic()
    with _LOGIN_LOCK:
        failures = _LOGIN_FAILURES.setdefault(bucket, deque())
        while failures and now - failures[0] >= LOGIN_WINDOW_SECONDS:
            failures.popleft()
        failures.append(now)


def _clear_failed_logins(bucket: tuple[str, str]) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(bucket, None)


def make_auth_router(templates: Jinja2Templates, model, session_key: str, destination_for, provision=None, resume_login=None):
    """Share form validation and throttling while keeping identity stores separate."""
    router = APIRouter()

    def _render(request: Request, page: str, *, status_code: int = 200, message: str | None = None) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name=page,
            context={"csrf_token": get_csrf_token(request), "message": message},
            status_code=status_code,
        )


    @router.get("/register", response_class=HTMLResponse, name="register")
    def register_page(request: Request) -> HTMLResponse:
        return _render(request, "auth/register.html")


    @router.post("/register", response_class=HTMLResponse, response_model=None)
    def register(
        request: Request,
        full_name: str = Form(..., max_length=120),
        email: str = Form(..., max_length=255),
        password: str = Form(..., max_length=128),
        password_confirm: str = Form(..., max_length=128),
        csrf_token: str = Form(...),
        db: Session = Depends(get_db),
    ) -> HTMLResponse | RedirectResponse:
        validate_csrf_token(request, csrf_token)
        normalized_name = full_name.strip()
        normalized_email = email.strip().lower()

        error = None
        if len(normalized_name) < 2:
            error = "Enter your name (at least 2 characters)."
        elif not EMAIL_PATTERN.fullmatch(normalized_email):
            error = "Enter a valid email address."
        elif len(password) < 12:
            error = "Use a password with at least 12 characters."
        elif password != password_confirm:
            error = "The passwords do not match."
        elif db.scalar(select(model.id).where(func.lower(model.email) == normalized_email)) is not None:
            error = "An account with that email already exists."
        if error:
            return _render(request, "auth/register.html", status_code=400, message=error)

        user = model(full_name=normalized_name, email=normalized_email, password_hash=hash_password(password))
        db.add(user)
        try:
            db.flush()
            if provision:
                provision(db, user.id)
            db.commit()
        except IntegrityError:
            db.rollback()
            return _render(request, "auth/register.html", status_code=400, message="An account with that email already exists.")

        request.session.clear()
        request.session[session_key] = user.id
        get_csrf_token(request)
        return RedirectResponse(url=destination_for(user), status_code=303)


    @router.get("/login", response_class=HTMLResponse, name="login")
    def login_page(request: Request) -> HTMLResponse:
        return _render(request, "auth/login.html")


    @router.post("/login", response_class=HTMLResponse, response_model=None)
    def login(
        request: Request,
        email: str = Form(..., max_length=255),
        password: str = Form(..., max_length=128),
        csrf_token: str = Form(...),
        db: Session = Depends(get_db),
    ) -> HTMLResponse | RedirectResponse:
        validate_csrf_token(request, csrf_token)
        login_bucket = _check_login_limit(request, session_key)
        normalized_email = email.strip().lower()
        user = db.scalar(select(model).where(func.lower(model.email) == normalized_email))
        verified = verify_password(password, user.password_hash if user is not None else _DUMMY_PASSWORD_HASH)
        if user is None or not user.is_active or not verified:
            _record_failed_login(login_bucket)
            return _render(request, "auth/login.html", status_code=401, message="Email or password is incorrect.")

        _clear_failed_logins(login_bucket)
        destination = resume_login(request, user) if resume_login else None
        request.session.clear()
        request.session[session_key] = user.id
        get_csrf_token(request)
        return RedirectResponse(url=destination or destination_for(user), status_code=303)


    @router.post("/logout")
    def logout(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
        validate_csrf_token(request, csrf_token)
        request.session.clear()
        return RedirectResponse(url="/", status_code=303)

    return router
