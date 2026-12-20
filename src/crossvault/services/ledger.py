"""Internal settlement for Demo Bank. The bank owns the surrounding transaction."""

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from crossvault.core.models import (
    Account, Bank, BinIinMapping, Card, LedgerEntry, Merchant, Order, Transaction, User,
)


def _locked(db: Session, model, key):
    return db.get(model, key, with_for_update=True, populate_existing=True)


def _decline(payment: Transaction, reason: str) -> Transaction:
    payment.status = "declined"
    payment.decision_reason = reason
    return payment


def settle_payment(db: Session, transaction_id: int) -> Transaction:
    """Post a bank-cleared attempt, returning its original outcome on replay.

    Only the bank decision service may call this after verifying any required
    OTP or approval. It must commit that evidence and settlement together.
    No caller-supplied amount, balance or destination is accepted here.
    """
    db.flush()
    # Card controls and checkout serialize on the owner before locking individual rows.
    owner_id = db.scalar(select(Transaction.customer_id).where(Transaction.id == transaction_id))
    if owner_id is None:
        raise ValueError("Unknown payment request.")
    owner = _locked(db, User, owner_id)
    payment = _locked(db, Transaction, transaction_id)
    if payment is None or payment.order_id is None or not payment.request_id:
        raise ValueError("Settlement requires an order and a payment request ID.")
    if payment.status != "pending":
        return payment

    order = _locked(db, Order, payment.order_id)
    if order.status != "open":
        return _decline(payment, "order_closed")
    if (order.merchant_id, order.amount, order.currency_code) != (
        payment.merchant_id, payment.amount, payment.currency_code
    ) or not order.amount.is_finite() or order.amount <= 0:
        return _decline(payment, "order_mismatch")

    if payment.customer_id != owner.id:
        raise ValueError("Payment owner changed.")
    card = _locked(db, Card, payment.card_id) if payment.card_id else None
    if not owner.is_active or owner.role != "customer":
        return _decline(payment, "customer_inactive")
    if not card or card.owner_id != owner.id or not card.is_active or card.account_id is None:
        return _decline(payment, "card_unavailable")
    if card.is_frozen:
        return _decline(payment, "card_frozen")

    mapping = _locked(db, BinIinMapping, card.bin_mapping_id)
    bank = _locked(db, Bank, mapping.bank_id)
    merchant = _locked(db, Merchant, payment.merchant_id)
    if not mapping.is_active or not bank.is_active or not merchant.is_active:
        return _decline(payment, "participant_inactive")
    domestic = mapping.issuing_country_code == merchant.acquiring_country_code
    if (payment.card_country_code != mapping.issuing_country_code
            or payment.merchant_country_code != merchant.acquiring_country_code
            or payment.transaction_type != ("domestic" if domestic else "international")
            or payment.merchant_requested_otp != merchant.requests_otp
            or payment.currency_code != merchant.currency_code):
        return _decline(payment, "payment_details_changed")

    # Authentication status is written by the bank, never populated from checkout input.
    can_skip = not domestic and not merchant.requests_otp and not card.protection_enabled
    if payment.authentication_status != "succeeded" and not (
        can_skip and payment.authentication_status == "not_required"
    ):
        raise ValueError("Bank authentication is incomplete.")

    # Always lock both accounts in ID order and refresh any cached balances.
    accounts = db.scalars(
        select(Account).where(
            Account.currency_code == payment.currency_code,
            or_(Account.id == card.account_id, Account.merchant_id == merchant.id),
        ).order_by(Account.id).with_for_update().execution_options(populate_existing=True)
    ).all()
    payer = next((a for a in accounts if a.id == card.account_id and a.customer_id == owner.id), None)
    payee = next((a for a in accounts if a.merchant_id == merchant.id), None)
    if payer is None or payee is None:
        return _decline(payment, "account_unavailable")
    if not payer.balance.is_finite() or not payee.balance.is_finite():
        raise ValueError("Invalid account balance.")
    if payer.balance < payment.amount:
        return _decline(payment, "insufficient_funds")

    payer.balance -= payment.amount
    payee.balance += payment.amount
    for account, direction in ((payer, "debit"), (payee, "credit")):
        db.add(LedgerEntry(transaction_id=payment.id, account_id=account.id, direction=direction,
                           amount=payment.amount, currency_code=payment.currency_code))
    order.status = "paid"
    payment.status = "approved"
    payment.decision_reason = "paid"
    db.flush()
    return payment
