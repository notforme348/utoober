// Cloudflare Worker: Telegram webhook -> triggers the GitHub Actions workflows.
const LINK = /https?:\/\/(?:www\.)?(?:nitroflare\.com|nitro\.download)\/view\/[A-Za-z0-9]+/i;
const LOCK_TTL = 15 * 60;             // longer than the order job timeout
const QUOTA_TTL = 24 * 60 * 60;       // one free file per rolling 24 h
const ORDER_TTL = 7 * 24 * 60 * 60;   // kept for phase 2 (matching the email)

const reply = (chat_id, text, reply_to_message_id) =>
  new Response(JSON.stringify({ method: "sendMessage", chat_id, text, reply_to_message_id }),
    { headers: { "content-type": "application/json" } });

async function dispatch(env, workflow, inputs, ref = "main") {
  try {
    const r = await fetch(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/${workflow}/dispatches`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GH_TOKEN}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "tg-yt-uploader",
      },
      body: JSON.stringify({ ref, inputs }),
    });
    if (r.status === 204) return { ok: true };
    const body = await r.text();
    console.log(`GitHub error: status=${r.status} repo=${env.GH_REPO} body=${body}`);
    return { ok: false, error: `GitHub ${r.status}` };
  } catch (e) {
    console.log(`GitHub request failed: ${e}`);
    return { ok: false, error: "network error" };
  }
}

async function startOrder(env, m) {
  const dryRun = /^\/test\b/i.test(m.text);
  const say = (text) => reply(m.chat.id, text, m.message_id);

  if (await env.STATE.get("lock")) return say("⏳ Another order is running. Try again in a few minutes.");
  if (!dryRun && await env.STATE.get("quota"))
    return say("🚫 Today's free file is already used. Try again 24 hours after that order.");

  await env.STATE.put("lock", String(m.message_id), { expirationTtl: LOCK_TTL });
  const r = await dispatch(env, "order.yml",
    { chat_id: String(m.chat.id), message_id: String(m.message_id), dry_run: String(dryRun) },
    env.ORDER_REF || "main");
  if (!r.ok) {
    await env.STATE.delete("lock");
    return say(`❌ Couldn't start the order (${r.error}).`);
  }
  return say(dryRun ? "🧪 Test run queued…" : "⏳ Order queued…");
}

// Called by the order job to update the lock, quota and order records.
async function orderResult(req, env) {
  if (!env.CALLBACK_SECRET || req.headers.get("Authorization") !== `Bearer ${env.CALLBACK_SECRET}`)
    return new Response("forbidden", { status: 403 });

  const { chat_id, message_id, status, order_id } = await req.json();
  const id = String(message_id);

  if (status === "placing") {         // reserve the quota BEFORE the order is placed
    await env.STATE.put("quota", id, { expirationTtl: QUOTA_TTL });
    return new Response("ok");
  }
  if (status === "completed" && order_id) {
    await env.STATE.put(`order:${order_id}`, JSON.stringify({ chat_id, message_id }), { expirationTtl: ORDER_TTL });
  } else if (status !== "unknown" && (await env.STATE.get("quota")) === id) {
    await env.STATE.delete("quota");  // the site definitely did not take the order
  }
  if ((await env.STATE.get("lock")) === id) await env.STATE.delete("lock");
  return new Response("ok");
}

export default {
  async fetch(req, env) {
    if (req.method !== "POST") return new Response("ok");
    if (new URL(req.url).pathname === "/order-result") return orderResult(req, env);
    if (req.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET)
      return new Response("forbidden", { status: 403 });

    const m = (await req.json()).message;
    if (!m || String(m.from?.id) !== String(env.ALLOWED_USER_ID)) return new Response("ok");

    const isVideo = m.video || m.animation || m.document?.mime_type?.startsWith("video/");
    if (!isVideo) {
      if (m.text && LINK.test(m.text)) return startOrder(env, m);
      return reply(m.chat.id, "Send a video file to upload it (caption: title, description, #public / #unlisted / #private), or a Nitroflare link to order it. /test <link> does a dry run.", m.message_id);
    }

    const r = await dispatch(env, "upload.yml", { chat_id: String(m.chat.id), message_id: String(m.message_id) });
    return reply(m.chat.id, r.ok ? "⏳ Queued. The upload runner is starting…" : `❌ Couldn't start the job (${r.error}).`, m.message_id);
  },
};
