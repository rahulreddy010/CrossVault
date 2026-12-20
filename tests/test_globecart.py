import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from conftest import csrf_token, login
from crossvault.core.config import get_settings
from crossvault.core.database import SessionLocal
from crossvault.core.models import CartItem, Merchant, Order, OrderItem, Product, ShopUser, User
from globecart.main import app


@pytest.fixture
def shop():
    emails = []
    with TestClient(app) as browser:
        def register(email=None):
            email = email or f"{uuid4().hex}@shop.test"
            emails.append(email)
            password = uuid4().hex
            page = browser.post("/register", data=dict(email=email, full_name="Test shopper",
                password=password, password_confirm=password, csrf_token=csrf_token(browser.get("/register"))))
            assert page.status_code == 200 and page.url.path == "/"
            return email, password
        browser.register = register
        yield browser
    with SessionLocal.begin() as db:
        ids = select(ShopUser.id).where(ShopUser.email.in_(emails))
        orders = select(Order.id).where(Order.shop_user_id.in_(ids))
        db.execute(delete(OrderItem).where(OrderItem.order_id.in_(orders)))
        db.execute(delete(Order).where(Order.shop_user_id.in_(ids)))
        db.execute(delete(CartItem).where(CartItem.shop_user_id.in_(ids)))
        db.execute(delete(ShopUser).where(ShopUser.email.in_(emails)))


@pytest.fixture
def product():
    with SessionLocal.begin() as db:
        seller = db.scalar(select(Merchant).where(Merchant.name == "CrossVault US Store"))
        p = Product(name=uuid4().hex, category="Test", merchant_id=seller.id, ships_from="IN",
                    price=Decimal("40.25"), shipping_cost=Decimal("5.50"))
        db.add(p)
        db.flush()
        pid, mid = p.id, seller.id
    yield pid, mid
    with SessionLocal.begin() as db:
        db.execute(delete(CartItem).where(CartItem.product_id == pid))
        db.execute(delete(Product).where(Product.id == pid))


def field(page, name):
    return re.search(fr'name="{name}" value="([^"]+)"', page.text).group(1)


def test_separate_sites(client, shop, customer_account):
    login(client, customer_account)
    assert client.get("/shop", follow_redirects=False).headers["location"] == get_settings().shop_url.rstrip("/") + "/"
    assert client.post("/checkout").status_code == 405
    assert shop.get("/customer/cards").status_code == 404
    assert shop.get("/admin").status_code == 404
    shop.cookies.set("globecart_session", client.cookies["crossvault_session"], domain="testserver.local")
    assert shop.get("/cart").url.path == "/login"
    assert shop.post("/login", data={**customer_account, "csrf_token": csrf_token(shop.get("/login"))}).status_code == 401
    email, password = shop.register(customer_account["email"])
    signed = shop.cookies["globecart_session"]
    assert shop.get("/orders").url.path == "/orders"
    assert shop.post("/logout", data={"csrf_token": csrf_token(shop.get("/"))}).url.path == "/"
    assert shop.get("/orders").url.path == "/login"
    assert client.get("/customer/cards").url.path == "/customer/cards"
    client.cookies.clear()
    client.cookies.set("crossvault_session", signed, domain="testserver.local")
    assert client.get("/customer/cards").url.path == "/login"
    assert client.post("/login", data=dict(email=email, password=password,
        csrf_token=csrf_token(client.get("/login")))).status_code == 401
    assert shop.post("/login", data=dict(email=email, password=password,
        csrf_token=csrf_token(shop.get("/login")))).url.path == "/"


def test_order_ownership_totals_and_replay(product, shop):
    pid, mid = product
    email, password = shop.register()
    detail = shop.get(f"/products/{pid}")
    assert "Ships from India" in detail.text and "Merchant country · United States" in detail.text and "45.75" in detail.text
    token = csrf_token(detail)
    add = f"/products/{pid}/add"
    assert shop.post(add, data={"csrf_token": "bad"}).status_code == 403
    cart = shop.post(add, data={"csrf_token": token})
    item = re.search(r'action="(/cart/\d+)"', cart.text).group(1)
    cart = shop.post(item, data=dict(quantity=2, csrf_token=token))
    assert "91.50" in cart.text
    data = dict(merchant_id=mid, revision=field(cart, "revision"), amount="1", status="paid")
    assert shop.post("/orders", data=dict(**data, csrf_token="bad")).status_code == 403
    shop.register()
    assert shop.post(item, data=dict(quantity=0, csrf_token=csrf_token(shop.get("/")))).status_code == 404
    other = shop.cookies["globecart_session"]
    shop.post("/login", data=dict(email=email, password=password, csrf_token=csrf_token(shop.get("/"))))
    data["csrf_token"] = csrf_token(shop.get("/cart"))
    receipt = shop.post("/orders", data=data)
    assert "Awaiting payment" in receipt.text and "91.50" in receipt.text
    assert shop.post("/orders", data=data).status_code == 409
    assert "Your cart is empty" in shop.get("/cart").text
    assert receipt.url.path in shop.get("/orders").text
    with SessionLocal.begin() as db:
        assert not db.scalar(select(User.id).where(User.email == email))
        order = db.scalars(select(Order).join(ShopUser).where(ShopUser.email == email)).one()
        assert order.amount == Decimal("91.50") and order.status == "open" and order.merchant_id == mid
        db.get(Product, pid).price = 700
    assert "40.25" in shop.get(receipt.url.path).text
    shop.cookies.clear()
    shop.cookies.set("globecart_session", other, domain="testserver.local")
    assert shop.get(receipt.url.path).status_code == 404
    assert receipt.url.path not in shop.get("/orders").text


def test_stale_price_and_remove(product, shop):
    pid, mid = product
    shop.register()
    token = csrf_token(shop.get("/"))
    cart = shop.post(f"/products/{pid}/add", data=dict(csrf_token=token))
    with SessionLocal.begin() as db:
        db.get(Product, pid).shipping_cost = 99
    assert shop.post("/orders", data=dict(csrf_token=token, merchant_id=mid,
                                          revision=field(cart, "revision"))).status_code == 409
    item = re.search(r'action="(/cart/\d+)"', cart.text).group(1)
    assert "Your cart is empty" in shop.post(item, data=dict(csrf_token=token, quantity=0)).text


def test_two_merchants_and_concurrent_order_submission(product, shop):
    pid, mid = product
    shop.register()
    token = csrf_token(shop.get("/"))
    with SessionLocal() as db:
        other = db.scalar(select(Product.id).where(Product.merchant_id != mid, Product.is_active,
                                                Product.ships_from.is_not(None)))
    for item in (pid, other):
        cart = shop.post(f"/products/{item}/add", data=dict(csrf_token=token))
    forms = dict(re.findall(r'name="merchant_id" value="(\d+)"><input type="hidden" name="revision" value="(\w+)"', cart.text))
    assert len(forms) == 2
    data = dict(merchant_id=mid, revision=forms[str(mid)], csrf_token=token)
    cookie = shop.cookies["globecart_session"]

    def submit(_):
        with TestClient(app) as browser:
            browser.cookies.set("globecart_session", cookie, domain="testserver.local")
            return browser.post("/orders", data=data, follow_redirects=False).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, range(2))) == [303, 409]
    assert shop.get("/cart").text.count('name="revision"') == 1
    assert shop.get("/orders").text.count('href="/orders/') == 1
