"""demo_bank_foundation

Revision ID: a81f69d24b73
Revises: df123c20f9cf
Create Date: 2026-12-10 01:49:00.817519

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a81f69d24b73'
down_revision: Union[str, Sequence[str], None] = 'df123c20f9cf'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # New links are nullable so historical purchases and carts retain their identities.
    op.create_table('shop_users',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('email', sa.String(length=255), nullable=False),
    sa.Column('full_name', sa.String(length=120), nullable=False),
    sa.Column('password_hash', sa.String(length=255), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('email')
    )
    op.create_table('accounts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('customer_id', sa.Integer(), nullable=True),
    sa.Column('merchant_id', sa.Integer(), nullable=True),
    sa.Column('currency_code', sa.String(length=3), server_default='INR', nullable=False),
    sa.Column('balance', sa.Numeric(precision=16, scale=2), server_default='0', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('(customer_id IS NULL) <> (merchant_id IS NULL)', name='ck_account_one_owner'),
    sa.CheckConstraint('balance >= 0', name='ck_account_balance'),
    sa.ForeignKeyConstraint(['customer_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('customer_id', 'currency_code', name='uq_customer_currency'),
    sa.UniqueConstraint('id', 'customer_id', name='uq_account_owner'),
    sa.UniqueConstraint('merchant_id', 'currency_code', name='uq_merchant_currency')
    )
    op.create_table('orders',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('public_id', sa.String(length=36), nullable=False),
    sa.Column('shop_user_id', sa.Integer(), nullable=False),
    sa.Column('merchant_id', sa.Integer(), nullable=False),
    sa.Column('amount', sa.Numeric(precision=12, scale=2), nullable=False),
    sa.Column('currency_code', sa.String(length=3), nullable=False),
    sa.Column('status', sa.String(length=12), server_default='open', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('open','paid','cancelled')", name='ck_order_status'),
    sa.CheckConstraint('amount > 0', name='ck_order_total'),
    sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], ),
    sa.ForeignKeyConstraint(['shop_user_id'], ['shop_users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('public_id')
    )
    op.create_index(op.f('ix_orders_shop_user_id'), 'orders', ['shop_user_id'], unique=False)
    op.create_table('order_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('order_id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=True),
    sa.Column('product_name', sa.String(length=180), nullable=False),
    sa.Column('quantity', sa.Integer(), nullable=False),
    sa.Column('unit_price', sa.Numeric(precision=12, scale=2), nullable=False),
    sa.Column('unit_shipping', sa.Numeric(precision=12, scale=2), nullable=False),
    sa.Column('ships_from', sa.String(length=2), nullable=False),
    sa.CheckConstraint('quantity > 0 AND unit_price >= 0 AND unit_shipping >= 0', name='ck_order_line'),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], ),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_order_items_order_id'), 'order_items', ['order_id'], unique=False)
    op.create_table('ledger_entries',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('transaction_id', sa.Integer(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=False),
    sa.Column('direction', sa.String(length=6), nullable=False),
    sa.Column('amount', sa.Numeric(precision=12, scale=2), nullable=False),
    sa.Column('currency_code', sa.String(length=3), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("direction IN ('debit','credit') AND amount > 0", name='ck_ledger_posting'),
    sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ),
    sa.ForeignKeyConstraint(['transaction_id'], ['transactions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('transaction_id', 'account_id', name='uq_ledger_account'),
    sa.UniqueConstraint('transaction_id', 'direction', name='uq_ledger_side')
    )
    op.create_index(op.f('ix_ledger_entries_account_id'), 'ledger_entries', ['account_id'], unique=False)
    op.create_table('notifications',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('transaction_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(length=48), nullable=False),
    sa.Column('status', sa.String(length=12), server_default='pending', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('pending','sent','failed')", name='ck_notification_status'),
    sa.ForeignKeyConstraint(['transaction_id'], ['transactions.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_notifications_user_id'), 'notifications', ['user_id'], unique=False)
    op.create_table('payment_approvals',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('public_id', sa.String(length=36), nullable=False),
    sa.Column('transaction_id', sa.Integer(), nullable=False),
    sa.Column('used_by_transaction_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=12), server_default='pending', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(approved_at IS NULL AND expires_at IS NULL) OR (approved_at IS NOT NULL AND expires_at IS NOT NULL AND expires_at = approved_at + interval '10 minutes')", name='ck_approval_window'),
    sa.CheckConstraint("(status = 'used') = (used_at IS NOT NULL) AND (status = 'used') = (used_by_transaction_id IS NOT NULL) AND (used_at IS NULL OR (used_at >= approved_at AND used_at < expires_at))", name='ck_approval_consumption'),
    sa.CheckConstraint("status IN ('pending','approved','rejected','expired','used','revoked')", name='ck_approval_status'),
    sa.CheckConstraint("status NOT IN ('approved','used') OR approved_at IS NOT NULL", name='ck_approval_granted'),
    sa.ForeignKeyConstraint(['transaction_id'], ['transactions.id'], ),
    sa.ForeignKeyConstraint(['used_by_transaction_id'], ['transactions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('public_id'),
    sa.UniqueConstraint('transaction_id'),
    sa.UniqueConstraint('used_by_transaction_id')
    )
    op.add_column('cards', sa.Column('account_id', sa.Integer(), nullable=True))
    op.add_column('cards', sa.Column('protection_enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False))
    op.add_column('cards', sa.Column('is_frozen', sa.Boolean(), server_default=sa.text('false'), nullable=False))
    op.create_foreign_key('fk_card_owned_account', 'cards', 'accounts', ['account_id', 'owner_id'], ['id', 'customer_id'], ondelete='RESTRICT')
    op.add_column('cart_items', sa.Column('shop_user_id', sa.Integer(), nullable=True))
    op.alter_column('cart_items', 'customer_id',
               existing_type=sa.INTEGER(),
               nullable=True)
    op.create_unique_constraint('uq_shop_cart_product', 'cart_items', ['shop_user_id', 'product_id'])
    op.create_foreign_key('fk_cart_shop_user', 'cart_items', 'shop_users', ['shop_user_id'], ['id'], ondelete='CASCADE')
    op.add_column('merchants', sa.Column('requests_otp', sa.Boolean(), server_default=sa.text('true'), nullable=False))
    op.add_column('products', sa.Column('merchant_id', sa.Integer(), nullable=True))
    op.add_column('products', sa.Column('ships_from', sa.String(length=2), nullable=True))
    op.add_column('products', sa.Column('shipping_cost', sa.Numeric(precision=12, scale=2), server_default='0', nullable=False))
    op.create_foreign_key('fk_product_merchant', 'products', 'merchants', ['merchant_id'], ['id'])
    op.add_column('transaction_items', sa.Column('unit_shipping', sa.Numeric(precision=12, scale=2), server_default='0', nullable=False))
    op.add_column('transaction_items', sa.Column('ships_from', sa.String(length=2), nullable=True))
    op.add_column('transactions', sa.Column('order_id', sa.Integer(), nullable=True))
    op.add_column('transactions', sa.Column('request_id', sa.String(length=36), nullable=True))
    op.add_column('transactions', sa.Column('decision_reason', sa.String(length=60), nullable=True))
    op.add_column('transactions', sa.Column('merchant_requested_otp', sa.Boolean(), nullable=True))
    op.create_index(op.f('ix_transactions_order_id'), 'transactions', ['order_id'], unique=False)
    op.create_index('uq_paid_order', 'transactions', ['order_id'], unique=True, postgresql_where=sa.text("status = 'approved'"))
    op.create_unique_constraint('uq_payment_request', 'transactions', ['request_id'])
    op.create_foreign_key('fk_transaction_order', 'transactions', 'orders', ['order_id'], ['id'])
    op.create_check_constraint('ck_cart_one_owner', 'cart_items', '(customer_id IS NULL) <> (shop_user_id IS NULL)')
    op.create_check_constraint('ck_product_shipping', 'products', 'shipping_cost >= 0')
    op.create_check_constraint('ck_transaction_item_shipping', 'transaction_items', 'unit_shipping >= 0')
    op.create_check_constraint('ck_order_request_id', 'transactions', 'order_id IS NULL OR request_id IS NOT NULL')


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_order_request_id', 'transactions', type_='check')
    op.drop_constraint('ck_transaction_item_shipping', 'transaction_items', type_='check')
    op.drop_constraint('ck_product_shipping', 'products', type_='check')
    op.drop_constraint('ck_cart_one_owner', 'cart_items', type_='check')
    op.drop_constraint('fk_transaction_order', 'transactions', type_='foreignkey')
    op.drop_constraint('uq_payment_request', 'transactions', type_='unique')
    op.drop_index('uq_paid_order', table_name='transactions', postgresql_where=sa.text("status = 'approved'"))
    op.drop_index(op.f('ix_transactions_order_id'), table_name='transactions')
    op.drop_column('transactions', 'merchant_requested_otp')
    op.drop_column('transactions', 'decision_reason')
    op.drop_column('transactions', 'request_id')
    op.drop_column('transactions', 'order_id')
    op.drop_column('transaction_items', 'ships_from')
    op.drop_column('transaction_items', 'unit_shipping')
    op.drop_constraint('fk_product_merchant', 'products', type_='foreignkey')
    op.drop_column('products', 'shipping_cost')
    op.drop_column('products', 'ships_from')
    op.drop_column('products', 'merchant_id')
    op.drop_column('merchants', 'requests_otp')
    op.drop_constraint('fk_cart_shop_user', 'cart_items', type_='foreignkey')
    op.drop_constraint('uq_shop_cart_product', 'cart_items', type_='unique')
    op.alter_column('cart_items', 'customer_id',
               existing_type=sa.INTEGER(),
               nullable=False)
    op.drop_column('cart_items', 'shop_user_id')
    op.drop_constraint('fk_card_owned_account', 'cards', type_='foreignkey')
    op.drop_column('cards', 'is_frozen')
    op.drop_column('cards', 'protection_enabled')
    op.drop_column('cards', 'account_id')
    op.drop_table('payment_approvals')
    op.drop_index(op.f('ix_notifications_user_id'), table_name='notifications')
    op.drop_table('notifications')
    op.drop_index(op.f('ix_ledger_entries_account_id'), table_name='ledger_entries')
    op.drop_table('ledger_entries')
    op.drop_index(op.f('ix_order_items_order_id'), table_name='order_items')
    op.drop_table('order_items')
    op.drop_index(op.f('ix_orders_shop_user_id'), table_name='orders')
    op.drop_table('orders')
    op.drop_table('accounts')
    op.drop_table('shop_users')
