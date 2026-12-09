
import os
import tempfile
import logging
import asyncio
import subprocess

from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import imageio_ffmpeg

from fastapi import FastAPI, Request, HTTPException
from telegram import Update
from telegram.ext import Application, MessageHandler, ContextTypes, filters

TOKEN = os.environ["BOT_TOKEN"]
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
RENDER_URL = os.environ["RENDER_EXTERNAL_URL"]

MAX_DOWNLOAD = 20 * 1024 * 1024

logging.basicConfig(level=logging.INFO)
app = FastAPI()

telegram_app = Application.builder().token(TOKEN).build()



WATERMARK_PATH = os.path.join(os.path.dirname(__file__), "Sticker.png")



WATERMARK_PATH = os.path.join(os.path.dirname(__file__), "Sticker.png")


def watermark_photo(source, destination):
    image = Image.open(source).convert("RGBA")
    logo = Image.open(WATERMARK_PATH).convert("RGBA")

    logo.thumbnail((
        int(image.width * 0.45),
        int(image.height * 0.35)
    ))

    x = (image.width - logo.width) // 2
    y = (image.height - logo.height) // 2

    image.alpha_composite(logo, (x, y))
    image.convert("RGB").save(destination, quality=92)


def watermark_video(source, destination):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

    command = [
        ffmpeg, "-y",
        "-i", source,
        "-loop", "1",
        "-i", WATERMARK_PATH,
        "-filter_complex",
        "[1:v][0:v]scale2ref="
        "w=main_w*0.45:h=main_h*0.35:"
        "force_original_aspect_ratio=decrease[logo][base];"
        "[base][logo]overlay=(W-w)/2:(H-h)/2:"
        "format=auto:shortest=1[out]",
        "-map", "[out]",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "26",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        "-shortest",
        destination
    ]

    subprocess.run(
        command,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=240
    )

async def process_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message

    if not message or not message.chat:
        return
        
    if message.from_user and message.from_user.is_bot:
        return
    
    if message.chat.type not in ("group", "supergroup"):
        return

    is_photo = bool(message.photo)
    is_video = bool(message.video)

    if not is_photo and not is_video:
        return

    media = message.photo[-1] if is_photo else message.video

    if media.file_size and media.file_size > MAX_DOWNLOAD:
        logging.warning("Fisier peste limita de 20 MB. Original pastrat.")
        return

    with tempfile.TemporaryDirectory() as temp_dir:
        original = str(Path(temp_dir) / "original")
        output = str(Path(temp_dir) / ("rezultat.jpg" if is_photo else "rezultat.mp4"))

        try:
            telegram_file = await context.bot.get_file(media.file_id)
            await telegram_file.download_to_drive(original)

            if is_photo:
                await asyncio.to_thread(
                    watermark_photo, original, output
                )

                with open(output, "rb") as photo:
                    await context.bot.send_photo(
                        chat_id=message.chat_id,
                        photo=photo,
                        caption=message.caption
                    )

            else:
                await asyncio.to_thread(
                    watermark_video, original, output
                )

                if os.path.getsize(output) > 50 * 1024 * 1024:
                    logging.warning("Rezultatul depaseste 50 MB. Original pastrat.")
                    return

                with open(output, "rb") as video:
                    await context.bot.send_video(
                        chat_id=message.chat_id,
                        video=video,
                        caption=message.caption,
                        supports_streaming=True
                    )

            # Originalul se sterge numai dupa publicarea reusita.
            await message.delete()

        except Exception:
            logging.exception("Eroare la procesarea materialului. Original pastrat.")


telegram_app.add_handler(
    MessageHandler(filters.PHOTO | filters.VIDEO, process_media)
)


@app.on_event("startup")
async def startup():
    await telegram_app.initialize()
    await telegram_app.start()

    await telegram_app.bot.set_webhook(
            info = await telegram_app.bot.get_webhook_info()
    logging.info("WEBHOOK URL: %s", info.url)
    logging.info("WEBHOOK PENDING: %s | LAST ERROR: %s", info.pending_update_count, info.last_error_message)
        url=f"{RENDER_URL}/telegram",
        secret_token=WEBHOOK_SECRET,
        allowed_updates=Update.ALL_TYPES
    )


@app.on_event("shutdown")
async def shutdown():
    await telegram_app.stop()
    await telegram_app.shutdown()


@app.get("/")
async def health():
    return {"status": "online"}



seen_updates = set()
updates_in_progress = set()


@app.post("/telegram")
async def telegram_webhook(request: Request):
    supplied_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token"
    )

    if supplied_secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403)

    data = await request.json()
    update_id = data.get("update_id")

    if update_id is None:
        return {"ok": True}

    if update_id in seen_updates or update_id in updates_in_progress:
        return {"ok": True}

    update = Update.de_json(data, telegram_app.bot)
    updates_in_progress.add(update_id)

    async def process_safely():
        try:
            await telegram_app.process_update(update)
        except Exception:
            logging.exception("Eroare la procesarea update-ului Telegram.")
        finally:
            updates_in_progress.discard(update_id)
            seen_updates.add(update_id)

            if len(seen_updates) > 10000:
                seen_updates.clear()

    asyncio.create_task(process_safely())

    return {"ok": True}



if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
