import asyncio
import logging
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("spotify-bot")

import subprocess
log.info(subprocess.run([sys.executable, "-m", "pip", "list"], capture_output=True, text=True).stdout)

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBHOOK_URL = os.environ["WEBHOOK_URL"].rstrip("/")
PORT = int(os.environ.get("PORT", 10000))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET")  # optional

# Your own Spotify app (free, developer.spotify.com). spotdl's built-in shared credentials
# get rate-limited quickly, especially from shared hosting IPs.
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET")
YT_COOKIE_FILE = os.environ.get("YT_COOKIE_FILE")  # optional Netscape cookies.txt (yt-dlp download step only)
PROXY = os.environ.get("PROXY")  # optional, e.g. http://user:pass@host:port, passed to spotdl --proxy
# Providers tried in order. Other spotdl providers: soundcloud, bandcamp, piped, slider-kz.
AUDIO_PROVIDERS = os.environ.get("AUDIO_PROVIDERS", "youtube-music youtube").split()

BITRATE = os.environ.get("BITRATE", "192k")
TIMEOUT_S = int(os.environ.get("DOWNLOAD_TIMEOUT", "180"))
MAX_BYTES = 50 * 1024 * 1024  # Bot API upload limit
MAX_CACHE = 2000

# Strict match: only single tracks, and we rebuild a clean URL from the 22-char ID.
# This also blocks option injection (a "URL" like "--output=/x open.spotify.com/").
TRACK_RE = re.compile(r"https://open\.spotify\.com/(?:intl-[a-z]{2,}/)?track/([A-Za-z0-9]{22})")

JOB_SLOTS = asyncio.Semaphore(2)   # spotdl + ffmpeg are CPU/RAM heavy on small instances
FILE_IDS: dict[str, str] = {}      # track_id -> Telegram file_id (instant re-send, no download)


async def run_spotdl(url: str, out_dir: str) -> tuple[int, str]:
    cmd = [
        sys.executable, "-m", "spotdl", "download", url,
        "--format", "mp3",
        "--bitrate", BITRATE,
        # explicit template: don't rely on how spotdl interprets a bare directory
        "--output", f"{out_dir}/{{artists}} - {{title}}.{{output-ext}}",
    ]
    if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
        cmd += ["--client-id", SPOTIFY_CLIENT_ID, "--client-secret", SPOTIFY_CLIENT_SECRET]
    if YT_COOKIE_FILE:
        cmd += ["--cookie-file", YT_COOKIE_FILE]
    if PROXY:
        cmd += ["--proxy", PROXY]
    cmd += ["--audio", *AUDIO_PROVIDERS]

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out.decode(errors="ignore")


def explain_failure(output: str) -> str:
    low = output.lower()
    if "blocked by youtube music" in low or "no usable results" in low or "lookuperror" in low:
        return ("No audio source found. The server's IP is probably being blocked by YouTube Music. "
                "This is a hosting-IP problem, not a bad link.")
    if "sign in to confirm" in low or "not a bot" in low:
        return "YouTube is blocking this server's IP (bot check). Try again later or configure cookies."
    if "429" in low or "rate limit" in low:
        return "Spotify rate-limited the request. Try again in a minute."
    if "ffmpeg" in low and ("not found" in low or "no such file" in low):
        return "ffmpeg is missing on the server."
    return "Download failed. Check the server logs."


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Send a Spotify track link (single tracks only).")


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return

    m = TRACK_RE.search(msg.text)
    if not m:
        if "open.spotify.com/" in msg.text:
            await msg.reply_text("Only single track links are supported (no albums or playlists).")
        return

    track_id = m.group(1)
    url = f"https://open.spotify.com/track/{track_id}"

    if track_id in FILE_IDS:  # cache hit: Telegram re-sends by file_id, no download or upload
        try:
            await msg.reply_audio(audio=FILE_IDS[track_id])
            return
        except Exception:
            FILE_IDS.pop(track_id, None)  # stale file_id, fall through to a fresh download

    status = await msg.reply_text("Queued…")
    async with JOB_SLOTS:
        await status.edit_text("Downloading…")
        with tempfile.TemporaryDirectory(prefix="spotdl_") as tmp:
            try:
                rc, output = await run_spotdl(url, tmp)
                files = sorted(Path(tmp).glob("*.mp3"))
                if rc != 0 or not files:
                    log.warning("spotdl rc=%s, tail:\n%s", rc, output[-1500:])
                    await status.edit_text(explain_failure(output))
                    return

                path = files[0]
                if path.stat().st_size > MAX_BYTES:
                    await status.edit_text("The MP3 is over Telegram's 50 MB bot upload limit.")
                    return

                await status.edit_text("Uploading…")
                with open(path, "rb") as f:
                    sent = await msg.reply_audio(
                        audio=f, filename=path.name, read_timeout=120, write_timeout=120
                    )
                if sent.audio:
                    if len(FILE_IDS) >= MAX_CACHE:
                        FILE_IDS.pop(next(iter(FILE_IDS)))
                    FILE_IDS[track_id] = sent.audio.file_id
                await status.delete()

            except asyncio.TimeoutError:
                await status.edit_text(f"Timed out after {TIMEOUT_S}s. Try again.")
            except Exception as e:
                log.exception("Unhandled error")
                await status.edit_text(f"Error: {e}")
            # TemporaryDirectory cleans up everything, including partial files and subdirs


def main():
    if not shutil.which("ffmpeg"):
        log.warning("ffmpeg not found on PATH, spotdl conversion will fail")

    # concurrent_updates: one slow download must not block every other chat
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))

    app.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=BOT_TOKEN,
        webhook_url=f"{WEBHOOK_URL}/{BOT_TOKEN}",
        secret_token=WEBHOOK_SECRET,
    )


if __name__ == "__main__":
    main()