from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.templating import Jinja2Templates

from crossvault.core.database import get_db
from crossvault.core.dependencies import get_current_user
from crossvault.core.models import SecurityLog, User
from crossvault.core.passwords import hash_password, verify_password
from crossvault.core.security import get_csrf_token, validate_csrf_token


TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
router = APIRouter(prefix="/customer")
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
PHONE_PATTERN = re.compile(r"^[+()0-9 -]{0,32}$")


def _render_profile(request: Request, user: User, *, status_code: int = 200, message: str | None = None) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request=request,
        name="customer/profile.html",
        context={"user": user, "csrf_token": get_csrf_token(request), "message": message},
        status_code=status_code,
    )


@router.get("/profile", response_class=HTMLResponse, name="customer_profile")
def profile_page(request: Request, user: User = Depends(get_current_user)) -> HTMLResponse:
    return _render_profile(request, user)


@router.post("/profile", response_class=HTMLResponse, response_model=None)
def update_profile(
    request: Request,
    full_name: str = Form(..., max_length=120),
    email: str = Form(..., max_length=255),
    phone: str = Form(default="", max_length=32),
    current_password: str = Form(default="", max_length=128),
    new_password: str = Form(default="", max_length=128),
    new_password_confirm: str = Form(default="", max_length=128),
    csrf_token: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    normalized_name = full_name.strip()
    normalized_email = email.strip().lower()
    normalized_phone = phone.strip()

    error = None
    if len(normalized_name) < 2:
        error = "Enter your name (at least 2 characters)."
    elif not EMAIL_PATTERN.fullmatch(normalized_email):
        error = "Enter a valid email address."
    elif normalized_phone and not PHONE_PATTERN.fullmatch(normalized_phone):
        error = "Use only digits and common phone punctuation in the phone field."
    elif db.scalar(select(User.id).where(func.lower(User.email) == normalized_email, User.id != user.id)) is not None:
        error = "An account with that email already exists."
    elif new_password or new_password_confirm:
        if not verify_password(current_password, user.password_hash):
            error = "Enter your current password to change it."
        elif len(new_password) < 12:
            error = "Use a new password with at least 12 characters."
        elif new_password != new_password_confirm:
            error = "The new passwords do not match."

    if error:
        return _render_profile(request, user, status_code=400, message=error)

    user.full_name = normalized_name
    user.email = normalized_email
    user.phone = normalized_phone or None
    changed_password = bool(new_password)
    if changed_password:
        user.password_hash = hash_password(new_password)
    db.add(SecurityLog(actor_user_id=user.id, event_type="profile_updated", details={"password_changed": changed_password}))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _render_profile(request, user, status_code=400, message="An account with that email already exists.")

    return RedirectResponse(url="/customer/profile?updated=1", status_code=303)
