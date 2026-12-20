"""Provision local simulation accounts without replenishing existing balances."""

from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from crossvault.core.models import Account, Card, Merchant, User


OPENING_BALANCE = Decimal("100000.00")


def customer_account_id(db: Session, user_id: int) -> int:
    db.execute(
        insert(Account).values(customer_id=user_id, currency_code="INR", balance=OPENING_BALANCE)
        .on_conflict_do_nothing(constraint="uq_customer_currency")
    )
    return db.scalars(select(Account.id).where(
        Account.customer_id == user_id, Account.currency_code == "INR"
    )).one()


def open_merchant_account(db: Session, merchant: Merchant) -> None:
    db.execute(
        insert(Account).values(merchant_id=merchant.id, currency_code=merchant.currency_code)
        .on_conflict_do_nothing(constraint="uq_merchant_currency")
    )


def provision_accounts(db: Session) -> None:
    """Link pre-existing cards without charging historical purchases."""
    db.flush()
    for user_id in db.scalars(select(User.id).where(User.role == "customer").order_by(User.id)):
        account_id = customer_account_id(db, user_id)
        db.execute(update(Card).where(Card.owner_id == user_id, Card.account_id.is_(None))
                   .values(account_id=account_id))
    for merchant in db.scalars(select(Merchant).order_by(Merchant.id)):
        open_merchant_account(db, merchant)
