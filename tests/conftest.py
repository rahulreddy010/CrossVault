from __future__ import annotations

import re
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crossvault.core.database import SessionLocal, engine
from crossvault.core.models import (
    Account,
    Base,
    Card,
    CartItem,
    OtpRequest,
    PaymentApproval,
    SecurityLog,
    Transaction,
    TransactionItem,
    User,
)
from crossvault.core.passwords import hash_password
from crossvault.core.web_auth import _LOGIN_FAILURES, _LOGIN_LOCK
from crossvault.main import app
from crossvault.services.accounts import customer_account_id


def cleanup_user(email: str) -> None:
    with SessionLocal.begin() as db:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            return
        user_id = user.id
        transaction_ids = select(Transaction.id).where(Transaction.customer_id == user_id)
        db.execute(delete(SecurityLog).where(SecurityLog.actor_user_id == user_id))
        db.execute(delete(PaymentApproval).where(PaymentApproval.transaction_id.in_(transaction_ids)))
        db.execute(delete(OtpRequest).where(OtpRequest.transaction_id.in_(transaction_ids)))
        db.execute(delete(TransactionItem).where(TransactionItem.transaction_id.in_(transaction_ids)))
        db.execute(delete(Transaction).where(Transaction.customer_id == user_id))
        db.execute(delete(CartItem).where(CartItem.customer_id == user_id))
        db.execute(delete(Card).where(Card.owner_id == user_id))
        db.execute(delete(Account).where(Account.customer_id == user_id))
        db.execute(delete(User).where(User.id == user_id))


@pytest.fixture(autouse=True)
def clear_login_throttle() -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.clear()
    yield
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.clear()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def customer_account():
    email = f"test-{uuid4().hex}@crossvault.local"
    password = f"LocalTest-{uuid4().hex[:16]}!"
    with SessionLocal.begin() as db:
        user = User(full_name="Regression Test Customer", email=email, password_hash=hash_password(password), role="customer")
        db.add(user)
        db.flush()
        user_id = user.id
        customer_account_id(db, user_id)
    yield {"id": user_id, "email": email, "password": password}
    cleanup_user(email)


@pytest.fixture
def admin_account():
    email = f"admin-{uuid4().hex}@crossvault.local"
    password = f"LocalAdmin-{uuid4().hex[:16]}!"
    with SessionLocal.begin() as db:
        user = User(full_name="Regression Test Admin", email=email, password_hash=hash_password(password), role="admin")
        db.add(user)
        db.flush()
        user_id = user.id
    yield {"id": user_id, "email": email, "password": password}
    cleanup_user(email)


def csrf_token(response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match is not None, "page should include a CSRF token"
    return match.group(1)


def login(client: TestClient, account: dict[str, object]) -> None:
    page = client.get("/login")
    response = client.post(
        "/login",
        data={
            "email": account["email"],
            "password": account["password"],
            "csrf_token": csrf_token(page),
        },
    )
    assert response.status_code == 200
    assert response.url.path == "/customer"


def add_card(client: TestClient, card_number: str = "9900011234567890") -> str:
    page = client.get("/customer/cards")
    response = client.post(
        "/customer/cards",
        data={"card_number": card_number, "nickname": "Regression demo", "csrf_token": csrf_token(page)},
    )
    assert response.status_code == 200
    assert response.url.path == "/customer/cards"
    return response.text


@pytest.fixture
def isolated_sessions():
    """Use real PostgreSQL row locks and commits without touching the demo records."""
    name = "payment_test_" + uuid4().hex
    isolated = engine.execution_options(schema_translate_map={None: name})
    with isolated.begin() as conn:
        conn.execute(CreateSchema(name))
        Base.metadata.create_all(conn)
    try:
        yield sessionmaker(isolated, autoflush=False)
    finally:
        with isolated.begin() as conn:
            Base.metadata.drop_all(conn)
            conn.execute(DropSchema(name))


@pytest.fixture
def inbox(monkeypatch):
    from crossvault.core import email
    messages = []
    monkeypatch.setattr(email, "deliver_bank_message", messages.append)
    return messages


@pytest.fixture
def routed(isolated_sessions, inbox):
    from decimal import Decimal
    from card_network import network
    from crossvault.core.models import Bank, BinIinMapping, Merchant, Order, OrderItem, ShopUser
    from crossvault.services.accounts import provision_accounts
    from crossvault.services.cards import issue_card

    with isolated_sessions.begin() as db:
        db.add_all([
            User(id=7, full_name="Bank owner", email="owner@example.test", password_hash=hash_password("bank-test-only")),
            ShopUser(full_name="Buyer", email="buyer@example.test", password_hash=hash_password("shop-test-only")),
            ShopUser(full_name="Other", email="other@example.test", password_hash=hash_password("shop-test-only")),
            Merchant(name="Foreign shop", country_code="US", requests_otp=True),
            Bank(name="Demo Bank", country_code="IN"),
        ])
        db.flush()
        db.add(BinIinMapping(bank_id=1, prefix="990901", network="Demo", issuing_country_code="IN", card_type="debit"))
        order = Order(shop_user_id=1, merchant_id=1, amount=Decimal("104.50"), currency_code="INR")
        db.add(order)
        db.flush()
        db.add(OrderItem(order_id=order.id, product_name="Local delivery", quantity=2,
                         unit_price=50, unit_shipping=Decimal("2.25"), ships_from="IN"))
        provision_accounts(db)
        number = issue_card(db, 7, "First", "issue-one")
        other = issue_card(db, 7, "Second", "issue-two")
        ticket = network.checkout_ticket(order, db.get(Merchant, 1), None)
        return order.public_id, number, other, ticket


@pytest.fixture
def sites(isolated_sessions, monkeypatch):
    from crossvault.core.database import get_db
    from globecart.main import app as shop_app

    def database():
        with isolated_sessions() as db:
            yield db

    for site in (app, shop_app):
        monkeypatch.setitem(site.dependency_overrides, get_db, database)
    with TestClient(shop_app) as shop, TestClient(app) as bank:
        yield shop, bank
