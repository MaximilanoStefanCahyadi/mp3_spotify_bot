import glob
import os
import asyncio
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBHOOK_URL = os.environ["WEBHOOK_URL"]
PORT = int(os.environ.get("PORT", 10000))

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Send a Spotify track link to download.")

async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    stdout, stderr = await proc.communicate()
    print("SPOTDL RC:", proc.returncode)
    print("SPOTDL STDOUT:", stdout.decode(errors="ignore"))
    print("SPOTDL STDERR:", stderr.decode(errors="ignore"))
    url = update.message.text.strip()
    if "open.spotify.com/" not in url:
        return

    status = await update.message.reply_text("Downloading...")
    out_dir = f"/tmp/{update.update_id}"
    os.makedirs(out_dir, exist_ok=True)

    try:
        proc = await asyncio.create_subprocess_exec(
            "spotdl", "download", url, "--output", out_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()

        files = glob.glob(f"{out_dir}/*.mp3")
        if not files:
            await status.edit_text("No audio file produced (check logs or track availability).")
            return

        for file_path in files:
            with open(file_path, "rb") as audio:
                await update.message.reply_audio(audio=audio)
        await status.delete()
    finally:
        for f in glob.glob(f"{out_dir}/*"):
            os.remove(f)
        if os.path.exists(out_dir):
            os.rmdir(out_dir)

def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))

    app.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=BOT_TOKEN,
        webhook_url=f"{WEBHOOK_URL}/{BOT_TOKEN}",
    )

if __name__ == "__main__":
    main()