from __future__ import annotations

from crossvault.core import email as email_delivery
from crossvault.core.config import Settings


def test_gmail_smtp_uses_starttls_and_sends_to_registered_address(monkeypatch):
    settings = Settings(
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        smtp_username="sender@gmail.com",
        smtp_password="test-app-password",
        smtp_from_email="sender@gmail.com",
    )
    monkeypatch.setattr(email_delivery, "get_settings", lambda: settings)
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            calls.append(("connect", host, port, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            calls.append(("ehlo",))

        def starttls(self, context):
            calls.append(("starttls", context))

        def login(self, username, password):
            calls.append(("login", username, password))

        def send_message(self, message):
            calls.append(("send", message))

    monkeypatch.setattr(email_delivery.smtplib, "SMTP", FakeSMTP)
    email_delivery.send_transaction_otp(
        "customer@gmail.com",
        "123456",
        merchant_name="CrossVault US Store",
        amount="1,099.00",
        currency_code="INR",
    )

    message = next(call[1] for call in calls if call[0] == "send")
    assert message["To"] == "customer@gmail.com"
    assert "CrossVault payment verification code" in message["Subject"]
    assert "123456" in message.get_content()
    assert any(call[0] == "starttls" for call in calls)
    assert not any("test-app-password" in str(call) for call in calls if call[0] == "send")


def test_local_inbox_is_default_even_with_external_credentials(monkeypatch):
    from datetime import datetime, timezone

    settings = Settings(_env_file=None, smtp_host="smtp.gmail.com", smtp_username="unused@example.test",
                        smtp_password="unused")
    monkeypatch.setattr(email_delivery, "get_settings", lambda: settings)
    delivered = []

    class Local:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 1025)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send_message(self, message):
            delivered.append(message)

    monkeypatch.setattr(email_delivery.smtplib, "SMTP", Local)
    email_delivery.send_bank_code("owner@example.test", "012345", merchant="Shop", amount="INR 10",
                                  last_four="1234", reference="test", expires_at=datetime.now(timezone.utc))
    assert len(delivered) == 1 and "012345" in delivered[0].get_content()

