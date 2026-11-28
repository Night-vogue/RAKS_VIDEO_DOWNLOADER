import os
import json
import time
import uuid
import threading
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import yt_dlp

app = FastAPI(title="RAKS Video Downloader API")

# 1. Allow global access from any client/network
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DOWNLOAD_DIR = "downloads"
HISTORY_FILE = "history.json"
COOKIES_FILE = "cookies.txt"
FILE_TTL_SECONDS = 1800  # Auto-delete files older than 30 minutes
history_lock = threading.Lock()

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
app.mount("/downloads", StaticFiles(directory=DOWNLOAD_DIR), name="downloads")


class VideoRequest(BaseModel):
    url: str
    extract_audio: bool = False


def cleanup_old_files():
    """Deletes files older than FILE_TTL_SECONDS to prevent Render disk overflow."""
    now = time.time()
    removed_files = set()

    for fname in os.listdir(DOWNLOAD_DIR):
        fpath = os.path.join(DOWNLOAD_DIR, fname)
        if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > FILE_TTL_SECONDS:
            try:
                os.remove(fpath)
                removed_files.add(fname)
            except OSError:
                pass

    if removed_files:
        with history_lock:
            history_list = read_history()
            history_list = [item for item in history_list if item.get("filename") not in removed_files]
            write_history(history_list)


def read_history() -> list:
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if not content:
                return []
            return json.loads(content).get("collection", [])
    except Exception:
        return []


def write_history(collection: list):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump({"collection": collection}, f, indent=4)


def resolve_actual_filename(ydl: yt_dlp.YoutubeDL, info: dict, unique_id: str, extract_audio: bool, platform: str) -> str:
    """Finds the real file created in DOWNLOAD_DIR after yt-dlp / postprocessors finish."""
    base_prefix = f"{info.get('id', 'media')}_{unique_id}"

    if extract_audio and platform == "YouTube Song":
        mp3_name = f"{base_prefix}.mp3"
        if os.path.exists(os.path.join(DOWNLOAD_DIR, mp3_name)):
            return mp3_name

    prepared_path = ydl.prepare_filename(info)
    root, _ = os.path.splitext(prepared_path)
    mp4_candidate = f"{root}.mp4"
    if os.path.exists(mp4_candidate):
        return os.path.basename(mp4_candidate)

    if os.path.exists(prepared_path):
        return os.path.basename(prepared_path)

    for fname in os.listdir(DOWNLOAD_DIR):
        if fname.startswith(base_prefix) and not fname.endswith(".part"):
            return fname

    return f"{base_prefix}.mp4"


# 2. Health check route for Render & uptime monitors
@app.get("/")
def health_check():
    return {"status": "online", "service": "RAKS Video Downloader API"}


@app.get("/api/downloads")
def get_downloads():
    with history_lock:
        return {"collection": read_history()}


@app.post("/api/download")
def process_video(data: VideoRequest, background_tasks: BackgroundTasks):
    url = data.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL cannot be empty")

    supported_domains = [
        "tiktok.com", "vm.tiktok.com",
        "instagram.com", "ig.me",
        "facebook.com", "fb.watch",
        "youtube.com", "youtu.be",
        "t.me", "telegram.dog",
        "snapchat.com"
    ]
    lower_url = url.lower()
    if not any(domain in lower_url for domain in supported_domains):
        raise HTTPException(status_code=400, detail="Platform not supported yet!")

    try:
        platform = "Universal"
        if "tiktok.com" in lower_url:
            platform = "TikTok"
        elif "instagram.com" in lower_url or "ig.me" in lower_url:
            platform = "Instagram"
        elif "facebook.com" in lower_url or "fb.watch" in lower_url:
            platform = "Facebook"
        elif "youtube.com" in lower_url or "youtu.be" in lower_url:
            platform = "YouTube Song" if data.extract_audio else "YouTube"
        elif "t.me" in lower_url or "telegram.dog" in lower_url:
            platform = "Telegram"
        elif "snapchat.com" in lower_url:
            platform = "Snapchat"

        # 3. Unique prefix per request prevents multi-user file collisions
        unique_id = uuid.uuid4().hex[:8]
        ydl_opts = {
            "outtmpl": f"{DOWNLOAD_DIR}/%(id)s_{unique_id}.%(ext)s",
            "geo_bypass": True,
            "nocheckcertificate": True,
            "ignoreerrors": False,
            "no_warnings": True,
            "socket_timeout": 30,
            "restrictfilenames": True,
        }

        if os.path.exists(COOKIES_FILE):
            ydl_opts["cookiefile"] = COOKIES_FILE

        if data.extract_audio and ("youtube.com" in lower_url or "youtu.be" in lower_url):
            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        else:
            ydl_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
            ydl_opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = resolve_actual_filename(ydl, info, unique_id, data.extract_audio, platform)
            title = info.get("title", "Downloaded Media")

        with history_lock:
            history_list = read_history()
            history_entry = {"title": title, "platform": platform, "filename": filename}
            history_list.insert(0, history_entry)
            write_history(history_list)

        # Clean up expired files in the background
        background_tasks.add_task(cleanup_old_files)

        return {"status": "success", "filename": filename, "title": title}

    except Exception as e:
        print(f"Download Error: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/download/{filename}")
def delete_download(filename: str):
    # 4. Prevent path traversal attacks (e.g., "../../main.py")
    safe_filename = os.path.basename(filename)
    if safe_filename != filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    try:
        file_path = os.path.join(DOWNLOAD_DIR, safe_filename)
        if os.path.exists(file_path):
            os.remove(file_path)

        with history_lock:
            collection = read_history()
            collection = [item for item in collection if item.get("filename") != safe_filename]
            write_history(collection)

        return {"status": "deleted"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))