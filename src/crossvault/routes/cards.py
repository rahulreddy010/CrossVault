import hashlib
import re
import secrets
from typing import Literal
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.templating import Jinja2Templates

from crossvault.core.database import get_db
from crossvault.core.dependencies import get_current_user
from crossvault.core.models import Bank, BinIinMapping, Card, SecurityLog, User
from crossvault.core.security import card_fingerprint, get_csrf_token, validate_csrf_token
from crossvault.services.accounts import customer_account_id
from crossvault.services.cards import ISSUER_PREFIX, block_card, issue_card, log_card, revoke_approvals


TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
router = APIRouter(prefix="/customer")
CARD_NUMBER_PATTERN = re.compile(r"^[0-9]{13,19}$")


def _lock_owner(db: Session, user: User) -> None:
    owner = db.get(User, user.id, with_for_update=True, populate_existing=True)
    if owner is None or not owner.is_active or owner.role != "customer":
        raise HTTPException(403, "An active customer account is required.")


def _render_cards(
    request: Request,
    db: Session,
    user: User,
    *,
    status_code: int = 200,
    message: str | None = None,
    issued_number: str | None = None,
) -> HTMLResponse:
    cards = db.scalars(
        select(Card)
        .where(Card.owner_id == user.id)
        .options(selectinload(Card.bin_mapping).joinedload(BinIinMapping.bank))
        .order_by(Card.created_at.desc())
    ).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="customer/cards.html",
        context={"user": user, "cards": cards, "csrf_token": get_csrf_token(request), "message": message,
                 "issued_number": issued_number,
                 "issue_token": request.session.setdefault("issue_token", secrets.token_hex(16))},
        status_code=status_code,
    )


@router.get("/cards", response_class=HTMLResponse, name="customer_cards")
def cards_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    return _render_cards(request, db, user)


@router.post("/cards/issue", response_model=None)
def issue_demo_card(
    request: Request,
    csrf_token: str = Form(...),
    issue_token: str = Form(...),
    nickname: str = Form("", max_length=60),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    if not issue_token or issue_token != request.session.get("issue_token"):
        return RedirectResponse("/customer/cards", status_code=303)
    _lock_owner(db, user)
    try:
        number = issue_card(db, user.id, nickname, hashlib.sha256(issue_token.encode()).hexdigest())
    except ValueError as exc:
        db.rollback()
        return _render_cards(request, db, user, status_code=409, message=str(exc))
    db.commit()
    request.session.pop("issue_token", None)
    if number is None:
        return RedirectResponse("/customer/cards", status_code=303)
    return _render_cards(request, db, user, issued_number=number)


@router.post("/cards", response_class=HTMLResponse, response_model=None)
def add_card(
    request: Request,
    card_number: str = Form(..., max_length=32),
    nickname: str = Form(default="", max_length=60),
    csrf_token: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    _lock_owner(db, user)
    number = card_number.replace(" ", "").replace("-", "")
    if not CARD_NUMBER_PATTERN.fullmatch(number):
        return _render_cards(request, db, user, status_code=400, message="Enter a fictional demo card number containing 13–19 digits.")

    if number.startswith(ISSUER_PREFIX):
        return _render_cards(request, db, user, status_code=400,
                             message="Demo Bank issues these cards directly. Manage issued cards in your list below.")
    possible_prefixes = {number[:length] for length in (6, 7, 8) if len(number) >= length}
    mappings = db.scalars(
        select(BinIinMapping)
        .join(Bank)
        .where(
            BinIinMapping.prefix.in_(possible_prefixes),
            BinIinMapping.is_active.is_(True),
            Bank.is_active.is_(True),
        )
        .with_for_update(of=[BinIinMapping, Bank])
    ).all()
    if not mappings:
        db.add(
            SecurityLog(
                actor_user_id=user.id,
                event_type="unregistered_card_attempt",
                details={"pan_length": len(number), "reason": "no_fictional_prefix_mapping"},
            )
        )
        db.commit()
        return _render_cards(request, db, user, status_code=400, message="That demo card prefix is not registered in CrossVault. The attempt was logged; no card number was saved.")

    mapping = max(mappings, key=lambda candidate: len(candidate.prefix))
    fingerprint = card_fingerprint(number)
    existing = db.scalar(select(Card).where(Card.fingerprint == fingerprint))
    if existing is not None:
        if existing.owner_id != user.id:
            return _render_cards(request, db, user, status_code=409, message="That demo card is already associated with another CrossVault account.")
        existing.is_active = True
        if existing.account_id is None:
            existing.account_id = customer_account_id(db, user.id)
        if nickname.strip():
            existing.nickname = nickname.strip()
        db.commit()
        return RedirectResponse(url="/customer/cards?updated=1", status_code=303)

    card = Card(
        owner_id=user.id,
        account_id=customer_account_id(db, user.id),
        bin_mapping_id=mapping.id,
        last_four=number[-4:],
        fingerprint=fingerprint,
        nickname=nickname.strip() or None,
    )
    db.add(card)
    db.flush()
    db.add(SecurityLog(actor_user_id=user.id, event_type="demo_card_registered", details={"card_id": card.id, "country": mapping.issuing_country_code}))
    db.commit()
    return RedirectResponse(url="/customer/cards?added=1", status_code=303)


@router.post("/cards/{card_id}/{action}")
def manage_card(
    card_id: int,
    action: Literal["freeze", "unfreeze", "protection", "deactivate", "activate"],
    request: Request,
    csrf_token: str = Form(...),
    enabled: Literal["on", "off"] | None = Form(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    _lock_owner(db, user)
    card = db.scalar(select(Card).where(Card.id == card_id, Card.owner_id == user.id).with_for_update())
    if card is None:
        raise HTTPException(404, "Card not found.")
    if action == "activate":
        if not card.is_active:
            card.is_active = True
            log_card(db, card, "demo_card_activated")
    elif not card.is_active:
        raise HTTPException(409, "Activate this card first.")
    elif action == "deactivate":
        block_card(db, card, deactivate=True)
    elif action == "freeze" and not card.is_frozen:
        block_card(db, card)
    elif action == "unfreeze" and card.is_frozen:
        card.is_frozen = False
        log_card(db, card, "card_unfrozen")
    elif action == "protection":
        if enabled is None:
            raise HTTPException(400, "Choose a protection setting.")
        if card.protection_enabled != (enabled == "on"):
            revoke_approvals(db, card)
            card.protection_enabled = enabled == "on"
            log_card(db, card, "crossvault_protection_" + enabled)
    db.commit()
    return RedirectResponse(url=f"/customer/cards#card-{card_id}", status_code=303)
