"""Exercise the seeded demo through both sites. Optional loopback HTTP and Mailpit."""
from contextlib import contextmanager, ExitStack
from html import unescape
import os
import re
import socket
from threading import Thread
import time
from uuid import uuid4

import httpx
from sqlalchemy import select

from conftest import csrf_token
from crossvault.core import email
from crossvault.core.config import get_settings
from crossvault.core.models import Account, Card, LedgerEntry, Product, Transaction
from crossvault.main import app as bank_app
from globecart.main import app as shop_app
from scripts import seed_demo


@contextmanager
def serve(app):
    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            with httpx.Client(base_url=url, follow_redirects=True, trust_env=False, timeout=10) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=10)


@contextmanager
def mail_reader(recipient, sites, monkeypatch):
    if os.getenv("CROSSVAULT_LIVE_TEST") != "1":
        messages = []
        monkeypatch.setattr(email, "deliver_bank_message", messages.append)

        def read():
            message = messages.pop(0)
            assert message["To"] == recipient
            return message.get_content()

        yield (*sites, read)
        assert not messages
        return

    # Never send the live test to a configured external provider.
    settings = get_settings()
    if settings.bank_mail_mode != "mailpit":
        raise RuntimeError("Live tests require BANK_MAIL_MODE=mailpit.")
    with ExitStack() as stack:
        shop = stack.enter_context(serve(shop_app))
        bank = stack.enter_context(serve(bank_app))
        monkeypatch.setattr(settings, "bank_url", str(bank.base_url).rstrip("/"))
        monkeypatch.setattr(settings, "shop_url", str(shop.base_url).rstrip("/"))
        mail = stack.enter_context(httpx.Client(base_url="http://127.0.0.1:8025/api/v1/", trust_env=False))
        seen = set()

        def read():
            for _ in range(30):
                result = mail.get("search", params={"query": "to:" + recipient}).raise_for_status()
                for msg in result.json()["messages"]:
                    if msg["ID"] not in seen and [to["Address"] for to in msg["To"]] == [recipient]:
                        seen.add(msg["ID"])
                        return mail.get("message/" + msg["ID"]).raise_for_status().json()["Text"]
                time.sleep(.1)
            raise AssertionError("Expected Demo Bank message missing from Mailpit")

        try:
            yield shop, bank, read
        finally:
            # Mailpit treats an empty list as delete-all. Only remove this run's exact IDs.
            if seen and all(seen):
                mail.request("DELETE", "messages", json={"IDs": sorted(seen)}).raise_for_status()


def field(page, name):
    return unescape(re.search(fr'name="{name}" value="([^"]+)"', page.text)[1])


def post(client, page, path, **data):
    result = client.post(path, data=dict(csrf_token=csrf_token(page), **data))
    result.raise_for_status()
    return result


def test_seed_to_checkout_and_bank_statement(sites, isolated_sessions, monkeypatch):
    monkeypatch.setattr(seed_demo, "SessionLocal", isolated_sessions)
    seed_demo.seed()
    seed_demo.seed()  # Re-running setup must leave a usable catalog.
    owner = "walkthrough-" + uuid4().hex + "@example.test"
    with mail_reader(owner, sites, monkeypatch) as (shop, bank, read):
        for client, address in [(shop, "buyer@example.test"), (bank, owner)]:
            password = uuid4().hex
            post(client, client.get("/register"), "/register", email=address, full_name="Demo Customer",
                 password=password, password_confirm=password)
        cards = bank.get("/customer/cards")
        issued = post(bank, cards, "/customer/cards/issue", issue_token=field(cards, "issue_token"))
        number = re.search(r'id="issued-number">([0-9 ]+)</code>', issued.text)[1].replace(" ", "")

        def pay(path):
            page = shop.get(path)
            return post(shop, page, path + "/payment", ticket=field(page, "ticket"), card_number=number)

        def order(name, quantity=1):
            with isolated_sessions() as db:
                product = db.scalars(select(Product).where(Product.name == name)).one()
                pid, mid = product.id, product.merchant_id
            cart = post(shop, shop.get(f"/products/{pid}"), f"/products/{pid}/add", quantity=quantity)
            receipt = post(shop, cart, "/orders", merchant_id=mid, revision=field(cart, "revision"))
            path = receipt.url.path
            return path, pay(path)

        for name, quantity, success in [("Hand blender", 1, True), ("Apple iPad mini (2021)", 1, True),
                                        ("Hand blender", 50, False)]:
            path, receipt = order(name, quantity)
            message = read()
            code = re.search(r"code is (\d{6})", message)[1]
            reference = re.search(r"Payment reference: ([a-f0-9-]+)", message)[1]
            assert code not in receipt.text and number not in message
            assert "Bank OTP" in bank.get("/customer/security").text
            page = bank.get("/customer/verification")
            action = f"/customer/payments/{reference}/verify"
            assert action in page.text
            result = post(bank, page, action, code=code)
            assert ("Payment approved" if success else "balance was too low") in result.text
            assert ("Payment complete" in shop.get(path).text) == success

        for decision in ("approve", "reject"):
            path, receipt = order("Apple HomePod mini")
            assert "CrossVault approval required" in receipt.text
            review = re.search(r"/customer/approvals/[a-f0-9-]+", read())[0]
            page = bank.get(review)
            assert "Approve one retry" in page.text
            post(bank, page, review + "/" + decision)
            assert "Payment complete" not in shop.get(path).text
            assert ("Payment complete" in pay(path).text) == (decision == "approve")
            if decision == "approve":
                detail = bank.get(review)
                retry = re.search(r'href="(/transactions/[^"]+)">View retry result', detail.text)[1]
                assert review in bank.get(retry).text

        # 2,298 + 38,850 + 10,050 including shipping. The failed attempts cost zero.
        with isolated_sessions() as db:
            assert db.scalars(select(Card)).one().is_frozen
            assert db.scalar(select(Account.balance).where(Account.customer_id.is_not(None))) == 48802
            assert sum(db.scalars(select(Account.balance).where(Account.merchant_id.is_not(None)))) == 51198
            entries = db.scalars(select(LedgerEntry)).all()
            assert len(entries) == 6
            for direction in ("debit", "credit"):
                assert sum(e.amount for e in entries if e.direction == direction) == 51198
            assert "card_frozen" in db.scalars(select(Transaction.decision_reason)).all()
        assert "48,802.00" in bank.get("/customer").text
