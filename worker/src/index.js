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

function staticUsers(env) {
  return (env.ALLOWED_USER_IDS || "").split(",").map((s) => s.trim()).filter(Boolean);
}

function adminUsers(env) {
  const configured = (env.ADMIN_USER_IDS || "").split(",").map((s) => s.trim()).filter(Boolean);
  return configured.length ? configured : staticUsers(env).slice(0, 1);
}

async function dynamicUsers(env) {
  if (!env.USERS) return [];
  try {
    const value = await env.USERS.get("allowed_users", "json");
    return Array.isArray(value) ? value.map(String) : [];
  } catch (e) {
    console.error("users KV read failed", e?.message);
    return [];
  }
}

async function allUsers(env) {
  return [...new Set([...staticUsers(env), ...(await dynamicUsers(env))])];
}

async function isAllowed(env, userId) {
  return (await allUsers(env)).includes(String(userId));
}

async function handleCallback(query, env) {
  const userId = query.from?.id;
  if (!(await isAllowed(env, userId))) {
    await tg(env, "answerCallbackQuery", { callback_query_id: query.id, text: "Нет доступа", show_alert: true });
    return;
  }

  const message = query.message;
  const chatId = message?.chat?.id;
  const statusId = message?.message_id;
  const replyTo = message?.reply_to_message?.message_id;
  const url = (message?.text?.match(URL_RE) || [])[0]?.replace(/[.,)]+$/, "");
  const mediaType = query.data === "dl:audio" ? "audio"
    : query.data === "dl:video" ? "video"
    : query.data === "dl:animation" ? "animation" : null;
  const hostname = url ? new URL(url).hostname.toLowerCase() : "";
  const isX = hostname === "x.com" || hostname.endsWith(".x.com") || hostname === "twitter.com" || hostname.endsWith(".twitter.com");

  if (!chatId || !statusId || !replyTo || !url || !mediaType || !isSupported(url) || (mediaType === "animation" && !isX)) {
    await tg(env, "answerCallbackQuery", { callback_query_id: query.id, text: "Не удалось определить ссылку или формат", show_alert: true });
    return;
  }

  await tg(env, "answerCallbackQuery", { callback_query_id: query.id, text: mediaType === "audio" ? "Готовлю аудио…" : mediaType === "animation" ? "Готовлю GIF-анимацию…" : "Готовлю видео…" });
  await tg(env, "editMessageText", {
    chat_id: chatId,
    message_id: statusId,
    text: mediaType === "audio" ? "🎵 Запускаю скачивание аудио…" : mediaType === "animation" ? "🎞️ Загружаю GIF-анимацию…" : "🎬 Запускаю скачивание видео…",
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
      ? (mediaType === "audio" ? "🎵 Задача на скачивание аудио запущена…" : mediaType === "animation" ? "🎞️ Задача на скачивание анимации запущена…" : "🎬 Задача на скачивание видео запущена…")
      : "Не удалось запустить загрузку. Проверь GH_TOKEN и GH_REPO в настройках Worker.",
  });
}


function b64(bytes) {
  let s = "";
  for (const b of new Uint8Array(bytes)) s += String.fromCharCode(b);
  return btoa(s);
}
function unb64(value) {
  return Uint8Array.from(atob(value), c => c.charCodeAt(0));
}
async function cookieKey(env) {
  const raw = unb64(env.COOKIE_ENCRYPTION_KEY || "");
  if (raw.length !== 32) throw new Error("COOKIE_ENCRYPTION_KEY must be base64 for 32 random bytes");
  return crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
}
async function encryptCookies(env, value) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const key = await cookieKey(env);
  const cipher = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, new TextEncoder().encode(value));
  return JSON.stringify({ iv: b64(iv), data: b64(cipher), updatedAt: new Date().toISOString() });
}
async function decryptCookies(env, record) {
  const item = JSON.parse(record);
  const key = await cookieKey(env);
  const plain = await crypto.subtle.decrypt({ name: "AES-GCM", iv: unb64(item.iv) }, key, unb64(item.data));
  return new TextDecoder().decode(plain);
}
function validCookieFile(value) {
  if (typeof value !== "string" || value.length <= 100 || value.length >= 2_000_000) return false;
  if (!(value.includes("# Netscape HTTP Cookie File") || value.includes("# HTTP Cookie File"))) return false;
  return value.split(/\r?\n/).some((line) => {
    if (!line || (line.startsWith("#") && !line.startsWith("#HttpOnly_"))) return false;
    const fields = line.split("\t");
    const domain = fields[0].replace(/^#HttpOnly_/i, "");
    return fields.length >= 7 && /(^|\.)youtube\.com$/i.test(domain);
  });
}
function authorizedCookieRequest(request, env) {
  const expected = env.COOKIE_ACCESS_TOKEN || "";
  const supplied = (request.headers.get("authorization") || "").replace(/^Bearer\s+/i, "");
  return expected.length >= 32 && supplied === expected;
}
async function handleInternalCookies(request, env) {
  if (!authorizedCookieRequest(request, env)) return new Response("unauthorized", { status: 401 });
  if (!env.USERS) return new Response("cookie storage unavailable", { status: 503 });
  if (request.method === "GET") {
    const record = await env.USERS.get("youtube_cookies_v1");
    if (!record) return new Response("cookies not configured", { status: 404 });
    try {
      const cookies = await decryptCookies(env, record);
      if (!validCookieFile(cookies)) return new Response("stored cookies invalid", { status: 500 });
      return new Response(cookies, { headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" } });
    } catch (error) {
      console.error("cookie decrypt failed", error?.message);
      return new Response("cookie storage error", { status: 500 });
    }
  }
  if (request.method === "POST") {
    const cookies = await request.text();
    if (!validCookieFile(cookies)) return new Response("invalid cookie file", { status: 400 });
    try {
      const encrypted = await encryptCookies(env, cookies);
      const updated = new Date().toISOString();
      await env.USERS.put("youtube_cookies_v1", encrypted);
      await env.USERS.put("youtube_cookies_updated", updated);
      return new Response("updated", { status: 200, headers: { "cache-control": "no-store" } });
    } catch (error) {
      console.error("cookie update failed", error?.message);
      return new Response("cookie update failed", { status: 500 });
    }
  }
  return new Response("method not allowed", { status: 405, headers: { allow: "GET, POST" } });
}

async function handleCookieDocument(msg, env) {
  const userId = String(msg.from?.id || "");
  if (!adminUsers(env).includes(userId)) {
    await tg(env, "sendMessage", { chat_id: msg.chat.id, text: "Загружать Cookies может только владелец." });
    return;
  }
  const doc = msg.document;
  if (!doc || (doc.file_name || "").toLowerCase() !== "cookies.txt" || doc.file_size > 2_000_000) {
    await tg(env, "sendMessage", { chat_id: msg.chat.id, text: "Пришли файл именно cookies.txt размером до 2 МБ." });
    return;
  }
  const meta = await tg(env, "getFile", { file_id: doc.file_id });
  const filePath = meta?.result?.file_path;
  if (!filePath) throw new Error("Telegram getFile failed");
  const response = await fetch(`https://api.telegram.org/file/bot${env.BOT_TOKEN}/${filePath}`);
  if (!response.ok) throw new Error("Telegram file download failed");
  const cookies = await response.text();
  if (!validCookieFile(cookies)) {
    await tg(env, "sendMessage", { chat_id: msg.chat.id, text: "Файл не похож на Netscape cookies.txt. Ничего не изменено." });
    return;
  }
  const encrypted = await encryptCookies(env, cookies);
  await env.USERS.put("youtube_cookies_v1", encrypted);
  await env.USERS.put("youtube_cookies_updated", new Date().toISOString());
  await tg(env, "sendMessage", { chat_id: msg.chat.id, text: "Cookies обновлены и сохранены в зашифрованном виде." });
}

async function handle(update, env) {
  if (update.callback_query) {
    await handleCallback(update.callback_query, env);
    return;
  }

  const msg = update.message;
  if (!msg) return;
  if (msg.document) {
    await handleCookieDocument(msg, env);
    return;
  }
  if (typeof msg.text !== "string") return;

  const chatId = msg.chat.id;
  const userId = msg.from?.id;
  const text = msg.text.trim();
  if (text.startsWith("/cookies_status")) {
    if (!adminUsers(env).includes(String(userId))) {
      await tg(env, "sendMessage", { chat_id: chatId, text: "Нет доступа." });
      return;
    }
    const updated = env.USERS ? await env.USERS.get("youtube_cookies_updated") : null;
    await tg(env, "sendMessage", { chat_id: chatId, text: updated ? `Cookies сохранены. Обновлено: ${updated}` : "Cookies ещё не загружены." });
    return;
  }
  if (text.startsWith("/cookies")) {
    await tg(env, "sendMessage", { chat_id: chatId, text: "Отправь документом файл cookies.txt в формате Netscape. Только владелец может обновлять Cookies." });
    return;
  }
  if (text.startsWith("/id")) {
    await tg(env, "sendMessage", { chat_id: chatId, text: `Твой Telegram id: ${userId}` });
    return;
  }
  const command = text.split(/\s+/)[0].split("@")[0].toLowerCase();
  const isAdmin = adminUsers(env).includes(String(userId));
  console.log("telegram command", { command, userId: String(userId ?? ""), isAdmin, hasUsersBinding: Boolean(env.USERS), chatType: msg.chat?.type });

  if (["/adduser", "/removeuser", "/users"].includes(command)) {
    if (!isAdmin) {
      await tg(env, "sendMessage", { chat_id: chatId, text: "Эта команда доступна только владельцу бота." });
      return;
    }
    if (!env.USERS) {
      await tg(env, "sendMessage", {
        chat_id: chatId,
        text: "Хранилище пользователей ещё не подключено. Добавь KV binding с именем USERS в настройках Cloudflare Worker.",
      });
      return;
    }
    if (command === "/users") {
      const users = await allUsers(env);
      await tg(env, "sendMessage", {
        chat_id: chatId,
        text: users.length ? "Пользователи с доступом:\n" + users.map((id) => "• " + id).join("\n") : "Список пользователей пуст.",
      });
      return;
    }
    const targetId = text.split(/\s+/)[1]?.trim();
    if (!targetId || !/^\d{5,20}$/.test(targetId)) {
      await tg(env, "sendMessage", {
        chat_id: chatId,
        text: command === "/adduser" ? "Формат: /adduser 123456789" : "Формат: /removeuser 123456789",
      });
      return;
    }
    if (adminUsers(env).includes(targetId)) {
      await tg(env, "sendMessage", { chat_id: chatId, text: "Нельзя изменять доступ владельца." });
      return;
    }
    const users = await allUsers(env);
    if (command === "/adduser") {
      if (users.includes(targetId)) {
        await tg(env, "sendMessage", { chat_id: chatId, text: "Этот пользователь уже имеет доступ." });
        return;
      }
      const updated = [...new Set([...users, targetId])];
      await env.USERS.put("allowed_users", JSON.stringify(updated));
      await tg(env, "sendMessage", { chat_id: chatId, text: `Пользователь ${targetId} добавлен. Всего пользователей: ${updated.length}.` });
      return;
    }
    if (!users.includes(targetId)) {
      await tg(env, "sendMessage", { chat_id: chatId, text: "Пользователь не найден в списке." });
      return;
    }
    const updated = users.filter((id) => id !== targetId);
    await env.USERS.put("allowed_users", JSON.stringify(updated));
    await tg(env, "sendMessage", { chat_id: chatId, text: `Доступ пользователя ${targetId} удалён.` });
    return;
  }

  if (!(await isAllowed(env, userId))) {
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
        "Для YouTube можно выбрать видео или аудио (MP3).\\n" +
        "Для X (Twitter) доступны видео и GIF-анимации.",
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

    const isX = hostname === "x.com" || hostname.endsWith(".x.com") || hostname === "twitter.com" || hostname.endsWith(".twitter.com");
    if (isX) {
      await tg(env, "sendMessage", {
        chat_id: chatId,
        text: `Что скачать из X (Twitter)?\n${url}`,
        reply_parameters: { message_id: msg.message_id, allow_sending_without_reply: true },
        reply_markup: {
          inline_keyboard: [[
            { text: "🎬 Видео", callback_data: "dl:video" },
            { text: "🎞️ GIF-анимацию", callback_data: "dl:animation" },
          ]],
        },
      });
      continue;
    }

    const status = await tg(env, "sendMessage", {
      chat_id: chatId,
      text: "📥 Ссылка принята.\\n⏳ Передаю задачу на запуск…",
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
    if (new URL(request.url).pathname === "/internal/cookies") return handleInternalCookies(request, env);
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
