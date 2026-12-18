"""Запускается в GitHub Actions: скачивает видео через yt-dlp и отправляет его в Telegram."""
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import requests
import yt_dlp

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHAT_ID = os.environ["CHAT_ID"]
REPLY_TO = int(os.environ["REPLY_TO"])
STATUS_ID = int(os.environ["STATUS_ID"])
URL = os.environ["VIDEO_URL"]
COOKIES = os.environ.get("COOKIES_TXT", "")

MAX_MB = int(os.getenv("MAX_FILE_MB", "50"))  # лимит облачного Bot API
MAX_MIN = int(os.getenv("MAX_DURATION_MIN", "30"))
HOSTS = ("youtube.com", "youtu.be", "twitter.com", "x.com", "instagram.com", "tiktok.com")
HEIGHTS = (1080, 720, 480, 360)

API = f"https://api.telegram.org/bot{TOKEN}"


class TooBig(Exception):
    pass


def safe(text: str) -> str:
    return text.replace(TOKEN, "***") if TOKEN else text


def tg(method: str, **payload):
    try:
        return requests.post(f"{API}/{method}", json=payload, timeout=60)
    except requests.RequestException as e:
        print("telegram request failed:", type(e).__name__)
        return None


def set_status(text: str):
    tg("editMessageText", chat_id=CHAT_ID, message_id=STATUS_ID, text=text)


def supported(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in HOSTS)


def download(url: str, workdir: str):
    max_bytes = MAX_MB * 1024 * 1024
    cookie_path = None
    if COOKIES.strip():
        cookie_path = Path(workdir) / "cookies.txt"
        cookie_path.write_text(COOKIES)
    last_title = ""

    for height in HEIGHTS:
        opts = {
            "outtmpl": f"{workdir}/%(id)s.%(ext)s",
            "format": f"bv*[height<={height}]+ba/b[height<={height}]/b",
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 30,
            "retries": 3,
            "max_filesize": max_bytes,
            "match_filter": yt_dlp.utils.match_filter_func(f"!is_live & duration <=? {MAX_MIN * 60}"),
        }
        if cookie_path:
            opts["cookiefile"] = str(cookie_path)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info is None:
                raise yt_dlp.utils.DownloadError("Видео слишком длинное или это прямой эфир")
            if "entries" in info:
                info = next(iter(info["entries"]), None) or info
            last_title = info.get("title", "")
            downloads = info.get("requested_downloads") or []
            path = Path(downloads[0]["filepath"]) if downloads else None
            if path and path.exists():
                if path.stat().st_size <= max_bytes:
                    return path, info
                path.unlink(missing_ok=True)  # не влезло — пробуем качество ниже
    raise TooBig(last_title)


def send_video(path: Path, info: dict):
    caption = f"{(info.get('title') or '')[:200]}\n{URL}".strip()
    data = {
        "chat_id": CHAT_ID,
        "caption": caption,
        "supports_streaming": "true",
        "reply_parameters": f'{{"message_id": {REPLY_TO}, "allow_sending_without_reply": true}}',
    }
    for key in ("duration", "width", "height"):
        if info.get(key):
            data[key] = str(int(info[key]))
    with open(path, "rb") as f:
        r = requests.post(f"{API}/sendVideo", data=data, files={"video": f}, timeout=900)
    if not r.ok:
        raise RuntimeError(f"telegram sendVideo {r.status_code}: {r.text[:200]}")


def main() -> int:
    if not TOKEN:
        print("configuration error: GitHub Actions secret BOT_TOKEN is missing or empty")
        return 1
    if not supported(URL):
        set_status("Ссылка не поддерживается.")
        return 1
    workdir = tempfile.mkdtemp(prefix="dl_")
    try:
        path, info = download(URL, workdir)
        set_status("📤 Отправляю…")
        send_video(path, info)
        tg("deleteMessage", chat_id=CHAT_ID, message_id=STATUS_ID)
        return 0
    except TooBig:
        set_status(f"Не удалось уложиться в {MAX_MB} МБ даже в минимальном качестве.")
        return 1
    except yt_dlp.utils.DownloadError as e:
        reason = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "")[:300]
        print("download error:", safe(reason))
        set_status(f"Не получилось скачать:\n{reason}")
        return 1
    except Exception as e:
        print("unexpected error:", type(e).__name__, safe(str(e))[:300])
        set_status("Что-то пошло не так. Попробуй позже.")
        return 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
