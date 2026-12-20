from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.templating import Jinja2Templates

from crossvault.core.database import get_db
from crossvault.core.dependencies import get_current_user
from crossvault.core.email import send_transaction_otp
from crossvault.core.config import get_settings
from crossvault.core.models import (
    Bank,
    BinIinMapping,
    Card,
    CartItem,
    Merchant,
    OtpRequest,
    PaymentApproval,
    Product,
    SecurityLog,
    Transaction,
    TransactionItem,
    User,
)
from crossvault.services.decisions import expire_codes, verify_bank_code
from crossvault.core.otp import create_otp, display_otp, verify_otp
from crossvault.core.security import card_fingerprint, get_csrf_token, validate_csrf_token


TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
router = APIRouter()
legacy_checkout = APIRouter()
OTP_LIFETIME = timedelta(minutes=5)
OTP_MAX_ATTEMPTS = 3
OTP_CODE_PATTERN = re.compile(r"^\d{6}$")


def _cart_items(db: Session, user_id: int, *, lock_products: bool = False) -> list[CartItem]:
    query = select(CartItem).join(Product).where(CartItem.customer_id == user_id, Product.is_active.is_(True))
    if lock_products:
        query = query.with_for_update(of=Product)
    items = db.scalars(query.options(joinedload(CartItem.product)).order_by(CartItem.created_at)).all()
    return [item for item in items if item.product is not None and item.product.is_active]


def _expire_overdue_otps(db: Session, user_id: int | None = None) -> int:
    now = datetime.now(timezone.utc)
    query = (
        select(Transaction)
        .join(OtpRequest)
        .where(Transaction.order_id.is_(None))
        .where(OtpRequest.status == "pending", OtpRequest.expires_at <= now, Transaction.status == "pending")
    )
    if user_id is not None:
        query = query.where(Transaction.customer_id == user_id)
    transactions = db.scalars(query.with_for_update(of=Transaction).execution_options(populate_existing=True)).all()
    expired_count = 0
    for transaction in transactions:
        otp_request = db.scalar(
            select(OtpRequest)
            .where(OtpRequest.transaction_id == transaction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if otp_request is None or otp_request.status != "pending" or otp_request.expires_at > now:
            continue
        otp_request.status = "expired"
        transaction.status = "declined"
        transaction.authentication_status = "failed"
        expired_count += 1
        db.add(
            SecurityLog(
                actor_user_id=transaction.customer_id,
                transaction_id=transaction.id,
                event_type="otp_expired_transaction_declined",
                details={"transaction_id": transaction.public_id},
            )
        )
    if expired_count:
        db.commit()
    return expired_count


def _owned_transaction(db: Session, public_id: str, customer_id: int) -> Transaction:
    transaction = db.scalar(
        select(Transaction)
        .where(Transaction.public_id == public_id, Transaction.customer_id == customer_id)
        .options(
            joinedload(Transaction.merchant),
            joinedload(Transaction.card).joinedload(Card.bin_mapping),
            selectinload(Transaction.items),
            selectinload(Transaction.otp_request),
        )
    )
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return transaction


@legacy_checkout.get("/checkout", response_class=HTMLResponse, name="checkout")
def checkout_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    _expire_overdue_otps(db, user.id)
    items = _cart_items(db, user.id)
    lines = [{"item": item, "line_total": item.product.price * item.quantity} for item in items]
    total = sum((line["line_total"] for line in lines), Decimal("0.00"))
    cards = db.scalars(
        select(Card)
        .join(Card.bin_mapping)
        .join(BinIinMapping.bank)
        .where(Card.owner_id == user.id, Card.is_active.is_(True), Card.is_frozen.is_(False))
        .where(BinIinMapping.is_active.is_(True), Bank.is_active.is_(True))
        .options(selectinload(Card.bin_mapping).joinedload(BinIinMapping.bank))
        .order_by(Card.created_at.desc())
    ).all()
    merchants = db.scalars(select(Merchant).where(Merchant.is_active.is_(True)).order_by(Merchant.country_code, Merchant.name)).all()
    pending = db.scalar(select(Transaction).where(Transaction.customer_id == user.id, Transaction.status == "pending"))
    return TEMPLATES.TemplateResponse(
        request=request,
        name="shop/checkout.html",
        context={
            "user": user,
            "csrf_token": get_csrf_token(request),
            "lines": lines,
            "total": total,
            "cards": cards,
            "merchants": merchants,
            "pending": pending,
        },
    )


@legacy_checkout.post("/checkout", response_class=HTMLResponse, response_model=None)
def start_checkout(
    request: Request,
    merchant_id: int = Form(...),
    card_id: int | None = Form(default=None),
    card_number: str = Form(default="", max_length=32),
    csrf_token: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    _expire_overdue_otps(db, user.id)

    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None or not locked_user.is_active:
        raise HTTPException(status_code=403, detail="This account is not active.")
    pending = db.scalar(select(Transaction).where(Transaction.customer_id == user.id, Transaction.status == "pending"))
    if pending is not None:
        return RedirectResponse(url="/customer/verification", status_code=303)

    supplied_number = card_number.replace(" ", "").replace("-", "")
    if card_id is not None and supplied_number:
        raise HTTPException(status_code=400, detail="Choose a saved card or enter a demo card number, not both.")
    card = None
    unregistered_attempt = False
    if supplied_number:
        if re.fullmatch(r"\d{13,19}", supplied_number):
            fingerprint = card_fingerprint(supplied_number)
            card = db.scalar(
                select(Card)
                .where(Card.owner_id == user.id, Card.fingerprint == fingerprint, Card.is_active.is_(True))
                .options(joinedload(Card.bin_mapping).joinedload(BinIinMapping.bank))
            )
        if card is None:
            unregistered_attempt = True
    elif card_id is not None:
        card = db.scalar(
            select(Card)
            .where(Card.id == card_id, Card.owner_id == user.id, Card.is_active.is_(True))
            .options(joinedload(Card.bin_mapping).joinedload(BinIinMapping.bank))
        )
    locked_mapping = (
        db.scalar(
            select(BinIinMapping)
            .where(BinIinMapping.id == card.bin_mapping_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if card is not None
        else None
    )
    locked_bank = (
        db.scalar(
            select(Bank)
            .where(Bank.id == locked_mapping.bank_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_mapping is not None
        else None
    )
    merchant = db.scalar(
        select(Merchant)
        .where(Merchant.id == merchant_id, Merchant.is_active.is_(True))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if merchant is None:
        raise HTTPException(status_code=400, detail="Choose an active merchant.")
    if card is None and not unregistered_attempt:
        raise HTTPException(status_code=400, detail="Choose a registered card or enter a fictional demo card number.")
    if card is not None and (
        locked_mapping is None
        or not locked_mapping.is_active
        or locked_bank is None
        or not locked_bank.is_active
    ):
        raise HTTPException(status_code=400, detail="Choose an active registered card and merchant.")

    items = _cart_items(db, user.id, lock_products=True)
    if not items:
        raise HTTPException(status_code=400, detail="Your cart is empty. Add a product before checkout.")
    currency_codes = {item.product.currency_code for item in items}
    if len(currency_codes) != 1 or merchant.currency_code not in currency_codes:
        raise HTTPException(status_code=400, detail="The cart and merchant currencies do not match in this demo.")

    total = sum((item.product.price * item.quantity for item in items), Decimal("0.00"))
    card_country = locked_mapping.issuing_country_code if card is not None and locked_mapping is not None else None
    international = card is not None and card_country != merchant.country_code
    frozen = card is not None and card.is_frozen
    blocked = unregistered_attempt or frozen
    transaction = Transaction(
        customer_id=user.id,
        card_id=card.id if card is not None else None,
        merchant_id=merchant.id,
        amount=total,
        currency_code=merchant.currency_code,
        card_country_code=card_country,
        merchant_country_code=merchant.country_code,
        transaction_type="unknown" if unregistered_attempt else "international" if international else "domestic",
        authentication_status="failed" if blocked else "pending" if international else "not_required",
        status="declined" if blocked else "pending" if international else "approved",
        decision_reason="card_frozen" if frozen else None,
    )
    db.add(transaction)
    for item in items:
        db.add(
            TransactionItem(
                transaction=transaction,
                product_id=item.product_id,
                product_name=item.product.name,
                unit_price=item.product.price,
                quantity=item.quantity,
            )
        )
    db.flush()

    email_otp_nonce: str | None = None
    if unregistered_attempt:
        db.add(
            SecurityLog(
                actor_user_id=user.id,
                transaction_id=transaction.id,
                event_type="unregistered_card_checkout_attempt",
                details={"pan_length": len(supplied_number), "reason": "card_not_registered_or_invalid"},
            )
        )
    elif frozen:
        db.add(SecurityLog(actor_user_id=user.id, transaction_id=transaction.id,
                           event_type="frozen_card_payment_declined", details={"last_four": card.last_four}))
    elif international:
        nonce, code_hash = create_otp()
        email_otp_nonce = nonce
        db.add(
            OtpRequest(
                transaction_id=transaction.id,
                code_hash=code_hash,
                code_nonce=nonce,
                expires_at=datetime.now(timezone.utc) + OTP_LIFETIME,
                attempts_count=0,
                max_attempts=OTP_MAX_ATTEMPTS,
                status="pending",
            )
        )
        db.add(
            SecurityLog(
                actor_user_id=user.id,
                transaction_id=transaction.id,
                event_type="international_transaction_otp_requested",
                details={"merchant_country": merchant.country_code, "card_country": card_country},
            )
        )
    else:
        for item in items:
            db.delete(item)
        db.add(
            SecurityLog(
                actor_user_id=user.id,
                transaction_id=transaction.id,
                event_type="domestic_transaction_approved",
                details={"merchant_country": merchant.country_code, "card_country": card_country},
            )
        )

    db.commit()
    settings = get_settings()
    if email_otp_nonce is not None and settings.otp_email_configured:
        try:
            send_transaction_otp(
                user.email,
                display_otp(email_otp_nonce),
                merchant_name=merchant.name,
                amount=f"{total:,.2f}",
                currency_code=merchant.currency_code,
                expires_in_minutes=int(OTP_LIFETIME.total_seconds() // 60),
            )
        except Exception as exc:
            otp_request = db.scalar(select(OtpRequest).where(OtpRequest.transaction_id == transaction.id))
            if otp_request is not None and otp_request.status == "pending":
                otp_request.status = "expired"
                transaction.status = "declined"
                transaction.authentication_status = "failed"
                db.add(
                    SecurityLog(
                        actor_user_id=user.id,
                        transaction_id=transaction.id,
                        event_type="international_transaction_otp_email_failed",
                        details={"error_type": type(exc).__name__},
                    )
                )
                db.commit()
            return RedirectResponse(url=f"/transactions/{transaction.public_id}?email=failed", status_code=303)

        db.add(
            SecurityLog(
                actor_user_id=user.id,
                transaction_id=transaction.id,
                event_type="international_transaction_otp_email_sent",
                details={"channel": "email"},
            )
        )
        db.commit()
    return RedirectResponse(url=f"/transactions/{transaction.public_id}", status_code=303)


@router.get("/customer/verification", response_class=HTMLResponse, name="customer_verification")
def verification_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    _expire_overdue_otps(db, user.id)
    if expire_codes(db, owner_id=user.id):
        db.commit()
    requests = db.scalars(
        select(OtpRequest)
        .join(Transaction)
        .where(Transaction.customer_id == user.id)
        .options(
            selectinload(OtpRequest.transaction).joinedload(Transaction.merchant),
            selectinload(OtpRequest.transaction).joinedload(Transaction.card).joinedload(Card.bin_mapping),
        )
        .order_by((OtpRequest.status == "pending").desc(), OtpRequest.created_at.desc())
        .limit(50)
    ).all()
    emailed_transaction_ids = set(
        db.scalars(
            select(SecurityLog.transaction_id).where(
                SecurityLog.actor_user_id == user.id,
                SecurityLog.event_type == "international_transaction_otp_email_sent",
                SecurityLog.transaction_id.in_([item.transaction_id for item in requests]),
            )
        ).all()
    ) if requests else set()
    notifications = [
        {
            "request": otp_request,
            "email_sent": otp_request.transaction.order_id is not None or otp_request.transaction_id in emailed_transaction_ids,
            "code": display_otp(otp_request.code_nonce)
            if otp_request.transaction.order_id is None and otp_request.status == "pending" and otp_request.transaction_id not in emailed_transaction_ids
            else None,
        }
        for otp_request in requests
    ]
    return TEMPLATES.TemplateResponse(
        request=request,
        name="customer/verification.html",
        context={"user": user, "csrf_token": get_csrf_token(request), "notifications": notifications,
                 "local_mail": getattr(get_settings(), "bank_mail_mode", "mailpit") == "mailpit"},
    )


@router.post("/customer/payments/{public_id}/verify")
def verify_network_payment(
    public_id: str, request: Request, csrf_token: str = Form(...), code: str = Form(""),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    try:
        payment = verify_bank_code(db, user.id, public_id, code)
    except ValueError:
        raise HTTPException(404, "Payment or verification request unavailable.") from None
    pending = payment.status == "pending"
    db.commit()
    if pending:
        return RedirectResponse("/customer/verification?result=incorrect", 303)
    return RedirectResponse(f"/transactions/{public_id}", 303)


@router.post("/customer/verification/{public_id}")
def submit_otp(
    public_id: str,
    request: Request,
    code: str = Form(..., max_length=6),
    csrf_token: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None or not locked_user.is_active:
        raise HTTPException(status_code=403, detail="This account is not active.")
    transaction = db.scalar(
        select(Transaction)
        # Legacy OTP completion never posts ledger entries. Exclude network orders.
        .where(Transaction.public_id == public_id, Transaction.customer_id == user.id,
               Transaction.order_id.is_(None))
        .options(selectinload(Transaction.items))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    otp_request = db.scalar(
        select(OtpRequest)
        .where(OtpRequest.transaction_id == transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if otp_request is None or transaction.status != "pending" or otp_request.status != "pending":
        return RedirectResponse(url=f"/transactions/{public_id}", status_code=303)

    card = db.get(Card, transaction.card_id, with_for_update=True, populate_existing=True) if transaction.card_id else None
    if not card or card.owner_id != user.id or not card.is_active or card.is_frozen:
        otp_request.status = "locked"
        transaction.status = "declined"
        transaction.authentication_status = "failed"
        transaction.decision_reason = "card_frozen" if card and card.is_frozen else "card_inactive"
        db.add(SecurityLog(actor_user_id=user.id, transaction_id=transaction.id,
                           event_type="payment_cancelled", details={"reason": transaction.decision_reason}))
        db.commit()
        return RedirectResponse(url=f"/transactions/{public_id}", status_code=303)

    now = datetime.now(timezone.utc)
    if otp_request.expires_at <= now:
        otp_request.status = "expired"
        transaction.status = "declined"
        transaction.authentication_status = "failed"
        db.add(SecurityLog(actor_user_id=user.id, transaction_id=transaction.id, event_type="otp_expired_transaction_declined", details={}))
        db.commit()
        return RedirectResponse(url=f"/transactions/{public_id}", status_code=303)

    if not OTP_CODE_PATTERN.fullmatch(code) or not verify_otp(otp_request.code_nonce, code, otp_request.code_hash):
        otp_request.attempts_count += 1
        locked = otp_request.attempts_count >= otp_request.max_attempts
        if locked:
            otp_request.status = "locked"
            transaction.status = "declined"
            transaction.authentication_status = "failed"
        db.add(
            SecurityLog(
                actor_user_id=user.id,
                transaction_id=transaction.id,
                event_type="otp_attempt_limit_reached" if locked else "otp_verification_failed",
                details={"attempt": otp_request.attempts_count},
            )
        )
        db.commit()
        if locked:
            return RedirectResponse(url=f"/transactions/{public_id}", status_code=303)
        return RedirectResponse(url="/customer/verification?result=incorrect", status_code=303)

    otp_request.status = "verified"
    otp_request.verified_at = now
    transaction.authentication_status = "succeeded"
    transaction.status = "approved"
    for purchased_item in transaction.items:
        cart_item = db.scalar(
            select(CartItem)
            .where(CartItem.customer_id == user.id, CartItem.product_id == purchased_item.product_id)
            .with_for_update()
        )
        if cart_item is None:
            continue
        if cart_item.quantity <= purchased_item.quantity:
            db.delete(cart_item)
        else:
            cart_item.quantity -= purchased_item.quantity
    db.add(
        SecurityLog(
            actor_user_id=user.id,
            transaction_id=transaction.id,
            event_type="international_transaction_approved",
            details={"merchant_country": transaction.merchant_country_code, "card_country": transaction.card_country_code},
        )
    )
    db.commit()
    return RedirectResponse(url=f"/transactions/{public_id}", status_code=303)


@router.get("/transactions/{public_id}", response_class=HTMLResponse, name="transaction_result")
def transaction_result(
    public_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if expire_codes(db, owner_id=user.id):
        db.commit()
    transaction = _owned_transaction(db, public_id, user.id)
    review_ref = db.scalar(
        select(PaymentApproval.public_id)
        .join(Transaction, Transaction.id == PaymentApproval.transaction_id)
        .where(Transaction.customer_id == user.id, Transaction.order_id == transaction.order_id,
               (PaymentApproval.transaction_id == transaction.id) |
               (PaymentApproval.used_by_transaction_id == transaction.id))
    ) if transaction.order_id else None
    otp_email_sent = db.scalar(
        select(SecurityLog.id).where(
            SecurityLog.transaction_id == transaction.id,
            SecurityLog.actor_user_id == user.id,
            SecurityLog.event_type == "international_transaction_otp_email_sent",
        ).limit(1)
    ) is not None
    return TEMPLATES.TemplateResponse(
        request=request,
        name="customer/transaction_result.html",
        context={
            "user": user,
            "transaction": transaction,
            "csrf_token": get_csrf_token(request),
            "otp_email_sent": otp_email_sent, "review_ref": review_ref,
        },
    )


@router.get("/customer/transactions", response_class=HTMLResponse, name="customer_transactions")
def transaction_history(
    request: Request,
    status: str = Query("", pattern="^(|pending|approved|declined)$"),
    region: str = Query("", pattern="^(|domestic|international|unknown)$"),
    merchant: str = Query("", max_length=100),
    page: int = Query(1, ge=1, le=1000000),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if expire_codes(db, owner_id=user.id):
        db.commit()
    query = select(Transaction).where(Transaction.customer_id == user.id)
    if status:
        query = query.where(Transaction.status == status)
    if region:
        query = query.where(Transaction.transaction_type == region)
    if merchant.strip():
        query = query.where(Transaction.merchant.has(Merchant.name.icontains(merchant.strip(), autoescape=True)))
    size = 20
    transactions = db.scalars(query.options(joinedload(Transaction.merchant), joinedload(Transaction.card))
                             .order_by(Transaction.created_at.desc(), Transaction.id.desc())
                             .offset((page - 1) * size).limit(size + 1)).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="customer/transactions.html",
        context={"user": user, "transactions": transactions[:size], "csrf_token": get_csrf_token(request),
                 "page": page, "more": len(transactions) > size, "status": status,
                 "region": region, "merchant": merchant},
    )
