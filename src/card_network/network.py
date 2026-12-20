"""Public shop-facing interface to the in-process simulated network."""

import re
from decimal import Decimal
from uuid import uuid4

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from card_network.contracts import Authorization, PaymentError, Result
from crossvault.core.config import get_settings
from crossvault.core.models import Merchant, Order, Transaction
from crossvault.core.security import card_fingerprint
from crossvault.services import bank_intake, decisions, reviews


def _tickets():
    return URLSafeTimedSerializer(get_settings().secret_key, salt="globecart.payment.v1")


def checkout_ticket(order: Order, merchant: Merchant, previous: Result | None) -> str:
    """Bind a unique attempt to the exact quote that the shopper reviewed."""
    return _tickets().dumps({
        "request_id": str(uuid4()), "shopper_id": order.shop_user_id,
        "order_reference": order.public_id, "merchant_id": merchant.id,
        "acquiring_country": merchant.acquiring_country_code, "requests_otp": merchant.requests_otp,
        "amount": str(order.amount), "currency": order.currency_code,
        "previous_attempt": previous.reference if previous else None,
    })


def _result(payment: Transaction) -> Result:
    # Only return the checkout outcome. Bank balances and private card state stay at the bank.
    public_reasons = {"received_by_bank", "otp_required", "approval_required", "insufficient_funds",
                      "paid", "withdrawn", "otp_expired", "otp_locked", "delivery_failed"}
    reason = payment.decision_reason if payment.decision_reason in public_reasons else "declined"
    return Result(payment.public_id, payment.status,
                  payment.status == "pending" and reason in {"received_by_bank", "otp_required"}, reason)


def refresh_expirations(db: Session, shopper_id: int) -> None:
    if decisions.expire_codes(db, shopper_id=shopper_id):
        db.commit()


def latest_for_orders(db: Session, shopper_id: int) -> dict[int, Result]:
    ids = select(func.max(Transaction.id)).join(Order, Transaction.order_id == Order.id).where(
        Order.shop_user_id == shopper_id,
    ).group_by(Transaction.order_id)
    payments = db.scalars(select(Transaction).where(Transaction.id.in_(ids))).all()
    return _current_results(db, payments)


def _current_results(db, payments):
    # The original attempt remains declined even when a later retry is permitted.
    results = {p.order_id: _result(p) for p in payments}
    blocked = {p.order_id: p for p in payments if p.decision_reason == "approval_required"}
    if not blocked:
        return results
    states = reviews.current_states(db, blocked)
    for order_id, state in states.items():
        reason = {"approved": "retry_allowed", "expired": "approval_expired",
                  "rejected": "declined", "revoked": "declined"}.get(state)
        if reason:
            results[order_id] = Result(blocked[order_id].public_id, "declined", False, reason)
    return results


def latest(db: Session, shopper_id: int, order_reference: str) -> Result | None:
    payment = db.scalar(select(Transaction).join(Order, Transaction.order_id == Order.id).where(
        Order.shop_user_id == shopper_id, Order.public_id == order_reference,
    ).order_by(Transaction.id.desc()).limit(1))
    return _current_results(db, [payment])[payment.order_id] if payment else None


def submit(db: Session, shopper_id: int, order_reference: str, ticket: str, number: str) -> Result:
    """Forward only a keyed digest. The bank independently checks the stored order."""
    try:
        fields = _tickets().loads(ticket, max_age=15 * 60)
    except BadData:
        raise PaymentError("This checkout form expired or changed. Reopen the order.") from None
    if fields["shopper_id"] != shopper_id or fields["order_reference"] != order_reference:
        raise PaymentError("This checkout form belongs to a different order.")
    digits = number.replace(" ", "").replace("-", "")
    if not re.fullmatch(r"99[0-9]{11,17}", digits):
        raise PaymentError("Enter a fictional 13–19 digit demo card starting with 99.")
    fields["amount"] = Decimal(fields["amount"])
    request = Authorization(**fields, card_fingerprint=card_fingerprint(digits))
    return _result(bank_intake.receive(db, request))


def withdraw(db: Session, shopper_id: int, order_reference: str, reference: str) -> None:
    bank_intake.withdraw(db, shopper_id, order_reference, reference)
