"""Owner-only Telegram bot that downloads YouTube videos you have the right to save."""
import asyncio
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import yt_dlp
from telethon import Button, TelegramClient, events

BASE = Path(__file__).resolve().parent
LIMIT = 2000 * 1024 * 1024  # Telegram upload limit for bots
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
log = logging.getLogger("ytbot")


def load_env():
    path = BASE / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def youtube_url(text):
    for url in re.findall(r"https?://\S+", text):
        if (urlsplit(url).hostname or "").lower() in HOSTS:
            return url
    return None


def get_info(url):
    with yt_dlp.YoutubeDL({"noplaylist": True, "quiet": True}) as ydl:
        return ydl.extract_info(url, download=False)


def stream_size(fmt, duration):
    """Bytes for one stream: exact if YouTube says, else estimated. None if unknown."""
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if not size and fmt.get("tbr") and duration:
        size = fmt["tbr"] * 1000 / 8 * duration
    return int(size) if size else None


def estimate_size(info, code):
    """Approximate final file size for a button code such as mp4:720 or mp3:0."""
    kind, height = code.split(":")
    duration = info.get("duration")
    if kind == "wav":  # uncompressed 16-bit stereo, 48 kHz
        return int(duration * 192000) if duration else None
    if kind == "mp3":  # best variable bitrate, about 245 kbps
        return int(duration * 245000 / 8) if duration else None
    # yt-dlp lists formats from worst to best, so the last match is the best one
    formats = info.get("formats", [])
    has_video = lambda f: f.get("vcodec") not in (None, "none")
    audio = [f for f in formats
             if not has_video(f) and f.get("acodec") not in (None, "none")]

    def prefer(items, test):
        return [f for f in items if test(f)] or items

    if height == "0":
        if kind == "m4a":
            audio = prefer(audio, lambda f: f.get("ext") == "m4a")
        else:
            audio = prefer(audio, lambda f: f.get("acodec") == "opus")
        return stream_size(audio[-1], duration) if audio else None

    video = [f for f in formats if has_video(f) and f.get("height") == int(height)]
    if kind == "webm":
        video = [f for f in video if f.get("ext") == "webm"]
        audio = [f for f in audio if f.get("ext") == "webm"]
    elif kind == "mp4":
        video = prefer(video, lambda f: str(f.get("vcodec")).startswith(("avc", "h264")))
        audio = prefer(audio, lambda f: f.get("ext") == "m4a")
    if not video:
        return None
    separate = [f for f in video if f.get("acodec") in (None, "none")]
    if separate and audio:
        sizes = [stream_size(separate[-1], duration), stream_size(audio[-1], duration)]
        return sum(sizes) if all(sizes) else None
    return stream_size(video[-1], duration)


def size_text(size):
    if not size:
        return "size unknown"
    if size >= 1024 ** 3:
        text = f"~{size / 1024 ** 3:.2f} GB"
    else:
        text = f"~{size / 1024 ** 2:.1f} MB"
    return text + (" ⚠️" if size > LIMIT else "")


def choices(info):
    """Map button code -> label, based on what this video really offers."""
    video = [f for f in info.get("formats", [])
             if f.get("vcodec") not in (None, "none") and f.get("height")
             and f.get("ext") in ("mp4", "webm")]
    result = {}
    for height in sorted({f["height"] for f in video}, reverse=True):
        result[f"mp4:{height}"] = f"{height}p MP4"
        result[f"mkv:{height}"] = f"{height}p MKV"
        if any(f["height"] == height and f["ext"] == "webm" for f in video):
            result[f"webm:{height}"] = f"{height}p WEBM"
    for audio in ("mp3", "m4a", "opus", "wav"):
        result[f"{audio}:0"] = f"Audio {audio.upper()}"
    return result


def options(choice, folder):
    kind, height = choice.split(":")
    opts = {"noplaylist": True, "quiet": True, "max_filesize": LIMIT,
            "outtmpl": str(Path(folder) / "%(title).80B [%(id)s].%(ext)s")}
    if height == "0":
        # take the matching source stream when there is one, to avoid re-encoding
        preferred = {"m4a": "ba[ext=m4a]/", "opus": "ba[acodec=opus]/"}.get(kind, "")
        opts["format"] = preferred + "ba/b"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": kind,
                                   "preferredquality": "0"}]
        return opts
    video = f"bv*[height={height}]"
    if kind == "webm":
        opts["format"] = f"{video}[ext=webm]+ba[ext=webm]/b[height={height}][ext=webm]"
    else:
        opts["format"] = f"{video}+ba/b[height={height}]"
        opts["merge_output_format"] = kind
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": kind}]
    if kind == "mp4":
        opts["format_sort"] = ["vcodec:h264", "acodec:m4a"]  # plays on most devices
    return opts


def download(url, choice, folder):
    with yt_dlp.YoutubeDL(options(choice, folder)) as ydl:
        ydl.download([url])
    files = [p for p in Path(folder).iterdir()
             if p.is_file() and p.suffix == "." + choice.split(":")[0]]
    if not files:
        raise RuntimeError("No file was produced. It may be over 2 GB.")
    path = max(files, key=lambda p: p.stat().st_size)
    if path.stat().st_size > LIMIT:
        raise RuntimeError("File is over the 2 GB limit. Choose a lower quality.")
    return path


class Bot:
    def __init__(self, client, owner):
        self.client, self.owner = client, owner
        self.pending = {}  # key -> (url, choices)
        self.lock = asyncio.Lock()

    async def message(self, event):
        if not event.is_private:
            return
        if not self.owner:
            await event.reply(f"Your ID is {event.sender_id}. Set OWNER_ID and restart.")
            return
        if event.sender_id != self.owner:
            return
        url = youtube_url(event.raw_text)
        if not url:
            await event.reply("Send a link to a YouTube video you have the right to download.")
            return
        status = await event.reply("Reading available formats...")
        try:
            info = await asyncio.to_thread(get_info, url)
            if info.get("is_live"):
                raise RuntimeError("Live streams are not supported.")
            if info.get("_type") == "playlist":
                raise RuntimeError("Send a single video link, not a playlist.")
        except Exception as e:
            await status.edit(f"Failed: {str(e)[:500]}")
            return
        key, available = secrets.token_hex(4), choices(info)
        self.pending[key] = (url, available)
        buttons = [Button.inline(f"{label} • {size_text(estimate_size(info, code))}",
                                 f"{key}|{code}".encode())
                   for code, label in list(available.items())[:90]]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        title = info.get("title", "Choose a format")
        await status.edit(f"{title}\n\nSizes are estimates. ⚠️ = over the 2 GB limit.",
                          buttons=rows)

    async def button(self, event):
        if event.sender_id != self.owner:
            return
        key, _, code = event.data.decode().partition("|")
        url, available = self.pending.get(key, (None, {}))
        if code not in available:
            await event.answer("This menu expired. Send the link again.", alert=True)
            return
        if self.lock.locked():
            await event.answer("Busy with another download.", alert=True)
            return
        async with self.lock:
            await event.answer()
            status = await event.respond(f"Downloading {available[code]}...")
            try:
                with tempfile.TemporaryDirectory() as folder:  # deleted after upload
                    path = await asyncio.to_thread(download, url, code, folder)
                    await status.edit("Uploading to Telegram...")
                    await self.client.send_file(
                        event.chat_id, str(path), caption=path.stem,
                        supports_streaming=path.suffix == ".mp4",
                        force_document=path.suffix in (".mkv", ".webm", ".wav"))
                await status.edit("Done.")
            except Exception as e:
                log.error("Job failed: %s", e)
                await status.edit(f"Failed: {str(e)[:500]}")


async def main():
    load_env()
    missing = [k for k in ("API_ID", "API_HASH", "BOT_TOKEN") if not os.environ.get(k)]
    if missing:
        sys.exit("Missing settings in .env: " + ", ".join(missing))
    for tool in ("ffmpeg", "deno"):
        if not shutil.which(tool):
            sys.exit(f"{tool} was not found. Install it and reopen VS Code.")
    client = TelegramClient(str(BASE / "ytbot"), int(os.environ["API_ID"]), os.environ["API_HASH"])
    client.parse_mode = None
    bot = Bot(client, int(os.environ.get("OWNER_ID") or 0))
    client.add_event_handler(bot.message, events.NewMessage(incoming=True))
    client.add_event_handler(bot.button, events.CallbackQuery())
    await client.start(bot_token=os.environ["BOT_TOKEN"])
    log.info("Bot is running")
    await client.run_until_disconnected()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())