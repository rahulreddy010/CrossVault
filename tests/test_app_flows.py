from __future__ import annotations

import pytest
import csv
import io
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from conftest import add_card, cleanup_user, csrf_token, login
from crossvault.core.database import SessionLocal
from crossvault.core.config import Settings
from crossvault.core.models import (
    Account,
    Bank,
    BinIinMapping,
    Card,
    CartItem,
    Merchant,
    OtpRequest,
    PaymentApproval,
    Product,
    SecurityLog,
    Transaction,
    User,
)
from crossvault.core.passwords import hash_password, verify_password
from crossvault.core.security import card_fingerprint
from crossvault.main import create_bank_app
from crossvault.routes.shop import router as old_storefront
from crossvault.routes.admin import _safe_csv_value
from crossvault.routes import payments as payment_routes


# Exercise the retired combined checkout only in the historical regression suite.
app = create_bank_app()
app.include_router(old_storefront)
app.include_router(payment_routes.legacy_checkout)


@pytest.fixture
def client():
    with TestClient(app) as browser:
        yield browser


def _reference_ids() -> tuple[int, int, int]:
    with SessionLocal() as db:
        product_id = db.scalar(select(Product.id).where(Product.is_active.is_(True)).order_by(Product.id))
        india_id = db.scalar(select(Merchant.id).where(Merchant.name == "CrossVault India Market"))
        us_id = db.scalar(select(Merchant.id).where(Merchant.name == "CrossVault US Store"))
    assert product_id is not None and india_id is not None and us_id is not None, "run the demo seed command first"
    return product_id, india_id, us_id


def _product_price(product_id: int) -> Decimal:
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        assert product is not None
        return product.price


def _add_product(client, product_id: int, quantity: int = 1) -> None:
    page = client.get("/customer/cards")
    response = client.post(
        f"/shop/products/{product_id}/add",
        data={"csrf_token": csrf_token(page), "quantity": str(quantity)},
    )
    assert response.status_code == 200
    assert response.url.path == "/shop/cart"


def _checkout(client, card_id: int, merchant_id: int):
    page = client.get("/checkout")
    return client.post(
        "/checkout",
        data={"csrf_token": csrf_token(page), "card_id": str(card_id), "merchant_id": str(merchant_id)},
    )


def _latest_card_id(user_id: int) -> int:
    with SessionLocal() as db:
        card_id = db.scalar(select(Card.id).where(Card.owner_id == user_id).order_by(Card.id.desc()))
    assert card_id is not None
    return card_id


def _issue(client):
    page = client.get("/customer/cards")
    token = re.search(r'name="issue_token" value="([^"]+)"', page.text).group(1)
    data = {"csrf_token": csrf_token(page), "issue_token": token, "nickname": "Travel"}
    result = client.post("/customer/cards/issue", data=data)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    number = re.search(r'id="issued-number">([0-9 ]+)</code>', result.text).group(1).replace(" ", "")
    assert number.startswith("990901") and len(number) == 16
    assert 'id="issued-number"' not in client.post("/customer/cards/issue", data=data).text
    return number


def _control(client, card_id, action, **fields):
    return client.post(f"/customer/cards/{card_id}/{action}",
                       data={"csrf_token": csrf_token(client.get("/customer/cards")), **fields})


def test_issue_and_independent_protection(client, customer_account):
    login(client, customer_account)
    number = _issue(client)
    first = _latest_card_id(customer_account["id"])
    second_number = _issue(client)
    assert number != second_number
    page = _control(client, first, "protection", enabled="off")
    assert "CrossVault protection off" in page.text and "CrossVault protection on" in page.text
    assert number not in page.text.replace(" ", "")
    with SessionLocal() as db:
        cards = db.scalars(select(Card).where(Card.owner_id == customer_account["id"]).order_by(Card.id)).all()
        assert len(cards) == 2 and cards[0].account_id == cards[1].account_id
        assert cards[0].account_id and cards[0].bin_mapping.bank.name == "Demo Bank"
        assert cards[0].fingerprint == card_fingerprint(number)
        assert cards[0].last_four == number[-4:]
        assert not cards[0].protection_enabled and cards[1].protection_enabled
        assert not cards[0].is_frozen
        logs = db.scalars(select(SecurityLog.details).where(SecurityLog.actor_user_id == customer_account["id"])).all()
        assert number not in str(logs)
    assert "CrossVault protection off" not in _control(client, first, "protection", enabled="on").text
    assert "Card ending " + number[-4:] in client.get("/customer/security").text


def test_freeze_blocks_saved_and_typed_card_until_unfrozen(client, customer_account):
    login(client, customer_account)
    number = _issue(client)
    card_id = _latest_card_id(customer_account["id"])
    product, india, overseas = _reference_ids()
    _add_product(client, product)
    assert "Unfreeze card" in _control(client, card_id, "freeze").text
    _control(client, card_id, "deactivate")
    assert "Unfreeze card" in _control(client, card_id, "activate").text
    page = client.get("/checkout")
    assert "···· " + number[-4:] not in page.text
    assert "Payment declined" in _checkout(client, card_id, india).text
    typed = client.post("/checkout", data={"csrf_token": csrf_token(page), "card_number": number, "merchant_id": overseas})
    assert "Payment declined" in typed.text and "card was frozen" in typed.text
    _control(client, card_id, "unfreeze")
    assert "Payment approved" in _checkout(client, card_id, india).text


def test_freeze_revokes_approvals_and_pending_code(client, customer_account, monkeypatch):
    login(client, customer_account)
    _issue(client)
    card_id = _latest_card_id(customer_account["id"])
    product, _, overseas = _reference_ids()
    _add_product(client, product)
    codes = []
    monkeypatch.setattr(payment_routes, "get_settings", lambda: SimpleNamespace(otp_email_configured=True))
    monkeypatch.setattr(payment_routes, "send_transaction_otp", lambda recipient, code, **kw: codes.append(code))
    result = _checkout(client, card_id, overseas)
    reference = result.url.path.rsplit("/", 1)[-1]
    with SessionLocal.begin() as db:
        tx = db.scalar(select(Transaction).where(Transaction.public_id == reference))
        tx_id = tx.id
        now = datetime.now(timezone.utc)
        db.add(PaymentApproval(transaction_id=tx_id, status="approved", approved_at=now,
                               expires_at=now + timedelta(minutes=10)))
    _control(client, card_id, "freeze")
    _control(client, card_id, "unfreeze")
    replay = client.post(f"/customer/verification/{reference}",
                         data={"csrf_token": csrf_token(result), "code": codes[0]})
    assert "Payment declined" in replay.text
    with SessionLocal() as db:
        assert db.scalar(select(PaymentApproval.status).where(PaymentApproval.transaction_id == tx_id)) == "revoked"
        assert db.scalar(select(OtpRequest.status).where(OtpRequest.transaction_id == tx_id)) == "locked"


def test_card_controls_require_owner_and_csrf(client, customer_account):
    login(client, customer_account)
    _issue(client)
    card_id = _latest_card_id(customer_account["id"])
    assert client.post(f"/customer/cards/{card_id}/freeze", data={"csrf_token": "invalid"}).status_code == 403
    assert client.get(f"/customer/cards/{card_id}/freeze").status_code == 405
    email = f"other-{uuid4().hex}@crossvault.local"
    password = "Test-only-" + uuid4().hex
    try:
        with SessionLocal.begin() as db:
            db.add(User(full_name="Other", email=email, password_hash=hash_password(password), role="customer"))
        with TestClient(app) as other:
            login(other, {"email": email, "password": password})
            assert _control(other, card_id, "freeze").status_code == 404
            assert _control(other, card_id, "protection", enabled="off").status_code == 404
        with SessionLocal() as db:
            card = db.get(Card, card_id)
            assert not card.is_frozen and card.protection_enabled
    finally:
        cleanup_user(email)


def _transaction_status(public_id: str) -> tuple[str, str, str]:
    with SessionLocal() as db:
        transaction = db.scalar(select(Transaction).where(Transaction.public_id == public_id))
        assert transaction is not None
        return transaction.status, transaction.authentication_status, transaction.transaction_type


def test_public_and_authenticated_pages_render_and_access_is_scoped(client, customer_account):
    product_id, _, _ = _reference_ids()
    home = client.get("/")
    assert home.status_code == 200
    shop = client.get("/shop")
    assert shop.status_code == 200
    assert shop.headers["cache-control"].startswith("no-store")
    assert shop.headers["x-content-type-options"] == "nosniff"
    assert shop.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in shop.headers["content-security-policy"]
    assert client.get("/shop?category=Smartphones").status_code == 200
    assert client.get(f"/shop/products/{product_id}").status_code == 200

    for path in (
        "/customer/cards",
        "/shop/cart",
        "/checkout",
        "/customer/verification",
        "/customer/transactions",
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert response.url.path == "/login"

    login(client, customer_account)
    dashboard = client.get("/customer")
    assert dashboard.status_code == 200
    assert "Welcome, Regression Test Customer" in dashboard.text
    assert "Demo balance" in dashboard.text
    assert "₹100,000.00" in dashboard.text
    assert "Account ledger" in dashboard.text
    for path in (
        "/customer",
        "/customer/cards",
        "/shop/cart",
        "/checkout",
        "/customer/verification",
        "/customer/transactions",
    ):
        assert client.get(path).status_code == 200, path
    assert client.get("/admin").status_code == 403
    assert client.get("/admin/products").status_code == 403
    assert client.get("/admin/reference-data").status_code == 403
    assert client.get("/admin/merchants").status_code == 403
    assert client.get("/admin/reports").status_code == 403
    assert client.get("/admin/reports.csv").status_code == 403
    assert client.get("/transactions/not-a-real-id").status_code == 404


def test_registration_csrf_role_lock_and_login_throttle(client):
    email = f"register-{uuid4().hex}@crossvault.local"
    password = f"LocalRegister-{uuid4().hex[:16]}!"
    try:
        page = client.get("/register")
        token = csrf_token(page)
        rejected = client.post(
            "/register",
            data={
                "csrf_token": "wrong-token",
                "full_name": "Regression User",
                "email": email,
                "password": password,
                "password_confirm": password,
                "role": "admin",
            },
        )
        assert rejected.status_code == 403

        created = client.post(
            "/register",
            data={
                "csrf_token": token,
                "full_name": "Regression User",
                "email": email,
                "password": password,
                "password_confirm": password,
                "role": "admin",
            },
        )
        assert created.status_code == 200
        assert created.url.path == "/customer"
        with SessionLocal() as db:
            user = db.scalar(select(User).where(User.email == email))
            assert user is not None
            assert user.role == "customer"
            assert user.password_hash != password
            assert verify_password(password, user.password_hash)

        client.post("/logout", data={"csrf_token": csrf_token(created)})
        page = client.get("/login")
        bad_data = {"csrf_token": csrf_token(page), "email": "missing@crossvault.local", "password": "Incorrect-Password-123!"}
        for _ in range(8):
            assert client.post("/login", data=bad_data).status_code == 401
        blocked = client.post("/login", data=bad_data)
        assert blocked.status_code == 429
        assert blocked.headers.get("retry-after")
    finally:
        cleanup_user(email)


def test_customer_profile_updates_contact_and_password_safely(client, customer_account):
    login(client, customer_account)
    page = client.get("/customer/profile")
    assert page.status_code == 200
    csrf = csrf_token(page)
    denied = client.post(
        "/customer/profile",
        data={
            "csrf_token": csrf,
            "full_name": "Updated Customer",
            "email": customer_account["email"],
            "phone": "+91 98765-43210",
            "current_password": "wrong-current-password",
            "new_password": "NewLocalPassword-2026!",
            "new_password_confirm": "NewLocalPassword-2026!",
        },
    )
    assert denied.status_code == 400
    assert "current password" in denied.text

    page = client.get("/customer/profile")
    changed = client.post(
        "/customer/profile",
        data={
            "csrf_token": csrf_token(page),
            "full_name": "Updated Customer",
            "email": customer_account["email"],
            "phone": "+91 98765-43210",
            "current_password": customer_account["password"],
            "new_password": "NewLocalPassword-2026!",
            "new_password_confirm": "NewLocalPassword-2026!",
        },
    )
    assert changed.status_code == 200
    assert changed.url.path == "/customer/profile"
    with SessionLocal() as db:
        user = db.get(User, customer_account["id"])
        assert user is not None
        assert user.full_name == "Updated Customer"
        assert user.phone == "+91 98765-43210"
        assert user.password_hash != "NewLocalPassword-2026!"
        assert verify_password("NewLocalPassword-2026!", user.password_hash)
        assert db.scalar(select(SecurityLog).where(SecurityLog.actor_user_id == user.id, SecurityLog.event_type == "profile_updated")) is not None


def test_customer_security_activity_is_scoped_and_masks_unregistered_card(client, customer_account):
    login(client, customer_account)
    cards_page = client.get("/customer/cards")
    attempted_pan = "1234567890123456"
    rejected = client.post(
        "/customer/cards",
        data={"csrf_token": csrf_token(cards_page), "card_number": attempted_pan},
    )
    assert rejected.status_code == 400
    security_page = client.get("/customer/security")
    assert security_page.status_code == 200
    assert "Unregistered Card Attempt" in security_page.text
    assert "Only card length recorded: 16 digits" in security_page.text
    assert attempted_pan not in security_page.text
    assert "9900011234567890" not in security_page.text


def test_production_settings_reject_the_development_secret():
    try:
        Settings(app_env="production", secret_key="development-only-change-me")
    except ValueError as error:
        assert "private SECRET_KEY" in str(error)
    else:
        raise AssertionError("production settings must reject the development secret")
    assert len(Settings(app_env="production", secret_key="safe-local-test-secret-1234567890").secret_key) >= 32


def test_card_registration_storage_deactivation_and_unregistered_logging(client, customer_account):
    login(client, customer_account)
    pan = "9900011234567890"
    page_text = add_card(client, pan)
    assert "7890" in page_text
    assert pan not in page_text

    with SessionLocal() as db:
        card = db.scalar(select(Card).where(Card.owner_id == customer_account["id"]))
        assert card is not None
        assert card.last_four == "7890"
        assert card.fingerprint != pan
        assert len(card.fingerprint) == 64
        assert not hasattr(card, "card_number")
        mapping = db.get(BinIinMapping, card.bin_mapping_id)
        assert mapping is not None and mapping.issuing_country_code == "IN"

    page = client.get("/customer/cards")
    rejected = client.post(
        "/customer/cards",
        data={"csrf_token": csrf_token(page), "card_number": "1234567890123456"},
    )
    assert rejected.status_code == 400
    assert "no card number was saved" in rejected.text
    with SessionLocal() as db:
        event = db.scalar(select(SecurityLog).where(SecurityLog.actor_user_id == customer_account["id"], SecurityLog.event_type == "unregistered_card_attempt"))
        assert event is not None
        assert "1234567890123456" not in str(event.details)

    card_id = _latest_card_id(customer_account["id"])
    page = client.get("/customer/cards")
    deactivated = client.post(f"/customer/cards/{card_id}/deactivate", data={"csrf_token": csrf_token(page)})
    assert deactivated.status_code == 200
    with SessionLocal() as db:
        card = db.get(Card, card_id)
        assert card is not None and not card.is_active


def test_unregistered_checkout_is_declined_and_only_metadata_is_logged(client, customer_account):
    product_id, india_id, _ = _reference_ids()
    login(client, customer_account)
    _add_product(client, product_id)
    page = client.get("/checkout")
    response = client.post(
        "/checkout",
        data={
            "csrf_token": csrf_token(page),
            "merchant_id": str(india_id),
            "card_number": "9912345678901234",
        },
    )
    assert response.status_code == 200
    assert response.url.path.startswith("/transactions/")
    assert "not associated with your CrossVault account" in response.text
    assert "no card number was saved" in response.text

    public_id = response.url.path.rsplit("/", 1)[-1]
    with SessionLocal() as db:
        transaction = db.scalar(select(Transaction).where(Transaction.public_id == public_id))
        assert transaction is not None
        log = db.scalar(select(SecurityLog).where(SecurityLog.transaction_id == transaction.id))
        assert transaction.card_id is None
        assert transaction.transaction_type == "unknown"
        assert transaction.status == "declined"
        assert transaction.card_country_code is None
        assert log is not None
        assert log.event_type == "unregistered_card_checkout_attempt"
        assert log.details == {"pan_length": 16, "reason": "card_not_registered_or_invalid"}
        assert "9912345678901234" not in str(log.details)


def test_cart_quantity_updates_and_owner_scope(client, customer_account):
    login(client, customer_account)
    product_id, _, _ = _reference_ids()
    _add_product(client, product_id, 2)
    cart = client.get("/shop/cart")
    assert "value=\"2\"" in cart.text
    item_match = re.search(r"/shop/cart/items/(\d+)/update", cart.text)
    assert item_match is not None
    item_id = item_match.group(1)
    update_response = client.post(
        f"/shop/cart/items/{item_id}/update",
        data={"csrf_token": csrf_token(cart), "quantity": "3"},
    )
    assert update_response.status_code == 200
    assert "value=\"3\"" in update_response.text
    assert f"₹{_product_price(product_id) * 3:,.2f}" in update_response.text

    removed = client.post(
        f"/shop/cart/items/{item_id}/remove",
        data={"csrf_token": csrf_token(update_response)},
    )
    assert removed.status_code == 200
    assert "Your cart is empty" in removed.text


def test_domestic_and_cross_border_success_flow(client, customer_account):
    login(client, customer_account)
    card_html = add_card(client)
    card_id = _latest_card_id(customer_account["id"])
    product_id, india_id, us_id = _reference_ids()

    _add_product(client, product_id)
    domestic = _checkout(client, card_id, india_id)
    assert domestic.url.path.startswith("/transactions/")
    assert "Payment approved" in domestic.text
    assert "DOMESTIC TRANSACTION" in domestic.text
    domestic_id = domestic.url.path.rsplit("/", 1)[-1]
    assert _transaction_status(domestic_id) == ("approved", "not_required", "domestic")
    assert "Your cart is empty" in client.get("/shop/cart").text

    _add_product(client, product_id)
    international = _checkout(client, card_id, us_id)
    assert "Verification required" in international.text
    assert "DEMO NOTIFICATION CODE" not in international.text
    public_id = international.url.path.rsplit("/", 1)[-1]
    assert _transaction_status(public_id) == ("pending", "pending", "international")

    notifications = client.get("/customer/verification")
    code_match = re.search(r"DEMO NOTIFICATION CODE\s*</span>\s*<strong>(\d{6})</strong>", notifications.text)
    assert code_match is not None
    assert "CARD ISSUED IN" in notifications.text
    assert "MERCHANT COUNTRY" in notifications.text
    verify_response = client.post(
        f"/customer/verification/{public_id}",
        data={"csrf_token": csrf_token(notifications), "code": code_match.group(1)},
    )
    assert "Payment approved" in verify_response.text
    assert _transaction_status(public_id) == ("approved", "succeeded", "international")
    assert "Your cart is empty" in client.get("/shop/cart").text

    history = client.get("/customer/transactions")
    assert domestic_id in history.text and public_id in history.text


def test_configured_otp_is_emailed_to_account_and_hidden_from_page(client, customer_account, monkeypatch):
    login(client, customer_account)
    add_card(client, "9900015555444433")
    card_id = _latest_card_id(customer_account["id"])
    product_id, _, us_id = _reference_ids()
    _add_product(client, product_id)

    delivered = {}
    monkeypatch.setattr(payment_routes, "get_settings", lambda: SimpleNamespace(otp_email_configured=True))

    def capture_email(recipient, code, **details):
        delivered.update(recipient=recipient, code=code, details=details)

    monkeypatch.setattr(payment_routes, "send_transaction_otp", capture_email)
    pending = _checkout(client, card_id, us_id)
    public_id = pending.url.path.rsplit("/", 1)[-1]
    assert delivered["recipient"] == customer_account["email"]
    assert "merchant_name" in delivered["details"]

    notifications = client.get("/customer/verification")
    assert "OTP SENT BY EMAIL" in notifications.text
    assert "DEMO NOTIFICATION CODE" not in notifications.text
    assert f"<strong>{delivered['code']}</strong>" not in notifications.text
    verified = client.post(
        f"/customer/verification/{public_id}",
        data={"csrf_token": csrf_token(notifications), "code": delivered["code"]},
    )
    assert "Payment approved" in verified.text
    assert _transaction_status(public_id) == ("approved", "succeeded", "international")


def test_email_delivery_failure_declines_pending_payment(client, customer_account, monkeypatch):
    login(client, customer_account)
    add_card(client, "9900016666555544")
    card_id = _latest_card_id(customer_account["id"])
    product_id, _, us_id = _reference_ids()
    _add_product(client, product_id)
    monkeypatch.setattr(payment_routes, "get_settings", lambda: SimpleNamespace(otp_email_configured=True))

    def fail_email(*args, **kwargs):
        raise OSError("SMTP is unavailable")

    monkeypatch.setattr(payment_routes, "send_transaction_otp", fail_email)
    result = _checkout(client, card_id, us_id)
    public_id = result.url.path.rsplit("/", 1)[-1]
    assert "could not deliver the verification email" in result.text
    assert _transaction_status(public_id) == ("declined", "failed", "international")

    notification_page = client.get("/customer/verification")
    assert "DEMO NOTIFICATION CODE" not in notification_page.text


def test_otp_wrong_attempt_limit_expiry_and_idor(client, customer_account):
    login(client, customer_account)
    add_card(client, "9900019876543210")
    card_id = _latest_card_id(customer_account["id"])
    product_id, _, us_id = _reference_ids()
    _add_product(client, product_id)

    pending = _checkout(client, card_id, us_id)
    public_id = pending.url.path.rsplit("/", 1)[-1]
    notifications = client.get("/customer/verification")
    correct_code = re.search(r"DEMO NOTIFICATION CODE\s*</span>\s*<strong>(\d{6})</strong>", notifications.text).group(1)
    wrong_code = "000001" if correct_code == "000000" else "000000"
    for attempt in range(3):
        response = client.post(
            f"/customer/verification/{public_id}",
            data={"csrf_token": csrf_token(notifications), "code": wrong_code},
        )
        notifications = response
        if attempt < 2:
            assert "That code was incorrect" in response.text
    assert "Payment declined" in response.text
    assert _transaction_status(public_id) == ("declined", "failed", "international")

    # The declined payment leaves its cart contents available for another attempt.
    next_pending = _checkout(client, card_id, us_id)
    expired_id = next_pending.url.path.rsplit("/", 1)[-1]
    with SessionLocal.begin() as db:
        transaction = db.scalar(select(Transaction).where(Transaction.public_id == expired_id))
        assert transaction is not None
        db.execute(
            update(OtpRequest)
            .where(OtpRequest.transaction_id == transaction.id)
            .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
    verification = client.get("/customer/verification")
    assert "DEMO NOTIFICATION CODE" not in verification.text
    expired_result = client.get(f"/transactions/{expired_id}")
    assert "Payment declined" in expired_result.text
    assert _transaction_status(expired_id) == ("declined", "failed", "international")


def test_customer_cannot_view_another_customers_transaction(client, customer_account):
    login(client, customer_account)
    add_card(client)
    card_id = _latest_card_id(customer_account["id"])
    product_id, _, us_id = _reference_ids()
    _add_product(client, product_id)
    pending = _checkout(client, card_id, us_id)
    public_id = pending.url.path.rsplit("/", 1)[-1]

    other_email = f"other-{uuid4().hex}@crossvault.local"
    other_password = f"LocalOther-{uuid4().hex[:16]}!"
    try:
        with SessionLocal.begin() as db:
            db.add(User(full_name="Other Test Customer", email=other_email, password_hash=hash_password(other_password), role="customer"))
        page = client.get("/login")
        client.post("/logout", data={"csrf_token": csrf_token(page)})
        page = client.get("/login")
        client.post("/login", data={"csrf_token": csrf_token(page), "email": other_email, "password": other_password})
        response = client.get(f"/transactions/{public_id}")
        assert response.status_code == 404
    finally:
        cleanup_user(other_email)


def test_admin_monitoring_is_role_protected_and_otp_is_never_exposed(client, customer_account, admin_account):
    login(client, customer_account)
    add_card(client)
    card_id = _latest_card_id(customer_account["id"])
    product_id, _, us_id = _reference_ids()
    _add_product(client, product_id)
    pending = _checkout(client, card_id, us_id)
    public_id = pending.url.path.rsplit("/", 1)[-1]
    customer_otp_page = client.get("/customer/verification")
    otp_match = re.search(r"DEMO NOTIFICATION CODE\s*</span>\s*<strong>(\d{6})</strong>", customer_otp_page.text)
    assert otp_match is not None
    simulated_code = otp_match.group(1)

    admin_client = TestClient(app)
    try:
        unauthenticated = admin_client.get("/admin", follow_redirects=False)
        assert unauthenticated.status_code == 303
        assert unauthenticated.headers["location"] == "/login"
        login_page = admin_client.get("/login")
        admin_login = admin_client.post(
            "/login",
            data={
                "email": admin_account["email"],
                "password": admin_account["password"],
                "csrf_token": csrf_token(login_page),
            },
        )
        assert admin_login.status_code == 200 and admin_login.url.path == "/admin"
        for path in (
            "/admin",
            "/admin/customers",
            f"/admin/customers/{customer_account['id']}",
            "/admin/cards",
            "/admin/reports",
            "/admin/transactions",
            f"/admin/transactions/{public_id}",
            "/admin/otp",
            "/admin/security",
        ):
            response = admin_client.get(path)
            assert response.status_code == 200, path

        otp_admin_page = admin_client.get("/admin/otp")
        assert simulated_code not in otp_admin_page.text
        assert "code_hash" not in otp_admin_page.text
        assert "code_nonce" not in otp_admin_page.text
        assert "···· 7890" in admin_client.get("/admin/cards").text
        assert "9900011234567890" not in admin_client.get("/admin/cards").text
        assert "manual approval" in admin_client.get("/admin/transactions").text

        customer_detail = admin_client.get(f"/admin/customers/{customer_account['id']}")
        csrf_rejected = admin_client.post(
            f"/admin/customers/{customer_account['id']}/active",
            data={"csrf_token": "invalid", "is_active": "false"},
        )
        assert csrf_rejected.status_code == 403
        with SessionLocal() as db:
            still_active = db.get(User, customer_account["id"])
            assert still_active is not None and still_active.is_active
        disabled = admin_client.post(
            f"/admin/customers/{customer_account['id']}/active",
            data={"csrf_token": csrf_token(customer_detail), "is_active": "false"},
        )
        assert disabled.status_code == 200 and disabled.url.path == f"/admin/customers/{customer_account['id']}"
        assert admin_client.get(f"/admin/customers/{customer_account['id']}").status_code == 200
        with SessionLocal() as db:
            target = db.get(User, customer_account["id"])
            assert target is not None and target.is_active is False
            event = db.scalar(
                select(SecurityLog).where(
                    SecurityLog.actor_user_id == admin_account["id"],
                    SecurityLog.event_type == "customer_deactivated",
                )
            )
            assert event is not None and event.details["customer_id"] == customer_account["id"]

        customer_response = client.get("/customer/cards", follow_redirects=False)
        assert customer_response.status_code == 303
        assert customer_response.headers["location"] == "/login"
    finally:
        admin_client.close()


def test_admin_product_catalog_lifecycle_and_cart_cleanup(customer_account, admin_account):
    admin_client = TestClient(app)
    customer_client = TestClient(app)
    product_id = None
    test_category = f"Regression-{uuid4().hex[:8]}"
    try:
        admin_login_page = admin_client.get("/login")
        admin_login = admin_client.post(
            "/login",
            data={
                "email": admin_account["email"],
                "password": admin_account["password"],
                "csrf_token": csrf_token(admin_login_page),
            },
        )
        assert admin_login.status_code == 200 and admin_login.url.path == "/admin"
        editor = admin_client.get("/admin/products/new")
        invalid_price = admin_client.post(
            "/admin/products",
            data={
                "csrf_token": csrf_token(editor),
                "name": "Invalid Price Item",
                "category": test_category,
                "description": "Must not be saved.",
                "price": "0.001",
            },
        )
        assert invalid_price.status_code == 400
        assert "finite price greater than zero" in invalid_price.text
        created = admin_client.post(
            "/admin/products",
            data={
                "csrf_token": csrf_token(editor),
                "name": "<script>Demo Lamp</script>",
                "category": test_category,
                "description": "Temporary catalog regression item.",
                "price": "1250.50",
            },
        )
        assert created.status_code == 200 and "/admin/products/" in created.url.path
        assert "&lt;script&gt;Demo Lamp&lt;/script&gt;" in created.text
        assert "<script>Demo Lamp</script>" not in created.text
        with SessionLocal() as db:
            product = db.scalar(select(Product).where(Product.category == test_category))
            assert product is not None and product.price == Decimal("1250.50")
            product_id = product.id

        customer_login_page = customer_client.get("/login")
        customer_login = customer_client.post(
            "/login",
            data={
                "email": customer_account["email"],
                "password": customer_account["password"],
                "csrf_token": csrf_token(customer_login_page),
            },
        )
        assert customer_login.status_code == 200
        shop_page = customer_client.get("/shop")
        add = customer_client.post(
            f"/shop/products/{product_id}/add",
            data={"csrf_token": csrf_token(shop_page), "quantity": "2"},
        )
        assert add.status_code == 200
        assert "Demo Lamp" in customer_client.get("/shop/cart").text

        product_page = admin_client.get(f"/admin/products/{product_id}/edit")
        saved = admin_client.post(
            f"/admin/products/{product_id}/edit",
            data={
                "csrf_token": csrf_token(product_page),
                "name": "Demo Lamp Revised",
                "category": test_category,
                "description": "Updated description.",
                "price": "1399.99",
            },
        )
        assert saved.status_code == 200
        assert "Demo Lamp Revised" in customer_client.get("/shop").text

        inventory = admin_client.get("/admin/products")
        invalid_csrf = admin_client.post(
            f"/admin/products/{product_id}/active",
            data={"csrf_token": "invalid", "is_active": "false"},
        )
        assert invalid_csrf.status_code == 403
        disabled = admin_client.post(
            f"/admin/products/{product_id}/active",
            data={"csrf_token": csrf_token(inventory), "is_active": "false"},
        )
        assert disabled.status_code == 200 and disabled.url.path == "/admin/products"
        assert "Demo Lamp Revised" not in customer_client.get("/shop").text
        assert "Your cart is empty" in customer_client.get("/shop/cart").text
        with SessionLocal() as db:
            product = db.get(Product, product_id)
            assert product is not None and not product.is_active
            assert db.scalar(select(CartItem.id).where(CartItem.product_id == product_id)) is None
            events = db.scalars(
                select(SecurityLog.event_type).where(
                    SecurityLog.actor_user_id == admin_account["id"],
                )
            ).all()
            assert "product_created" in events
            assert "product_updated" in events
            assert "product_deactivated" in events
    finally:
        if product_id is not None:
            with SessionLocal.begin() as db:
                db.execute(delete(CartItem).where(CartItem.product_id == product_id))
                db.execute(delete(Product).where(Product.id == product_id))
        admin_client.close()
        customer_client.close()


def test_admin_bank_and_bin_mapping_controls_geographic_card_resolution(customer_account, admin_account):
    admin_client = TestClient(app)
    customer_client = TestClient(app)
    bank_id = None
    mapping_ids: list[int] = []
    try:
        admin_login_page = admin_client.get("/login")
        admin_login = admin_client.post(
            "/login",
            data={
                "email": admin_account["email"],
                "password": admin_account["password"],
                "csrf_token": csrf_token(admin_login_page),
            },
        )
        assert admin_login.status_code == 200

        reference_page = admin_client.get("/admin/reference-data")
        bank_name = f"CrossVault Regression Bank {uuid4().hex[:8]}"
        bank_created = admin_client.post(
            "/admin/banks",
            data={"csrf_token": csrf_token(reference_page), "name": bank_name, "country_code": "CA"},
        )
        assert bank_created.status_code == 200 and bank_created.url.path == "/admin/reference-data"
        with SessionLocal() as db:
            bank = db.scalar(select(Bank).where(Bank.name == bank_name))
            assert bank is not None
            bank_id = bank.id

        while True:
            prefix6 = f"{700000 + int(uuid4().hex[:4], 16) % 200000:06d}"
            prefix8 = prefix6 + "42"
            with SessionLocal() as db:
                collision = db.scalar(select(BinIinMapping.id).where(BinIinMapping.prefix.in_([prefix6, prefix8])))
            if collision is None:
                break

        map_form = admin_client.get("/admin/bin-mappings/new")
        map6_created = admin_client.post(
            "/admin/bin-mappings",
            data={
                "csrf_token": csrf_token(map_form),
                "prefix": prefix6,
                "bank_id": str(bank_id),
                "network": "Visa",
                "issuing_country_code": "CA",
                "card_type": "debit",
            },
        )
        assert map6_created.status_code == 200
        with SessionLocal() as db:
            map6 = db.scalar(select(BinIinMapping).where(BinIinMapping.prefix == prefix6))
            assert map6 is not None
            map6_id = map6.id
            mapping_ids.append(map6.id)

        duplicate_page = admin_client.get("/admin/bin-mappings/new")
        duplicate = admin_client.post(
            "/admin/bin-mappings",
            data={
                "csrf_token": csrf_token(duplicate_page),
                "prefix": prefix6,
                "bank_id": str(bank_id),
                "network": "Visa",
                "issuing_country_code": "CA",
                "card_type": "debit",
            },
        )
        assert duplicate.status_code == 400
        assert "already registered" in duplicate.text

        map8_page = admin_client.get("/admin/bin-mappings/new")
        map8_created = admin_client.post(
            "/admin/bin-mappings",
            data={
                "csrf_token": csrf_token(map8_page),
                "prefix": prefix8,
                "bank_id": str(bank_id),
                "network": "Mastercard",
                "issuing_country_code": "CA",
                "card_type": "credit",
            },
        )
        assert map8_created.status_code == 200
        with SessionLocal() as db:
            map8 = db.scalar(select(BinIinMapping).where(BinIinMapping.prefix == prefix8))
            assert map8 is not None
            map8_id = map8.id
            mapping_ids.append(map8.id)

        customer_login_page = customer_client.get("/login")
        customer_login = customer_client.post(
            "/login",
            data={
                "email": customer_account["email"],
                "password": customer_account["password"],
                "csrf_token": csrf_token(customer_login_page),
            },
        )
        assert customer_login.status_code == 200
        pan = prefix8 + "12345678"
        add_card(customer_client, pan)
        with SessionLocal() as db:
            card = db.scalar(select(Card).where(Card.owner_id == customer_account["id"], Card.last_four == "5678"))
            assert card is not None and card.bin_mapping_id == map8_id
            long_card_id = card.id
            assert db.get(BinIinMapping, card.bin_mapping_id).issuing_country_code == "CA"
        product_id, _, us_id = _reference_ids()
        _add_product(customer_client, product_id)

        map8_edit_page = admin_client.get(f"/admin/bin-mappings/{map8_id}/edit")
        blocked_change = admin_client.post(
            f"/admin/bin-mappings/{map8_id}/edit",
            data={
                "csrf_token": csrf_token(map8_edit_page),
                "prefix": prefix8,
                "bank_id": str(bank_id),
                "network": "Mastercard",
                "issuing_country_code": "US",
                "card_type": "credit",
            },
        )
        assert blocked_change.status_code == 400
        assert "locked to preserve" in blocked_change.text

        reference_page = admin_client.get("/admin/reference-data")
        deactivate_mapping = admin_client.post(
            f"/admin/bin-mappings/{map8_id}/active",
            data={"csrf_token": csrf_token(reference_page), "is_active": "false"},
        )
        assert deactivate_mapping.status_code == 200
        unavailable_mapping_checkout = _checkout(customer_client, long_card_id, us_id)
        assert unavailable_mapping_checkout.status_code == 400
        assert "active registered card" in unavailable_mapping_checkout.text
        shorter_card_number = prefix8 + "87654321"
        add_card(customer_client, shorter_card_number)
        with SessionLocal() as db:
            fallback_card = db.scalar(
                select(Card).where(Card.owner_id == customer_account["id"], Card.last_four == "4321")
            )
            assert fallback_card is not None and fallback_card.bin_mapping_id == map6_id
            fallback_card_id = fallback_card.id

        reference_page = admin_client.get("/admin/reference-data")
        deactivate_bank = admin_client.post(
            f"/admin/banks/{bank_id}/active",
            data={"csrf_token": csrf_token(reference_page), "is_active": "false"},
        )
        assert deactivate_bank.status_code == 200
        unavailable_bank_checkout = _checkout(customer_client, fallback_card_id, us_id)
        assert unavailable_bank_checkout.status_code == 400
        assert "active registered card" in unavailable_bank_checkout.text
        inactive_bank_cards = customer_client.get("/customer/cards")
        rejected_card = customer_client.post(
            "/customer/cards",
            data={
                "csrf_token": csrf_token(inactive_bank_cards),
                "card_number": prefix6 + "11112222",
                "nickname": "Must not register",
            },
        )
        assert rejected_card.status_code == 400
        assert "no card number was saved" in rejected_card.text
        reference_page = admin_client.get("/admin/reference-data")
        reactivate_bank = admin_client.post(
            f"/admin/banks/{bank_id}/active",
            data={"csrf_token": csrf_token(reference_page), "is_active": "true"},
        )
        assert reactivate_bank.status_code == 200

        bank_page = admin_client.get(f"/admin/banks/{bank_id}/edit")
        changed_bank = admin_client.post(
            f"/admin/banks/{bank_id}/edit",
            data={"csrf_token": csrf_token(bank_page), "name": bank_name + " Updated", "country_code": "ca"},
        )
        assert changed_bank.status_code == 200
        with SessionLocal() as db:
            bank = db.get(Bank, bank_id)
            assert bank is not None and bank.country_code == "CA"
            reference_events = db.scalars(
                select(SecurityLog.event_type).where(SecurityLog.actor_user_id == admin_account["id"])
            ).all()
            assert "bank_created" in reference_events
            assert "bank_updated" in reference_events
            assert "bin_mapping_created" in reference_events
            assert "bin_mapping_deactivated" in reference_events
            assert "bank_deactivated" in reference_events
            assert "bank_activated" in reference_events
    finally:
        if bank_id is not None:
            with SessionLocal.begin() as db:
                db.execute(delete(Card).where(Card.bin_mapping_id.in_(mapping_ids)))
                db.execute(delete(BinIinMapping).where(BinIinMapping.id.in_(mapping_ids)))
                db.execute(delete(Bank).where(Bank.id == bank_id))
        admin_client.close()
        customer_client.close()


def test_admin_merchant_lifecycle_and_transaction_country_snapshot(customer_account, admin_account):
    admin_client = TestClient(app)
    customer_client = TestClient(app)
    merchant_id = None
    try:
        admin_login_page = admin_client.get("/login")
        admin_login = admin_client.post(
            "/login",
            data={
                "email": admin_account["email"],
                "password": admin_account["password"],
                "csrf_token": csrf_token(admin_login_page),
            },
        )
        assert admin_login.status_code == 200

        merchant_name = f"CrossVault Regression Merchant {uuid4().hex[:8]}"
        merchant_form = admin_client.get("/admin/merchants/new")
        invalid_country = admin_client.post(
            "/admin/merchants",
            data={"csrf_token": csrf_token(merchant_form), "name": merchant_name, "country_code": "1!"},
        )
        assert invalid_country.status_code == 400
        merchant_created = admin_client.post(
            "/admin/merchants",
            data={"csrf_token": csrf_token(merchant_form), "name": merchant_name, "country_code": "DE"},
        )
        assert merchant_created.status_code == 200 and merchant_created.url.path == "/admin/merchants"
        with SessionLocal() as db:
            merchant = db.scalar(select(Merchant).where(Merchant.name == merchant_name))
            assert merchant is not None and merchant.currency_code == "INR"
            merchant_id = merchant.id

        customer_login_page = customer_client.get("/login")
        customer_login = customer_client.post(
            "/login",
            data={
                "email": customer_account["email"],
                "password": customer_account["password"],
                "csrf_token": csrf_token(customer_login_page),
            },
        )
        assert customer_login.status_code == 200
        add_card(customer_client, "9900012222333344")
        card_id = _latest_card_id(customer_account["id"])
        product_id, _, _ = _reference_ids()
        _add_product(customer_client, product_id)

        merchant_list = admin_client.get("/admin/merchants")
        disabled = admin_client.post(
            f"/admin/merchants/{merchant_id}/active",
            data={"csrf_token": csrf_token(merchant_list), "is_active": "false"},
        )
        assert disabled.status_code == 200
        rejected_checkout = _checkout(customer_client, card_id, merchant_id)
        assert rejected_checkout.status_code == 400
        assert "active merchant" in rejected_checkout.text

        merchant_list = admin_client.get("/admin/merchants")
        enabled = admin_client.post(
            f"/admin/merchants/{merchant_id}/active",
            data={"csrf_token": csrf_token(merchant_list), "is_active": "true"},
        )
        assert enabled.status_code == 200
        transaction_response = _checkout(customer_client, card_id, merchant_id)
        assert transaction_response.url.path.startswith("/transactions/")
        public_id = transaction_response.url.path.rsplit("/", 1)[-1]
        assert _transaction_status(public_id) == ("pending", "pending", "international")

        merchant_editor = admin_client.get(f"/admin/merchants/{merchant_id}/edit")
        locked_name = admin_client.post(
            f"/admin/merchants/{merchant_id}/edit",
            data={
                "csrf_token": csrf_token(merchant_editor),
                "name": merchant_name + " Renamed",
                "country_code": "DE",
            },
        )
        assert locked_name.status_code == 400
        assert "name is locked" in locked_name.text

        merchant_editor = admin_client.get(f"/admin/merchants/{merchant_id}/edit")
        country_updated = admin_client.post(
            f"/admin/merchants/{merchant_id}/edit",
            data={
                "csrf_token": csrf_token(merchant_editor),
                "name": merchant_name,
                "country_code": "fr",
            },
        )
        assert country_updated.status_code == 200
        with SessionLocal() as db:
            transaction = db.scalar(select(Transaction).where(Transaction.public_id == public_id))
            merchant = db.get(Merchant, merchant_id)
            assert transaction is not None and transaction.merchant_country_code == "DE"
            assert merchant is not None and merchant.country_code == "FR"
            events = db.scalars(
                select(SecurityLog.event_type).where(SecurityLog.actor_user_id == admin_account["id"])
            ).all()
            assert "merchant_created" in events
            assert "merchant_updated" in events
            assert "merchant_deactivated" in events
            assert "merchant_activated" in events
    finally:
        cleanup_user(customer_account["email"])
        if merchant_id is not None:
            with SessionLocal.begin() as db:
                db.execute(delete(Account).where(Account.merchant_id == merchant_id))
                db.execute(delete(Merchant).where(Merchant.id == merchant_id))
        admin_client.close()
        customer_client.close()


def test_admin_transaction_reports_filter_and_match_payment_snapshots(customer_account, admin_account):
    admin_client = TestClient(app)
    customer_client = TestClient(app)
    try:
        admin_login_page = admin_client.get("/login")
        admin_login = admin_client.post(
            "/login",
            data={
                "email": admin_account["email"],
                "password": admin_account["password"],
                "csrf_token": csrf_token(admin_login_page),
            },
        )
        assert admin_login.status_code == 200
        baseline = admin_client.get("/admin/reports?days=7")
        assert baseline.status_code == 200
        baseline_total = int(re.search(r'data-report="total-count">(\d+)', baseline.text).group(1))
        baseline_approved = int(re.search(r'data-report="approved-count">(\d+)', baseline.text).group(1))
        baseline_pending = int(re.search(r'data-report="pending-count">(\d+)', baseline.text).group(1))
        baseline_value = Decimal(re.search(r'data-report="approved-value">INR ([\d,]+\.\d{2})', baseline.text).group(1).replace(",", ""))

        login(customer_client, customer_account)
        add_card(customer_client)
        card_id = _latest_card_id(customer_account["id"])
        product_id, india_id, us_id = _reference_ids()
        _add_product(customer_client, product_id)
        domestic = _checkout(customer_client, card_id, india_id)
        assert "Payment approved" in domestic.text
        domestic_id = domestic.url.path.rsplit("/", 1)[-1]
        _add_product(customer_client, product_id)
        cross_border = _checkout(customer_client, card_id, us_id)
        assert "Verification required" in cross_border.text
        cross_border_id = cross_border.url.path.rsplit("/", 1)[-1]

        report = admin_client.get("/admin/reports?days=7")
        assert report.status_code == 200
        total = int(re.search(r'data-report="total-count">(\d+)', report.text).group(1))
        approved = int(re.search(r'data-report="approved-count">(\d+)', report.text).group(1))
        pending = int(re.search(r'data-report="pending-count">(\d+)', report.text).group(1))
        approved_value = Decimal(re.search(r'data-report="approved-value">INR ([\d,]+\.\d{2})', report.text).group(1).replace(",", ""))
        assert total == baseline_total + 2
        assert approved == baseline_approved + 1
        assert pending == baseline_pending + 1
        assert approved_value == baseline_value + _product_price(product_id)
        assert "CrossVault India Market" in report.text
        assert "CrossVault US Store" in report.text
        assert "IN → US" in report.text
        assert "Last 7 days" in report.text
        assert admin_client.get("/admin/reports?days=all").status_code == 200
        assert admin_client.get("/admin/reports?days=365").status_code == 422

        exported = admin_client.get("/admin/reports.csv?days=7")
        assert exported.status_code == 200
        assert exported.headers["content-type"].startswith("text/csv")
        assert "attachment;" in exported.headers["content-disposition"]
        rows = list(csv.reader(io.StringIO(exported.text)))
        assert rows[0] == [
            "transaction_id",
            "created_at_utc",
            "status",
            "authentication_status",
            "transaction_type",
            "card_country",
            "merchant_country",
            "merchant",
            "currency",
            "amount",
        ]
        transaction_rows = {row[0]: row for row in rows[1:]}
        assert domestic_id in transaction_rows and cross_border_id in transaction_rows
        assert transaction_rows[domestic_id][2] == "approved"
        assert transaction_rows[cross_border_id][5:7] == ["IN", "US"]
        assert customer_account["email"] not in exported.text
        assert "9900011234567890" not in exported.text
        assert "code_hash" not in exported.text
        assert _safe_csv_value("=SUM(1,2)") == "'=SUM(1,2)"
        assert _safe_csv_value("  @dangerous") == "'  @dangerous"
    finally:
        cleanup_user(customer_account["email"])
        admin_client.close()
        customer_client.close()
