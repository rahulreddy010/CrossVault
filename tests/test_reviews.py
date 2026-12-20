import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select

from conftest import csrf_token
from crossvault.core.models import (
    Card, LedgerEntry, Merchant, Notification, Order, OrderItem, OtpRequest,
    PaymentApproval, Transaction, User,
)
from crossvault.core.passwords import hash_password
from crossvault.services.reviews import ReviewClosed, decide_review


def login(site, who="owner"):
    password = "shop-test-only" if who == "buyer" else "bank-test-only"
    return site.post("/login", data=dict(email=who + "@example.test", password=password,
                                         csrf_token=csrf_token(site.get("/login"))))


def pay(shop, path, number):
    page = shop.get(path)
    ticket = re.search(r'name="ticket" value="([^"]+)"', page.text)[1]
    return shop.post(path + "/payment", data=dict(csrf_token=csrf_token(page), ticket=ticket, card_number=number))


@pytest.fixture
def blocked(sites, routed, isolated_sessions):
    shop, bank = sites
    with isolated_sessions.begin() as db:
        db.get(Merchant, 1).requests_otp = False
    login(shop, "buyer")
    path = "/orders/" + routed[0]
    assert "CrossVault approval required" in pay(shop, path, routed[1]).text
    with isolated_sessions() as db:
        review = db.scalars(select(PaymentApproval)).one()
        return path, "/customer/approvals/" + review.public_id


def test_alert_login_approve_and_explicit_retry(sites, routed, blocked, inbox, isolated_sessions):
    shop, bank = sites
    path, review = blocked
    assert "CrossVault approval required" in pay(shop, path, routed[1]).text
    assert len(inbox) == 1 and inbox[0]["To"] == "owner@example.test"
    body = inbox[0].get_content()
    assert "INR 104.50" in body and "Foreign shop" in body and routed[1][-4:] in body
    assert routed[1] not in body and "/approve\n" not in body
    link = urlsplit(re.search(r"https?://\S+", body)[0])
    assert link.path == review and not link.query
    assert bank.get(review).url.path == "/login"
    page = login(bank)
    assert page.url.path == review and "Approve one retry" in page.text
    assert review in bank.get("/customer/approvals").text
    assert "1 to review" in bank.get("/customer").text
    for action in ("approve", "reject"):
        assert bank.get(review + "/" + action).status_code == 405
        assert bank.post(review + "/" + action, data={"csrf_token": "bad"}).status_code == 403
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 1).status == "pending"
        assert db.scalar(select(LedgerEntry.id)) is None
    data = {"csrf_token": csrf_token(page)}
    approved = bank.post(review + "/approve", data=data)
    assert "Approved for one retry" in approved.text and path in approved.text
    assert bank.post(review + "/reject", data=data).status_code == 409
    assert bank.post(review + "/approve", data=data).status_code == 409
    with isolated_sessions() as db:
        grant = db.get(PaymentApproval, 1)
        assert grant.expires_at - grant.approved_at == timedelta(minutes=10)
        assert db.get(Order, 1).status == "open" and db.scalar(select(LedgerEntry.id)) is None
    assert "Ready to retry" in shop.get("/orders").text
    assert "Payment complete" in pay(shop, path, routed[1]).text
    assert "Approval used" in bank.get(review).text
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 1).status == "used"
        assert db.get(Transaction, 1).status == "declined"
        assert len(db.scalars(select(LedgerEntry)).all()) == 2


def test_only_owner_can_read_or_decide(sites, blocked, isolated_sessions):
    _, bank = sites
    _, review = blocked
    with isolated_sessions.begin() as db:
        db.add(User(full_name="Stranger", email="other@example.test", password_hash=hash_password("bank-test-only")))
    login(bank, "other")
    listing = bank.get("/customer/approvals")
    assert review not in listing.text and bank.get(review).status_code == 404
    for action in ("approve", "reject"):
        assert bank.post(review + "/" + action, data=dict(csrf_token=csrf_token(listing))).status_code == 404
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 1).status == "pending" and not db.get(Card, 1).is_frozen


def test_reject_freezes_and_cancels_other_requests(sites, routed, blocked, isolated_sessions):
    shop, bank = sites
    path, review = blocked
    login(bank)
    with isolated_sessions.begin() as db:
        merchant = Merchant(name="Domestic", country_code="IN")
        db.add(merchant)
        db.flush()
        order = Order(shop_user_id=1, merchant_id=merchant.id, amount=10, currency_code="INR")
        db.add(order)
        db.flush()
        db.add(OrderItem(order_id=order.id, product_name="Test", quantity=1, unit_price=10,
                         unit_shipping=0, ships_from="IN"))
        domestic = "/orders/" + order.public_id
    assert "Bank OTP required" in pay(shop, domestic, routed[1]).text
    token = csrf_token(bank.get(review))
    rejected = bank.post(review + "/reject", data=dict(csrf_token=token))
    assert "Request rejected" in rejected.text
    assert "Approve one retry" not in rejected.text
    assert "Request closed without payment" in pay(shop, path, routed[1]).text
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 1).status == "rejected"
        assert db.get(Card, 1).is_frozen and not db.get(Card, 2).is_frozen
        assert db.get(OtpRequest, 1).status == "locked"
        assert db.get(Transaction, 2).decision_reason == "card_frozen"
        assert db.get(Transaction, 3).decision_reason == "card_frozen"
        assert db.scalar(select(LedgerEntry.id)) is None
    bank.post("/customer/cards/1/unfreeze", data=dict(csrf_token=token)).raise_for_status()
    assert bank.post(review + "/approve", data=dict(csrf_token=token)).status_code == 409
    assert "CrossVault approval required" in pay(shop, path, routed[1]).text
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 2).status == "pending"


def test_expired_grant_requires_new_review(sites, routed, blocked, inbox, isolated_sessions):
    shop, bank = sites
    path, review = blocked
    login(bank)
    bank.post(review + "/approve", data=dict(csrf_token=csrf_token(bank.get(review)))).raise_for_status()
    with isolated_sessions.begin() as db:
        grant = db.get(PaymentApproval, 1)
        grant.approved_at = datetime.now(timezone.utc) - timedelta(minutes=11)
        grant.expires_at = grant.approved_at + timedelta(minutes=10)
    assert "Approval expired" in bank.get(review).text
    assert "Approval expired" in shop.get(path).text
    assert "CrossVault approval required" in pay(shop, path, routed[1]).text
    assert len(inbox) == 2


def test_failed_alert_keeps_review_and_retries_delivery(sites, routed, isolated_sessions, inbox, monkeypatch):
    from crossvault.core import email

    shop, bank = sites
    path = "/orders/" + routed[0]
    login(shop, "buyer")
    login(bank)
    with isolated_sessions.begin() as db:
        db.get(Merchant, 1).requests_otp = False

    def fail(message):
        raise OSError("private diagnostic")

    with monkeypatch.context() as patch:
        patch.setattr(email, "deliver_bank_message", fail)
        assert "CrossVault approval required" in pay(shop, path, routed[1]).text
    with isolated_sessions() as db:
        review = "/customer/approvals/" + db.get(PaymentApproval, 1).public_id
        assert db.get(Notification, 1).status == "failed"
    assert "Email delivery failed" in bank.get(review).text
    pay(shop, path, routed[1])
    assert len(inbox) == 1 and review in inbox[0].get_content()
    assert "Email delivery failed" not in bank.get(review).text
    with isolated_sessions() as db:
        assert db.scalars(select(PaymentApproval)).one().status == "pending"
        assert db.scalar(select(LedgerEntry.id)) is None


def test_simultaneous_decisions_have_one_winner(blocked, isolated_sessions):
    reference = blocked[1].split("/")[-1]
    barrier = Barrier(2)

    def submit(action):
        with isolated_sessions.begin() as db:
            barrier.wait(timeout=5)
            try:
                decide_review(db, 7, reference, action)
                return action
            except ReviewClosed:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["approve", "reject"]))
    assert results.count(None) == 1
    rejected = "reject" in results
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 1).status == ("rejected" if rejected else "approved")
        assert db.get(Card, 1).is_frozen == rejected
        assert db.scalar(select(LedgerEntry.id)) is None


def test_rejection_revokes_another_grant_and_unfreeze_does_not_restore_it(sites, routed, blocked, isolated_sessions):
    shop, bank = sites
    first_path, first_review = blocked
    login(bank)
    token = csrf_token(bank.get(first_review))
    bank.post(first_review + "/approve", data=dict(csrf_token=token)).raise_for_status()
    with isolated_sessions.begin() as db:
        order = Order(shop_user_id=1, merchant_id=1, amount=25, currency_code="INR")
        db.add(order)
        db.flush()
        db.add(OrderItem(order_id=order.id, product_name="Second order", quantity=1, unit_price=25,
                         unit_shipping=0, ships_from="US"))
        second_path = "/orders/" + order.public_id
    assert "CrossVault approval required" in pay(shop, second_path, routed[1]).text
    with isolated_sessions() as db:
        second_review = "/customer/approvals/" + db.get(PaymentApproval, 2).public_id
    bank.post(second_review + "/reject", data=dict(csrf_token=token)).raise_for_status()
    bank.post("/customer/cards/1/unfreeze", data=dict(csrf_token=token)).raise_for_status()
    assert "Approval revoked" in bank.get(first_review).text
    assert "CrossVault approval required" in pay(shop, first_path, routed[1]).text
    with isolated_sessions() as db:
        assert db.scalar(select(LedgerEntry.id)) is None


def test_changed_order_cannot_be_approved(sites, blocked, isolated_sessions):
    _, bank = sites
    _, review = blocked
    login(bank)
    token = csrf_token(bank.get(review))
    with isolated_sessions.begin() as db:
        db.get(Order, 1).amount += 1
    response = bank.post(review + "/approve", data=dict(csrf_token=token))
    assert response.status_code == 409 and "payment details changed" in response.text
    with isolated_sessions() as db:
        assert db.get(PaymentApproval, 1).status == "pending"
        assert db.scalar(select(LedgerEntry.id)) is None



def test_cardholder_alerts_and_filtered_history(sites, routed, blocked, isolated_sessions):
    shop, bank = sites
    path, review = blocked
    login(bank)
    alerts = bank.get("/customer/security").text
    assert review in alerts and "CrossVault approval request" in alerts and "Sent" in alerts
    assert "INR 104.50" in alerts and routed[1] not in alerts
    history = "/customer/transactions"
    for params in (dict(merchant="FOREIGN", region="international", status="declined"), {}):
        page = bank.get(history, params=params)
        assert page.status_code == 200 and "Foreign shop" in page.text
        assert routed[1][-4:] in page.text and routed[1] not in page.text
    for query in ("merchant=%25", "status=approved", "region=domestic"):
        assert "Foreign shop" not in bank.get(history + "?" + query).text
    assert bank.get(history + "?page=0").status_code == 422
    for _ in range(20):
        assert "CrossVault approval required" in pay(shop, path, routed[1]).text
    first = bank.get(history + "?merchant=Foreign&status=declined")
    from html import unescape
    link = unescape(re.search(r'href="([^"]+)">Older', first.text)[1])
    assert "merchant=Foreign" in link and "status=declined" in link
    second = bank.get(history + link)
    assert "Foreign shop" in second.text and "Newer" in second.text
    refs = lambda page: set(re.findall(r'href="/transactions/([^"]+)"', page.text))
    assert len(refs(first)) == 20 and len(refs(second)) == 1 and refs(first).isdisjoint(refs(second))
    with isolated_sessions.begin() as db:
        db.add(User(full_name="Stranger", email="other@example.test", password_hash=hash_password("bank-test-only")))
    bank.cookies.clear()
    login(bank, "other")
    for url in (history, "/customer/security", "/customer"):
        page = bank.get(url)
        assert page.status_code == 200 and "Foreign shop" not in page.text and review not in page.text
