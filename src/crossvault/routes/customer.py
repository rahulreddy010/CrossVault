from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload
from starlette.templating import Jinja2Templates

from crossvault.core.database import get_db
from crossvault.core.dependencies import get_current_user
from crossvault.core.models import Account, Card, LedgerEntry, Merchant, PaymentApproval, Transaction, User
from crossvault.core.security import get_csrf_token
from crossvault.services.decisions import expire_codes


TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
router = APIRouter(prefix="/customer")


@router.get("", response_class=HTMLResponse, name="customer_dashboard")
def customer_dashboard(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if expire_codes(db, owner_id=user.id):
        db.commit()
    account = db.scalar(select(Account).where(Account.customer_id == user.id, Account.currency_code == "INR"))
    postings = db.execute(
        select(LedgerEntry, Merchant.name, Transaction.public_id)
        .join(Transaction, Transaction.id == LedgerEntry.transaction_id)
        .join(Merchant, Merchant.id == Transaction.merchant_id)
        .where(LedgerEntry.account_id == account.id)
        .order_by(LedgerEntry.id.desc()).limit(10)
    ).all() if account else []
    transaction_counts = dict(
        db.execute(
            select(Transaction.status, func.count(Transaction.id))
            .where(Transaction.customer_id == user.id)
            .group_by(Transaction.status)
        ).all()
    )
    review_count = db.scalar(select(func.count(PaymentApproval.id)).join(
        Transaction, Transaction.id == PaymentApproval.transaction_id,
    ).where(Transaction.customer_id == user.id, PaymentApproval.status == "pending",
            Transaction.decision_reason == "approval_required"))
    card_count = db.scalar(select(func.count(Card.id)).where(
        Card.owner_id == user.id, Card.is_active.is_(True), Card.is_frozen.is_(False)
    )) or 0
    frozen_count = db.scalar(select(func.count(Card.id)).where(
        Card.owner_id == user.id, Card.is_active.is_(True), Card.is_frozen.is_(True)
    ))
    protected_count = db.scalar(select(func.count(Card.id)).where(
        Card.owner_id == user.id, Card.is_active.is_(True), Card.is_frozen.is_(False),
        Card.protection_enabled.is_(True),
    ))
    transaction_count = sum(transaction_counts.values())
    recent_transactions = db.scalars(
        select(Transaction)
        .where(Transaction.customer_id == user.id)
        .options(joinedload(Transaction.merchant))
        .order_by(Transaction.created_at.desc())
        .limit(5)
    ).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="customer/dashboard.html",
        context={
            "user": user,
            "csrf_token": get_csrf_token(request),
            "account": account,
            "postings": postings,
            "review_count": review_count,
            "card_count": card_count, "protected_count": protected_count, "frozen_count": frozen_count,
            "transaction_count": transaction_count,
            "approved_count": transaction_counts.get("approved", 0),
            "pending_count": transaction_counts.get("pending", 0),
            "declined_count": transaction_counts.get("declined", 0),
            "recent_transactions": recent_transactions,
        },
    )
