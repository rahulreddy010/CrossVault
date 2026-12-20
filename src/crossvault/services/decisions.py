"""Demo Bank policy. Authentication evidence and ledger postings share one commit."""

from datetime import datetime, timedelta, timezone
import re

from sqlalchemy import select, update

from crossvault.core import email as mail
from sqlalchemy.orm import Session

from crossvault.core.models import (
    Card, Notification, Order, OtpRequest, PaymentApproval, SecurityLog, Transaction, User,
)
from crossvault.core.otp import new_bank_code, verify_otp
from crossvault.services.ledger import settle_payment
from crossvault.services.reviews import notify_review


def _record(db: Session, payment: Transaction) -> Transaction:
    db.add(SecurityLog(actor_user_id=payment.customer_id, transaction_id=payment.id,
                       event_type="bank_decision", details={"reason": payment.decision_reason}))
    return payment


def _settle(db: Session, payment: Transaction) -> Transaction:
    result = settle_payment(db, payment.id)
    if result.status == "approved":
        # A different card may have triggered a review for this same order.
        attempts = select(Transaction.id).where(Transaction.order_id == result.order_id)
        db.execute(update(PaymentApproval).where(
            PaymentApproval.transaction_id.in_(attempts),
            PaymentApproval.status.in_(("pending", "approved")),
        ).values(status="revoked"))
    return _record(db, result)


def _consume_approval_or_queue(db: Session, payment: Transaction) -> bool:
    """The caller holds the owner, order and card locks. Never authorize a different order."""
    matches = db.scalars(select(PaymentApproval).join(
        Transaction, Transaction.id == PaymentApproval.transaction_id,
    ).where(
        PaymentApproval.status.in_(("pending", "approved")),
        Transaction.status == "declined", Transaction.decision_reason == "approval_required",
        Transaction.order_id == payment.order_id, Transaction.customer_id == payment.customer_id,
        Transaction.card_id == payment.card_id, Transaction.merchant_id == payment.merchant_id,
        Transaction.amount == payment.amount, Transaction.currency_code == payment.currency_code,
        Transaction.card_country_code == payment.card_country_code,
        Transaction.merchant_country_code == payment.merchant_country_code,
        Transaction.merchant_requested_otp.is_(False),
    ).order_by(PaymentApproval.id).with_for_update(of=PaymentApproval)
       .execution_options(populate_existing=True)).all()
    now = datetime.now(timezone.utc)
    pending = None
    for approval in matches:
        if approval.status == "pending":
            pending = approval
        elif approval.expires_at <= now:
            approval.status = "expired"
        elif approval.approved_at <= now:
            approval.status = "used"
            approval.used_at = now
            approval.used_by_transaction_id = payment.id
            return True
    if pending is None:
        pending = PaymentApproval(transaction_id=payment.id, status="pending")
        db.add(pending)
        db.flush()
    notify_review(db, pending)
    return False


def decide_new_request(db: Session, payment: Transaction, card: Card) -> Transaction:
    """Called once by intake with the verified order, merchant, issuer and card locked."""
    if payment.status != "pending" or payment.decision_reason != "received_by_bank":
        return payment
    if payment.transaction_type == "domestic" or payment.merchant_requested_otp:
        payment.decision_reason = "otp_required"
        payment.authentication_status = "pending"
        return _send_challenge(db, payment, card)
    if payment.transaction_type != "international" or payment.merchant_requested_otp is not False:
        raise ValueError("Incomplete payment classification.")
    if not card.protection_enabled:
        payment.authentication_status = "not_required"
    elif _consume_approval_or_queue(db, payment):
        payment.authentication_status = "succeeded"
    else:
        payment.status = "declined"
        payment.authentication_status = "failed"
        payment.decision_reason = "approval_required"
        return _record(db, payment)
    return _settle(db, payment)


def issue_bank_code(db: Session, transaction_id: int) -> str:
    """For the bank delivery service only. Never expose the returned code to the shop."""
    db.flush()
    payment = db.get(Transaction, transaction_id, with_for_update=True, populate_existing=True)
    if (not payment or not payment.order_id or payment.status != "pending"
            or payment.decision_reason != "otp_required"):
        raise ValueError("This payment is not awaiting a bank code.")
    if db.scalar(select(OtpRequest.id).where(OtpRequest.transaction_id == payment.id)):
        raise ValueError("A code was already issued for this attempt.")
    code, nonce, digest = new_bank_code()
    db.add(OtpRequest(transaction_id=payment.id, code_nonce=nonce, code_hash=digest,
                      expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                      attempts_count=0, max_attempts=3, status="pending"))
    db.flush()
    return code


def _send_challenge(db: Session, payment: Transaction, card: Card) -> Transaction:
    # Only the initial request reaches this point. Replays return the stored decision.
    code = issue_bank_code(db, payment.id)
    otp = db.scalars(select(OtpRequest).where(OtpRequest.transaction_id == payment.id)).one()
    notice = Notification(user_id=payment.customer_id, transaction_id=payment.id, kind="bank_otp")
    db.add(notice)
    recipient = payment.customer.email
    merchant = payment.merchant.name
    try:
        mail.send_bank_code(recipient, code, merchant=merchant,
                            amount=f"{payment.currency_code} {payment.amount:,.2f}",
                            last_four=card.last_four, reference=payment.public_id, expires_at=otp.expires_at)
    except Exception:
        # Transport errors can contain addresses or message bodies. Never persist those.
        notice.status = "failed"
        otp.status = "locked"
        payment.status = "declined"
        payment.authentication_status = "failed"
        payment.decision_reason = "delivery_failed"
    else:
        notice.status = "sent"
        notice.sent_at = datetime.now(timezone.utc)
    return _record(db, payment)


def expire_codes(db: Session, *, owner_id=None, shopper_id=None) -> int:
    """Close overdue requests on read. Verification also enforces the deadline under lock."""
    if (owner_id is None) == (shopper_id is None):
        raise ValueError("Choose one expiry scope.")
    query = (select(Transaction).join(OtpRequest).join(Order, Order.id == Transaction.order_id)
             .where(Transaction.status == "pending", Transaction.decision_reason == "otp_required",
                    OtpRequest.status == "pending", OtpRequest.expires_at <= datetime.now(timezone.utc)))
    scope = Transaction.customer_id == owner_id if owner_id is not None else Order.shop_user_id == shopper_id
    payments = db.scalars(query.where(scope).order_by(Transaction.id).with_for_update(of=Transaction)
                          .execution_options(populate_existing=True)).all()
    for payment in payments:
        payment.otp_request.status = "expired"
        payment.status = "declined"
        payment.authentication_status = "failed"
        payment.decision_reason = "otp_expired"
        _record(db, payment)
    return len(payments)


def verify_bank_code(db: Session, owner_id: int, reference: str, code: str) -> Transaction:
    """Complete an issued challenge. Only a matching, live bank code may release funds."""
    owner = db.get(User, owner_id, with_for_update=True, populate_existing=True)
    if not owner or not owner.is_active or owner.role != "customer":
        raise ValueError("Cardholder unavailable.")
    payment = db.scalar(select(Transaction).where(
        Transaction.public_id == reference, Transaction.customer_id == owner_id,
        Transaction.order_id.is_not(None),
    ).with_for_update().execution_options(populate_existing=True))
    if not payment:
        raise ValueError("Payment unavailable.")
    if payment.status != "pending" or payment.decision_reason != "otp_required":
        return payment
    challenge = db.scalar(select(OtpRequest).where(
        OtpRequest.transaction_id == payment.id,
    ).with_for_update().execution_options(populate_existing=True))
    if not challenge or challenge.status != "pending":
        raise ValueError("No active bank code for this payment.")
    now = datetime.now(timezone.utc)
    limit = min(3, challenge.max_attempts)
    if now >= challenge.expires_at:
        challenge.status = "expired"
    elif challenge.attempts_count >= limit:
        challenge.status = "locked"
    elif re.fullmatch(r"[0-9]{6}", code) and verify_otp(challenge.code_nonce, code, challenge.code_hash):
        challenge.status = "verified"
        challenge.verified_at = now
        payment.authentication_status = "succeeded"
        return _settle(db, payment)
    else:
        challenge.attempts_count += 1
        if challenge.attempts_count < limit:
            return payment
        challenge.status = "locked"
    payment.status = "declined"
    payment.authentication_status = "failed"
    payment.decision_reason = "otp_" + challenge.status
    return _record(db, payment)
