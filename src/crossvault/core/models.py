from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, synonym


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('customer', 'admin')", name="ck_users_role"),
        Index("ix_users_role_active", "role", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="customer", server_default="customer")
    phone: Mapped[str | None] = mapped_column(String(32))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    cards: Mapped[list[Card]] = relationship(back_populates="owner")
    transactions: Mapped[list[Transaction]] = relationship(back_populates="customer")
    cart_items: Mapped[list[CartItem]] = relationship(back_populates="customer", cascade="all, delete-orphan")
    security_logs: Mapped[list[SecurityLog]] = relationship(back_populates="actor")


class Bank(Base):
    __tablename__ = "banks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    country_code: Mapped[str] = mapped_column(String(2), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    bin_mappings: Mapped[list[BinIinMapping]] = relationship(back_populates="bank")


class BinIinMapping(Base):
    __tablename__ = "bin_iin_mappings"
    __table_args__ = (
        CheckConstraint("length(prefix) BETWEEN 6 AND 8", name="ck_bin_iin_prefix_length"),
        CheckConstraint("card_type IN ('debit', 'credit')", name="ck_bin_iin_card_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    prefix: Mapped[str] = mapped_column(String(8), nullable=False, unique=True)
    bank_id: Mapped[int] = mapped_column(ForeignKey("banks.id", ondelete="RESTRICT"), nullable=False)
    network: Mapped[str] = mapped_column(String(24), nullable=False)
    issuing_country_code: Mapped[str] = mapped_column(String(2), nullable=False)
    card_type: Mapped[str] = mapped_column(String(12), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    bank: Mapped[Bank] = relationship(back_populates="bin_mappings")
    cards: Mapped[list[Card]] = relationship(back_populates="bin_mapping")


class Card(Base):
    __tablename__ = "cards"
    __table_args__ = (
        CheckConstraint("length(last_four) = 4", name="ck_cards_last_four_length"),
        Index("ix_cards_owner_active", "owner_id", "is_active"),
        ForeignKeyConstraint(["account_id", "owner_id"], ["accounts.id", "accounts.customer_id"],
                             name="fk_card_owned_account", ondelete="RESTRICT"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    bin_mapping_id: Mapped[int] = mapped_column(ForeignKey("bin_iin_mappings.id", ondelete="RESTRICT"), nullable=False)
    last_four: Mapped[str] = mapped_column(String(4), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    nickname: Mapped[str | None] = mapped_column(String(60))
    account_id: Mapped[int | None] = mapped_column(Integer)
    protection_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    is_frozen: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    owner: Mapped[User] = relationship(back_populates="cards")
    bin_mapping: Mapped[BinIinMapping] = relationship(back_populates="cards")
    transactions: Mapped[list[Transaction]] = relationship(back_populates="card")


class Merchant(Base):
    __tablename__ = "merchants"

    # The existing country column describes where the merchant is acquired.
    acquiring_country_code = synonym("country_code")
    requests_otp: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False, unique=True)
    country_code: Mapped[str] = mapped_column(String(2), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default="INR")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    transactions: Mapped[list[Transaction]] = relationship(back_populates="merchant")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_products_price_nonnegative"),
        CheckConstraint("shipping_cost >= 0", name="ck_product_shipping"),
        Index("ix_products_category_active", "category", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(180), nullable=False)
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default="INR")
    image_url: Mapped[str | None] = mapped_column(String(500))
    merchant_id: Mapped[int | None] = mapped_column(ForeignKey("merchants.id", name="fk_product_merchant"))
    ships_from: Mapped[str | None] = mapped_column(String(2))
    shipping_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    cart_items: Mapped[list[CartItem]] = relationship(back_populates="product")


class CartItem(Base):
    __tablename__ = "cart_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_cart_items_quantity_positive"),
        UniqueConstraint("customer_id", "product_id", name="uq_cart_items_customer_product"),
        UniqueConstraint("shop_user_id", "product_id", name="uq_shop_cart_product"),
        CheckConstraint("(customer_id IS NULL) <> (shop_user_id IS NULL)", name="ck_cart_one_owner"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Preserve old carts until the shop has independent logins.
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    shop_user_id: Mapped[int | None] = mapped_column(ForeignKey("shop_users.id", name="fk_cart_shop_user", ondelete="CASCADE"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    customer: Mapped[User | None] = relationship(back_populates="cart_items")
    product: Mapped[Product] = relationship(back_populates="cart_items")


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_transactions_amount_positive"),
        CheckConstraint("transaction_type IN ('domestic', 'international', 'unknown')", name="ck_transactions_type"),
        CheckConstraint("authentication_status IN ('not_required', 'pending', 'succeeded', 'failed')", name="ck_transactions_auth_status"),
        CheckConstraint("status IN ('pending', 'approved', 'declined')", name="ck_transactions_status"),
        Index("ix_transactions_customer_created", "customer_id", "created_at"),
        Index("ix_transactions_status_created", "status", "created_at"),
        Index("uq_paid_order", "order_id", unique=True, postgresql_where=text("status = 'approved'")),
        UniqueConstraint("request_id", name="uq_payment_request"),
        CheckConstraint("order_id IS NULL OR request_id IS NOT NULL", name="ck_order_request_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True, default=lambda: str(uuid.uuid4()))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id", name="fk_transaction_order"), index=True)
    request_id: Mapped[str | None] = mapped_column(String(36))
    decision_reason: Mapped[str | None] = mapped_column(String(60))
    merchant_requested_otp: Mapped[bool | None] = mapped_column(Boolean)
    customer_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    card_id: Mapped[int | None] = mapped_column(ForeignKey("cards.id", ondelete="RESTRICT"))
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id", ondelete="RESTRICT"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    card_country_code: Mapped[str | None] = mapped_column(String(2))
    merchant_country_code: Mapped[str] = mapped_column(String(2), nullable=False)
    transaction_type: Mapped[str] = mapped_column(String(16), nullable=False)
    authentication_status: Mapped[str] = mapped_column(String(16), nullable=False, default="not_required", server_default="not_required")
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending", server_default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    customer: Mapped[User] = relationship(back_populates="transactions")
    card: Mapped[Card | None] = relationship(back_populates="transactions")
    merchant: Mapped[Merchant] = relationship(back_populates="transactions")
    items: Mapped[list[TransactionItem]] = relationship(back_populates="transaction", cascade="all, delete-orphan")
    otp_request: Mapped[OtpRequest | None] = relationship(back_populates="transaction", uselist=False, cascade="all, delete-orphan")
    security_logs: Mapped[list[SecurityLog]] = relationship(back_populates="transaction")


class TransactionItem(Base):
    __tablename__ = "transaction_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_transaction_items_quantity_positive"),
        CheckConstraint("unit_price >= 0", name="ck_transaction_items_unit_price_nonnegative"),
        CheckConstraint("unit_shipping >= 0", name="ck_transaction_item_shipping"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))
    product_name: Mapped[str] = mapped_column(String(180), nullable=False)
    unit_shipping: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0")
    ships_from: Mapped[str | None] = mapped_column(String(2))
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)

    transaction: Mapped[Transaction] = relationship(back_populates="items")
    product: Mapped[Product | None] = relationship()


class OtpRequest(Base):
    __tablename__ = "otp_requests"
    __table_args__ = (
        CheckConstraint("attempts_count >= 0", name="ck_otp_requests_attempts_nonnegative"),
        CheckConstraint("max_attempts > 0", name="ck_otp_requests_max_attempts_positive"),
        CheckConstraint("status IN ('pending', 'verified', 'expired', 'locked')", name="ck_otp_requests_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False, unique=True)
    code_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    code_nonce: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default="3")
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending", server_default="pending")
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    transaction: Mapped[Transaction] = relationship(back_populates="otp_request")


class SecurityLog(Base):
    __tablename__ = "security_logs"
    __table_args__ = (
        Index("ix_security_logs_created", "created_at"),
        Index("ix_security_logs_event_created", "event_type", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    transaction_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id", ondelete="SET NULL"))
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    actor: Mapped[User | None] = relationship(back_populates="security_logs")
    transaction: Mapped[Transaction | None] = relationship(back_populates="security_logs")


class ShopUser(Base):
    __tablename__ = "shop_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    full_name: Mapped[str] = mapped_column(String(120))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        CheckConstraint("(customer_id IS NULL) <> (merchant_id IS NULL)", name="ck_account_one_owner"),
        CheckConstraint("balance >= 0", name="ck_account_balance"),
        UniqueConstraint("id", "customer_id", name="uq_account_owner"),
        UniqueConstraint("customer_id", "currency_code", name="uq_customer_currency"),
        UniqueConstraint("merchant_id", "currency_code", name="uq_merchant_currency"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    merchant_id: Mapped[int | None] = mapped_column(ForeignKey("merchants.id"))
    currency_code: Mapped[str] = mapped_column(String(3), server_default="INR")
    balance: Mapped[Decimal] = mapped_column(Numeric(16, 2), server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_order_total"),
        CheckConstraint("status IN ('open','paid','cancelled')", name="ck_order_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), unique=True, default=lambda: str(uuid.uuid4()))
    shop_user_id: Mapped[int] = mapped_column(ForeignKey("shop_users.id"), index=True)
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id"))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency_code: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(12), server_default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0 AND unit_price >= 0 AND unit_shipping >= 0", name="ck_order_line"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))
    product_name: Mapped[str] = mapped_column(String(180))
    quantity: Mapped[int]
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    unit_shipping: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    ships_from: Mapped[str] = mapped_column(String(2))


class PaymentApproval(Base):
    """The original declined attempt holds the order, card, merchant, amount and currency snapshot."""

    __tablename__ = "payment_approvals"
    __table_args__ = (
        CheckConstraint("status IN ('pending','approved','rejected','expired','used','revoked')", name="ck_approval_status"),
        CheckConstraint("(approved_at IS NULL AND expires_at IS NULL) OR "
                        "(approved_at IS NOT NULL AND expires_at IS NOT NULL AND "
                        "expires_at = approved_at + interval '10 minutes')", name="ck_approval_window"),
        CheckConstraint("status NOT IN ('approved','used') OR approved_at IS NOT NULL", name="ck_approval_granted"),
        CheckConstraint("(status = 'used') = (used_at IS NOT NULL) AND "
                        "(status = 'used') = (used_by_transaction_id IS NOT NULL) AND "
                        "(used_at IS NULL OR (used_at >= approved_at AND used_at < expires_at))",
                        name="ck_approval_consumption"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), unique=True, default=lambda: str(uuid.uuid4()))
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"), unique=True)
    used_by_transaction_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id"), unique=True)
    status: Mapped[str] = mapped_column(String(12), server_default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint("direction IN ('debit','credit') AND amount > 0", name="ck_ledger_posting"),
        UniqueConstraint("transaction_id", "direction", name="uq_ledger_side"),
        UniqueConstraint("transaction_id", "account_id", name="uq_ledger_account"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    direction: Mapped[str] = mapped_column(String(6))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency_code: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Notification(Base):
    """Delivery metadata only. Never persist message bodies or plaintext OTPs."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint("status IN ('pending','sent','failed')", name="ck_notification_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    transaction_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id"))
    kind: Mapped[str] = mapped_column(String(48))
    status: Mapped[str] = mapped_column(String(12), server_default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
