# Telegram-бот для скачивания видео: Cloudflare Worker + GitHub Actions

Бесплатный вариант без своего сервера.

```
Telegram ──webhook──▶ Cloudflare Worker ──workflow_dispatch──▶ GitHub Actions
                                                               (yt-dlp + ffmpeg)
Telegram ◀───────────────── sendVideo ───────────────────────────┘
```

Worker только принимает сообщение, проверяет ссылку и пользователя и запускает workflow. Скачивание и отправка видео в чат происходят в Actions.

## Важно для публичного репозитория

Репозиторий публичный. Поэтому параметры запусков GitHub Actions (включая ссылки на видео и ID чатов), история запусков и логи могут быть доступны посторонним. Не отправляй боту конфиденциальные ссылки и не используй его для приватного контента. Не публикуй токены, cookies, ID пользователей или другие секреты в файлах и Issues.

- Бот работает только для пользователей из `ALLOWED_USER_IDS`: каждый запуск тратит минуты.
- Ответ приходит через 30–90 секунд (запуск раннера + скачивание).
- Лимит Telegram — 50 МБ; бот сам понижает качество, чтобы влезть.
- YouTube и Instagram часто блокируют IP GitHub Actions. TikTok и X обычно работают. Для YouTube/Instagram можно добавить cookies (см. ниже), но гарантий нет.
- Скачивай только материалы, на которые у тебя есть права; соблюдай условия платформ и авторские права.

## Установка

### 1. Бот
Создай бота у [@BotFather](https://t.me/BotFather), сохрани токен.

### 2. Репозиторий
Используй этот репозиторий. В *Settings → Secrets and variables → Actions → New repository secret* добавь:
- `BOT_TOKEN` — токен бота.
- `COOKIES_TXT` — необязательно, содержимое `cookies.txt` (формат Netscape). Не добавляй cookies в сам репозиторий.

### 3. Токен GitHub для Worker
*Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate*:
- Repository access: только этот репозиторий.
- Permissions → Repository permissions → **Actions: Read and write**.

### 4. Деплой Worker
В `worker/wrangler.toml` уже указан репозиторий `bipolaroc4ka/download`. Заполни `ALLOWED_USER_IDS` своим Telegram ID и выполни:
```bash
cd worker
npx wrangler login
npx wrangler secret put BOT_TOKEN
npx wrangler secret put WEBHOOK_SECRET
npx wrangler secret put GH_TOKEN
npx wrangler deploy
```

Wrangler выведет адрес вида `https://tg-video-bot.<твой-поддомен>.workers.dev`.

### 5. Webhook
```bash
curl "https://api.telegram.org/bot<BOT_TOKEN>/setWebhook" \
  --data-urlencode "url=https://tg-video-bot.<поддомен>.workers.dev" \
  --data-urlencode "secret_token=<WEBHOOK_SECRET>"
```

### 6. Доступ
Напиши боту `/id`, получишь свой Telegram ID. Впиши его в `ALLOWED_USER_IDS` в `worker/wrangler.toml` (несколько ID через запятую) и сделай `npx wrangler deploy` ещё раз.

Готово: отправь боту ссылку на видео.

## Если что-то не работает

- Бот молчит: `npx wrangler tail`, и проверь `getWebhookInfo` (`https://api.telegram.org/bot<TOKEN>/getWebhookInfo`, поле `last_error_message`).
- «Не удалось запустить загрузку»: неверный `GH_REPO`, токен без права Actions: write, или нет ветки `main` (поменяй `GH_REF`).
- Запуск в Actions есть, но видео нет: смотри лог запуска во вкладке *Actions* репозитория. Типичные причины — блокировка IP площадкой (нужны cookies) или видео больше лимита.
- yt-dlp ставится свежий на каждом запуске, поэтому «сломалась поддержка сайта» обычно решается ожиданием фикса в самом yt-dlp.
