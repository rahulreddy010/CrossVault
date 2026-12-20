"""Demo Bank issuance and card controls. The caller owns the transaction."""

import secrets

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from crossvault.core.models import (
    Bank, BinIinMapping, Card, OtpRequest, PaymentApproval, SecurityLog, Transaction,
)
from crossvault.core.security import card_fingerprint
from crossvault.services.accounts import customer_account_id


ISSUER_PREFIX = "990901"


def setup_issuer(db: Session) -> None:
    """Reserve a fictional range without overwriting existing issuer settings."""
    db.execute(insert(Bank).values(name="Demo Bank", country_code="IN").on_conflict_do_nothing())
    bank = db.scalars(select(Bank).where(Bank.name == "Demo Bank")).one()
    db.execute(insert(BinIinMapping).values(
        prefix=ISSUER_PREFIX, bank_id=bank.id, network="Demo", issuing_country_code="IN", card_type="debit",
    ).on_conflict_do_nothing())
    mapping = db.scalars(select(BinIinMapping).where(BinIinMapping.prefix == ISSUER_PREFIX)).one()
    if (bank.country_code, mapping.bank_id, mapping.issuing_country_code, mapping.card_type) != (
        "IN", bank.id, "IN", "debit"
    ):
        raise ValueError("Demo Bank issuer settings conflict with an existing mapping.")


def _fictional_number() -> str:
    # Deliberately fail the standard card checksum, even though this range is local.
    digits = ISSUER_PREFIX + f"{secrets.randbelow(10**9):09d}"
    total = 0
    for index, digit in enumerate(digits):
        value = int(digit) * (2 if index % 2 == 0 else 1)
        total += value - 9 if value > 9 else value
    return digits + str((1 - total) % 10)


def log_card(db: Session, card: Card, event: str) -> None:
    db.add(SecurityLog(actor_user_id=card.owner_id, event_type=event,
                       details={"card_id": card.id, "last_four": card.last_four}))


def issue_card(db: Session, owner_id: int, nickname: str, request_key: str) -> str | None:
    # The owner lock serializes simultaneous submissions from the same issue form.
    if db.scalar(select(SecurityLog.id).where(
        SecurityLog.actor_user_id == owner_id, SecurityLog.event_type == "demo_card_issued",
        SecurityLog.details["request_key"].as_string() == request_key,
    )) is not None:
        return None
    mapping = db.scalar(select(BinIinMapping).join(Bank).where(
        Bank.name == "Demo Bank", Bank.country_code == "IN", Bank.is_active.is_(True),
        BinIinMapping.prefix == ISSUER_PREFIX, BinIinMapping.issuing_country_code == "IN",
        BinIinMapping.card_type == "debit", BinIinMapping.is_active.is_(True),
    ).with_for_update())
    if mapping is None:
        raise ValueError("Demo Bank cannot issue cards right now. Check the issuer settings.")
    account_id = customer_account_id(db, owner_id)
    for _ in range(5):
        number = _fictional_number()
        card = db.scalar(insert(Card).values(
            owner_id=owner_id, account_id=account_id, bin_mapping_id=mapping.id,
            nickname=nickname.strip() or "Demo Bank debit", last_four=number[-4:],
            fingerprint=card_fingerprint(number), protection_enabled=True, is_frozen=False,
        ).on_conflict_do_nothing(index_elements=[Card.fingerprint]).returning(Card))
        if card is not None:
            db.add(SecurityLog(actor_user_id=owner_id, event_type="demo_card_issued",
                               details={"card_id": card.id, "last_four": card.last_four, "request_key": request_key}))
            return number
    raise ValueError("Could not issue a unique demo card. Please try again.")


def revoke_approvals(db: Session, card: Card) -> None:
    attempts = select(Transaction.id).where(Transaction.card_id == card.id)
    db.execute(update(PaymentApproval).where(
        PaymentApproval.transaction_id.in_(attempts),
        PaymentApproval.status.in_(("pending", "approved")),
    ).values(status="revoked"))


def block_card(db: Session, card: Card, *, deactivate: bool = False) -> None:
    """Call with the owner and card locked. Unfreezing cannot revive earlier requests."""
    if deactivate:
        card.is_active = False
    else:
        card.is_frozen = True
    reason = "card_inactive" if deactivate else "card_frozen"
    revoke_approvals(db, card)
    pending = db.scalars(select(Transaction).where(
        Transaction.card_id == card.id, Transaction.status == "pending",
    ).order_by(Transaction.id).with_for_update()).all()
    for payment in pending:
        payment.status = "declined"
        payment.authentication_status = "failed"
        payment.decision_reason = reason
        db.execute(update(OtpRequest).where(
            OtpRequest.transaction_id == payment.id, OtpRequest.status == "pending",
        ).values(status="locked"))
        db.add(SecurityLog(actor_user_id=card.owner_id, transaction_id=payment.id,
                           event_type="payment_cancelled", details={"reason": reason}))
    log_card(db, card, "demo_card_deactivated" if deactivate else "card_frozen")
