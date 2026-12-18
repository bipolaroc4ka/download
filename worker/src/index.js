// Cloudflare Worker: принимает webhook от Telegram и запускает GitHub Actions workflow,
// который скачивает видео и сам отправляет его в чат.

const URL_RE = /https?:\/\/[^\s<>"']+/g;
const HOSTS = ["youtube.com", "youtu.be", "twitter.com", "x.com", "instagram.com", "tiktok.com"];
const MAX_LINKS = 3;

function isSupported(raw) {
  try {
    const host = new URL(raw).hostname.toLowerCase();
    return HOSTS.some((h) => host === h || host.endsWith("." + h));
  } catch {
    return false;
  }
}

async function tg(env, method, payload) {
  const res = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  return res.json();
}

async function dispatchWorkflow(env, inputs) {
  const res = await fetch(
    `https://api.github.com/repos/${env.GH_REPO}/actions/workflows/download.yml/dispatches`,
    {
      method: "POST",
      headers: {
        authorization: `Bearer ${env.GH_TOKEN}`,
        accept: "application/vnd.github+json",
        "x-github-api-version": "2022-11-28",
        "user-agent": "tg-video-bot",
        "content-type": "application/json",
      },
      body: JSON.stringify({ ref: env.GH_REF || "main", inputs }),
    },
  );
  if (res.status !== 204) {
    console.error("dispatch failed", res.status, (await res.text()).slice(0, 300));
    return false;
  }
  return true;
}

async function handleCallback(query, env) {
  const userId = query.from?.id;
  const allowed = new Set((env.ALLOWED_USER_IDS || "").split(",").map((s) => s.trim()).filter(Boolean));
  if (!allowed.has(String(userId))) {
    await tg(env, "answerCallbackQuery", { callback_query_id: query.id, text: "Нет доступа", show_alert: true });
    return;
  }

  const message = query.message;
  const chatId = message?.chat?.id;
  const statusId = message?.message_id;
  const replyTo = message?.reply_to_message?.message_id;
  const url = (message?.text?.match(URL_RE) || [])[0]?.replace(/[.,)]+$/, "");
  const mediaType = query.data === "dl:audio" ? "audio" : query.data === "dl:video" ? "video" : null;

  if (!chatId || !statusId || !replyTo || !url || !mediaType || !isSupported(url)) {
    await tg(env, "answerCallbackQuery", { callback_query_id: query.id, text: "Не удалось определить ссылку или формат", show_alert: true });
    return;
  }

  await tg(env, "answerCallbackQuery", { callback_query_id: query.id, text: mediaType === "audio" ? "Готовлю аудио…" : "Готовлю видео…" });
  await tg(env, "editMessageText", {
    chat_id: chatId,
    message_id: statusId,
    text: mediaType === "audio" ? "🎵 Запускаю скачивание аудио…" : "🎬 Запускаю скачивание видео…",
    reply_markup: { inline_keyboard: [] },
  });

  const ok = await dispatchWorkflow(env, {
    chat_id: String(chatId),
    reply_to: String(replyTo),
    status_id: String(statusId),
    url,
    media_type: mediaType,
  });
  await tg(env, "editMessageText", {
    chat_id: chatId,
    message_id: statusId,
    text: ok
      ? (mediaType === "audio" ? "🎵 Задача на скачивание аудио запущена…" : "🎬 Задача на скачивание видео запущена…")
      : "Не удалось запустить загрузку. Проверь GH_TOKEN и GH_REPO в настройках Worker.",
  });
}

async function handle(update, env) {
  if (update.callback_query) {
    await handleCallback(update.callback_query, env);
    return;
  }

  const msg = update.message;
  if (!msg || typeof msg.text !== "string") return;

  const chatId = msg.chat.id;
  const userId = msg.from?.id;
  const text = msg.text.trim();
  const allowed = new Set(
    (env.ALLOWED_USER_IDS || "").split(",").map((s) => s.trim()).filter(Boolean),
  );

  if (text.startsWith("/id")) {
    await tg(env, "sendMessage", { chat_id: chatId, text: `Твой Telegram id: ${userId}` });
    return;
  }
  if (!allowed.has(String(userId))) {
    await tg(env, "sendMessage", {
      chat_id: chatId,
      text: `Нет доступа. Твой id: ${userId} — передай его владельцу бота.`,
    });
    return;
  }
  if (text.startsWith("/start")) {
    await tg(env, "sendMessage", {
      chat_id: chatId,
      text:
        "Пришли ссылку на видео из YouTube, X (Twitter), Instagram или TikTok.\n" +
        "Для YouTube можно выбрать видео или аудио (MP3).",
    });
    return;
  }

  const urls = (text.match(URL_RE) || [])
    .map((u) => u.replace(/[.,)]+$/, ""))
    .filter(isSupported)
    .slice(0, MAX_LINKS);

  if (urls.length === 0) {
    if (msg.chat.type === "private") {
      await tg(env, "sendMessage", {
        chat_id: chatId,
        text: "Не вижу поддерживаемой ссылки (YouTube / X / Instagram / TikTok).",
      });
    }
    return;
  }

  for (const url of urls) {
    const hostname = new URL(url).hostname.toLowerCase();
    const isYouTube = hostname === "youtube.com" || hostname.endsWith(".youtube.com") || hostname === "youtu.be";
    if (isYouTube) {
      await tg(env, "sendMessage", {
        chat_id: chatId,
        text: `Выбери, что скачать:\n${url}`,
        reply_parameters: { message_id: msg.message_id, allow_sending_without_reply: true },
        reply_markup: {
          inline_keyboard: [[
            { text: "🎬 Видео", callback_data: "dl:video" },
            { text: "🎵 Аудио MP3", callback_data: "dl:audio" },
          ]],
        },
      });
      continue;
    }

    const status = await tg(env, "sendMessage", {
      chat_id: chatId,
      text: "📥 Ссылка принята.\n⏳ Передаю задачу на запуск…",
      reply_parameters: { message_id: msg.message_id, allow_sending_without_reply: true },
    });
    const statusId = status?.result?.message_id;
    if (!statusId) continue;

    const ok = await dispatchWorkflow(env, {
      chat_id: String(chatId),
      reply_to: String(msg.message_id),
      status_id: String(statusId),
      url,
      media_type: "video",
    });
    await tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: statusId,
      text: ok
        ? "🚀 Задача передана. Ожидаю запуска загрузки…"
        : "Не удалось запустить загрузку. Проверь GH_TOKEN и GH_REPO в настройках Worker.",
    });
  }
}
export default {
  async fetch(request, env, ctx) {
    if (request.method !== "POST") return new Response("ok");
    if (request.headers.get("x-telegram-bot-api-secret-token") !== env.WEBHOOK_SECRET) {
      return new Response("forbidden", { status: 403 });
    }
    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("bad request", { status: 400 });
    }
    ctx.waitUntil(handle(update, env).catch((e) => console.error("handle error", e?.message)));
    return new Response("ok");
  },
};
