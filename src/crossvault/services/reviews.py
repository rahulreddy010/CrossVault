"""Cardholder reviews. A grant only permits a later matching checkout attempt."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from crossvault.core import email
from crossvault.core.models import (
    Bank, BinIinMapping, Card, Merchant, Notification, Order, PaymentApproval, SecurityLog,
    Transaction, User,
)
from crossvault.services.cards import block_card


class ReviewUnavailable(ValueError):
    pass


class ReviewClosed(ValueError):
    pass


def notify_review(db: Session, review: PaymentApproval) -> None:
    # The intake path holds the cardholder and order locks. A second checkout
    # can retry a failed delivery, but must not generate another successful alert.
    sent = db.scalar(select(Notification.id).where(
        Notification.transaction_id == review.transaction_id,
        Notification.kind == "approval_alert", Notification.status == "sent",
    ))
    if sent is not None:
        return
    payment = db.get(Transaction, review.transaction_id)
    notice = Notification(user_id=payment.customer_id, transaction_id=payment.id, kind="approval_alert")
    db.add(notice)
    try:
        email.send_review_alert(
            payment.customer.email, merchant=payment.merchant.name,
            amount=f"{payment.currency_code} {payment.amount:,.2f}", last_four=payment.card.last_four,
            country=payment.merchant_country_code, reference=payment.public_id, review_id=review.public_id,
        )
    except Exception:
        # The payment stays blocked and the owner can still review it in the bank.
        notice.status = "failed"
    else:
        notice.status = "sent"
        notice.sent_at = datetime.now(timezone.utc)
    db.add(SecurityLog(actor_user_id=payment.customer_id, transaction_id=payment.id,
                       event_type="approval_alert", details={"reason": notice.status}))


def owned_reviews(owner_id: int):
    return (select(PaymentApproval, Transaction, Order)
            .join(Transaction, Transaction.id == PaymentApproval.transaction_id)
            .join(Order, Order.id == Transaction.order_id)
            .where(Transaction.customer_id == owner_id, Transaction.decision_reason == "approval_required",
                   Transaction.status == "declined"))


def visible_status(review: PaymentApproval) -> str:
    if review.status == "approved" and review.expires_at <= datetime.now(timezone.utc):
        return "expired"
    return review.status


def current_states(db, blocked):
    """Expose only the review relevant to the latest blocked attempt on each order."""
    rows = db.execute(select(PaymentApproval, Transaction).join(
        Transaction, Transaction.id == PaymentApproval.transaction_id,
    ).where(Transaction.order_id.in_(blocked)).order_by(PaymentApproval.id.desc()))
    states = {}
    fields = ("customer_id", "card_id", "merchant_id", "amount", "currency_code",
              "card_country_code", "merchant_country_code", "merchant_requested_otp")
    for review, original in rows:
        latest = blocked[original.order_id]
        if all(getattr(original, key) == getattr(latest, key) for key in fields):
            states.setdefault(original.order_id, visible_status(review))
    return states


def _lock(db, model, key):
    return db.get(model, key, with_for_update=True, populate_existing=True)


def decide_review(db: Session, owner_id: int, reference: str, action: str) -> None:
    if action not in ("approve", "reject"):
        raise ValueError("Unknown review action.")
    owner = _lock(db, User, owner_id)
    row = db.execute(owned_reviews(owner_id).where(PaymentApproval.public_id == reference)).first()
    if not owner or not owner.is_active or owner.role != "customer" or not row:
        raise ReviewUnavailable("Review unavailable.")
    review, payment, order = row
    # Use the same owner/order/card lock order as bank intake. Re-read the review
    # after waiting in case a concurrent payment or card action closed it.
    order = _lock(db, Order, order.id)
    card = _lock(db, Card, payment.card_id)
    review = _lock(db, PaymentApproval, review.id)
    if not card or card.owner_id != owner_id:
        raise ReviewUnavailable("Review unavailable.")
    if review.status != "pending" or order.status != "open":
        raise ReviewClosed("This review is closed. Refresh to see its current status.")

    if action == "reject":
        review.status = "rejected"
        # Persist this outcome before block_card revokes all other open reviews.
        db.flush()
        block_card(db, card)
    else:
        merchant = _lock(db, Merchant, payment.merchant_id)
        mapping = _lock(db, BinIinMapping, card.bin_mapping_id)
        issuer = _lock(db, Bank, mapping.bank_id)
        if (not card.is_active or card.is_frozen or not card.protection_enabled or not card.account_id
                or not merchant.is_active or merchant.requests_otp or not mapping.is_active or not issuer.is_active
                or payment.transaction_type != "international" or payment.merchant_requested_otp is not False
                or mapping.issuing_country_code == merchant.acquiring_country_code
                or mapping.issuing_country_code != payment.card_country_code
                or merchant.acquiring_country_code != payment.merchant_country_code
                or merchant.currency_code != payment.currency_code
                or (order.merchant_id, order.amount, order.currency_code)
                != (payment.merchant_id, payment.amount, payment.currency_code)):
            raise ReviewClosed("The payment details changed. Return to GlobeCart and request a new payment.")
        review.status = "approved"
        review.approved_at = datetime.now(timezone.utc)
        review.expires_at = review.approved_at + timedelta(minutes=10)

    db.add(SecurityLog(actor_user_id=owner_id, transaction_id=payment.id,
                       event_type="crossvault_review_" + review.status,
                       details={"last_four": card.last_four, "review": review.public_id}))
