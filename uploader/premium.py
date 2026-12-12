"""Everything specific to premiumdownloader.net lives here.

Never print or log links, emails, order ids, cookies or page bodies (public logs).
"""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import html
import re

import httpx

BASE = "https://premiumdownloader.net"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
UNITS = {"B": 1, "KB": 1024, "KIB": 1024, "MB": 1024 ** 2, "MIB": 1024 ** 2,
         "GB": 1024 ** 3, "GIB": 1024 ** 3, "TB": 1024 ** 4, "TIB": 1024 ** 4}


class NeedsManual(Exception):
    """CAPTCHA or bot block. Raise only when the order was definitely NOT placed."""


class OrderRejected(Exception):
    """The site definitely refused. The message is shown to the user."""


@dataclass
class Quote:
    link: str
    size_bytes: int
    ref: dict = field(default_factory=dict)   # cart/session ids the site needs


def _clean_html(raw: str, *redact: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    for secret in redact:
        if secret:
            text = text.replace(secret, "")
    return " ".join(text.split())


def _guard_response(r: httpx.Response):
    if r.status_code in (403, 429):
        raise NeedsManual
    body = r.text
    if any(m in body for m in ("cf-browser-verification", "challenge-platform", "Just a moment...")):
        raise NeedsManual
    r.raise_for_status()


def _parse_size_bytes(size_val, unit_val) -> int:
    unit = str(unit_val or "B").strip().upper()
    mult = UNITS.get(unit)
    if mult is None:
        raise RuntimeError(f"Unknown size unit: {unit}")
    try:
        return int(Decimal(str(size_val).strip()) * mult)
    except (InvalidOperation, ValueError) as e:
        raise RuntimeError("Invalid file size") from e


def _find(pattern: str, text: str, label: str) -> str:
    m = re.search(pattern, text, re.S)
    if not m:
        raise RuntimeError(f"Missing {label}")
    return m.group(1)


class PremiumSite:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http

    def _headers(self, referer: str = f"{BASE}/", ajax: bool = False) -> dict:
        h = {"User-Agent": UA, "Origin": BASE, "Referer": referer}
        if ajax:
            h["X-Requested-With"] = "XMLHttpRequest"
        return h

    async def check(self, link: str) -> Quote:
        """Submit the link and return the file size."""
        r = await self.http.post(
            f"{BASE}/get_info.php",
            data={"link": link},
            headers=self._headers(ajax=True),
        )
        _guard_response(r)
        try:
            j = r.json()
        except ValueError as e:
            raise NeedsManual from e
        if j.get("status") != "success":
            msg = _clean_html(str(j.get("message") or "Link check failed."), link)
            raise OrderRejected(msg or "Link check failed.")
        data = j.get("data") or {}
        size_bytes = _parse_size_bytes(data.get("file_size"), data.get("file_block_size"))
        return Quote(link=data.get("link") or link, size_bytes=size_bytes)

    async def apply_coupon(self, quote: Quote, code: str) -> Decimal:
        """Add to cart, apply the coupon, and return the total still to pay."""
        r = await self.http.post(
            f"{BASE}/product/premium-link-generator/",
            data={
                "wapf[field_64140cac7c21d]": quote.link,
                "wapf_field_groups": "270",
                "add-to-cart": "3482",
            },
            headers=self._headers(),
        )
        _guard_response(r)
        if "/checkout" not in str(r.url):
            r = await self.http.get(f"{BASE}/checkout/", headers=self._headers())
            _guard_response(r)

        page = r.text
        if "cf-turnstile" in page or "g-recaptcha" in page:
            raise NeedsManual
        if "woocommerce-error" in page and "woocommerce-process-checkout-nonce" not in page:
            err = _clean_html(_find(r'<ul class="woocommerce-error"[^>]*>(.*?)</ul>', page, "error"), quote.link)
            raise OrderRejected(err or "Could not add file to cart.")

        apply_nonce = _find(r'"apply_coupon_nonce":"([^"]+)"', page, "apply_coupon_nonce")
        update_nonce = _find(r'"update_order_review_nonce":"([^"]+)"', page, "update_order_review_nonce")
        checkout_nonce = _find(
            r'name="woocommerce-process-checkout-nonce"\s+value="([^"]+)"', page, "checkout_nonce"
        )

        rc = await self.http.post(
            f"{BASE}/?wc-ajax=apply_coupon",
            data={"security": apply_nonce, "coupon_code": code},
            headers=self._headers(f"{BASE}/checkout/", ajax=True),
        )
        _guard_response(rc)
        if "woocommerce-error" in rc.text:
            raise OrderRejected(_clean_html(rc.text, quote.link) or "Coupon rejected.")

        ru = await self.http.post(
            f"{BASE}/?wc-ajax=update_order_review",
            data={
                "security": update_nonce,
                "post_data": (
                    f"billing_email=&coupon_code=&woocommerce-process-checkout-nonce={checkout_nonce}"
                    "&_wp_http_referer=%2Fcheckout%2F"
                ),
            },
            headers=self._headers(f"{BASE}/checkout/", ajax=True),
        )
        _guard_response(ru)
        uj = ru.json()
        frags = uj.get("fragments") or {}
        payment_html = frags.get(".woocommerce-checkout-payment", "")
        if "cf-turnstile" in payment_html or "g-recaptcha" in payment_html:
            raise NeedsManual
        m_nonce = re.search(r'name="woocommerce-process-checkout-nonce"\s+value="([^"]+)"', payment_html)
        quote.ref["checkout_nonce"] = m_nonce.group(1) if m_nonce else checkout_nonce

        table_html = frags.get(".woocommerce-checkout-review-order-table", "")
        total_block = _find(r'class="order-total">(.*?)</tr>', table_html, "order total")
        amount_text = _clean_html(total_block)
        m_amt = re.search(r"([0-9]+(?:\.[0-9]+)?)", amount_text)
        if not m_amt:
            raise RuntimeError("Could not parse order total")
        return Decimal(m_amt.group(1))

    async def place_order(self, quote: Quote, email: str) -> str:
        """Place the order ONCE (no retries) and return the order number."""
        nonce = quote.ref.get("checkout_nonce")
        if not nonce:
            raise RuntimeError("Missing checkout nonce")

        r = await self.http.post(
            f"{BASE}/?wc-ajax=checkout",
            data={
                "billing_email": email,
                "coupon_code": "",
                "terms": "on",
                "terms-field": "1",
                "woocommerce-process-checkout-nonce": nonce,
                "_wp_http_referer": "/?wc-ajax=update_order_review",
            },
            headers=self._headers(f"{BASE}/checkout/", ajax=True),
        )
        if r.status_code in (403, 429):
            raise NeedsManual
        r.raise_for_status()
        j = r.json()
        if j.get("result") != "success":
            msg = _clean_html(str(j.get("messages") or ""), quote.link, email)
            if any(w in msg.lower() for w in ("captcha", "turnstile", "verify you are human")):
                raise NeedsManual
            if msg:
                raise OrderRejected(msg)
            raise RuntimeError("Checkout failed")

        redirect = str(j.get("redirect") or "")
        m = re.search(r"/order-received/(\d+)", redirect)
        if not m:
            raise RuntimeError("Order id missing from redirect")
        return m.group(1)
