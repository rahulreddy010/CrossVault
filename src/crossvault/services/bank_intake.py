"""Demo Bank intake. The caller commits the entire request or rolls it back."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from card_network.contracts import Authorization, PaymentError
from crossvault.services.decisions import decide_new_request
from crossvault.core.models import (
    Bank, BinIinMapping, Card, Merchant, Order, OrderItem, OtpRequest, SecurityLog, Transaction,
    TransactionItem, User,
)


def _locked(db, model, key):
    return db.get(model, key, with_for_update=True, populate_existing=True)


def _owned_order(db, shopper_id, reference):
    order = db.scalar(select(Order).where(
        Order.public_id == reference, Order.shop_user_id == shopper_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not order:
        raise PaymentError("Order unavailable.")
    return order


def receive(db: Session, request: Authorization) -> Transaction:
    # The shopper and cardholder can be different people. Only the registered
    # fingerprint determines which bank customer receives this attempt.
    identity = db.execute(select(Card.id, Card.owner_id).where(
        Card.fingerprint == request.card_fingerprint,
    )).first()
    if not identity:
        raise PaymentError("This demo card could not be used. Check the number or try another demo card.")
    owner = _locked(db, User, identity.owner_id)
    order = _owned_order(db, request.shopper_id, request.order_reference)
    quote = (request.merchant_id, request.amount, request.currency,
             request.acquiring_country, request.requests_otp)
    replay = db.scalar(select(Transaction).where(Transaction.request_id == request.request_id))
    if replay:
        original = (replay.merchant_id, replay.amount, replay.currency_code,
                    replay.merchant_country_code, replay.merchant_requested_otp)
        if replay.order_id != order.id or replay.card_id != identity.id or original != quote:
            raise PaymentError("This request was already used for different payment details.")
        return replay

    # The order lock serializes distinct forms, even if they use different cards.
    last = db.scalar(select(Transaction).where(Transaction.order_id == order.id)
                     .order_by(Transaction.id.desc()).limit(1))
    if (order.status != "open" or (last and last.status != "declined")
            or request.previous_attempt != (last.public_id if last else None)):
        raise PaymentError("This order changed or already has a payment request. Reopen the order.")

    card = _locked(db, Card, identity.id)
    if not card or card.owner_id != owner.id or card.fingerprint != request.card_fingerprint:
        raise PaymentError("This demo card is unavailable.")
    mapping = _locked(db, BinIinMapping, card.bin_mapping_id)
    issuer = _locked(db, Bank, mapping.bank_id)
    merchant = _locked(db, Merchant, order.merchant_id)
    if (not merchant.is_active or merchant.currency_code != order.currency_code
            or quote != (order.merchant_id, order.amount, order.currency_code,
                         merchant.acquiring_country_code, merchant.requests_otp)):
        raise PaymentError("The merchant or order details changed. Review the order again.")
    lines = db.scalars(select(OrderItem).where(OrderItem.order_id == order.id)
                       .order_by(OrderItem.id).with_for_update().execution_options(populate_existing=True)).all()
    total = sum((line.unit_price + line.unit_shipping) * line.quantity for line in lines)
    if not lines or not order.amount.is_finite() or total != order.amount or total <= 0:
        raise PaymentError("The saved items do not match the order total.")

    domestic = mapping.issuing_country_code == merchant.acquiring_country_code
    reason = None
    if card.is_frozen:
        reason = "card_frozen"
    elif not card.is_active or not card.account_id:
        reason = "card_inactive"
    elif not owner.is_active or owner.role != "customer":
        reason = "customer_inactive"
    elif not mapping.is_active or not issuer.is_active:
        reason = "participant_inactive"

    payment = Transaction(
        order_id=order.id, request_id=request.request_id, customer_id=owner.id, card_id=card.id,
        merchant_id=merchant.id, amount=order.amount, currency_code=order.currency_code,
        card_country_code=mapping.issuing_country_code, merchant_country_code=merchant.acquiring_country_code,
        merchant_requested_otp=merchant.requests_otp,
        transaction_type="domestic" if domestic else "international",
        status="declined" if reason else "pending", authentication_status="failed" if reason else "pending",
        decision_reason=reason or "received_by_bank",
    )
    payment.items = [TransactionItem(
        product_id=line.product_id, product_name=line.product_name, quantity=line.quantity,
        unit_price=line.unit_price, unit_shipping=line.unit_shipping, ships_from=line.ships_from,
    ) for line in lines]
    db.add(payment)
    db.flush()
    db.add(SecurityLog(actor_user_id=owner.id, transaction_id=payment.id,
                       event_type="network_request_received",
                       details={"reason": payment.decision_reason, "merchant_id": merchant.id}))
    return decide_new_request(db, payment, card)


def withdraw(db: Session, shopper_id: int, order_reference: str, reference: str) -> None:
    """Only an unsettled request can be withdrawn. This never reverses a payment."""
    identity = db.execute(select(Transaction.id, Transaction.customer_id).join(Order).where(
        Order.public_id == order_reference, Order.shop_user_id == shopper_id,
        Transaction.public_id == reference,
    )).first()
    if not identity:
        raise PaymentError("Request unavailable.")
    _locked(db, User, identity.customer_id)
    payment = _locked(db, Transaction, identity.id)
    order = _owned_order(db, shopper_id, order_reference)
    if (payment.order_id != order.id or order.status != "open" or payment.status != "pending"
            or payment.decision_reason not in ("received_by_bank", "otp_required")):
        raise PaymentError("Only a pending request can be withdrawn.")
    challenge = db.scalar(select(OtpRequest).where(OtpRequest.transaction_id == payment.id).with_for_update())
    if challenge and challenge.status == "pending":
        challenge.status = "locked"
    payment.status = "declined"
    payment.authentication_status = "failed"
    payment.decision_reason = "withdrawn"
    db.add(SecurityLog(actor_user_id=payment.customer_id, transaction_id=payment.id,
                       event_type="network_request_withdrawn", details={"reason": "withdrawn_before_decision"}))
