"""Order one Nitroflare file on premiumdownloader.net with the free coupon.

Env: CHAT_ID, MESSAGE_ID, DRY_RUN, TG_API_ID, TG_API_HASH, TG_BOT_TOKEN,
     ORDER_EMAIL, WORKER_URL, CALLBACK_SECRET
Actions logs are public: print only exception type names.
"""
import asyncio, os, re, sys

import httpx
from telethon import TelegramClient
from telethon.sessions import StringSession

from premium import NeedsManual, OrderRejected, PremiumSite
from upload import BotAPI

COUPON = "FREE512MB"
MAX_BYTES = 512 * 1024 * 1024
LINK = re.compile(r"https?://(?:www\.)?(?:nitroflare\.com|nitro\.download)/view/[A-Za-z0-9]+(?:/\S*)?", re.I)


async def read_link(message_id):
    """Read the link from Telegram so it never appears in workflow inputs."""
    client = TelegramClient(StringSession(), int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])
    await client.start(bot_token=os.environ["TG_BOT_TOKEN"])
    try:
        msg = await client.get_messages(None, ids=message_id)
    finally:
        await client.disconnect()
    match = LINK.search((msg and msg.message) or "")
    if not match:
        raise OrderRejected("No Nitroflare link in that message.")
    return match.group(0)


async def report(http, status, order_id=None):
    body = {"chat_id": int(os.environ["CHAT_ID"]), "message_id": int(os.environ["MESSAGE_ID"]),
            "status": status, "order_id": order_id}
    for attempt in range(4):
        try:
            r = await http.post(os.environ["WORKER_URL"].rstrip("/") + "/order-result", json=body,
                                headers={"Authorization": f"Bearer {os.environ['CALLBACK_SECRET']}"})
            r.raise_for_status()
            return True
        except Exception as e:
            print(f"report failed: {type(e).__name__}", flush=True)
            await asyncio.sleep(2 ** attempt)
    return False


async def main():
    chat_id, message_id = int(os.environ["CHAT_ID"]), int(os.environ["MESSAGE_ID"])
    dry_run = os.environ.get("DRY_RUN") == "true"
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as http:
        bot = BotAPI(http, os.environ["TG_BOT_TOKEN"], chat_id)
        order_id, placed = None, False
        try:
            link = await read_link(message_id)
            await bot.say("🔎 Checking the file…")
            site = PremiumSite(http)
            quote = await site.check(link)
            if quote.size_bytes >= MAX_BYTES:
                raise OrderRejected(f"File is {quote.size_bytes / 1024 ** 2:,.0f} MB. The coupon covers files under 512 MB.")
            total = await site.apply_coupon(quote, COUPON)
            if total != 0:
                raise OrderRejected(f"The total after the coupon is ${total}, not $0.")
            if dry_run:
                status, text = "dry_run", "🧪 Test passed. Stopped before placing the order."
            else:
                email = os.environ["ORDER_EMAIL"]
                if not await report(http, "placing"):
                    raise RuntimeError("Worker unreachable")
                placed = True
                order_id = await site.place_order(quote, email)
                status, text = "completed", f"✅ Order {order_id} placed. The download link will come by email."
        except OrderRejected as e:
            status, text = "rejected", f"🚫 {e}"
        except NeedsManual:
            status, text = "needs_manual", "✋ The site wants a manual check. Finish it here: https://premiumdownloader.net/"
        except NotImplementedError:
            status, text = "failed", "⚙️ Ordering isn't built yet (premium.py is a stub)."
        except Exception as e:
            print(f"order error: {type(e).__name__}", flush=True)
            if placed:
                status, text = "unknown", "⚠️ The order may have gone through. Check your email before trying again."
            else:
                status, text = "failed", "❌ Order failed before it was placed."

        if not await report(http, status, order_id):
            text += "\n\n⚠️ Couldn't update the bot's state. The lock clears within 15 minutes."
        await bot.say(text)
        if status in ("failed", "unknown"):
            sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
