from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from conftest import csrf_token
from crossvault.core.database import SessionLocal
from crossvault.core.models import Account, Merchant, Product
from globecart.main import app as shop_app


def test_admin_listing_and_merchant_preference_reach_shop(client, admin_account):
    token = csrf_token(client.get("/login"))
    page = client.post("/login", data={**admin_account, "csrf_token": token})
    token = csrf_token(page)
    name = "Catalog test " + uuid4().hex
    merchant = dict(name=name, country_code="US", requests_otp="false", csrf_token=token)
    try:
        assert client.post("/admin/merchants", data=merchant).status_code == 200
        with SessionLocal() as db:
            seller = db.scalar(select(Merchant).where(Merchant.name == name))
            assert not seller.requests_otp
            mid = seller.id
        assert 'name="merchant_id"' in client.get("/admin/products/new").text
        data = dict(name=name, category="Appliances", price="999", shipping_cost="51.50",
                    ships_from="in", merchant_id=mid, csrf_token=token)
        for invalid in (dict(shipping_cost="-1"), dict(shipping_cost="0.001"),
                        dict(ships_from="9!"), dict(merchant_id=-1)):
            assert client.post("/admin/products", data={**data, **invalid}).status_code == 400
        saved = client.post("/admin/products", data=data)
        assert saved.status_code == 200
        with SessionLocal() as db:
            product = db.scalars(select(Product).where(Product.name == name)).one()
            assert product.shipping_cost == Decimal("51.50") and product.ships_from == "IN"
            pid = product.id
        with TestClient(shop_app) as shop:
            assert name in shop.get("/?category=Appliances&origin=IN&acquiring=US").text
            for query in ("origin=imports", "origin=US", "acquiring=IN", "category=Tablets"):
                assert name not in shop.get("/?" + query).text
            detail = shop.get(f"/products/{pid}").text
            assert "₹1,050.50" in detail and "Merchant requests OTP · No" in detail
            path = f"/admin/merchants/{mid}/edit"
            assert 'name="requests_otp"' in client.get(path).text
            assert client.post(path, data={**merchant, "requests_otp": "true", "csrf_token": "bad"}).status_code == 403
            assert client.post(path, data={**merchant, "requests_otp": "true"}).status_code == 200
            assert "Merchant requests OTP · Yes" in shop.get(f"/products/{pid}").text
            assert client.post(f"/admin/products/{pid}/edit",
                               data={**data, "ships_from": "JP", "shipping_cost": "0"}).status_code == 200
            imports = shop.get("/?origin=imports&acquiring=US").text
            assert name in imports and "Free shipping" in imports
            assert "Ships from Japan" in shop.get(f"/products/{pid}").text
    finally:
        with SessionLocal.begin() as db:
            ids = select(Merchant.id).where(Merchant.name == name)
            db.execute(delete(Product).where(Product.name == name))
            db.execute(delete(Account).where(Account.merchant_id.in_(ids)))
            db.execute(delete(Merchant).where(Merchant.name == name))


def test_catalog_seed_is_repeatable_and_images_are_local(monkeypatch):
    from scripts import seed_demo

    # Exercise fresh insertion without relying on the user's edited product records.
    products = tuple(dict(p, name=uuid4().hex) for p in seed_demo.PRODUCTS)
    monkeypatch.setattr(seed_demo, "PRODUCTS", products)

    with SessionLocal() as db, TestClient(shop_app) as shop:
        # Roll back temporary edits even if a check fails.
        seed_demo.seed_catalog(db)
        names = [p["name"] for p in products]
        items = db.scalars(select(Product).where(Product.name.in_(names))).all()
        assert len(items) == len(names) == len(set(names))
        assert {"IN", "US", "GB", "JP"} <= {p.ships_from for p in items}
        assert any(db.get(Merchant, p.merchant_id).country_code != p.ships_from for p in items)
        for p in items:
            assert p.image_url.startswith("/assets/products/")
            response = shop.get(p.image_url)
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("image/")
            assert response.content.startswith((b"RIFF", b"\x89PNG"))
        items[0].shipping_cost = Decimal("123.45")
        items[0].is_active = False
        seed_demo.seed_catalog(db)
        assert len(db.scalars(select(Product).where(Product.name.in_(names))).all()) == len(names)
        db.refresh(items[0])
        assert items[0].shipping_cost == Decimal("123.45") and not items[0].is_active
