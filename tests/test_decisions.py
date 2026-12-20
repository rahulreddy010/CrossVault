from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier

import re

import pytest
from sqlalchemy import select

from card_network import network
from card_network.contracts import PaymentError
from crossvault.core.models import (
    Account, Card, LedgerEntry, Merchant, Order, OrderItem, OtpRequest, PaymentApproval, Transaction,
)
from crossvault.services.decisions import issue_bank_code, verify_bank_code


def configure(sessions, *, country="US", otp=False, protection=True, balance=100000):
    with sessions.begin() as db:
        merchant = db.get(Merchant, 1)
        merchant.country_code = country
        merchant.requests_otp = otp
        db.get(Card, 1).protection_enabled = protection
        db.scalar(select(Account).where(Account.customer_id == 7)).balance = balance


def ticket(db):
    order = db.get(Order, 1)
    return network.checkout_ticket(order, db.get(Merchant, order.merchant_id),
                                   network.latest(db, 1, order.public_id))


def send(sessions, routed, *, second=False):
    with sessions.begin() as db:
        return network.submit(db, 1, routed[0], ticket(db), routed[2 if second else 1])


def check_money(db, paid=False, opening=100000):
    amount = Decimal("104.50") if paid else Decimal(0)
    assert db.scalar(select(Account.balance).where(Account.customer_id == 7)) == opening - amount
    assert db.scalar(select(Account.balance).where(Account.merchant_id == 1)) == amount
    assert db.get(Order, 1).status == ("paid" if paid else "open")
    postings = db.execute(select(LedgerEntry.direction, LedgerEntry.amount)
                          .order_by(LedgerEntry.direction)).all()
    assert postings == ([("credit", amount), ("debit", amount)] if paid else [])


def grant(db, minutes_ago=0):
    # Stand in for the future authenticated review page. No public grant shortcut.
    approval = db.scalars(select(PaymentApproval).where(PaymentApproval.status == "pending")).one()
    approval.status = "approved"
    approval.approved_at = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    approval.expires_at = approval.approved_at + timedelta(minutes=10)


@pytest.mark.parametrize("country,requested,protected", [
    ("IN", False, False), ("IN", True, True), ("US", True, False), ("US", True, True),
])
def test_bank_code_before_settlement(isolated_sessions, routed, inbox, country, requested, protected):
    configure(isolated_sessions, country=country, otp=requested, protection=protected)
    result = send(isolated_sessions, routed)
    assert result.status == "pending" and result.reason == "otp_required"
    with isolated_sessions.begin() as db:
        check_money(db)
        tx = db.scalars(select(Transaction)).one()
        code = re.search(r"code is ([0-9]{6})", inbox[0].get_content())[1]
        assert len(code) == 6 and code.isdigit()
        otp = db.scalars(select(OtpRequest)).one()
        assert otp.code_hash != code and len(otp.code_hash) == 64
        assert 290 < (otp.expires_at - datetime.now(timezone.utc)).total_seconds() <= 300
        with pytest.raises(ValueError):
            issue_bank_code(db, tx.id)
        with pytest.raises(ValueError):
            verify_bank_code(db, 123, result.reference, code)
    with isolated_sessions.begin() as db:
        assert verify_bank_code(db, 7, result.reference, code).status == "approved"
    with isolated_sessions.begin() as db:
        assert verify_bank_code(db, 7, result.reference, code).status == "approved"
        assert db.scalars(select(OtpRequest)).one().status == "verified"
        check_money(db, paid=True)


@pytest.mark.parametrize("failure", ["locked", "expired", "insufficient_funds", "withdrawn"])
def test_unpaid_code_outcomes(isolated_sessions, routed, inbox, failure):
    configure(isolated_sessions, country="IN", balance=1)
    result = send(isolated_sessions, routed)
    assert result.reason == "otp_required"  # Even a low balance must authenticate first.
    with isolated_sessions.begin() as db:
        code = re.search(r"code is ([0-9]{6})", inbox[0].get_content())[1]
        if failure == "expired":
            db.get(OtpRequest, 1).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        if failure == "withdrawn":
            network.withdraw(db, 1, routed[0], result.reference)
    if failure == "locked":
        wrong = "000000" if code != "000000" else "111111"
        for count in range(1, 4):
            with isolated_sessions.begin() as db:
                tx = verify_bank_code(db, 7, result.reference, wrong)
                assert tx.status == ("pending" if count < 3 else "declined")
    with isolated_sessions.begin() as db:
        tx = verify_bank_code(db, 7, result.reference, code)
        assert tx.status == "declined"
        assert tx.decision_reason == ("otp_" + failure if failure in ("locked", "expired") else failure)
    with isolated_sessions() as db:
        check_money(db, opening=1)


@pytest.mark.parametrize("funded", [True, False])
def test_no_challenge_when_protection_off(isolated_sessions, routed, funded):
    opening = Decimal("104.50") if funded else Decimal("104.49")
    configure(isolated_sessions, protection=False, balance=opening)
    result = send(isolated_sessions, routed)
    assert result.reason == ("paid" if funded else "insufficient_funds")
    with isolated_sessions() as db:
        assert db.get(Transaction, 1).authentication_status == "not_required"
        assert db.scalar(select(PaymentApproval.id)) is None
        assert db.scalar(select(OtpRequest.id)) is None
        check_money(db, paid=funded, opening=opening)


def test_protected_retry_is_single_use_even_after_insufficient_funds(isolated_sessions, routed):
    configure(isolated_sessions, balance=1)
    for _ in range(2):
        result = send(isolated_sessions, routed)
        assert result.status == "declined" and result.reason == "approval_required"
    with isolated_sessions.begin() as db:
        grant(db)  # Both denied attempts share one review.
        check_money(db, opening=1)
    assert send(isolated_sessions, routed).reason == "insufficient_funds"
    assert send(isolated_sessions, routed).reason == "approval_required"
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 1).status == "used"
        check_money(db, opening=1)


@pytest.mark.parametrize("change", ["expired", "card", "amount", "merchant", "currency", "order"])
def test_approval_must_match_original_payment(isolated_sessions, routed, change):
    configure(isolated_sessions)
    assert send(isolated_sessions, routed).reason == "approval_required"
    with isolated_sessions.begin() as db:
        grant(db, minutes_ago=11 if change == "expired" else 0)
        order = db.get(Order, 1)
        if change == "amount":
            order.amount += 2
            db.get(OrderItem, 1).unit_price += 1
        elif change == "merchant":
            db.add(Merchant(name="Different seller", country_code="US", requests_otp=False))
            db.flush()
            order.merchant_id = 2
        elif change == "currency":
            order.currency_code = db.get(Merchant, 1).currency_code = "USD"
        elif change == "order":
            other = Order(shop_user_id=1, merchant_id=1, amount=order.amount, currency_code="INR")
            db.add(other)
            db.flush()
            db.add(OrderItem(order_id=other.id, product_name="Different order", quantity=1,
                             unit_price=order.amount, unit_shipping=0, ships_from="IN"))
            other_ref = other.public_id
    if change == "order":
        with isolated_sessions.begin() as db:
            form = network.checkout_ticket(db.get(Order, 2), db.get(Merchant, 1), None)
            result = network.submit(db, 1, other_ref, form, routed[1])
    else:
        result = send(isolated_sessions, routed, second=change == "card")
    assert result.reason == "approval_required"
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 1).status == ("expired" if change == "expired" else "approved")
        check_money(db)


def test_concurrent_approved_retry_and_rollback(isolated_sessions, routed):
    configure(isolated_sessions)
    assert send(isolated_sessions, routed).reason == "approval_required"
    with isolated_sessions.begin() as db:
        grant(db)
        form = ticket(db)
    with isolated_sessions() as db:
        assert network.submit(db, 1, routed[0], form, routed[1]).reason == "paid"
        db.rollback()
    with isolated_sessions() as db:
        check_money(db)
        assert db.get(PaymentApproval, 1).status == "approved"
    barrier = Barrier(2)

    def retry(_):
        with isolated_sessions.begin() as db:
            barrier.wait(timeout=5)
            return network.submit(db, 1, routed[0], form, routed[1])

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(retry, range(2))
    assert first == second and first.reason == "paid"
    with isolated_sessions() as db:
        check_money(db, paid=True)
        approval = db.get(PaymentApproval, 1)
        assert approval.status == "used"
        assert db.get(Transaction, approval.used_by_transaction_id).public_id == first.reference
        with pytest.raises(PaymentError):
            network.submit(db, 1, routed[0], ticket(db), routed[1])


def test_simultaneous_correct_codes_post_only_once(isolated_sessions, routed, inbox):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    result = send(isolated_sessions, routed)
    code = re.search(r"code is ([0-9]{6})", inbox[0].get_content())[1]
    ready = Barrier(2)

    def verify(_):
        with isolated_sessions.begin() as db:
            ready.wait(timeout=10)
            return verify_bank_code(db, 7, result.reference, code).status

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(verify, range(2))) == ["approved", "approved"]
    with isolated_sessions() as db:
        check_money(db, paid=True)
