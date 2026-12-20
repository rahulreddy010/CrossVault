"""Insert or refresh fictional CrossVault reference and storefront data."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import select, update

from crossvault.core.database import SessionLocal
from crossvault.core.models import Bank, BinIinMapping, Merchant, Product
from crossvault.services.accounts import provision_accounts
from crossvault.services.cards import setup_issuer


BANKS = (
    {"name": "CrossVault Demo India Bank", "country_code": "IN"},
    {"name": "CrossVault Demo US Bank", "country_code": "US"},
    {"name": "CrossVault Demo UK Bank", "country_code": "GB"},
    {"name": "CrossVault Demo Japan Bank", "country_code": "JP"},
)

BIN_MAPPINGS = (
    {"prefix": "990001", "bank": "CrossVault Demo India Bank", "network": "Visa", "country": "IN", "card_type": "debit"},
    {"prefix": "990002", "bank": "CrossVault Demo India Bank", "network": "Mastercard", "country": "IN", "card_type": "credit"},
    {"prefix": "990101", "bank": "CrossVault Demo US Bank", "network": "Visa", "country": "US", "card_type": "credit"},
    {"prefix": "990201", "bank": "CrossVault Demo UK Bank", "network": "Mastercard", "country": "GB", "card_type": "debit"},
    {"prefix": "990301", "bank": "CrossVault Demo Japan Bank", "network": "JCB", "country": "JP", "card_type": "debit"},
)

MERCHANTS = (
    {"name": "CrossVault India Market", "country_code": "IN", "currency_code": "INR"},
    {"name": "CrossVault US Store", "country_code": "US", "currency_code": "INR"},
    {"name": "CrossVault UK Store", "country_code": "GB", "currency_code": "INR"},
    {"name": "CrossVault Japan Store", "country_code": "JP", "currency_code": "INR"},
)

PHONES = (
    {
        "name": "realme P4 5G (8GB + 128GB)",
        "category": "Smartphones",
        "description": "Steel Grey · 8GB RAM · 128GB storage · 7000mAh battery · 80W charging.",
        "price": "30999.00",
        "image_url": "/assets/products/realme-p4.webp",
    },
    {
        "name": "realme 16x 5G (4GB + 128GB)",
        "category": "Smartphones",
        "description": "Glory White · 4GB RAM · 128GB storage · 7000mAh battery · 144Hz display.",
        "price": "28999.00",
        "image_url": "/assets/products/realme-16x.png",
    },
    {
        "name": "realme 16 Pro 5G (8GB + 128GB)",
        "category": "Smartphones",
        "description": "Master Gold · 8GB RAM · 128GB storage · 7000mAh battery · 200MP main camera.",
        "price": "44999.00",
        "image_url": "/assets/products/realme-16-pro.png",
    },
)

PRODUCTS = (
    *(dict(p, seller="CrossVault India Market", ships_from="IN", shipping_cost="0") for p in PHONES),
    dict(name="Apple AirPods Max · Silver", category="Audio",
         description="Over-ear wireless headphones with a silver finish.",
         price="39900", shipping_cost="1800", seller="CrossVault US Store", ships_from="US",
         image_url="/assets/products/apple-airpods-max-silver.webp"),
    dict(name="Apple HomePod mini", category="Audio",
         description="Compact smart speaker in space grey. This US seller ships from an Indian warehouse.",
         price="9900", shipping_cost="150", seller="CrossVault US Store", ships_from="IN",
         image_url="/assets/products/apple-homepod-mini-cosmic-grey.webp"),
    dict(name="ASUS ZenBook Pro Duo", category="Laptops",
         description="Dual-screen laptop with a secondary display above the keyboard.",
         price="86900", shipping_cost="4200", seller="CrossVault Japan Store", ships_from="JP",
         image_url="/assets/products/asus-zenbook-pro-dual-screen-laptop.webp"),
    dict(name="Dell XPS 13 9300", category="Laptops",
         description="A compact 13-inch laptop for work and travel.",
         price="72500", shipping_cost="3250", seller="CrossVault US Store", ships_from="US",
         image_url="/assets/products/new-dell-xps-13-9300-laptop.webp"),
    dict(name="Apple iPad mini (2021)", category="Tablets",
         description="Pocket-sized tablet in the Starlight finish.",
         price="36900", shipping_cost="1950", seller="CrossVault UK Store", ships_from="GB",
         image_url="/assets/products/ipad-mini-2021-starlight.webp"),
    dict(name="Samsung Galaxy Tab S8+", category="Tablets",
         description="Large-screen Android tablet in grey.",
         price="54900", shipping_cost="0", seller="CrossVault India Market", ships_from="IN",
         image_url="/assets/products/samsung-galaxy-tab-s8-plus-grey.webp"),
    dict(name="Countertop microwave oven", category="Appliances",
         description="Freestanding microwave for everyday heating and defrosting.",
         price="15900", shipping_cost="2800", seller="CrossVault Japan Store", ships_from="JP",
         image_url="/assets/products/microwave-oven.webp"),
    dict(name="Electric cooktop", category="Appliances",
         description="Countertop electric stove for a compact kitchen.",
         price="4590", shipping_cost="950", seller="CrossVault UK Store", ships_from="GB",
         image_url="/assets/products/electric-stove.webp"),
    dict(name="Hand blender", category="Appliances",
         description="Handheld blender for soups, sauces and smoothies.",
         price="2199", shipping_cost="99", seller="CrossVault India Market", ships_from="IN",
         image_url="/assets/products/hand-blender.webp"),
)

RETIRED_DEMO_PRODUCTS = (
    "Aster 5G Smartphone", "USB-C Fast Charger", "Northstar 14 Laptop", "Wireless Travel Mouse",
    "Everyday Cotton T-Shirt", "City Runner Sneakers", "Meridian Analog Watch", "Breeze Air Purifier",
    "Kitchen Starter Cookware Set", "Daily Care Essentials Set", "Weekly Desk Planner",
    "Adjustable Desk Lamp", "Carry-on Day Backpack",
)


def upsert_by_name(session, model, values: dict) -> None:
    record = session.scalar(select(model).where(model.name == values["name"]))
    if record is None:
        session.add(model(**values))
    else:
        for key, value in values.items():
            setattr(record, key, value)


def seed_catalog(session):
    """Add missing listings without resetting edited prices, seller settings or visibility."""
    session.flush()
    sellers = {m.name: m for m in session.scalars(select(Merchant))}
    for row in PRODUCTS:
        values = row.copy()
        seller = sellers[values.pop("seller")]
        product = session.scalar(select(Product).where(Product.name == values["name"]))
        if product is None:
            session.add(Product(**values, merchant_id=seller.id, currency_code="INR"))
            continue
        if product.merchant_id is None:
            product.merchant_id = seller.id
        if product.merchant_id == seller.id and not product.ships_from:
            product.ships_from = values["ships_from"]
        if not product.image_url or product.image_url.startswith((
            "https://image.cdn.shpy.in/", "https://cdn.beebom.com/", "https://media-ik.croma.com/",
        )):
            product.image_url = values["image_url"]
    session.flush()


def seed() -> tuple[int, int, int, int]:
    with SessionLocal.begin() as session:
        for values in BANKS:
            upsert_by_name(session, Bank, values)
        session.flush()

        bank_ids = {bank.name: bank.id for bank in session.scalars(select(Bank))}
        for values in BIN_MAPPINGS:
            mapping = session.scalar(select(BinIinMapping).where(BinIinMapping.prefix == values["prefix"]))
            mapped_values = {
                "prefix": values["prefix"],
                "bank_id": bank_ids[values["bank"]],
                "network": values["network"],
                "issuing_country_code": values["country"],
                "card_type": values["card_type"],
                "is_active": True,
            }
            if mapping is None:
                session.add(BinIinMapping(**mapped_values))
            else:
                for key, value in mapped_values.items():
                    setattr(mapping, key, value)

        for values in MERCHANTS:
            if not session.scalar(select(Merchant.id).where(Merchant.name == values["name"])):
                session.add(Merchant(**values, requests_otp=values["country_code"] != "US"))

        session.execute(update(Product).where(Product.name.in_(RETIRED_DEMO_PRODUCTS)).values(is_active=False))
        seed_catalog(session)
        provision_accounts(session)
        setup_issuer(session)
        return len(BANKS) + 1, len(BIN_MAPPINGS) + 1, len(MERCHANTS), len(PRODUCTS)


if __name__ == "__main__":
    bank_count, prefix_count, merchant_count, product_count = seed()
    print(
        "Seeded CrossVault reference data: "
        f"{bank_count} banks, {prefix_count} BIN/IIN mappings, "
        f"{merchant_count} merchants, {product_count} products."
    )
