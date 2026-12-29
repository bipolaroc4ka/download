"""Download a video with yt-dlp and send it to Telegram with live progress."""
import json
import os
import re
import shutil
import subprocess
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
COOKIES_URL = os.environ.get("COOKIES_URL", "").strip()
COOKIE_ACCESS_TOKEN = os.environ.get("COOKIE_ACCESS_TOKEN", "").strip()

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


def valid_cookie_file(value: str) -> bool:
    if len(value) <= 100 or len(value) >= 2_000_000:
        return False
    if "# Netscape HTTP Cookie File" not in value and "# HTTP Cookie File" not in value:
        return False
    for line in value.splitlines():
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        fields = line.split("\t")
        domain = fields[0].replace("#HttpOnly_", "")
        if len(fields) >= 7 and domain.lower().lstrip(".").endswith("youtube.com"):
            return True
    return False


def fetch_cookies() -> str:
    if not COOKIES_URL or not COOKIE_ACCESS_TOKEN:
        raise RuntimeError("COOKIE_ACCESS_TOKEN or COOKIES_URL is not configured")
    response = requests.get(COOKIES_URL, headers={"Authorization": f"Bearer {COOKIE_ACCESS_TOKEN}"}, timeout=30)
    if response.status_code != 200:
        raise RuntimeError(f"Cookie service returned HTTP {response.status_code}")
    cookies = response.text
    if not valid_cookie_file(cookies):
        raise RuntimeError("Cookie service returned an invalid cookies.txt")
    return cookies


def save_cookies(cookies: str) -> bool:
    if not valid_cookie_file(cookies):
        print("cookie update skipped: resulting cookie file failed validation")
        return False
    response = requests.post(
        COOKIES_URL,
        data=cookies.encode("utf-8"),
        headers={"Authorization": f"Bearer {COOKIE_ACCESS_TOKEN}", "Content-Type": "text/plain; charset=utf-8"},
        timeout=30,
    )
    if response.status_code != 200:
        print(f"cookie update failed: HTTP {response.status_code}")
        return False
    print("cookie jar updated in secure storage")
    return True


def compress_to_limit(path: Path, duration: float, workdir: str, source_height: int = 0) -> Path:
    """Re-encode an oversized video to fit Telegram's upload limit."""
    target_bytes = int(MAX_MB * 1024 * 1024 * 0.98)  # use most of the limit while keeping upload headroom
    if not duration or duration <= 0:
        raise TooBig("")

    output = Path(workdir) / f"{path.stem}_telegram.mp4"
    passlog = str(Path(workdir) / "ffmpeg_pass")
    audio_bitrate = 96_000
    last_size = path.stat().st_size
    total_bitrate = int(target_bytes * 8 / duration * 0.96)
    video_bitrate = max(120_000, total_bitrate - audio_bitrate)

    # Pick the highest useful resolution for the available bitrate. Higher
    # resolutions at low bitrates can look worse than a clean downscaled image.
    if video_bitrate >= 3_500_000:
        preferred_height = 1080
    elif video_bitrate >= 1_400_000:
        preferred_height = 720
    elif video_bitrate >= 650_000:
        preferred_height = 480
    else:
        preferred_height = 360

    source_height = int(source_height or 720)
    candidate_heights = [h for h in (1080, 720, 480, 360) if h <= source_height]
    heights = [h for h in candidate_heights if h <= preferred_height]
    if not heights:
        heights = candidate_heights[-1:] or [360]
    print(
        f"adaptive resolution: source_height={source_height}, "
        f"video_bitrate={video_bitrate / 1000:.0f} kbps, "
        f"preferred_height<={heights[0]}"
    )

    # If an encode is still too large, lower the bitrate and retry before
    # falling back to the next smaller resolution.
    for height in heights:
        for attempt in range(3):
            if output.exists():
                output.unlink()
            print(
                f"compression attempt: height<={height}, pass={attempt + 1}, "
                f"video_bitrate={video_bitrate / 1000:.0f} kbps"
            )
            common = [
                "ffmpeg", "-y", "-i", str(path),
                "-map", "0:v:0", "-map", "0:a?",
                "-vf", f"scale=-2:min({height}\\,ih)",
                "-c:v", "libx264", "-preset", "medium",
                "-pix_fmt", "yuv420p", "-tag:v", "avc1",
                "-b:v", str(video_bitrate), "-maxrate", str(video_bitrate),
                "-bufsize", str(video_bitrate * 2),
                "-c:a", "aac", "-b:a", str(audio_bitrate),
                "-movflags", "+faststart",
            ]
            pass_started = time.monotonic()
            first_pass = subprocess.run(
                common + ["-pass:v", "1", "-passlogfile", passlog, "-an", "-f", "mp4", "/dev/null"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            print(f"compression first pass completed in {time.monotonic() - pass_started:.1f}s")
            if first_pass.returncode != 0:
                print(f"video compression first pass failed (height={height}, bitrate={video_bitrate})")
                if first_pass.stderr:
                    print(safe(first_pass.stderr[-2500:]))
                break
            pass_started = time.monotonic()
            second_pass = subprocess.run(
                common + ["-pass:v", "2", "-passlogfile", passlog, str(output)],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            print(f"compression second pass completed in {time.monotonic() - pass_started:.1f}s")
            if second_pass.returncode != 0 or not output.is_file():
                print(f"video compression second pass failed (height={height}, bitrate={video_bitrate}, exit={second_pass.returncode})")
                if second_pass.stderr:
                    print(safe(second_pass.stderr[-3500:]))
                break

            last_size = output.stat().st_size
            if last_size <= target_bytes:
                print(f"video compressed to {last_size / (1024 * 1024):.1f} MB")
                return output

            # Recalculate a lower bitrate based on the actual encoded size.
            video_bitrate = max(100_000, int(video_bitrate * target_bytes / last_size * 0.90))

    raise TooBig("")



def probe_duration(path: Path) -> float:
    """Read media duration from the downloaded file when yt-dlp metadata is missing."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration:stream=duration", "-of", "json", str(path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if result.returncode != 0:
        print("duration probe failed:", safe(result.stderr[-800:]))
        return 0.0
    try:
        metadata = json.loads(result.stdout)
        durations = [metadata.get("format", {}).get("duration")]
        durations.extend(stream.get("duration") for stream in metadata.get("streams", []))
        valid = [float(value) for value in durations if value not in (None, "", "N/A") and float(value) > 0]
        return max(valid, default=0.0)
    except (ValueError, TypeError):
        print("duration probe returned invalid metadata")
        return 0.0


def normalize_video(path: Path, workdir: str) -> Path:
    """Prepare an iPhone-friendly MP4, avoiding video re-encoding when possible."""
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "format=format_name:stream=codec_type,codec_name,pix_fmt",
            "-of", "json", str(path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if probe.returncode == 0:
        try:
            metadata = json.loads(probe.stdout)
            streams = metadata.get("streams", [])
            video = next((s for s in streams if s.get("codec_type") == "video"), {})
            audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
            formats = set((metadata.get("format", {}).get("format_name") or "").split(","))
            video_copy_ok = video.get("codec_name") == "h264" and video.get("pix_fmt") == "yuv420p"
            audio_copy_ok = audio is None or audio.get("codec_name") == "aac"
            mp4_container = bool(formats.intersection({"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}))

            # Already compatible: do not spend CPU cycles encoding it again.
            if video_copy_ok and audio_copy_ok and mp4_container:
                print("video already iPhone-compatible; skipped normalization")
                return path

            # H.264/yuv420p can be copied without quality loss. Only convert audio
            # when needed, or remux when the source container is not MP4-compatible.
            if video_copy_ok:
                output = Path(workdir) / f"{path.stem}_iphone.mp4"
                command = [
                    "ffmpeg", "-y", "-i", str(path),
                    "-map", "0:v:0", "-map", "0:a:0?",
                    "-map_metadata", "0", "-map_chapters", "-1",
                    "-c:v", "copy",
                ]
                if audio_copy_ok:
                    command += ["-c:a", "copy"]
                else:
                    command += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
                command += ["-tag:v", "avc1", "-movflags", "+faststart", str(output)]
                result = subprocess.run(
                    command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                )
                if result.returncode == 0 and output.is_file() and output.stat().st_size > 0:
                    print(
                        "video remuxed for iPhone without video re-encoding: "
                        f"{output.stat().st_size / (1024 * 1024):.1f} MB"
                    )
                    return output
                print("lossless video remux failed; falling back to full conversion")
                if result.stderr:
                    print(safe(result.stderr[-1200:]))

        except (ValueError, TypeError, StopIteration) as exc:
            print("video compatibility probe could not be parsed:", type(exc).__name__)

    output = Path(workdir) / f"{path.stem}_iphone.mp4"
    command = [
        "ffmpeg", "-y", "-i", str(path),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-map_metadata", "0", "-map_chapters", "-1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-tag:v", "avc1",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-movflags", "+faststart",
        str(output),
    ]
    result = subprocess.run(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
        print("iPhone-compatible video conversion failed")
        if result.stderr:
            print(safe(result.stderr[-1200:]))
        raise yt_dlp.utils.DownloadError("Не удалось подготовить совместимое с iPhone видео")
    print(
        f"video normalized for iPhone: H.264/AAC, "
        f"{output.stat().st_size / (1024 * 1024):.1f} MB"
    )
    return output


def make_animation(path: Path, workdir: str) -> Path:
    """Prepare a silent H.264 MP4 that Telegram displays as a looping animation."""
    output = Path(workdir) / f"{path.stem}_animation.mp4"
    command = [
        "ffmpeg", "-y", "-i", str(path),
        "-map", "0:v:0", "-an",
        "-vf", "scale='min(720,iw)':-2",
        "-c:v", "libx264", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(output),
    ]
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0 or not output.is_file():
        print("animation conversion failed")
        raise yt_dlp.utils.DownloadError("Не удалось подготовить GIF-анимацию")
    return output


def download(url: str, workdir: str):
    max_bytes = MAX_MB * 1024 * 1024
    cookie_path = None
    original_cookies = None
    host = (urlparse(url).hostname or "").lower()
    is_youtube = host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")

    is_audio = MEDIA_TYPE == "audio"
    is_animation = MEDIA_TYPE == "animation"
    download_format = (
        "bestaudio/best" if is_audio
        else "bestvideo[acodec=none]/bestvideo/best" if is_animation
        else "bestvideo*+bestaudio/best"
    )
    opts = {
        "outtmpl": f"{workdir}/%(id)s.%(ext)s",
        "format": download_format,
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
        # Download first, then re-encode locally if the result exceeds Telegram's limit.
        "progress_hooks": [progress_hook],
        "match_filter": yt_dlp.utils.match_filter_func(f"!is_live & duration <=? {MAX_MIN * 60}"),
    }
    try:
        download_started = time.monotonic()
        try:
            # YouTube: try without cookies first; most public and unlisted videos
            # do not need authentication and may work better without a cookie jar.
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            print(f"download stage completed in {time.monotonic() - download_started:.1f}s (without cookies)")
        except yt_dlp.utils.DownloadError as first_error:
            if not is_youtube:
                raise
            print("YouTube download without cookies failed; trying once with cookies")
            try:
                original_cookies = fetch_cookies()
                cookie_path = Path(workdir) / "cookies.txt"
                cookie_path.write_text(original_cookies, encoding="utf-8")
                retry_opts = dict(opts)
                retry_opts["cookiefile"] = str(cookie_path)
                with yt_dlp.YoutubeDL(retry_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                print(f"download stage completed in {time.monotonic() - download_started:.1f}s (with cookies)")
            except Exception as cookie_retry_error:
                print("YouTube retry with cookies failed:", safe(str(cookie_retry_error))[:300])
                raise first_error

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
        media_duration = float(info.get("duration") or 0)
        if media_duration <= 0:
            media_duration = probe_duration(path)
            if media_duration > 0:
                info["duration"] = media_duration
                print(f"duration recovered from media file: {media_duration:.1f}s")
            else:
                print("media duration unavailable from both yt-dlp and ffprobe")
        processing_started = time.monotonic()
        source_size_mb = path.stat().st_size / (1024 * 1024)
        print(f"source file ready: {source_size_mb:.1f} MB")
        print(
            "source media: "
            f"{int(info.get('width') or 0)}x{int(info.get('height') or 0)}, "
            f"{float(info.get('duration') or 0):.1f}s, "
            f"format={info.get('format_id') or 'unknown'}"
        )
        if is_animation:
            path = make_animation(path, workdir)
        elif not is_audio:
            # Oversized originals can be encoded directly to the final Telegram/iPhone
            # format. Avoid a full intermediate normalization pass followed by another
            # full compression pass.
            if path.stat().st_size > max_bytes:
                path = compress_to_limit(path, media_duration, workdir, int(info.get('height') or 0))
            else:
                path = normalize_video(path, workdir)
        if path.stat().st_size > max_bytes:
            if is_audio:
                raise TooBig(info.get("title", ""))
            path = compress_to_limit(path, media_duration, workdir, int(info.get('height') or 0))
        print(
            f"media processing completed in {time.monotonic() - processing_started:.1f}s; "
            f"final file: {path.stat().st_size / (1024 * 1024):.1f} MB"
        )
    finally:
        if cookie_path and original_cookies is not None and cookie_path.exists():
            try:
                updated_cookies = cookie_path.read_text(encoding="utf-8")
                if updated_cookies != original_cookies:
                    save_cookies(updated_cookies)
            except (OSError, UnicodeError) as exc:
                print("cookie update skipped:", type(exc).__name__)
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
    elif MEDIA_TYPE == "animation":
        data = {
            "chat_id": CHAT_ID,
            "caption": caption,
            "reply_parameters": reply,
        }
        for key in ("duration", "width", "height"):
            if info.get(key):
                data[key] = str(int(info[key]))
        method, field, status = "sendAnimation", "animation", "📤 GIF-анимация готова. Отправляю в Telegram…"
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
    upload_started = time.monotonic()
    with open(path, "rb") as file:
        response = requests.post(f"{API}/{method}", data=data, files={field: file}, timeout=900)
    if not response.ok:
        raise RuntimeError(f"telegram {method} {response.status_code}: {response.text[:200]}")
    upload_seconds = time.monotonic() - upload_started
    upload_mb = path.stat().st_size / (1024 * 1024)
    print(
        f"telegram upload completed in {upload_seconds:.1f}s "
        f"({upload_mb:.1f} MB, {upload_mb / max(upload_seconds, 0.001):.2f} MB/s)"
    )


def main() -> int:
    if not TOKEN:
        print("configuration error: GitHub Actions secret BOT_TOKEN is missing or empty")
        return 1
    if not supported(URL):
        set_status("Ссылка не поддерживается.")
        return 1

    workdir = tempfile.mkdtemp(prefix="dl_")
    run_started = time.monotonic()
    try:
        set_status("🔎 Получаю информацию о видео…")
        path, info = download(URL, workdir)
        send_media(path, info)
        print(f"total job runtime: {time.monotonic() - run_started:.1f}s")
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
