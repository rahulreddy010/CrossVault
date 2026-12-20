from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload
from starlette.templating import Jinja2Templates

from crossvault.core.database import get_db
from crossvault.core.dependencies import get_current_user
from crossvault.core.models import Notification, PaymentApproval, SecurityLog, Transaction, User
from crossvault.core.security import get_csrf_token


TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
router = APIRouter(prefix="/customer")


@router.get("/security", response_class=HTMLResponse, name="customer_security")
def security_activity_page(
    request: Request,
    page: int = Query(1, ge=1, le=1000000),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    size = 20
    offset = (page - 1) * size
    alerts = db.execute(
        select(Notification, Transaction, PaymentApproval.public_id)
        .join(Transaction, Transaction.id == Notification.transaction_id)
        .outerjoin(PaymentApproval, PaymentApproval.transaction_id == Transaction.id)
        .where(Notification.user_id == user.id, Transaction.customer_id == user.id)
        .options(joinedload(Transaction.merchant))
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .offset(offset).limit(size + 1)
    ).all()
    events = db.scalars(
        select(SecurityLog)
        .where(SecurityLog.actor_user_id == user.id)
        .options(joinedload(SecurityLog.transaction).joinedload(Transaction.merchant))
        .where(SecurityLog.transaction_id.is_(None) |
               SecurityLog.transaction.has(Transaction.customer_id == user.id))
        .order_by(SecurityLog.created_at.desc(), SecurityLog.id.desc())
        .offset(offset).limit(size + 1)
    ).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="customer/security.html",
        context={"user": user, "csrf_token": get_csrf_token(request), "events": events[:size],
                 "alerts": alerts[:size], "page": page, "more": max(len(events), len(alerts)) > size},
    )
