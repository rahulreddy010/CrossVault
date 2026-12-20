from email.headerregistry import Address
from email.message import EmailMessage
import smtplib
import ssl

from crossvault.core.config import get_settings


def send_transaction_otp(
    recipient: str,
    code: str,
    *,
    merchant_name: str,
    amount: str,
    currency_code: str,
    expires_in_minutes: int = 5,
) -> None:
    """Send a transaction verification code over authenticated TLS SMTP."""
    settings = get_settings()
    if not settings.otp_email_configured:
        raise RuntimeError("OTP email is not configured.")

    sender = settings.smtp_from_email.strip() or settings.smtp_username.strip()
    message = EmailMessage()
    message["Subject"] = "Your CrossVault payment verification code"
    message["From"] = f"{settings.app_name} <{sender}>"
    message["To"] = recipient
    message.set_content(
        f"Your CrossVault code is {code}.\n\n"
        f"Use it to verify the demo payment at {merchant_name} for {currency_code} {amount}.\n"
        f"It expires in {expires_in_minutes} minutes. If you did not start this payment, ignore this email.\n\n"
        "CrossVault is a payment security demonstration. No real payment will be made."
    )

    _send_authenticated(message, settings)


def _send_authenticated(message, settings):
    if settings.smtp_port == 465:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=10, context=ssl.create_default_context()) as smtp:
            smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(message)
        return

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
        smtp.ehlo()
        smtp.starttls(context=ssl.create_default_context())
        smtp.ehlo()
        smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(message)


def deliver_bank_message(message: EmailMessage) -> None:
    settings = get_settings()
    if settings.bank_mail_mode == "mailpit":
        with smtplib.SMTP("127.0.0.1", 1025, timeout=5) as smtp:
            smtp.send_message(message)
    else:
        _send_authenticated(message, settings)


def _bank_message(recipient: str) -> EmailMessage:
    settings = get_settings()
    sender = ("demo-bank@crossvault.test" if settings.bank_mail_mode == "mailpit"
              else settings.smtp_from_email.strip() or settings.smtp_username.strip())
    message = EmailMessage()
    message["From"] = Address("Demo Bank", addr_spec=sender)
    message["To"] = Address(addr_spec=recipient)
    return message


def send_bank_code(recipient: str, code: str, *, merchant: str, amount: str,
                   last_four: str, reference: str, expires_at) -> None:
    settings = get_settings()
    message = _bank_message(recipient)
    message["Subject"] = "Demo Bank · Payment verification code"
    message.set_content(
        f"Your Demo Bank verification code is {code}.\n\n"
        f"Merchant: {merchant}\nTotal: {amount}\nCard ending: {last_four}\n"
        f"Payment reference: {reference}\n\n"
        f"Expires at {expires_at:%Y-%m-%d %H:%M:%S UTC} (5 minutes). You have 3 attempts.\n"
        f"Sign in to Demo Bank and open Verify to enter the code.\n"
        f"{settings.bank_url.rstrip('/')}/customer/verification\n\n"
        "If you did not request this payment, do not share the code. Freeze the demo card in My cards.\n"
        "CrossVault simulation only. No real money is involved."
    )
    deliver_bank_message(message)


def send_review_alert(recipient: str, *, merchant: str, amount: str, last_four: str,
                      country: str, reference: str, review_id: str) -> None:
    message = _bank_message(recipient)
    message["Subject"] = "Demo Bank · CrossVault blocked an international payment"
    url = f"{get_settings().bank_url.rstrip('/')}/customer/approvals/{review_id}"
    message.set_content(
        "CrossVault declined an international payment because the merchant did not request an OTP. "
        "No money moved.\n\n"
        f"Merchant: {merchant}\nAcquiring country: {country}\nTotal: {amount}\n"
        f"Card ending: {last_four}\nPayment reference: {reference}\n\n"
        f"Sign in to Demo Bank to review this request:\n{url}\n\n"
        "Opening the link does not approve anything. If you recognize the purchase, approve it "
        "and retry the same order with the same card within 10 minutes. "
        "If you do not recognize it, choose Reject and freeze card.\n\n"
        "CrossVault simulation only. No real money is involved."
    )
    deliver_bank_message(message)


