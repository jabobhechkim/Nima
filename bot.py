import asyncio
import json
import logging
import math
import os
import re
import subprocess
import time
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import FSInputFile, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from pytubefix import YouTube as PyTube
from yt_dlp import YoutubeDL

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

TOKEN            = os.getenv("BOT_TOKEN", "")
CHANNEL_USERNAME = "@dls26akks"
HEALTH_PORT      = int(os.getenv("PORT", 8000))

BASE_DIR     = Path(__file__).parent
DL_DIR       = BASE_DIR / "downloads"
HIST_FILE    = BASE_DIR / "history.json"
FILEID_FILE  = BASE_DIR / "fileid_cache.json"
COOKIES_FILE = BASE_DIR / "cookies.txt"
DL_DIR.mkdir(exist_ok=True)

MAX_HISTORY      = 10
PAGE_SIZE        = 10
SEARCH_COUNT     = 10
SEARCH_CACHE_TTL = 600
TG_CHUNK_SIZE    = 45 * 1024 * 1024

_YT_URL_RE = re.compile(
    r"(?:youtube\.com/watch\?.*v=|youtu\.be/)([\w-]{11})", re.IGNORECASE
)
URL_RE = re.compile(
    r"https?://(?:www\.)?(?:youtube\.com|youtu\.be|instagram\.com|tiktok\.com|"
    r"t\.me|facebook\.com|fb\.watch|twitter\.com|x\.com|vimeo\.com|"
    r"ok\.ru|vk\.com|dailymotion\.com|soundcloud\.com)[^\s]*",
    re.IGNORECASE,
)
_YT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

search_cache:  dict = {}
video_info:    dict = {}
fileid_cache:  dict = {}
_prefetch_bg:  dict = {}
_dl_locks:     dict = {}
_active_dl:    set  = set()
link_info:     dict = {}
_url_store:    dict = {}

def _load_fileid():
    global fileid_cache
    fileid_cache = _load_json(FILEID_FILE, {})

def _load_json(path, default):
    try:
        if path.exists():
            return json.loads(path.read_text())
    except Exception:
        pass
    return default

def _save_json(path, data):
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    except Exception as e:
        logger.warning("JSON saqlanmadi: %s", e)

def _load_history():
    return _load_json(HIST_FILE, {})

def _add_history(user_id, title, vid):
    h   = _load_history()
    uid = str(user_id)
    entries = [e for e in h.get(uid, []) if e.get("video_id") != vid]
    entries.insert(0, {"title": title, "video_id": vid, "ts": int(time.time())})
    h[uid] = entries[:MAX_HISTORY]
    _save_json(HIST_FILE, h)

def dur_str(sec):
    if not sec:
        return "?"
    h, r = divmod(int(sec), 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

def size_str(nb: int) -> str:
    if nb < 1 << 20:
        return f"{nb/1024:.1f} KB"
    if nb < 1 << 30:
        return f"{nb/1024/1024:.1f} MB"
    return f"{nb/1024/1024/1024:.2f} GB"

def _has_cookies() -> bool:
    return COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0

def _base_ydl_opts() -> dict:
    opts: dict = dict(
        quiet=True, no_warnings=True, noplaylist=True,
        nocheckcertificate=True, retries=3, http_headers=_YT_HEADERS,
    )
    if _has_cookies():
        opts["cookiefile"] = str(COOKIES_FILE)
    return opts

def _is_yt_url(url: str) -> bool:
    return bool(re.search(r"(youtube\.com|youtu\.be)", url, re.I))

def _yt_vid_from_url(url: str) -> str | None:
    m = _YT_URL_RE.search(url)
    return m.group(1) if m else None

def _get_lock(key: str) -> asyncio.Lock:
    if key not in _dl_locks:
        _dl_locks[key] = asyncio.Lock()
    return _dl_locks[key]

async def _in_exec(func, *args):
    return await asyncio.get_event_loop().run_in_executor(None, func, *args)

async def check_sub(bot: Bot, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(CHANNEL_USERNAME, user_id)
        return m.status not in ("left", "kicked", "banned")
    except Exception:
        return True

def sub_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="📢 Obuna bo'lish",
              url=f"https://t.me/{CHANNEL_USERNAME.lstrip('@')}")
    kb.button(text="✅ Tekshirish", callback_data="check_sub")
    kb.adjust(1)
    return kb.as_markup()

def _m4a_to_mp3(m4a: Path) -> Path:
    mp3 = m4a.with_suffix(".mp3")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(m4a),
             "-codec:a", "libmp3lame", "-q:a", "2", str(mp3)],
            check=True, capture_output=True, timeout=180,
        )
        m4a.unlink(missing_ok=True)
        return mp3
    except Exception as e:
        logger.warning("m4a→mp3 xato: %s", e)
        return m4a

def _yt_audio_sync(video_id: str, out_name: str) -> Path:
    yt  = PyTube(f"https://www.youtube.com/watch?v={video_id}")
    stm = yt.streams.get_audio_only()
    if not stm:
        raise FileNotFoundError(f"Audio stream topilmadi: {video_id}")
    fname = f"{out_name}.m4a"
    dl    = stm.download(output_path=str(DL_DIR), filename=fname)
    p     = Path(dl) if dl else DL_DIR / fname
    if not p.exists():
        raise FileNotFoundError(f"Fayl yuklanmadi: {p}")
    return _m4a_to_mp3(p)

def _yt_video_sync(video_id: str, out_name: str, quality: str = "720") -> Path:
    yt  = PyTube(f"https://www.youtube.com/watch?v={video_id}")
    res = f"{quality}p"
    vstream = (
        yt.streams.filter(adaptive=True, file_extension="mp4", only_video=True)
          .filter(res=res).first()
        or yt.streams.filter(adaptive=True, file_extension="mp4", only_video=True)
             .order_by("resolution").last()
    )
    astream = yt.streams.get_audio_only()
    if vstream and astream:
        vp = DL_DIR / f"{out_name}_v.mp4"
        ap = DL_DIR / f"{out_name}_a.m4a"
        vstream.download(output_path=str(DL_DIR), filename=vp.name)
        astream.download(output_path=str(DL_DIR), filename=ap.name)
        outp = DL_DIR / f"{out_name}.mp4"
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(vp), "-i", str(ap),
                 "-c:v", "copy", "-c:a", "aac", "-strict", "experimental",
                 str(outp)],
                check=True, capture_output=True, timeout=600,
            )
            vp.unlink(missing_ok=True)
            ap.unlink(missing_ok=True)
            return outp
        except Exception as e:
            logger.warning("ffmpeg merge xato: %s", e)
            vp.unlink(missing_ok=True)
            ap.unlink(missing_ok=True)
    prog = (
        yt.streams.filter(progressive=True, file_extension="mp4")
          .order_by("resolution").last()
    )
    if prog:
        dl = prog.download(output_path=str(DL_DIR), filename=f"{out_name}.mp4")
        return Path(dl)
    raise FileNotFoundError(f"Video stream topilmadi: {video_id}")

def _search_sync(query: str, count: int):
    opts = {
        **_base_ydl_opts(),
        "socket_timeout": 25,
        "extract_flat": "in_playlist",
        "default_search": f"ytsearch{count}",
    }
    results = []
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False) or {}
        for e in (info.get("entries") or []):
            if not e:
                continue
            vid = e.get("id", "")
            if len(vid) != 11:
                continue
            results.append({
                "id":       vid,
                "title":    (e.get("title") or "Nomsiz")[:80],
                "duration": int(e.get("duration") or 0),
            })
    return results

async def yt_search(query: str):
    now    = time.time()
    cached = search_cache.get(query)
    if cached and now - cached["ts"] < SEARCH_CACHE_TTL:
        return cached["results"]
    results = await _in_exec(_search_sync, query, SEARCH_COUNT)
    search_cache[query] = {"ts": now, "results": results}
    for r in results:
        video_info[r["id"]] = {"title": r["title"], "duration": r["duration"]}
    return results

def _ydl_audio_sync(url: str, uid: str) -> Path:
    out  = str(DL_DIR / uid)
    opts = {
        **_base_ydl_opts(),
        "socket_timeout": 120,
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
        "outtmpl": f"{out}.%(ext)s",
    }
    with YoutubeDL(opts) as ydl:
        ydl.download([url])
    for ext in ("mp3", "m4a", "webm", "opus", "ogg", "aac"):
        p = Path(f"{out}.{ext}")
        if p.exists() and p.stat().st_size > 0:
            return p
    files = sorted(
        [f for f in DL_DIR.glob(f"{uid}*") if f.stat().st_size > 0],
        key=lambda f: f.stat().st_mtime, reverse=True,
    )
    if files:
        return files[0]
    raise FileNotFoundError("Audio topilmadi")

def _ydl_video_sync(url: str, uid: str) -> Path:
    out  = str(DL_DIR / uid)
    opts = {
        **_base_ydl_opts(),
        "socket_timeout": 600,
        "merge_output_format": "mp4",
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
        "outtmpl": f"{out}.%(ext)s",
    }
    with YoutubeDL(opts) as ydl:
        ydl.download([url])
    for ext in ("mp4", "mkv", "webm", "avi"):
        p = Path(f"{out}.{ext}")
        if p.exists() and p.stat().st_size > 0:
            return p
    files = sorted(
        [f for f in DL_DIR.glob(f"{uid}*") if f.stat().st_size > 0],
        key=lambda f: f.stat().st_mtime, reverse=True,
    )
    if files:
        return files[0]
    raise FileNotFoundError("Video topilmadi")

def _link_info_sync(url: str) -> dict:
    if _is_yt_url(url):
        vid = _yt_vid_from_url(url)
        if vid:
            try:
                yt = PyTube(f"https://www.youtube.com/watch?v={vid}")
                return {
                    "title":    (yt.title or "Video")[:80],
                    "duration": yt.length or 0,
                    "uploader": yt.author or "",
                    "filesize": 0,
                }
            except Exception as e:
                logger.warning("PyTube info xato: %s", e)
    opts = {**_base_ydl_opts(), "socket_timeout": 20}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    return {
        "title":    (info.get("title") or "Video")[:80],
        "duration": int(info.get("duration") or 0),
        "uploader": info.get("uploader") or "",
        "filesize": info.get("filesize") or info.get("filesize_approx") or 0,
    }

async def _do_prefetch(video_id: str):
    if video_id in fileid_cache:
        return
    out = f"pf_{video_id}"
    for ext in ("mp3", "m4a"):
        if (DL_DIR / f"{out}.{ext}").exists():
            return
    try:
        await _in_exec(_yt_audio_sync, video_id, out)
        logger.info("Prefetch tayyor: %s", video_id)
    except Exception as e:
        logger.warning("Prefetch xato [%s]: %s", video_id, e)

def _start_prefetch(video_id: str):
    task = _prefetch_bg.get(video_id)
    if task and not task.done():
        return
    if video_id in fileid_cache:
        return
    _prefetch_bg[video_id] = asyncio.create_task(_do_prefetch(video_id))

async def send_yt_audio(
    bot: Bot, chat_id: int,
    video_id: str, title: str, duration: int,
    status_msg=None,
) -> bool:
    async def upd(text: str):
        if status_msg:
            try:
                await status_msg.edit_text(text)
            except Exception:
                pass

    if video_id in fileid_cache:
        try:
            await bot.send_audio(chat_id, fileid_cache[video_id],
                                  title=title, caption=f"🎵 {title}")
            return True
        except Exception:
            fileid_cache.pop(video_id, None)

    async with _get_lock(video_id):
        if video_id in fileid_cache:
            try:
                await bot.send_audio(chat_id, fileid_cache[video_id],
                                      title=title, caption=f"🎵 {title}")
                return True
            except Exception:
                fileid_cache.pop(video_id, None)

        path: Path | None = None
        for ext in ("mp3", "m4a"):
            candidate = DL_DIR / f"pf_{video_id}.{ext}"
            if candidate.exists() and candidate.stat().st_size > 100:
                path = candidate
                logger.info("Prefetch ishlatildi: %s", candidate.name)
                break

        if path is None:
            bg = _prefetch_bg.get(video_id)
            if bg and not bg.done():
                await upd("⏳ Yuklanmoqda.")
                dots = 0
                while not bg.done():
                    dots = dots % 3 + 1
                    await upd(f"⏳ Yuklanmoqda{'.' * dots}")
                    await asyncio.sleep(1.5)
                for ext in ("mp3", "m4a"):
                    candidate = DL_DIR / f"pf_{video_id}.{ext}"
                    if candidate.exists() and candidate.stat().st_size > 100:
                        path = candidate
                        break

        if path is None:
            await upd("⏳ Yuklanmoqda...")
            try:
                out  = f"dl_{video_id}_{int(time.time())}"
                path = await _in_exec(_yt_audio_sync, video_id, out)
            except Exception as e:
                logger.error("Audio DL xato [%s]: %s", video_id, e)
                await upd(f"❌ Yuklab bo'lmadi.\n<code>{str(e)[:120]}</code>")
                return False

        if not path or not path.exists():
            await upd("❌ Fayl topilmadi.")
            return False

        await upd("📤 Yuborilmoqda...")
        try:
            sent = await bot.send_audio(
                chat_id,
                FSInputFile(str(path), filename=f"{title}.mp3"),
                title=title,
                duration=duration,
                caption=f"🎵 {title}",
            )
            if sent and sent.audio:
                fileid_cache[video_id] = sent.audio.file_id
                _save_json(FILEID_FILE, fileid_cache)
            return True
        except Exception as e:
            logger.error("Audio yuborish xato [%s]: %s", video_id, e)
            await upd(f"❌ Yuborishda xato: {str(e)[:100]}")
            return False
        finally:
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass
            _prefetch_bg.pop(video_id, None)

async def split_and_send(bot: Bot, chat_id: int, path: Path, title: str, caption: str):
    size  = path.stat().st_size
    total = math.ceil(size / TG_CHUNK_SIZE)
    with open(path, "rb") as f:
        for i in range(1, total + 1):
            chunk = f.read(TG_CHUNK_SIZE)
            if not chunk:
                break
            cp = path.parent / f"{path.stem}_p{i}{path.suffix}"
            cp.write_bytes(chunk)
            try:
                await bot.send_document(
                    chat_id,
                    FSInputFile(str(cp), filename=f"{title}_part{i}{path.suffix}"),
                    caption=f"{caption}\n📦 {i}/{total}",
                )
            finally:
                cp.unlink(missing_ok=True)
            await asyncio.sleep(0.5)

def results_text(results, page, query):
    s = page * PAGE_SIZE
    e = min(s + PAGE_SIZE, len(results))
    lines = [f"🎵 <b>'{query}'</b> natijalari ({s+1}–{e} / {len(results)}):\n"]
    for i, r in enumerate(results[s:e], 1):
        lines.append(f"{i}. {r['title']} ({dur_str(r['duration'])})")
    return "\n".join(lines)

def results_kb(results, page, query):
    s     = page * PAGE_SIZE
    items = results[s:s + PAGE_SIZE]
    total = (len(results) + PAGE_SIZE - 1) // PAGE_SIZE
    q30   = query[:30]
    kb    = InlineKeyboardBuilder()
    r1, r2 = items[:5], items[5:]
    for i, r in enumerate(r1, 1):
        kb.button(text=str(i), callback_data=f"dl:{r['id']}")
    for i, r in enumerate(r2, len(r1) + 1):
        kb.button(text=str(i), callback_data=f"dl:{r['id']}")
    if r1:
        kb.adjust(len(r1), len(r2)) if r2 else kb.adjust(len(r1))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"pg:{page-1}:{q30}"))
    if page < total - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"pg:{page+1}:{q30}"))
    if nav:
        kb.row(*nav)
    return kb.as_markup()

def link_kb(h: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="🎵 Musiqani yukla (MP3)", callback_data=f"lnk_a:{h}")
    kb.button(text="🎬 Video 720p",           callback_data=f"lnk_v:{h}:720")
    kb.adjust(1)
    return kb.as_markup()

def _store_url(url: str) -> str:
    h = str(abs(hash(url)) % 10 ** 9)
    _url_store[h] = url
    return h

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp  = Dispatcher()

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    name = message.from_user.first_name or "Do'stim"
    cook = "✅ Cookies ulangan" if _has_cookies() else "⚠️ Cookies yo'q"
    await message.answer(
        f"🎵 Salom, <b>{name}</b>!\n\n"
        "▪️ Qo'shiq nomini yozing — topib yuboraman\n"
        "▪️ YouTube / Instagram / TikTok / Facebook link yuboring\n\n"
        f"📡 {cook}\n\n"
        "/history — oxirgi qo'shiqlar\n"
        "/status — holat"
    )

@dp.message(Command("status"))
async def cmd_status(message: types.Message):
    cook = "✅ Cookies ulangan" if _has_cookies() else "⚠️ Cookies yo'q"
    cached = len(fileid_cache)
    pf_files = list(DL_DIR.glob("pf_*.mp3")) + list(DL_DIR.glob("pf_*.m4a"))
    await message.answer(
        f"📡 <b>Holat</b>\n\n"
        f"Cookies: {cook}\n"
        f"Kesh: {cached} qo'shiq\n"
        f"Prefetch: {len(pf_files)} tayyor fayl\n\n"
        "🎵 YouTube audio — <b>pytubefix</b> ✅\n"
        "🎬 YouTube video — <b>pytubefix + ffmpeg</b> ✅\n"
        "📷 Instagram/TikTok/FB — <b>yt-dlp</b> ✅\n\n"
        "Cookies yangilash: <code>cookies.txt</code> faylini yuboring."
    )

@dp.message(Command("history"))
async def cmd_history(message: types.Message):
    entries = _load_history().get(str(message.from_user.id), [])
    if not entries:
        await message.answer("📭 Tarix bo'sh.")
        return
    kb    = InlineKeyboardBuilder()
    lines = ["🕓 <b>Oxirgi qo'shiqlar:</b>\n"]
    for i, e in enumerate(entries, 1):
        lines.append(f"{i}. {e['title'][:40]}")
        kb.button(text=str(i), callback_data=f"dl:{e['video_id']}")
        video_info.setdefault(e["video_id"], {"title": e["title"], "duration": 0})
    kb.adjust(5)
    await message.answer("\n".join(lines), reply_markup=kb.as_markup())

@dp.message(F.document)
async def handle_document(message: types.Message):
    doc = message.document
    if not doc or not doc.file_name:
        return
    if doc.file_name.lower() == "cookies.txt":
        await message.answer("⏳ Cookies saqlanmoqda...")
        try:
            file = await bot.get_file(doc.file_id)
            await bot.download_file(file.file_path, destination=str(COOKIES_FILE))
            await message.answer(
                f"✅ <b>Cookies saqlandi!</b>\n"
                f"Hajm: {size_str(COOKIES_FILE.stat().st_size)}"
            )
        except Exception as e:
            await message.answer(f"❌ Xato: {e}")

@dp.message(F.text)
async def handle_message(message: types.Message):
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return
    if not await check_sub(bot, message.from_user.id):
        await message.answer(
            f"📢 Kanalga obuna bo'ling: {CHANNEL_USERNAME}",
            reply_markup=sub_kb(),
        )
        return
    url_m = URL_RE.search(text)
    if url_m:
        url  = url_m.group(0)
        wait = await message.answer("⏳ Link tekshirilmoqda...")
        try:
            info = await _in_exec(_link_info_sync, url)
        except Exception as e:
            logger.warning("Link info xato: %s", e)
            await wait.edit_text("❌ Bu link qo'llab-quvvatlanmaydi.")
            return
        h = _store_url(url)
        link_info[h] = info
        size_t = f"\n💾 {size_str(info['filesize'])}" if info.get("filesize") else ""
        cap = (
            f"🔗 <b>{info['title']}</b>\n"
            f"⏱ {dur_str(info['duration'])}"
            + (f"\n👤 {info['uploader']}" if info.get("uploader") else "")
            + size_t
            + "\n\nNimani yuklash kerak?"
        )
        await wait.edit_text(cap, reply_markup=link_kb(h))
        return
    lower = text.lower()
    uzbek_kw = ("uzbek", "o'zbek", "o`zbek", "ўзбек", "узбек", "o'z", "uz ")
    q = text if any(w in lower for w in uzbek_kw) else f"{text} uzbek"
    wait = await message.answer("🔍 Qidirilmoqda...")
    try:
        results = await yt_search(q)
    except Exception as e:
        logger.error("Qidiruv xato: %s", e)
        await wait.edit_text("❌ Qidirishda xato yuz berdi.")
        return
    if not results:
        try:
            results = await yt_search(text)
        except Exception:
            results = []
    if not results:
        await wait.edit_text("😕 Natija topilmadi. Boshqa nom bilan urinib ko'ring.")
        return
    await wait.edit_text(results_text(results, 0, text),
                          reply_markup=results_kb(results, 0, text))
    for r in results[:3]:
        _start_prefetch(r["id"])

@dp.callback_query(F.data.startswith("pg:"))
async def cb_page(call: types.CallbackQuery):
    _, page_str, *q_parts = call.data.split(":")
    query   = ":".join(q_parts)
    page    = int(page_str)
    results = await yt_search(query)
    if not results:
        await call.answer("Natija topilmadi", show_alert=True)
        return
    try:
        await call.message.edit_text(
            results_text(results, page, query),
            reply_markup=results_kb(results, page, query),
        )
    except Exception:
        pass
    await call.answer()

@dp.callback_query(F.data.startswith("dl:"))
async def cb_download(call: types.CallbackQuery):
    video_id = call.data.split(":")[1]
    if not await check_sub(bot, call.from_user.id):
        await call.answer("Avval kanalga obuna bo'ling!", show_alert=True)
        return
    guard = f"{call.from_user.id}:{video_id}"
    if guard in _active_dl:
        await call.answer("⏳ Yuklanmoqda...", show_alert=False)
        return
    _active_dl.add(guard)
    await call.answer("⬇️ Yuklanmoqda...")
    info     = video_info.get(video_id, {})
    title    = info.get("title") or "Qo'shiq"
    duration = info.get("duration") or 0
    need_msg = (
        video_id not in fileid_cache
        and not any(
            (DL_DIR / f"pf_{video_id}.{ext}").exists()
            for ext in ("mp3", "m4a")
        )
    )
    sms = await call.message.answer("⏳ Yuklanmoqda...") if need_msg else None
    try:
        ok = await send_yt_audio(bot, call.message.chat.id, video_id, title, duration, sms)
    finally:
        _active_dl.discard(guard)
        if sms:
            try:
                await sms.delete()
            except Exception:
                pass
    if ok:
        _add_history(call.from_user.id, title, video_id)
    else:
        await call.message.answer(
            "❌ Yuklab bo'lmadi.\nQayta urinib ko'ring yoki boshqa qo'shiq tanlang."
        )

@dp.callback_query(F.data.startswith("lnk_a:"))
async def cb_link_audio(call: types.CallbackQuery):
    h   = call.data.split(":")[1]
    url = _url_store.get(h)
    if not url:
        await call.answer("Link topilmadi", show_alert=True)
        return
    guard = f"la:{call.from_user.id}:{h}"
    if guard in _active_dl:
        await call.answer("⏳ Yuklanmoqda...", show_alert=False)
        return
    _active_dl.add(guard)
    await call.answer("🎵")
    info = link_info.get(h, {})
    sms  = await call.message.answer("⏳ Musiqa yuklanmoqda...")
    try:
        if _is_yt_url(url):
            vid = _yt_vid_from_url(url)
            path = await _in_exec(_yt_audio_sync, vid, f"lnka_{h}") if vid \
                   else await _in_exec(_ydl_audio_sync, url, f"lnka_{h}")
        else:
            path = await _in_exec(_ydl_audio_sync, url, f"lnka_{h}")
    except Exception as e:
        logger.error("Link audio xato: %s", e)
        await sms.edit_text(f"❌ Musiqa yuklab bo'lmadi.\n<code>{str(e)[:100]}</code>")
        _active_dl.discard(guard)
        return
    title = info.get("title") or "Audio"
    await sms.edit_text("📤 Yuborilmoqda...")
    try:
        await bot.send_audio(
            call.message.chat.id,
            FSInputFile(str(path), filename=f"{title}.mp3"),
            title=title, duration=info.get("duration") or 0,
            caption=f"🎵 {title}",
        )
        await sms.delete()
    except Exception as e:
        logger.error("Link audio yuborish xato: %s", e)
        await sms.edit_text(f"❌ Yuborishda xato: {str(e)[:100]}")
    finally:
        path.unlink(missing_ok=True)
        _active_dl.discard(guard)

@dp.callback_query(F.data.startswith("lnk_v:"))
async def cb_link_video(call: types.CallbackQuery):
    parts   = call.data.split(":")
    h, quality = parts[1], (parts[2] if len(parts) > 2 else "720")
    url = _url_store.get(h)
    if not url:
        await call.answer("Link topilmadi", show_alert=True)
        return
    guard = f"lv:{call.from_user.id}:{h}"
    if guard in _active_dl:
        await call.answer("⏳ Yuklanmoqda...", show_alert=False)
        return
    _active_dl.add(guard)
    await call.answer("🎬")
    info = link_info.get(h, {})
    sms  = await call.message.answer(
        f"⏳ Video yuklanmoqda ({quality}p)...\n⚡ Katta fayllar qismlarga bo'linadi"
    )
    try:
        if _is_yt_url(url):
            vid = _yt_vid_from_url(url)
            path = await _in_exec(_yt_video_sync, vid, f"lnkv_{h}", quality) if vid \
                   else await _in_exec(_ydl_video_sync, url, f"lnkv_{h}")
        else:
            path = await _in_exec(_ydl_video_sync, url, f"lnkv_{h}")
    except Exception as e:
        logger.error("Link video xato: %s", e)
        await sms.edit_text(f"❌ Video yuklab bo'lmadi.\n<code>{str(e)[:100]}</code>")
        _active_dl.discard(guard)
        return
    title    = info.get("title") or "Video"
    filesize = path.stat().st_size
    await sms.edit_text(f"📤 Yuborilmoqda... ({size_str(filesize)})")
    try:
        if filesize <= TG_CHUNK_SIZE:
            await bot.send_video(
                call.message.chat.id,
                FSInputFile(str(path), filename=f"{title}.mp4"),
                duration=info.get("duration") or 0,
                caption=f"🎬 {title}", supports_streaming=True,
            )
        else:
            total = math.ceil(filesize / TG_CHUNK_SIZE)
            await sms.edit_text(f"📦 {size_str(filesize)} → {total} qism yuborilmoqda...")
            await split_and_send(bot, call.message.chat.id, path, title, f"🎬 {title}")
        await sms.delete()
    except Exception as e:
        logger.error("Video yuborish xato: %s", e)
        await sms.edit_text(f"❌ Yuborishda xato: {str(e)[:100]}")
    finally:
        path.unlink(missing_ok=True)
        _active_dl.discard(guard)

@dp.callback_query(F.data == "check_sub")
async def cb_check_sub(call: types.CallbackQuery):
    if await check_sub(bot, call.from_user.id):
        await call.message.edit_text(
            "✅ Obuna tasdiqlandi! Endi botdan foydalanishingiz mumkin 🎵"
        )
    else:
        await call.answer("❌ Hali obuna emassiz!", show_alert=True)

async def _health(req):
    return web.Response(text="ok")

async def start_health():
    app = web.Application()
    app.router.add_get("/",       _health)
    app.router.add_get("/health", _health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", HEALTH_PORT).start()
    logger.info("Health server: :%d", HEALTH_PORT)

async def main():
    _load_fileid()
    me   = await bot.get_me()
    cook = "✅ Cookies bor" if _has_cookies() else "⚠️ Cookies yo'q"
    logger.info("Bot: @%s | %s | pytubefix ✅ | yt-dlp ✅", me.username, cook)
    await asyncio.gather(
        start_health(),
        dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types()),
    )

if __name__ == "__main__":
    asyncio.run(main())
