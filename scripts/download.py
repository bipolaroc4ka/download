"""Download a video with yt-dlp and send it to Telegram with live progress."""
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
import yt_dlp

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHAT_ID = os.environ["CHAT_ID"]
REPLY_TO = int(os.environ["REPLY_TO"])
STATUS_ID = int(os.environ["STATUS_ID"])
URL = os.environ["VIDEO_URL"]
MEDIA_TYPE = os.getenv("MEDIA_TYPE", "video").lower()
COOKIES_URL = os.environ.get("COOKIES_URL", "").strip()\nCOOKIE_ACCESS_TOKEN = os.environ.get("COOKIE_ACCESS_TOKEN", "").strip()

MAX_MB = int(os.getenv("MAX_FILE_MB", "50"))
MAX_MIN = int(os.getenv("MAX_DURATION_MIN", "30"))
HOSTS = ("youtube.com", "youtu.be", "twitter.com", "x.com", "instagram.com", "tiktok.com")
API = f"https://api.telegram.org/bot{TOKEN}"
_last_progress_at = 0.0
_last_progress_percent = -10


class TooBig(Exception):
    pass


def safe(text: str) -> str:
    return text.replace(TOKEN, "***") if TOKEN else text


def tg(method: str, **payload):
    try:
        response = requests.post(f"{API}/{method}", json=payload, timeout=30)
        if not response.ok:
            print(f"telegram {method} failed: HTTP {response.status_code}")
        return response
    except requests.RequestException as exc:
        print("telegram request failed:", type(exc).__name__)
        return None


def set_status(text: str):
    tg("editMessageText", chat_id=CHAT_ID, message_id=STATUS_ID, text=text)


def progress_bar(percent: int, width: int = 10) -> str:
    filled = round(width * percent / 100)
    return "▓" * filled + "░" * (width - filled)


def progress_hook(data: dict):
    global _last_progress_at, _last_progress_percent
    state = data.get("status")
    if state == "finished":
        set_status("🧩 Скачивание завершено. Обрабатываю видео…")
        return
    if state != "downloading":
        return

    total = data.get("total_bytes") or data.get("total_bytes_estimate")
    downloaded = data.get("downloaded_bytes") or 0
    if not total:
        now = time.monotonic()
        if now - _last_progress_at >= 5:
            set_status("⬇️ Скачиваю видео…")
            _last_progress_at = now
        return

    percent = max(0, min(100, int(downloaded * 100 / total)))
    now = time.monotonic()
    if percent < 100 and now - _last_progress_at < 3 and percent - _last_progress_percent < 5:
        return

    size_mb = downloaded / (1024 * 1024)
    total_mb = total / (1024 * 1024)
    eta = data.get("eta")
    eta_text = f" · осталось ~{max(1, int(eta))} сек." if eta is not None and eta > 0 else ""
    set_status(
        f"⬇️ Скачиваю видео…\n"
        f"{progress_bar(percent)} {percent}%\n"
        f"{size_mb:.1f} / {total_mb:.1f} МБ{eta_text}"
    )
    _last_progress_at = now
    _last_progress_percent = percent


def supported(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == item or host.endswith("." + item) for item in HOSTS)


def download(url: str, workdir: str):
    max_bytes = MAX_MB * 1024 * 1024
    cookie_path = None
    if COOKIES.strip():
        cookie_path = Path(workdir) / "cookies.txt"
        cookie_path.write_text(COOKIES)

    is_audio = MEDIA_TYPE == "audio"
    opts = {
        "outtmpl": f"{workdir}/%(id)s.%(ext)s",
        "format": "bestaudio/best" if is_audio else "bestvideo*+bestaudio/best",
        "js_runtimes": {"deno": {}},
        "merge_output_format": "mp4",
        "postprocessors": ([{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }] if is_audio else []),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "max_filesize": max_bytes,
        "progress_hooks": [progress_hook],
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
        downloads = info.get("requested_downloads") or []
        candidates = [Path(item["filepath"]) for item in downloads if item.get("filepath")]
        if info.get("_filename"):
            candidates.append(Path(info["_filename"]))
        files = list(Path(workdir).glob(f"{info.get('id', '*')}.*"))
        if is_audio:
            candidates = [item for item in files if item.suffix.lower() == ".mp3"] + candidates
        else:
            candidates += files
        path = next((item for item in candidates if item.is_file() and item.suffix not in (".part", ".ytdl")), None)
        if path is None:
            raise yt_dlp.utils.DownloadError("Не удалось найти скачанный видеофайл")
        if path.stat().st_size > max_bytes:
            raise TooBig(info.get("title", ""))
        return path, info


def send_media(path: Path, info: dict):
    caption = f"{(info.get('title') or '')[:180]}\n{URL}".strip()
    reply = f'{{"message_id": {REPLY_TO}, "allow_sending_without_reply": true}}'
    if MEDIA_TYPE == "audio":
        data = {
            "chat_id": CHAT_ID,
            "caption": caption,
            "title": (info.get("title") or "Audio")[:64],
            "performer": (info.get("artist") or info.get("uploader") or "")[:64],
            "reply_parameters": reply,
        }
        method, field, status = "sendAudio", "audio", "📤 MP3 готов. Отправляю в Telegram…"
    else:
        data = {
            "chat_id": CHAT_ID,
            "caption": caption,
            "supports_streaming": "true",
            "reply_parameters": reply,
        }
        for key in ("duration", "width", "height"):
            if info.get(key):
                data[key] = str(int(info[key]))
        method, field, status = "sendVideo", "video", "📤 Видео скачано. Отправляю в Telegram…"

    set_status(status)
    with open(path, "rb") as file:
        response = requests.post(f"{API}/{method}", data=data, files={field: file}, timeout=900)
    if not response.ok:
        raise RuntimeError(f"telegram {method} {response.status_code}: {response.text[:200]}")


def main() -> int:
    if not TOKEN:
        print("configuration error: GitHub Actions secret BOT_TOKEN is missing or empty")
        return 1
    if not supported(URL):
        set_status("Ссылка не поддерживается.")
        return 1

    workdir = tempfile.mkdtemp(prefix="dl_")
    try:
        set_status("🔎 Получаю информацию о видео…")
        path, info = download(URL, workdir)
        send_media(path, info)
        tg("deleteMessage", chat_id=CHAT_ID, message_id=STATUS_ID)
        return 0
    except TooBig:
        set_status(f"Не удалось уложиться в {MAX_MB} МБ даже в минимальном качестве.")
        return 1
    except yt_dlp.utils.DownloadError as exc:
        reason = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "")[:300]
        print("download error:", safe(reason))
        set_status(f"Не получилось скачать:\n{reason}")
        return 1
    except Exception as exc:
        print("unexpected error:", type(exc).__name__, safe(str(exc))[:300])
        set_status("Что-то пошло не так. Попробуй позже.")
        return 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
