from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.templating import Jinja2Templates

from crossvault.core.config import get_settings
from crossvault.core.database import get_db
from crossvault.core.dependencies import get_current_user
from crossvault.core.models import Notification, PaymentApproval, Transaction, User
from crossvault.core.security import get_csrf_token, validate_csrf_token
from crossvault.services.reviews import (
    ReviewClosed, ReviewUnavailable, decide_review, owned_reviews, visible_status,
)


router = APIRouter(prefix="/customer/approvals")
templates = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
templates.env.globals["review_status"] = visible_status


def reviewer(request: Request, db: Session = Depends(get_db)) -> User:
    try:
        user = get_current_user(request, db)
    except HTTPException as error:
        if error.status_code == 303 and request.method == "GET":
            # Remember only a validated local review identifier, never a return URL or action.
            request.session["review_after_login"] = request.path_params.get("reference", "")
        raise
    if user.role != "customer":
        raise HTTPException(403, "Sign in as the cardholder to review payments.")
    return user


@router.get("")
def reviews(request: Request, user: User = Depends(reviewer), db: Session = Depends(get_db)):
    rows = db.execute(owned_reviews(user.id).options(
        joinedload(Transaction.merchant), joinedload(Transaction.card),
    ).order_by((PaymentApproval.status == "pending").desc(), PaymentApproval.id.desc())).all()
    return templates.TemplateResponse(request=request, name="customer/approvals.html", context={
        "user": user, "csrf_token": get_csrf_token(request), "rows": rows,
        "local_mail": get_settings().bank_mail_mode == "mailpit",
    })


@router.get("/{reference}")
def review_page(reference: UUID, request: Request, user: User = Depends(reviewer),
                db: Session = Depends(get_db)):
    row = db.execute(owned_reviews(user.id).where(PaymentApproval.public_id == str(reference)).options(
        joinedload(Transaction.merchant), joinedload(Transaction.card), selectinload(Transaction.items),
    )).first()
    if not row:
        raise HTTPException(404, "Review unavailable.")
    review, payment, order = row
    retry = db.scalar(select(Transaction).where(
        Transaction.id == review.used_by_transaction_id, Transaction.customer_id == user.id,
        Transaction.order_id == order.id,
    )) if review.used_by_transaction_id else None
    delivery = db.scalar(select(Notification.status).where(
        Notification.transaction_id == payment.id, Notification.kind == "approval_alert",
    ).order_by(Notification.id.desc()).limit(1))
    return templates.TemplateResponse(request=request, name="customer/approval.html", context={
        "user": user, "csrf_token": get_csrf_token(request), "review": review, "payment": payment,
        "state": visible_status(review), "delivery": delivery, "retry": retry,
        "order_url": get_settings().shop_url.rstrip("/") + "/orders/" + order.public_id,
    })


@router.post("/{reference}/{action}")
def respond(reference: UUID, action: Literal["approve", "reject"], request: Request,
            csrf_token: str = Form(...), user: User = Depends(reviewer), db: Session = Depends(get_db)):
    validate_csrf_token(request, csrf_token)
    try:
        decide_review(db, user.id, str(reference), action)
    except ReviewUnavailable as error:
        raise HTTPException(404, str(error)) from None
    except ReviewClosed as error:
        db.rollback()
        return templates.TemplateResponse(request=request, name="customer/review_closed.html", status_code=409,
            context={"user": user, "csrf_token": get_csrf_token(request), "message": str(error),
                     "reference": reference})
    db.commit()
    return RedirectResponse(f"/customer/approvals/{reference}", 303)
