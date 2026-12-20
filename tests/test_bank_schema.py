"""Exercise the migration in a disposable PostgreSQL schema, including rollback."""

from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from crossvault.core.database import engine


@pytest.fixture
def schema():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "migrations"))
    revisions = list(reversed(list(scripts.walk_revisions(head="a81f69d24b73"))))
    with engine.connect() as connection:
        # All DDL and rows roll back on close. Never include public in this search path.
        run = connection.exec_driver_sql
        name = "test_bank_" + uuid4().hex
        run(f"CREATE SCHEMA {name}")
        run(f"SET LOCAL search_path TO {name}")
        assert run("SELECT current_schema()").scalar_one() == name
        with Operations.context(MigrationContext.configure(connection)):
            for revision in revisions[:-1]:
                revision.module.upgrade()
            run("INSERT INTO users (full_name,email,password_hash) VALUES "
                "('Owner','a@example.test','unused'), ('Other','b@example.test','unused')")
            run("INSERT INTO merchants (name,country_code) VALUES ('Shop','US')")
            run("INSERT INTO products (name,category,price) VALUES ('Phone','Tech',500)")
            run("INSERT INTO cart_items (customer_id,product_id,quantity) VALUES (1,1,2)")
            migration = revisions[-1].module
            migration.upgrade()
            yield connection, migration


def rejected(db, statement, constraint):
    with pytest.raises(IntegrityError) as error, db.begin_nested():
        db.exec_driver_sql(statement)
    assert error.value.orig.diag.constraint_name == constraint


def test_upgrade_and_downgrade_preserve_legacy_cart(schema):
    db, migration = schema
    run = db.exec_driver_sql
    assert run("SELECT customer_id, shop_user_id, quantity FROM cart_items").one() == (1, None, 2)
    assert run("SELECT requests_otp FROM merchants").scalar_one() is True
    assert run("SELECT shipping_cost FROM products").scalar_one() == 0
    migration.downgrade()
    assert "accounts" not in inspect(db).get_table_names()
    assert run("SELECT customer_id, quantity FROM cart_items").one() == (1, 2)
    migration.upgrade()
    assert run("SELECT count(*) FROM cart_items").scalar_one() == 1


def test_ownership_and_money_constraints(schema):
    db, _ = schema
    run = db.exec_driver_sql
    run("INSERT INTO accounts (customer_id) VALUES (1)")
    rejected(db, "UPDATE accounts SET balance=-1", "ck_account_balance")
    rejected(db, "UPDATE accounts SET merchant_id=1", "ck_account_one_owner")
    rejected(db, "UPDATE products SET shipping_cost=-1", "ck_product_shipping")
    rejected(db, "UPDATE cart_items SET customer_id=NULL", "ck_cart_one_owner")
    run("INSERT INTO banks (name,country_code) VALUES ('Demo Bank','IN')")
    run("INSERT INTO bin_iin_mappings (prefix,bank_id,network,issuing_country_code,card_type) "
        "VALUES ('990001',1,'Demo','IN','debit')")
    run("INSERT INTO cards (owner_id,account_id,bin_mapping_id,last_four,fingerprint) "
        "VALUES (1,1,1,'0329','fictional')")
    assert run("SELECT protection_enabled,is_frozen FROM cards").one() == (True, False)
    rejected(db, "UPDATE cards SET owner_id=2", "fk_card_owned_account")


def test_order_retry_and_ledger_constraints(schema):
    db, _ = schema
    run = db.exec_driver_sql
    run("INSERT INTO shop_users (full_name,email,password_hash) VALUES ('Buyer','shop@example.test','unused')")
    run("INSERT INTO orders (public_id,shop_user_id,merchant_id,amount,currency_code) VALUES ('order',1,1,500,'INR')")
    run("INSERT INTO transactions (public_id,request_id,order_id,customer_id,merchant_id,amount,"
        "currency_code,merchant_country_code,transaction_type,authentication_status,status) VALUES "
        "('first','a',1,1,1,500,'INR','US','international','failed','declined'),"
        "('retry','b',1,1,1,500,'INR','US','international','succeeded','approved')")
    rejected(db, "UPDATE transactions SET request_id='a' WHERE id=2", "uq_payment_request")
    rejected(db, "UPDATE transactions SET status='approved' WHERE id=1", "uq_paid_order")
    run("INSERT INTO payment_approvals (public_id,transaction_id) VALUES ('approval',1)")
    rejected(db, "UPDATE payment_approvals SET approved_at=now(), expires_at=now()+interval '11 minutes'",
             "ck_approval_window")
    run("UPDATE payment_approvals SET status='approved', approved_at=now(), expires_at=now()+interval '10 minutes'")
    rejected(db, "UPDATE payment_approvals SET status='used', used_by_transaction_id=2, used_at=expires_at",
             "ck_approval_consumption")
    run("UPDATE payment_approvals SET status='used', used_by_transaction_id=2, used_at=now()")
    run("INSERT INTO accounts (customer_id) VALUES (1)")
    run("INSERT INTO accounts (merchant_id) VALUES (1)")
    run("INSERT INTO ledger_entries (transaction_id,account_id,direction,amount,currency_code) "
        "VALUES (2,1,'debit',500,'INR')")
    rejected(db, "INSERT INTO ledger_entries (transaction_id,account_id,direction,amount,currency_code) "
             "VALUES (2,2,'debit',500,'INR')", "uq_ledger_side")
