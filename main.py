
import os
import asyncio
import logging
import tempfile
import subprocess

from pathlib import Path
from contextlib import asynccontextmanager

from PIL import Image
import imageio_ffmpeg

from fastapi import FastAPI, Request, HTTPException
from telegram import Update
from telegram.ext import Application, MessageHandler, ContextTypes, filters

# CONFIGURARE
TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip()
ARCHIVE_CHAT_ID = int(os.getenv("ARCHIVE_CHAT_ID", "0"))
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0"))

BASE_DIR = Path(__file__).resolve().parent
WATERMARK_PATH = BASE_DIR / "Sticker.png"

MAX_DOWNLOAD = 20 * 1024 * 1024
MAX_UPLOAD = 50 * 1024 * 1024

logging.basicConfig(level=logging.INFO)

# Ascundem URL-urile care pot conține tokenul botului.
logging.getLogger("httpx").setLevel(logging.WARNING)

telegram_app = None

seen_updates = set()
background_tasks = set()


def watermark_photo(source, destination):
    image = Image.open(source).convert("RGBA")
    logo = Image.open(WATERMARK_PATH).convert("RGBA")
    logo.putalpha(logo.getchannel("A").point(lambda p: int(p * 0.50)))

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
        "-i", str(source),
        "-loop", "1",
        "-i", str(WATERMARK_PATH),
        "-filter_complex",
        "[0:v]scale=w='min(1920,iw)':h='min(1080,ih)':"
        "force_original_aspect_ratio=decrease:"
        "force_divisible_by=2[video];"
        "[1:v]format=rgba,colorchannelmixer=aa=0.25[logo0];"
        "[logo0][video]scale2ref="
        "w=main_w*0.45:h=main_h*0.35:"
        "force_original_aspect_ratio=decrease[logo][base];"
        "[base][logo]overlay=(W-w)/2:(H-h)/2:"
        "format=auto:shortest=1[out]",
        "-map", "[out]",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-profile:v", "high",
        "-preset", "ultrafast",
        "-crf", "26",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        "-shortest",
        str(destination)
    ]

    subprocess.run(
        command,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=600
    )


async def process_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message

    if not message or not message.chat:
        return

    if message.chat.type not in ("group", "supergroup"):
        return

    # Nu procesăm mesajele trimise de boți.
    if message.from_user and message.from_user.is_bot and not message.sender_chat:
        return

    is_photo = bool(message.photo)
    is_video = bool(message.video)

    if not is_photo and not is_video:
        return

    media = message.photo[-1] if is_photo else message.video

    if ARCHIVE_CHAT_ID:
        try:
            if message.sender_chat:
                sender_name = message.sender_chat.title
                sender_username = message.sender_chat.username
                sender_id = message.sender_chat.id
            elif message.from_user:
                sender_name = message.from_user.full_name
                sender_username = message.from_user.username
                sender_id = message.from_user.id
            else:
                sender_name = "Necunoscut"
                sender_username = None
                sender_id = "Necunoscut"

            username = (
                f"@{sender_username}"
                if sender_username else "Indisponibil"
            )

            archive_message = await context.bot.copy_message(
                chat_id=ARCHIVE_CHAT_ID,
                from_chat_id=message.chat_id,
                message_id=message.message_id
            )

            await context.bot.send_message(
                chat_id=ARCHIVE_CHAT_ID,
                reply_to_message_id=archive_message.message_id,
                text=(
                    "📁 INFORMATII POSTARE ORIGINALA\n\n"
                    f"👤 Expeditor: {sender_name}\n"
                    f"🔹 Username: {username}\n"
                    f"🆔 ID: {sender_id}\n"
                    f"📅 Data: {message.date.strftime('%d.%m.%Y %H:%M UTC')}\n"
                    f"📍 Grup: {message.chat.title}"
                )
            )

            logging.info("Original salvat in arhiva.")
        except Exception:
            logging.exception("Eroare la arhivarea originalului.")
            return


    if media.file_size and media.file_size > MAX_DOWNLOAD:
        size_mb = media.file_size / (1024 * 1024)

        if ADMIN_CHAT_ID:
            try:
                await context.bot.send_message(
                    chat_id=ADMIN_CHAT_ID,
                    text=(
                        "⚠️ MATERIAL FARA LOGO\n\n"
                        f"Grup: {message.chat.title}\n"
                        f"Dimensiune: {size_mb:.1f} MB\n"
                        "❌ Fisierul depaseste limita de 20 MB.\n"
                        "📁 Verifica arhiva privata.\n\n"
                        f"Postare: https://t.me/c/{str(message.chat_id)[4:]}/{message.message_id}"
                    )
                )
            except Exception:
                logging.exception("Eroare la trimiterea notificarii.")

        logging.warning("Fisier peste 20 MB. Originalul ramane in grup.")
        return

    if not WATERMARK_PATH.exists():
        logging.error("Nu găsesc Sticker.png!")
        return

    with tempfile.TemporaryDirectory() as temp_dir:
        original = Path(temp_dir) / (
            "original.jpg" if is_photo else "original.mp4"
        )

        output = Path(temp_dir) / (
            "rezultat.jpg" if is_photo else "rezultat.mp4"
        )

        
        from telegram.error import BadRequest, NetworkError

        original_deleted = False
        sending = False

        try:
            telegram_file = await context.bot.get_file(media.file_id)
            await telegram_file.download_to_drive(str(original))

            await message.delete()
            original_deleted = True
            logging.info("Original sters din grup dupa arhivare.")

            if is_photo:
                await asyncio.to_thread(
                    watermark_photo, original, output
                )

                with open(output, "rb") as photo:
                    sending = True
                    await context.bot.send_photo(
                        chat_id=message.chat_id,
                        photo=photo,
                        caption=message.caption,
                        caption_entities=message.caption_entities,
                        write_timeout=120
                    )

            else:
                await asyncio.to_thread(
                    watermark_video, original, output
                )

                if output.stat().st_size > MAX_UPLOAD:
                    raise RuntimeError(
                        "Videoclipul rezultat depaseste 50 MB."
                    )

                with open(output, "rb") as video:
                    sending = True
                    await context.bot.send_video(
                        chat_id=message.chat_id,
                        video=video,
                        caption=message.caption,
                        caption_entities=message.caption_entities,
                        supports_streaming=True,
                        write_timeout=120
                    )

        except Exception as e:
            logging.exception("Eroare la procesarea materialului.")

            status = "Stergerea originalului nu a fost confirmata."

            if original_deleted:
                status = "Originalul este disponibil in arhiva."

                uncertain = (
                    sending
                    and isinstance(e, NetworkError)
                    and not isinstance(e, BadRequest)
                )

                if uncertain:
                    status = (
                        "Publicare neconfirmata. Verifica grupul "
                        "si arhiva pentru a evita duplicatele."
                    )
                else:
                    try:
                        if is_photo:
                            await context.bot.send_photo(
                                chat_id=message.chat_id,
                                photo=media.file_id,
                                caption=message.caption,
                                caption_entities=message.caption_entities
                            )
                        else:
                            await context.bot.send_video(
                                chat_id=message.chat_id,
                                video=media.file_id,
                                caption=message.caption,
                                caption_entities=message.caption_entities
                            )

                        status = "Originalul a fost republicat fara logo."
                        logging.info(status)

                    except Exception:
                        logging.exception(
                            "Republicarea originalului a esuat."
                        )
                        status = "Republicare esuata. Verifica arhiva."

            if ADMIN_CHAT_ID:
                try:
                    await context.bot.send_message(
                        chat_id=ADMIN_CHAT_ID,
                        text=(
                            "⚠️ EROARE WATERMARK\n\n"
                            f"Grup: {message.chat.title}\n"
                            f"Mesaj ID: {message.message_id}\n"
                            f"Eroare: {type(e).__name__}\n\n"
                            f"{status}"
                        )
                    )
                except Exception:
                    logging.exception("Notificarea adminului a esuat.")

            return

        logging.info("Material procesat si publicat cu succes.")



async def process_safely(update):
    try:
        await telegram_app.process_update(update)
    except Exception:
        logging.exception("Eroare la procesarea actualizării Telegram.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global telegram_app

    if not TOKEN:
        raise RuntimeError("Lipsește variabila BOT_TOKEN.")

    if not WEBHOOK_SECRET:
        raise RuntimeError("Lipsește variabila WEBHOOK_SECRET.")

    if not RENDER_URL:
        raise RuntimeError("Lipsește adresa RENDER_EXTERNAL_URL.")

    if not WATERMARK_PATH.exists():
        raise RuntimeError("Fișierul Sticker.png nu există.")

    telegram_app = Application.builder().token(TOKEN).build()

    telegram_app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.VIDEO,
            process_media
        )
    )

    await telegram_app.initialize()
    await telegram_app.start()

    await telegram_app.bot.set_webhook(
        url=f"{RENDER_URL}/telegram",
        secret_token=WEBHOOK_SECRET,
        allowed_updates=["message"]
    )

    info = await telegram_app.bot.get_webhook_info()

    logging.info("WEBHOOK CONFIGURAT")
    logging.info("WEBHOOK PENDING: %s", info.pending_update_count)
    logging.info("WEBHOOK LAST ERROR: %s", info.last_error_message)

    yield

    await telegram_app.stop()
    await telegram_app.shutdown()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def health():
    return {"status": "online"}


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

    if update_id in seen_updates:
        return {"ok": True}

    seen_updates.add(update_id)

    if len(seen_updates) > 10000:
        seen_updates.clear()
        seen_updates.add(update_id)

    update = Update.de_json(data, telegram_app.bot)

    task = asyncio.create_task(process_safely(update))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)

    return {"ok": True}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
