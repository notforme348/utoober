"""Everything specific to premiumdownloader.net lives here.

STUB: fill in once the checkout requests have been captured in DevTools.
Never print or log links, emails, order ids, cookies or page bodies (public logs).
"""
from dataclasses import dataclass, field
from decimal import Decimal

import httpx


class NeedsManual(Exception):
    """CAPTCHA or bot block. Raise only when the order was definitely NOT placed."""


class OrderRejected(Exception):
    """The site definitely refused. The message is shown to the user."""


@dataclass
class Quote:
    link: str
    size_bytes: int
    ref: dict = field(default_factory=dict)   # cart/session ids the site needs


class PremiumSite:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http

    async def check(self, link: str) -> Quote:
        """Submit the link and return the file size."""
        raise NotImplementedError

    async def apply_coupon(self, quote: Quote, code: str) -> Decimal:
        """Apply the coupon and return the total still to pay."""
        raise NotImplementedError

    async def place_order(self, quote: Quote, email: str) -> str:
        """Place the order ONCE (no retries) and return the order number."""
        raise NotImplementedError
