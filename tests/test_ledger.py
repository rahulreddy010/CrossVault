"""Test real PostgreSQL commits and concurrent requests outside application data."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import select

from crossvault.core.database import get_db
from crossvault.core.dependencies import get_current_user
from crossvault.main import app
from crossvault.core.models import (
    Account, Bank, BinIinMapping, Card, LedgerEntry, Merchant, Order, ShopUser,
    Transaction, User,
)
from crossvault.services.accounts import provision_accounts
from crossvault.services.ledger import settle_payment


def attempt(order_id=1):
    return Transaction(order_id=order_id, request_id=str(uuid4()), customer_id=1, card_id=1,
                       merchant_id=1, amount=Decimal("42499.25"), currency_code="INR",
                       card_country_code="IN", merchant_country_code="US",
                       merchant_requested_otp=True, transaction_type="international",
                       authentication_status="succeeded", status="pending")


def order():
    return Order(shop_user_id=1, merchant_id=1, amount=Decimal("42499.25"), currency_code="INR")


@pytest.fixture
def sessions(isolated_sessions):
    factory = isolated_sessions
    with factory.begin() as db:
        db.add_all([
            User(full_name="Owner", email="owner@example.test", password_hash="unused"),
            ShopUser(full_name="Buyer", email="buyer@example.test", password_hash="unused"),
            Merchant(name="Shop", country_code="US"),
            Bank(name="Demo Bank", country_code="IN"),
        ])
        db.flush()
        db.add(BinIinMapping(bank_id=1, prefix="990001", network="Demo",
                             issuing_country_code="IN", card_type="debit"))
        db.add(order())
        db.flush()
        db.add(Card(owner_id=1, bin_mapping_id=1, last_four="0329", fingerprint="test"))
        provision_accounts(db)
        db.add(attempt())
    yield factory


def balances(db):
    return (db.scalar(select(Account.balance).where(Account.customer_id == 1)),
            db.scalar(select(Account.balance).where(Account.merchant_id == 1)))


def assert_unposted(db):
    assert db.get(Order, 1).status == "open"
    assert db.scalar(select(LedgerEntry.id)) is None


def test_transfer_replay_and_setup_preserve_funds(sessions):
    with sessions.begin() as db:
        assert settle_payment(db, 1).status == "approved"
    with sessions.begin() as db:
        provision_accounts(db)
        assert settle_payment(db, 1).decision_reason == "paid"
        assert balances(db) == (Decimal("57500.75"), Decimal("42499.25"))
        assert db.get(Order, 1).status == "paid"
        rows = db.execute(select(LedgerEntry.direction, LedgerEntry.amount, LedgerEntry.currency_code,
                                 Account.customer_id, Account.merchant_id)
                          .join(Account).order_by(LedgerEntry.direction)).all()
        assert rows == [("credit", Decimal("42499.25"), "INR", None, 1),
                        ("debit", Decimal("42499.25"), "INR", 1, None)]


def test_dashboard_reads_posted_balance_and_customer_side_only(sessions, client, monkeypatch):
    with sessions.begin() as db:
        settle_payment(db, 1)
    with sessions() as db:
        monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: db.get(User, 1))
        page = client.get("/customer")
        assert page.status_code == 200
        assert "₹57,500.75" in page.text
        assert "INR 42,499.25" in page.text
        assert "<td>Debit</td>" in page.text
        assert "<td>Credit</td>" not in page.text


def test_insufficient_funds_and_exact_balance(sessions):
    with sessions.begin() as db:
        payer = db.scalar(select(Account).where(Account.customer_id == 1))
        payer.balance = Decimal("42499.24")
        assert settle_payment(db, 1).decision_reason == "insufficient_funds"
        assert balances(db) == (Decimal("42499.24"), 0)
        assert_unposted(db)
        payer.balance += Decimal("0.01")
        assert settle_payment(db, 1).status == "declined"
        db.add(attempt())
        assert settle_payment(db, 2).status == "approved"
        assert balances(db) == (0, Decimal("42499.25"))


def test_outer_rollback_undoes_both_postings(sessions):
    with pytest.raises(RuntimeError, match="abort"):
        with sessions.begin() as db:
            assert settle_payment(db, 1).status == "approved"
            raise RuntimeError("abort after ledger flush")
    with sessions() as db:
        assert balances(db) == (100000, 0)
        assert db.get(Transaction, 1).status == "pending"
        assert_unposted(db)


@pytest.mark.parametrize("change,reason", [
    ("frozen", "card_frozen"), ("amount", "order_mismatch"), ("currency", "order_mismatch"),
    ("inactive", "customer_inactive"), ("missing_account", "account_unavailable"),
])
def test_invalid_settlement(sessions, change, reason):
    with sessions.begin() as db:
        if change == "frozen":
            db.get(Card, 1).is_frozen = True
        elif change == "amount":
            db.get(Order, 1).amount += 1
        elif change == "currency":
            db.get(Order, 1).currency_code = "USD"
        elif change == "inactive":
            db.get(User, 1).is_active = False
        else:
            db.scalar(select(Account).where(Account.merchant_id == 1)).currency_code = "USD"
        assert settle_payment(db, 1).decision_reason == reason
        assert balances(db) == (100000, 0)
        assert_unposted(db)


def test_incomplete_authentication_cannot_post(sessions):
    with sessions.begin() as db:
        db.get(Transaction, 1).authentication_status = "not_required"
        with pytest.raises(ValueError, match="authentication"):
            settle_payment(db, 1)
        assert_unposted(db)
        db.get(Merchant, 1).requests_otp = False
        db.get(Transaction, 1).merchant_requested_otp = False
        db.get(Card, 1).protection_enabled = False
        assert settle_payment(db, 1).status == "approved"


@pytest.mark.parametrize("race", ["same_request", "same_order", "same_balance"])
def test_concurrent_payments(sessions, race):
    with sessions.begin() as db:
        db.scalar(select(Account).where(Account.customer_id == 1)).balance = Decimal("50000")
        if race == "same_balance":
            db.add(order())
            db.flush()
        if race != "same_request":
            db.add(attempt(2 if race == "same_balance" else 1))
    ready = Barrier(2)

    def pay(key):
        with sessions.begin() as db:
            db.connection()
            ready.wait(timeout=10)
            return settle_payment(db, key).decision_reason

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay, [1, 1 if race == "same_request" else 2]))
    other = {"same_request": "paid", "same_order": "order_closed", "same_balance": "insufficient_funds"}
    assert sorted(results) == sorted(["paid", other[race]])
    with sessions() as db:
        assert balances(db) == (Decimal("7500.75"), Decimal("42499.25"))
        assert len(db.scalars(select(LedgerEntry)).all()) == 2
