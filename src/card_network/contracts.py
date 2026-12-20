from dataclasses import dataclass
from decimal import Decimal


class PaymentError(ValueError):
    """Safe to show to the shopper. Never include a card number or bank account details."""


@dataclass(frozen=True)
class Authorization:
    request_id: str
    shopper_id: int
    order_reference: str
    merchant_id: int
    acquiring_country: str
    requests_otp: bool
    amount: Decimal
    currency: str
    previous_attempt: str | None
    card_fingerprint: str


@dataclass(frozen=True)
class Result:
    reference: str
    status: str
    can_withdraw: bool
    reason: str
