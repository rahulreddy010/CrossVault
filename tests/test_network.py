from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from threading import Barrier
import re
import time

from itsdangerous import TimestampSigner

from conftest import csrf_token, login

import pytest
from sqlalchemy import select

from card_network import network
from card_network.contracts import PaymentError
from crossvault.core.models import (
    Account, Bank, BinIinMapping, Card, LedgerEntry, Merchant, Order, OrderItem,
    Notification, OtpRequest, SecurityLog, Transaction, User,
)


def test_routing_snapshot_and_conflicting_replay(isolated_sessions, routed):
    ref, number, other, ticket = routed
    with isolated_sessions.begin() as db:
        result = network.submit(db, 1, ref, ticket, number)
        assert result.status == "pending" and result.can_withdraw
    with isolated_sessions.begin() as db:
        assert network.submit(db, 1, ref, ticket, number) == result
        with pytest.raises(PaymentError):
            network.submit(db, 1, ref, ticket, other)
        tx = db.scalars(select(Transaction)).one()
        assert (tx.card_country_code, tx.merchant_country_code, tx.transaction_type) == ("IN", "US", "international")
        assert tx.merchant_requested_otp and tx.amount == Decimal("104.50")
        assert tx.items[0].ships_from == "IN" and tx.items[0].unit_shipping == Decimal("2.25")
        assert tx.customer_id == 7 and tx.authentication_status == "pending"
        assert network.latest(db, 2, ref) is None
        assert db.get(Order, 1).status == "open"
        assert db.scalar(select(LedgerEntry.id)) is None
        assert sorted(db.scalars(select(Account.balance))) == [0, 100000]
        assert number not in str(db.scalars(select(SecurityLog.details)).all())


@pytest.mark.parametrize("same_form", [True, False])
def test_simultaneous_requests(isolated_sessions, routed, same_form):
    ref, number, other, ticket = routed
    with isolated_sessions() as db:
        second = network.checkout_ticket(db.get(Order, 1), db.get(Merchant, 1), None)
    barrier = Barrier(2)

    def send(args):
        with isolated_sessions.begin() as db:
            barrier.wait(timeout=5)
            try:
                return network.submit(db, 1, ref, *args).reference
            except PaymentError:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(send, [(ticket, number), (ticket, number) if same_form else (second, other)]))
    with isolated_sessions() as db:
        tx = db.scalars(select(Transaction)).one()
        assert outcomes.count(tx.public_id) == (2 if same_form else 1)
        assert db.scalar(select(LedgerEntry.id)) is None


@pytest.mark.parametrize("change", ["merchant", "amount", "shipping", "currency", "closed", "otp", "inactive"])
def test_reject_changed_quote(isolated_sessions, routed, change):
    ref, number, _, ticket = routed
    with isolated_sessions.begin() as db:
        order, merchant = db.get(Order, 1), db.get(Merchant, 1)
        if change == "merchant":
            merchant.country_code = "JP"
        elif change == "amount":
            order.amount = 1
        elif change == "shipping":
            db.get(OrderItem, 1).unit_shipping = 0
        elif change == "currency":
            order.currency_code = "USD"
        elif change == "closed":
            order.status = "cancelled"
        elif change == "otp":
            merchant.requests_otp = False
        else:
            merchant.is_active = False
    with isolated_sessions.begin() as db:
        with pytest.raises(PaymentError):
            network.submit(db, 1, ref, ticket, number)
        assert db.scalar(select(Transaction.id)) is None


def test_domestic_and_frozen_retry(isolated_sessions, routed):
    ref, number, _, _ = routed
    with isolated_sessions.begin() as db:
        merchant = db.get(Merchant, 1)
        merchant.country_code = "IN"
        merchant.requests_otp = False
        db.get(OrderItem, 1).ships_from = "US"
        db.get(Card, 1).is_frozen = True
        ticket = network.checkout_ticket(db.get(Order, 1), merchant, None)
    with isolated_sessions.begin() as db:
        result = network.submit(db, 1, ref, ticket, number)
        assert result.status == "declined" and not result.can_withdraw
        tx = db.scalars(select(Transaction)).one()
        assert tx.transaction_type == "domestic" and tx.decision_reason == "card_frozen"
        db.get(Card, 1).is_frozen = False
    with isolated_sessions.begin() as db:
        assert network.submit(db, 1, ref, ticket, number) == result
        fresh = network.checkout_ticket(db.get(Order, 1), db.get(Merchant, 1), result)
        assert network.submit(db, 1, ref, fresh, number).status == "pending"


def sign_in(shop, name="buyer"):
    response = shop.post("/login", data={
        "csrf_token": csrf_token(shop.get("/login")), "email": name + "@example.test", "password": "shop-test-only",
    })
    assert response.url.path == "/"


def payment_form(page, number):
    return {"csrf_token": csrf_token(page), "card_number": number,
            "ticket": re.search(r'name="ticket" value="([^"]+)"', page.text).group(1)}


def test_checkout_to_bank_activity_and_withdraw(sites, routed, isolated_sessions):
    ref, number, other, _ = routed
    shop, bank = sites
    path = "/orders/" + ref
    sign_in(shop)
    form = payment_form(shop.get(path), " ".join(number[i:i+4] for i in range(0, 16, 4)))
    sent = shop.post(path + "/payment", data=form)
    assert sent.status_code == 200 and sent.url.path == path
    assert "Bank OTP required" in sent.text and "sent a six-digit code" in sent.text
    assert number not in sent.text and "owner@example.test" not in sent.text and "Bank owner" not in sent.text
    assert "Bank OTP required" in shop.get("/orders").text
    assert "Bank OTP required" in shop.post(path + "/payment", data=form).text
    with isolated_sessions() as db:
        tx = db.scalars(select(Transaction)).one()
        payment_path = "/transactions/" + tx.public_id
        withdraw = path + "/payment/" + tx.public_id + "/withdraw"
    assert bank.get(payment_path).url.path == "/login"
    login(bank, dict(email="owner@example.test", password="bank-test-only"))
    assert payment_path in bank.get("/customer/transactions").text
    detail = bank.get(payment_path)
    assert "Bank OTP required" in detail.text and "104.50" in detail.text
    assert number[-4:] in detail.text and number not in detail.text
    assert "Open security notifications" not in detail.text
    legacy = bank.post("/customer/verification/" + tx.public_id,
                       data=dict(csrf_token=csrf_token(detail), code="123456"))
    assert legacy.status_code == 404
    assert shop.get(withdraw).status_code == 405
    assert shop.post(withdraw, data={"csrf_token": "wrong"}).status_code == 403
    sign_in(shop, "other")
    assert shop.post(withdraw, data={"csrf_token": csrf_token(shop.get("/"))}).status_code == 409
    sign_in(shop)
    closed = shop.post(withdraw, data={"csrf_token": csrf_token(shop.get(path))})
    assert "Request closed without payment" in closed.text
    assert "shopper withdrew" in bank.get(payment_path).text
    form["csrf_token"] = csrf_token(closed)
    assert "Request closed" in shop.post(path + "/payment", data=form).text
    retry = shop.post(path + "/payment", data=payment_form(closed, other))
    assert "Bank OTP required" in retry.text
    with isolated_sessions() as db:
        assert list(db.scalars(select(Transaction.status).order_by(Transaction.id))) == ["declined", "pending"]
        assert db.scalar(select(LedgerEntry.id)) is None


def test_web_rejects_forgery_and_never_echoes_number(sites, routed, isolated_sessions):
    ref, number, _, _ = routed
    shop, _ = sites
    path = "/orders/" + ref
    sign_in(shop)
    form = payment_form(shop.get(path), number)
    assert shop.get(path + "/payment").status_code == 405
    for changes, status in [
        (dict(csrf_token="invalid"), 403), (dict(csrf_token="é"), 403), (dict(amount="1", status="approved"), 400),
        (dict(merchant_id=1), 400), (dict(card_number=number * 3), 400),
        (dict(card_number="9909010000000000"), 409), (dict(card_number="0000000000000000"), 409),
        (dict(ticket="invalid"), 409),
    ]:
        response = shop.post(path + "/payment", data={**form, **changes})
        assert response.status_code == status
        assert number not in response.text
    sign_in(shop, "other")
    form["csrf_token"] = csrf_token(shop.get("/"))
    assert shop.post(path + "/payment", data=form).status_code == 409
    with isolated_sessions() as db:
        assert db.scalar(select(Transaction.id)) is None


def test_expired_form_and_rollback(isolated_sessions, routed, monkeypatch):
    ref, number, _, ticket = routed
    with monkeypatch.context() as clock:
        clock.setattr(TimestampSigner, "get_timestamp", lambda self: int(time.time()) + 901)
        with isolated_sessions() as db, pytest.raises(PaymentError):
            network.submit(db, 1, ref, ticket, number)
    with isolated_sessions() as db:
        network.submit(db, 1, ref, ticket, number)
        db.rollback()
    with isolated_sessions() as db:
        assert db.scalar(select(Transaction.id)) is None
        assert network.latest(db, 1, ref) is None


@pytest.mark.parametrize("model,attribute", [
    (Card, "is_active"), (User, "is_active"), (Bank, "is_active"), (BinIinMapping, "is_active"),
])
def test_disabled_participants_cannot_enter_pending_state(isolated_sessions, routed, model, attribute):
    ref, number, _, ticket = routed
    with isolated_sessions.begin() as db:
        setattr(db.get(model, 7 if model is User else 1), attribute, False)
    with isolated_sessions.begin() as db:
        result = network.submit(db, 1, ref, ticket, number)
        assert result.status == "declined" and not result.can_withdraw
        assert db.scalar(select(LedgerEntry.id)) is None


def test_stale_second_tab_cannot_restart_withdrawn_request(isolated_sessions, routed):
    ref, number, _, ticket = routed
    with isolated_sessions.begin() as db:
        stale = network.checkout_ticket(db.get(Order, 1), db.get(Merchant, 1), None)
        result = network.submit(db, 1, ref, ticket, number)
    with isolated_sessions.begin() as db:
        network.withdraw(db, 1, ref, result.reference)
    with isolated_sessions.begin() as db:
        with pytest.raises(PaymentError):
            network.submit(db, 1, ref, stale, number)
        assert db.scalars(select(Transaction)).one().decision_reason == "withdrawn"


@pytest.mark.parametrize("funded", [True, False])
def test_shop_and_bank_display_real_decisions(sites, routed, isolated_sessions, funded):
    ref, number, _, _ = routed
    shop, bank = sites
    with isolated_sessions.begin() as db:
        db.get(Merchant, 1).requests_otp = False
        if not funded:
            db.scalar(select(Account).where(Account.customer_id == 7)).balance = 1
    sign_in(shop)
    login(bank, dict(email="owner@example.test", password="bank-test-only"))
    path = "/orders/" + ref
    denied = shop.post(path + "/payment", data=payment_form(shop.get(path), number))
    assert "CrossVault approval required" in denied.text
    assert "Approval required" in shop.get("/orders").text
    with isolated_sessions() as db:
        tx = db.scalars(select(Transaction)).one()
        assert "Approval required" in bank.get("/transactions/" + tx.public_id).text
        assert db.scalar(select(LedgerEntry.id)) is None
    # Only the cardholder can change protection, through the authenticated bank form.
    bank.post("/customer/cards/1/protection", data={
        "csrf_token": csrf_token(bank.get("/customer/cards")), "enabled": "off",
    }).raise_for_status()
    form = payment_form(denied, number)
    for _ in range(2):
        receipt = shop.post(path + "/payment", data=form)
        assert ("Payment complete" if funded else "Insufficient funds") in receipt.text
    with isolated_sessions() as db:
        attempts = db.scalars(select(Transaction).order_by(Transaction.id)).all()
        assert len(attempts) == 2
        detail = bank.get("/transactions/" + attempts[-1].public_id)
        assert ("Payment approved" if funded else "balance was too low") in detail.text
        assert len(db.scalars(select(LedgerEntry)).all()) == (2 if funded else 0)
    if funded:
        assert 'name="card_number"' not in receipt.text
        assert "99,895.50" in bank.get("/customer").text
        assert shop.post(path + "/payment/" + attempts[-1].public_id + "/withdraw",
                         data={"csrf_token": csrf_token(receipt)}).status_code == 409


def test_email_and_authenticated_verification(sites, routed, isolated_sessions, inbox):
    shop, bank = sites
    ref, number, _, _ = routed
    path = "/orders/" + ref
    sign_in(shop)
    form = payment_form(shop.get(path), number)
    for _ in range(2):
        receipt = shop.post(path + "/payment", data=form)
        assert "Bank OTP required" in receipt.text
    assert len(inbox) == 1
    message = inbox[0]
    body = message.get_content()
    assert message["To"] == "owner@example.test"
    assert "Foreign shop" in body and "INR 104.50" in body and number[-4:] in body and number not in body
    code = re.search(r"code is ([0-9]{6})", body)[1]
    assert code not in receipt.text and "owner@example.test" not in receipt.text
    with isolated_sessions() as db:
        tx = db.scalars(select(Transaction)).one()
        reference = tx.public_id
        assert reference in body
        assert db.scalars(select(Notification)).one().status == "sent"
        assert db.scalar(select(LedgerEntry.id)) is None
    action = f"/customer/payments/{reference}/verify"
    assert bank.get("/customer/verification").url.path == "/login"
    login(bank, dict(email="owner@example.test", password="bank-test-only"))
    verify = bank.get("/customer/verification")
    assert action in verify.text and "Verify and pay" in verify.text
    assert "DEMO NOTIFICATION CODE" not in verify.text and code not in verify.text
    assert bank.get(action).status_code == 405
    assert bank.post(action, data=dict(csrf_token="bad", code=code)).status_code == 403
    wrong = "000000" if code != "000000" else "111111"
    error = bank.post(action, data=dict(csrf_token=csrf_token(verify), code=wrong))
    assert "2 attempts remaining" in error.text
    for _ in range(2):
        paid = bank.post(action, data=dict(csrf_token=csrf_token(verify), code=code))
        assert "Payment approved" in paid.text
    assert "Payment complete" in shop.get(path).text
    with isolated_sessions() as db:
        assert len(db.scalars(select(LedgerEntry)).all()) == 2
        assert db.get(OtpRequest, 1).status == "verified"


def test_failed_email_closes_request_without_exposing_code(sites, routed, isolated_sessions, monkeypatch):
    from crossvault.core import email

    def fail(message):
        raise OSError("private SMTP diagnostic")

    monkeypatch.setattr(email, "deliver_bank_message", fail)
    shop, _ = sites
    path = "/orders/" + routed[0]
    sign_in(shop)
    receipt = shop.post(path + "/payment", data=payment_form(shop.get(path), routed[1]))
    assert "Email delivery failed" in receipt.text and "private SMTP diagnostic" not in receipt.text
    with isolated_sessions() as db:
        assert db.get(Transaction, 1).status == "declined"
        assert db.get(OtpRequest, 1).status == "locked"
        assert db.get(Notification, 1).status == "failed"
        assert db.scalar(select(LedgerEntry.id)) is None


@pytest.mark.parametrize("first", ["shop", "bank"])
def test_expired_email_releases_order_on_view(sites, routed, isolated_sessions, first):
    shop, bank = sites
    path = "/orders/" + routed[0]
    sign_in(shop)
    shop.post(path + "/payment", data=payment_form(shop.get(path), routed[1]))
    with isolated_sessions.begin() as db:
        db.get(OtpRequest, 1).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    if first == "bank":
        login(bank, dict(email="owner@example.test", password="bank-test-only"))
        assert "Verify and pay" not in bank.get("/customer/verification").text
    expired = shop.get(path)
    assert "OTP expired" in expired.text and 'name="ticket"' in expired.text
    with isolated_sessions() as db:
        assert db.get(Transaction, 1).decision_reason == "otp_expired"
        assert db.get(OtpRequest, 1).status == "expired"
        assert db.scalar(select(LedgerEntry.id)) is None




