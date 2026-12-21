#!/usr/bin/env python3
"""
PeakCuts Clip Hunter
--------------------
Local, unlimited VOD clip finder + 9:16 split-screen formatter.
Runs on http://localhost:5000 (Flask). Needs: ffmpeg, yt-dlp (pip), and for
Twitch chat analysis TwitchDownloaderCLI.
"""
from __future__ import annotations

import bisect
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
import uuid
from collections import Counter, deque
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from flask import Flask, abort, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

try:
    import yt_dlp
    from yt_dlp.utils import download_range_func
    YT_DLP_ERROR = None
except Exception as _exc:  # pragma: no cover
    yt_dlp = None
    download_range_func = None
    YT_DLP_ERROR = str(_exc)

try:
    import cv2
    import numpy as np
    CV_ERROR = None
except Exception as _cv_exc:  # pragma: no cover
    cv2 = None
    np = None
    CV_ERROR = str(_cv_exc)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
EXPORT_DIR = BASE_DIR / "exports"
CACHE_DIR = BASE_DIR / "cache"
SCANS_DIR = CACHE_DIR                 # one saved scan per VOD: cache/scan_<platform>_<video_id>.json
LEGACY_SCANS_DIR = BASE_DIR / "scans"
DETECT_DIR = CACHE_DIR / "detect"     # last analysed frame per VOD (shown behind the crop boxes)
PRESETS_FILE = BASE_DIR / "presets.json"  # older PeakCuts versions (migrated on start, never deleted)
TEMPLATE_DIR = BASE_DIR / "templates"
IS_WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

BUCKET_SECONDS = 10      # window length used for chat velocity
STEP_SECONDS = 5         # rolling step of the window
MAX_CLIPS_LIMIT = 200    # highest "Max Clips to Find" accepted
MERGE_WINDOW = 20        # spikes closer than this are merged into one moment
BASELINE_FLOOR = 1.0     # min baseline (msgs / 10 s) to avoid silly multipliers
CHAT_CONTEXT = 8         # +/- seconds of chat shown for each moment

DEFAULT_KEYWORDS = [
    "LUL", "LULW", "OMEGALUL", "W", "CLIP", "CLIP IT", "NO WAY", "WTF",
    "BRO", "💀", "😭", "🔥", "???",
]

TWITCH_CLI_HINT = (
    "1. Download TwitchDownloaderCLI for Windows from "
    "https://github.com/lay295/TwitchDownloader/releases "
    "(the file is named like TwitchDownloaderCLI-x.x.x-Windows-x64.zip).\n"
    "2. Unzip it and copy TwitchDownloaderCLI.exe into the PeakCuts folder (next to app.py), "
    "or into any folder on your PATH.\n"
    "3. Click 'Scan Stream' again - no restart needed."
)
FFMPEG_HINT = (
    "Download a Windows build from https://www.gyan.dev/ffmpeg/builds/ "
    "(ffmpeg-release-essentials.zip), unzip it and copy bin\\ffmpeg.exe into the PeakCuts "
    "folder next to app.py (or run 'winget install Gyan.FFmpeg'). No restart needed."
)

FORMAT_SELECTOR = "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b"
FORMAT_SORT = ["res:1080", "fps", "vcodec:h264", "acodec:aac"]

TITLE_X = 70
# split-screen short sizes: aspect -> (output height at 1080 wide, file / folder tag)
ASPECTS = {"9:16": (1920, "9x16"), "4:5": (1350, "4x5"), "1:1": (1080, "1x1")}


def aspect_of(settings):
    a = (settings or {}).get("aspect")
    return a if a in ASPECTS else "9:16"


def out_height(aspect):
    return ASPECTS.get(aspect, ASPECTS["9:16"])[0]


TITLE_W = 840      # keeps text away from the right-side TikTok/Reels/Shorts icons
TITLE_Y = 190      # keeps text below the top UI bar

app = Flask(__name__, static_folder=None)
app.json.ensure_ascii = False
app.json.sort_keys = False

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
SCANS: dict[str, dict] = {}
RENDER_LOCK = threading.Lock()
SCAN_FILE_LOCK = threading.Lock()
PRESET_LOCK = threading.Lock()
DETECT_LOCK = threading.Lock()


class UserError(Exception):
    def __init__(self, message, code="error", hint=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.hint = hint


class Cancelled(Exception):
    pass


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def clean_err(exc) -> str:
    s = ANSI_RE.sub("", str(exc))
    s = re.sub(r"^ERROR:\s*", "", s.strip())
    return s.strip()


def console_log(tag, msg):
    """Always visible in the run.bat console window."""
    print(f"[{datetime.now():%H:%M:%S}] [{tag}] {msg}", file=sys.stderr, flush=True)


def log_exception(tag, exc, context=""):
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    console_log(tag, f"{context}{type(exc).__name__}: {exc}\n{tb}")


class YtLogger:
    """yt-dlp logger: buffers every line, prints warnings/errors immediately, dump() prints it all."""

    def __init__(self, tag="YT-DLP", job=None):
        self.tag = tag
        self.job = job
        self.buf = deque(maxlen=500)

    def _add(self, msg):
        line = ANSI_RE.sub("", str(msg))
        self.buf.append(line)
        return line

    def debug(self, msg):
        self._add(msg)

    def info(self, msg):
        self._add(msg)

    def warning(self, msg):
        line = self._add(str(msg) if str(msg).startswith("WARNING") else "WARNING: " + str(msg))
        console_log(self.tag, line)
        if self.job is not None:
            job_log(self.job, line, "warn")

    def error(self, msg):
        line = self._add(str(msg) if str(msg).startswith("ERROR") else "ERROR: " + str(msg))
        console_log(self.tag, line)
        if self.job is not None:
            job_log(self.job, line, "error")

    def dump(self, reason=""):
        console_log(self.tag, f"full yt-dlp output ({reason}):\n" + "\n".join(self.buf))


def parse_timestamp(value, label="Timestamp"):
    """'1:23:45', '83:20', '1h2m3s' or plain seconds -> float seconds. Blank -> None."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", s, re.I)
    if m and any(m.groups()):
        h, mi, se = (int(x or 0) for x in m.groups())
        return float(h * 3600 + mi * 60 + se)
    if re.fullmatch(r"\d{1,7}", s):
        return float(int(s))
    parts = [p.strip() for p in s.split(":")]
    if len(parts) in (2, 3) and all(re.fullmatch(r"\d{1,6}", p) for p in parts):
        nums = [int(p) for p in parts]
        hh, mm, ss = (0, nums[0], nums[1]) if len(nums) == 2 else nums
        if ss >= 60 or (len(nums) == 3 and mm >= 60):
            raise UserError(f"{label} '{s}': minutes and seconds must be below 60 "
                            f"(use HH:MM:SS, e.g. 1:25:30).", "bad_range")
        return float(hh * 3600 + mm * 60 + ss)
    raise UserError(f"{label} '{s}' is not a valid time. Use HH:MM:SS or MM:SS, e.g. 1:25:30 or 45:10.",
                    "bad_range")


def fmt_hms(sec) -> str:
    sec = max(0, int(round(sec)))
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"


def fmt_file(sec) -> str:
    sec = max(0, int(round(sec)))
    return f"{sec // 3600:02d}h{(sec % 3600) // 60:02d}m{sec % 60:02d}s"


def safe_name(s, fallback="channel") -> str:
    s = re.sub(r"[^\w\-]+", "_", str(s or ""), flags=re.UNICODE).strip("_")
    return s[:60] or fallback


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def to_float(v, default):
    try:
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (TypeError, ValueError):
        return default


def find_binary(names):
    folders = [BASE_DIR, BASE_DIR / "bin", BASE_DIR / "ffmpeg" / "bin", BASE_DIR / "tools"]
    for name in names:
        for folder in folders:
            p = folder / name
            if p.is_file():
                return str(p)
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def find_ffmpeg():
    return find_binary(["ffmpeg.exe", "ffmpeg"])


def find_twitch_cli():
    return find_binary(["TwitchDownloaderCLI.exe", "TwitchDownloaderCLI"])


def find_font():
    cands = [BASE_DIR / "font.ttf"]
    root = os.environ.get("SystemRoot", r"C:\Windows")
    for n in ("impact.ttf", "arialbd.ttf", "segoeuib.ttf", "arial.ttf"):
        cands.append(Path(root) / "Fonts" / n)
    cands += [
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ]
    for c in cands:
        if c.is_file():
            return c
    return None


def detect_url(url: str):
    url = (url or "").strip()
    m = re.search(r"twitch\.tv/(?:[\w]+/)?(?:v|videos?)/(\d+)", url, re.I)
    if m:
        return "twitch", m.group(1)
    m = re.search(
        r"(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|live/|shorts/|embed/)|youtu\.be/)([\w-]{11})",
        url, re.I)
    if m:
        return "youtube", m.group(1)
    return None, None


def canonical_url(platform, vid):
    if platform == "twitch":
        return f"https://www.twitch.tv/videos/{vid}"
    return f"https://www.youtube.com/watch?v={vid}"


def reveal_hint(path):
    return str(path)


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------
def new_job(kind):
    jid = uuid.uuid4().hex[:12]
    job = {
        "id": jid, "kind": kind, "status": "queued", "progress": 0, "stage": "Queued",
        "indeterminate": False, "logs": [], "result": None, "error": None, "meta": None,
        "platform": None, "cancel": False, "created": time.time(), "updated": time.time(),
    }
    with JOBS_LOCK:
        JOBS[jid] = job
        if len(JOBS) > 60:
            old = sorted(JOBS.values(), key=lambda j: j["created"])[:20]
            for o in old:
                if o["status"] in ("done", "error", "cancelled"):
                    JOBS.pop(o["id"], None)
    return job


def job_log(job, msg, level="info"):
    job["logs"].append({"t": datetime.now().strftime("%H:%M:%S"), "level": level, "msg": str(msg)})
    job["updated"] = time.time()


def job_progress(job, pct=None, stage=None, indeterminate=None):
    if pct is not None:
        job["progress"] = round(clamp(pct, 0, 100), 1)
    if stage is not None:
        job["stage"] = stage
    if indeterminate is not None:
        job["indeterminate"] = indeterminate
    job["updated"] = time.time()


def job_fail(job, exc):
    if isinstance(exc, UserError):
        job["error"] = {"code": exc.code, "message": exc.message, "hint": exc.hint}
    else:
        job["error"] = {"code": "internal", "message": str(exc) or exc.__class__.__name__, "hint": None}
    job["status"] = "error"
    job["indeterminate"] = False
    job_log(job, job["error"]["message"], "error")


def check_cancel(job):
    if job.get("cancel"):
        raise Cancelled()


def run_job(job, fn, *args):
    def runner():
        job["status"] = "running"
        try:
            fn(job, *args)
            if job["status"] == "running":
                job["status"] = "done"
                job_progress(job, 100, "Done", False)
        except Cancelled:
            job["status"] = "cancelled"
            job_progress(job, None, "Cancelled", False)
            job_log(job, "Cancelled by user.", "warn")
        except UserError as exc:
            log_exception(job["kind"].upper(), exc, f"job {job['id']} failed [{exc.code}]: ")
            job_fail(job, exc)
        except Exception as exc:  # noqa
            log_exception(job["kind"].upper(), exc, f"job {job['id']} crashed: ")
            job_fail(job, UserError(f"Unexpected error: {exc}", "internal"))
    threading.Thread(target=runner, daemon=True).start()


# --------------------------------------------------------------------------
# yt-dlp metadata
# --------------------------------------------------------------------------
def require_ytdlp():
    if yt_dlp is None:
        raise UserError("yt-dlp is not installed in this Python environment.", "ytdlp_missing",
                        hint="Run setup.bat again, or: venv\\Scripts\\python -m pip install -U yt-dlp")


def ydl_base_opts():
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "socket_timeout": 30, "retries": 5}
    ff = find_ffmpeg()
    if ff:
        opts["ffmpeg_location"] = ff
    return opts


def fetch_info(url, comments=False):
    require_ytdlp()
    opts = ydl_base_opts()
    opts["skip_download"] = True
    if comments:
        opts["getcomments"] = True
        opts["extractor_args"] = {"youtube": {"max_comments": ["150"], "comment_sort": ["top"]}}
    lg = YtLogger("YT-DLP")
    opts["logger"] = lg
    opts["verbose"] = True
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    except Exception as exc:
        lg.dump(f"metadata{' + comments' if comments else ''} fetch of {url} failed")
        log_exception("YT-DLP", exc, f"fetch of {url} failed: ")
        raise UserError(clean_err(exc), "fetch_failed",
                        hint="Check the link, make sure the VOD is public (not sub-only / deleted) "
                             "and try updating yt-dlp: venv\\Scripts\\python -m pip install -U yt-dlp")


def build_meta(platform, vid, info):
    dur = info.get("duration") or 0
    if info.get("is_live"):
        raise UserError("This is a live stream. Wait until the VOD is available, then scan it.", "is_live")
    if not dur:
        raise UserError("Could not read the video duration.", "no_duration")
    ud = info.get("upload_date") or ""
    upload = f"{ud[0:4]}-{ud[4:6]}-{ud[6:8]}" if re.fullmatch(r"\d{8}", ud) else ""
    channel = (info.get("channel") or info.get("uploader") or info.get("uploader_id") or "channel")
    return {
        "platform": platform, "video_id": vid, "url": canonical_url(platform, vid),
        "title": info.get("title") or "Untitled", "channel": channel,
        "duration": float(dur), "duration_hms": fmt_hms(dur),
        "thumbnail": info.get("thumbnail") or "", "upload_date": upload,
        "view_count": info.get("view_count"),
    }


# --------------------------------------------------------------------------
# Saved scans + already-clipped detection (never deletes / overwrites exports)
# --------------------------------------------------------------------------
SCAN_FILE_VERSION = 3
CLIP_NAME_RE = re.compile(
    r"^(\d{2,3})_(\d{2})h(\d{2})m(\d{2})s_hype(\d+)_(9x16|4x5|1x1|raw)(?:_v(\d+))?\.mp4$", re.I)
VARIANT_DIRS = {"vertical": "shorts_9x16", "raw": "raw"}
VARIANT_DIR_LIST = [("vertical", "shorts_9x16"), ("vertical", "shorts_4x5"), ("vertical", "shorts_1x1"), ("raw", "raw")]
FILE_VARIANT = {"9x16": "vertical", "4x5": "vertical", "1x1": "vertical", "raw": "raw"}
KEY_RE = re.compile(r"^[\w\-]{1,120}$")


def inside_exports(p: Path) -> bool:
    try:
        p.resolve().relative_to(EXPORT_DIR.resolve())
        return True
    except Exception:
        return False


def file_info(path: Path, source="record"):
    st = path.stat()
    rel = path.resolve().relative_to(EXPORT_DIR.resolve()).as_posix()
    return {"url": "/exports/" + quote(rel) + f"?v={int(st.st_mtime)}", "rel": rel,
            "size": st.st_size, "mtime": st.st_mtime, "source": source}


def unique_path(p: Path) -> Path:
    """Never overwrite: 01_..._9x16.mp4 -> 01_..._9x16_v2.mp4 -> _v3 ..."""
    if not p.exists():
        return p
    for n in range(2, 10000):
        cand = p.with_name(f"{p.stem}_v{n}{p.suffix}")
        if not cand.exists():
            return cand
    raise UserError("Too many clips with the same name in this folder.", "export_failed")


def scan_key(platform, vid):
    return f"scan_{platform}_{vid}"


def scan_file(key):
    return SCANS_DIR / f"{key}.json"


def read_scan_json(key):
    p = scan_file(key)
    if not KEY_RE.match(key) or not p.is_file():
        return None
    try:
        with open(p, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:
        log_exception("SCANS", exc, f"could not read {p}: ")
        return None


def pick_export_folder(meta):
    """Stable export folder name for a VOD (reuses the one an earlier scan of it used)."""
    cands = [scan_file(scan_key(meta.get("platform"), meta.get("video_id")))]
    if LEGACY_SCANS_DIR.is_dir():
        cands += sorted(LEGACY_SCANS_DIR.glob(f"{meta.get('platform')}_{meta.get('video_id')}_*.json"))
    for f in cands:
        if not f.is_file():
            continue
        try:
            with open(f, "r", encoding="utf-8") as fh:
                ef = (json.load(fh).get("meta") or {}).get("export_folder")
            if ef:
                return ef
        except Exception:
            continue
    date = meta.get("upload_date") or datetime.now().strftime("%Y-%m-%d")
    return f"{safe_name(meta['channel'])}_{date}"


def discover_exports(meta):
    """Look in this VOD's exports folder for clips named like 01_01h24m15s_hype96_9x16.mp4."""
    base = EXPORT_DIR / (meta.get("export_folder") or pick_export_folder(meta))
    found = []
    for variant, sub in VARIANT_DIR_LIST:
        d = base / sub
        if not d.is_dir():
            continue
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            m = CLIP_NAME_RE.match(p.name)
            if not m or not p.is_file():
                continue
            _rank, h, mi, s, _score, tag, _ver = m.groups()
            if FILE_VARIANT[tag.lower()] != variant:
                continue
            found.append((int(h) * 3600 + int(mi) * 60 + int(s), variant, file_info(p, "folder")))
    return found


def attach_clips(meta, moments, records):
    """Set moment['clips'] (newest EXISTING file per variant) and moment['clipped']."""
    cands = []
    for rec in records or []:
        for variant, f in (rec.get("files") or {}).items():
            try:
                p = EXPORT_DIR / str(f.get("rel", ""))
                if f.get("rel") and inside_exports(p) and p.is_file():
                    cands.append((float(rec.get("t", -1)), variant, file_info(p, "record")))
            except Exception:
                continue
    try:
        cands += discover_exports(meta)
    except Exception as exc:
        log_exception("SCANS", exc, "exports folder check failed: ")
    for m in moments:
        best = {}
        for t, variant, info in cands:
            if abs(t - m["t"]) <= 1.5:
                cur = best.get(variant)
                if cur is None or info["mtime"] > cur["mtime"]:
                    best[variant] = info
        m["clips"] = best
        m["clipped"] = bool(best)


def write_scan_file(scan):
    with SCAN_FILE_LOCK:
        SCANS_DIR.mkdir(parents=True, exist_ok=True)
        # one file per VOD: keep clip records written by other scans/cuts of the same VOD meanwhile
        def rec_id(r):
            return (r.get("clipped_at"), tuple(sorted((f or {}).get("rel", "") for f in (r.get("files") or {}).values())))
        on_disk = read_scan_json(scan["key"]) or {}
        mine = {rec_id(r) for r in scan.get("clips", [])}
        for r in on_disk.get("clips") or []:
            if rec_id(r) not in mine:
                scan.setdefault("clips", []).append(r)
                mine.add(rec_id(r))
        moments = []
        for m in scan["moments"].values():
            moments.append({k: v for k, v in m.items() if k not in ("clips", "clipped")})
        data = {
            "version": SCAN_FILE_VERSION, "key": scan["key"], "created_at": scan.get("created_at"),
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "platform": scan["platform"], "meta": scan["meta"], "range": scan.get("range"),
            "moments": moments, "timeline": scan.get("timeline"), "warnings": scan.get("warnings", []),
            "clips": scan.get("clips", []), "cam_detect": scan.get("cam_detect"), "max_clips": scan.get("max_clips"),
        }
        path = scan_file(scan["key"])
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)


def save_scan_safely(scan):
    try:
        write_scan_file(scan)
        return True
    except Exception as exc:
        log_exception("SCANS", exc, "could not save scan JSON: ")
        return False


def record_clip(scan, moment, clip, mode, files):
    """Remember a finished clip (moment index/timestamp, mode, output paths) in the scan JSON."""
    if scan.get("ephemeral"):                       # Quick Clip: nothing to save, just remember the files
        moment.setdefault("clips", {}).update(files)
        moment["clipped"] = True
        return
    rec = {
        "moment_id": moment["id"], "moment_index": moment["rank"], "t": moment["t"],
        "timestamp": moment["timestamp"], "mode": mode,
        "start": round(clip["start"], 1), "end": round(clip["end"], 1),
        "files": {v: {"rel": f["rel"], "size": f["size"]} for v, f in files.items()},
        "clipped_at": datetime.now().isoformat(timespec="seconds"),
    }
    with SCAN_FILE_LOCK:
        scan.setdefault("clips", []).append(rec)
    moment.setdefault("clips", {}).update(files)
    moment["clipped"] = True
    save_scan_safely(scan)


def scan_result_payload(scan_id, scan, loaded=False, saved_at=None):
    return {"scan_id": scan_id, "key": scan["key"], "platform": scan["platform"], "meta": scan["meta"],
            "moments": list(scan["moments"].values()), "timeline": scan.get("timeline"),
            "warnings": scan.get("warnings", []), "range": scan.get("range"),
            "loaded": loaded, "saved_at": saved_at, "cam_detect": scan.get("cam_detect"),
            "preset": get_preset(scan["platform"], (scan.get("meta") or {}).get("channel"))}


def load_saved_scan(key):
    data = read_scan_json(key)
    if not data:
        raise UserError("That saved scan could not be found or read.", "scan_not_found")
    meta = data.get("meta") or {}
    meta.setdefault("export_folder", pick_export_folder(meta))
    moments = data.get("moments") or []
    records = data.get("clips") or []
    attach_clips(meta, moments, records)
    scan_id = uuid.uuid4().hex[:12]
    scan = {"key": key, "meta": meta, "platform": data.get("platform") or meta.get("platform"),
            "moments": {m["id"]: m for m in moments}, "range": data.get("range"),
            "timeline": data.get("timeline"), "warnings": data.get("warnings") or [],
            "clips": records, "created_at": data.get("created_at"), "created": time.time(),
            "cam_detect": data.get("cam_detect"), "max_clips": data.get("max_clips")}
    SCANS[scan_id] = scan
    return scan_result_payload(scan_id, scan, loaded=True, saved_at=data.get("saved_at"))


def list_saved_scans(limit=100):
    out = []
    if not SCANS_DIR.is_dir():
        return out
    files = sorted(SCANS_DIR.glob("scan_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    for p in files:
        try:
            with open(p, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            meta = d.get("meta") or {}
            moments = d.get("moments") or []
            meta.setdefault("export_folder", pick_export_folder(meta))
            attach_clips(meta, moments, d.get("clips") or [])
            out.append({"key": p.stem, "platform": d.get("platform"), "title": meta.get("title"),
                        "channel": meta.get("channel"), "range": d.get("range"),
                        "moments": len(moments), "clipped": sum(1 for m in moments if m.get("clipped")),
                        "saved_at": d.get("saved_at")})
        except Exception as exc:
            log_exception("SCANS", exc, f"skipping unreadable saved scan {p.name}: ")
    return out


def migrate_legacy_scans():
    """Copy scans saved by older versions (scans/<platform>_<id>_<from>-<to>.json) into the per-VOD cache.
    The newest scan of each VOD wins; clip records from every old file are kept. Old files are not touched."""
    if not LEGACY_SCANS_DIR.is_dir():
        return 0
    merged = {}
    for p in sorted(LEGACY_SCANS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            with open(p, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            meta = d.get("meta") or {}
            platform, vid = d.get("platform") or meta.get("platform"), meta.get("video_id")
            if not platform or not vid:
                continue
            key = scan_key(platform, vid)
            prev = merged.get(key)
            clips = (prev.get("clips") if prev else []) + (d.get("clips") or [])
            d["clips"] = clips
            d["key"] = key
            merged[key] = d
        except Exception as exc:
            log_exception("SCANS", exc, f"skipping legacy scan {p.name}: ")
    n = 0
    for key, d in merged.items():
        if scan_file(key).exists():
            continue
        try:
            SCANS_DIR.mkdir(parents=True, exist_ok=True)
            with open(scan_file(key), "w", encoding="utf-8") as fh:
                json.dump(d, fh, ensure_ascii=False, indent=1)
            n += 1
        except Exception as exc:
            log_exception("SCANS", exc, f"could not migrate {key}: ")
    return n


def cached_scan_matches(data, rs, re_, want=None):
    """Does a saved scan cover the requested range and clip count? (blank From/To = start/end of the VOD)"""
    meta = (data or {}).get("meta") or {}
    rng = (data or {}).get("range") or {}
    dur = float(meta.get("duration") or 0)
    if not dur or data.get("moments") is None:
        return False
    want_s = rs or 0.0
    want_e = dur if (re_ is None or re_ > dur) else re_
    have_s = float(rng.get("start", 0.0))
    have_e = float(rng.get("end", dur))
    if want is not None and want > int(data.get("max_clips") or len(data.get("moments") or [])):
        return False                                   # asked for more clips than that scan looked for
    return abs(want_s - have_s) < 1.0 and abs(want_e - have_e) < 1.0


# --------------------------------------------------------------------------
# Twitch: chat download + spike detection
# --------------------------------------------------------------------------
def parse_keywords(s):
    out, seen = [], set()
    for part in re.split(r"[,\n]+", s or ""):
        kw = part.strip()
        if kw and kw.casefold() not in seen:
            seen.add(kw.casefold())
            out.append(kw)
    return out[:60]


def build_keyword_regex(keywords):
    parts, seen = [], set()
    for kw in keywords:
        kw = kw.strip()
        if not kw or kw.casefold() in seen:
            continue
        seen.add(kw.casefold())
        esc = re.escape(kw).replace("\\ ", r"\s+")
        if len(kw) == 1 and kw.isalpha():
            esc += "+"          # "W" also matches "WWWW"
        pre = r"(?<!\w)" if (kw[0].isalnum() or kw[0] == "_") else ""
        post = r"(?!\w)" if (kw[-1].isalnum() or kw[-1] == "_") else ""
        parts.append(pre + esc + post)
    if not parts:
        return None
    return re.compile("|".join(parts), re.IGNORECASE)


def download_chat(job, cli, video_id, dest):
    tmp_out = dest.with_name(dest.stem + ".part.json")
    if tmp_out.exists():
        tmp_out.unlink()
    cmd = [cli, "chatdownload", "--id", video_id, "-o", str(tmp_out)]
    job_log(job, "Downloading chat log with TwitchDownloaderCLI (long VODs can take a few minutes)...")
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=NO_WINDOW)
    except OSError as exc:
        log_exception("TWITCH-CLI", exc, f"could not start {cli}: ")
        raise UserError(f"Could not start TwitchDownloaderCLI: {exc}", "twitch_cli_failed", hint=TWITCH_CLI_HINT)

    buf, tail, last_pct, last_logged = "", deque(maxlen=12), -1, -100
    all_out = deque(maxlen=500)

    def handle(seg):
        nonlocal last_pct, last_logged
        seg = seg.strip()
        if not seg:
            return
        all_out.append(seg)
        m = re.search(r"(\d{1,3})%", seg)
        if m and "ownload" in seg:
            pct = int(m.group(1))
            if pct != last_pct:
                last_pct = pct
                job_progress(job, 6 + pct * 0.49, f"Downloading chat log ({pct}%)")
                if pct - last_logged >= 10 or pct == 100:
                    last_logged = pct
                    job_log(job, f"Chat download {pct}%")
        else:
            tail.append(seg)
            job_log(job, seg)

    while True:
        chunk = proc.stdout.read1(1024) if hasattr(proc.stdout, "read1") else proc.stdout.read(1024)
        if not chunk:
            break
        if job.get("cancel"):
            proc.kill()
            proc.wait()
            if tmp_out.exists():
                tmp_out.unlink()
            raise Cancelled()
        buf += chunk.decode("utf-8", "replace")
        parts = re.split(r"[\r\n]+", buf)
        buf = parts.pop()
        for seg in parts:
            handle(seg)
    handle(buf)
    rc = proc.wait()
    if rc != 0 or not tmp_out.exists():
        console_log("TWITCH-CLI", f"FAILED (exit code {rc})\ncommand: {subprocess.list2cmdline(cmd)}\n"
                                  f"output:\n" + "\n".join(all_out))
        if tmp_out.exists():
            tmp_out.unlink()
        raise UserError("TwitchDownloaderCLI failed (exit code %s). %s" % (rc, " | ".join(tail)[-400:]),
                        "twitch_cli_failed",
                        hint="The VOD may be deleted, sub-only, or the chat has expired. "
                             "Try updating TwitchDownloaderCLI from https://github.com/lay295/TwitchDownloader/releases")
    os.replace(tmp_out, dest)


def top_chat_messages(items, times, t, kre, limit=5):
    lo = bisect.bisect_left(times, t - CHAT_CONTEXT)
    hi = bisect.bisect_right(times, t + CHAT_CONTEXT)
    groups = {}
    for _t, user, body in items[lo:hi]:
        text = re.sub(r"\s+", " ", body.strip())
        if not text or text.startswith("!") or len(text) > 220:
            continue
        key = text.casefold()
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"user": user, "text": text, "count": 0,
                               "hype": bool(kre and kre.search(text))}
        g["count"] += 1
    ranked = sorted(groups.values(),
                    key=lambda g: (g["count"] * 2 + (4 if g["hype"] else 0) + (1 if len(g["text"]) <= 40 else 0)),
                    reverse=True)
    return [{"user": g["user"], "text": g["text"][:140], "count": g["count"]} for g in ranked[:limit]]


def analyze_twitch(job, video_id, meta, extra_keywords, max_clips, refresh, rs, re_):
    cli = find_twitch_cli()
    if not cli:
        raise UserError("TwitchDownloaderCLI was not found, so Twitch chat can't be downloaded.",
                        "twitch_cli_missing", hint=TWITCH_CLI_HINT)
    CACHE_DIR.mkdir(exist_ok=True)
    chat_path = CACHE_DIR / f"chat_{video_id}.json"
    if refresh and chat_path.exists():
        chat_path.unlink()
    if chat_path.exists() and chat_path.stat().st_size > 256:
        job_log(job, "Using cached chat log (tick 'Force fresh chat download' to refresh).")
        job_progress(job, 55, "Using cached chat log")
    else:
        download_chat(job, cli, video_id, chat_path)
    check_cancel(job)

    job_progress(job, 58, "Parsing chat log")
    try:
        with open(chat_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        log_exception("SCAN", exc, f"chat file {chat_path} unreadable: ")
        chat_path.unlink(missing_ok=True)
        raise UserError(f"Chat file could not be read ({exc}). It was deleted - please scan again.", "chat_parse")
    comments = data.get("comments") or data.get("Comments") or []
    items_all = []
    for c in comments:
        try:
            t = float(c.get("content_offset_seconds") or 0)
            body = (c.get("message") or {}).get("body") or ""
            cm = c.get("commenter") or {}
            user = cm.get("display_name") or cm.get("name") or "user"
        except Exception:
            continue
        if body and t >= 0:
            items_all.append((t, user, body))
    if not items_all:
        raise UserError("No chat messages were found for this VOD (chat may be disabled or expired).", "no_chat")
    items_all.sort(key=lambda x: x[0])
    times_all = [x[0] for x in items_all]

    # ---- keep only the requested [rs, re_] window BEFORE baseline / peak detection ----
    lo = bisect.bisect_left(times_all, rs)
    hi = bisect.bisect_right(times_all, re_)
    items = items_all[lo:hi]
    job_log(job, f"Loaded {len(items_all):,} chat messages; {len(items):,} are inside "
                 f"{fmt_hms(rs)} -> {fmt_hms(re_)}.")
    if not items:
        raise UserError(f"No chat messages fall inside {fmt_hms(rs)} -> {fmt_hms(re_)}. "
                        f"Widen Scan From / Scan To, or press Reset Range to scan the whole VOD.",
                        "no_chat_in_range")

    keywords = list(DEFAULT_KEYWORDS) + list(extra_keywords)
    kre = build_keyword_regex(keywords)

    job_progress(job, 66, "Scoring chat spikes")
    span = re_ - rs
    nb = int(span // STEP_SECONDS) + 2
    bins = [0] * nb
    kbins = [0] * nb
    for t, _u, body in items:
        b = int((t - rs) // STEP_SECONDS)
        if b < 0 or b >= nb:
            continue
        bins[b] += 1
        if kre and kre.search(body):
            kbins[b] += 1
    nw = nb - 1
    wc = [bins[i] + bins[i + 1] for i in range(nw)]
    wk = [kbins[i] + kbins[i + 1] for i in range(nw)]
    valid = [i for i in range(nw) if rs + (i + 1) * STEP_SECONDS <= re_ + 1e-6]
    if not valid:
        valid = [0]
    baseline = max(BASELINE_FLOOR, sum(wc[i] for i in valid) / len(valid))
    job_log(job, f"Baseline chat speed in range: {baseline:.1f} messages per {BUCKET_SECONDS}s.")

    raw = [0.0] * nw
    for i in valid:
        if wc[i] >= 3:
            raw[i] = (wc[i] / baseline) * (1 + 1.5 * (wk[i] / wc[i]))
    max_raw = max(raw) or 1.0
    order = sorted(valid, key=lambda i: raw[i], reverse=True)
    chosen = []
    for i in order:
        if raw[i] <= 0 or len(chosen) >= max_clips:
            break
        center = rs + (i + 1) * STEP_SECONDS
        if all(abs(center - (rs + (j + 1) * STEP_SECONDS)) >= MERGE_WINDOW for j in chosen):
            chosen.append(i)
    job_progress(job, 80, "Collecting chat highlights")

    moments = []
    for rank, i in enumerate(chosen, start=1):
        center = rs + (i + 1) * STEP_SECONDS
        score = int(round(100 * raw[i] / max_raw))
        moments.append({
            "id": f"m{rank}", "rank": rank, "t": float(center), "timestamp": fmt_hms(center),
            "score": score, "multiplier": round(wc[i] / baseline, 1), "msgs_10s": wc[i],
            "kw_pct": int(round(100 * wk[i] / max(1, wc[i]))),
            "chat": top_chat_messages(items_all, times_all, center, kre),
            "source": "chat", "chart_y": float(score),
        })

    g = max(1, math.ceil(len(valid) / 700))
    points = []
    for s in range(0, len(valid), g):
        idx = valid[s:s + g]
        mid = rs + (sum(idx) / len(idx) + 1) * STEP_SECONDS
        points.append([round(mid, 1), round(100 * max(raw[k] for k in idx) / max_raw, 1)])
    timeline = {"label": "Chat velocity x hype", "points": points, "duration": meta["duration"],
                "start": rs, "end": re_}
    return moments, timeline, []

# --------------------------------------------------------------------------
# YouTube: "Most Replayed" heatmap + comment timestamps
# --------------------------------------------------------------------------
TS_RE = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?([0-5]?\d):([0-5]\d)(?![\d:])(?!\s?[AaPp]\.?[Mm]\b)")


def extract_comment_timestamps(comments, duration):
    found = []
    for c in comments or []:
        text = c.get("text") or ""
        hits = []
        for m in TS_RE.finditer(text):
            sec = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            if 0 <= sec <= duration:
                hits.append(sec)
        if not hits or len(hits) >= 5:      # 5+ timestamps = a chapter list, not a callout
            continue
        for sec in set(hits):
            found.append({"t": sec, "likes": int(c.get("like_count") or 0),
                          "text": re.sub(r"\s+", " ", text).strip()[:160],
                          "author": c.get("author") or ""})
    return found


def cluster_comment_timestamps(found, gap=8):
    found = sorted(found, key=lambda x: x["t"])
    clusters, cur = [], []
    for f in found:
        if cur and f["t"] - cur[-1]["t"] > gap:
            clusters.append(cur)
            cur = []
        cur.append(f)
    if cur:
        clusters.append(cur)
    out = []
    for cl in clusters:
        best = max(cl, key=lambda x: x["likes"] + 1)
        uniq = {}
        for x in sorted(cl, key=lambda x: x["likes"], reverse=True):
            uniq.setdefault(x["text"], x)
        top = list(uniq.values())[:3]
        out.append({"t": best["t"], "n": len(cl), "likes": sum(x["likes"] for x in cl),
                    "comments": [{"text": x["text"], "likes": x["likes"], "author": x["author"]} for x in top]})
    return out


def analyze_youtube(job, url, info, meta, max_clips, use_comments, rs, re_):
    warnings = []
    dur = meta["duration"]
    heat = [h for h in (info.get("heatmap") or []) if h.get("end_time") is not None]
    clusters = []
    if use_comments:
        job_progress(job, 35, "Reading top comments for timestamps")
        job_log(job, "Fetching top comments (this can take 10-40 seconds)...")
        try:
            cinfo = fetch_info(url, comments=True)
            comments = cinfo.get("comments") or []
            found = [f for f in extract_comment_timestamps(comments, dur) if rs <= f["t"] <= re_]
            clusters = cluster_comment_timestamps(found)
            job_log(job, f"Scanned {len(comments)} comments, {len(found)} timestamp mentions inside the range.")
            if not comments:
                warnings.append({"level": "info", "message": "No comments were available (comments may be disabled)."})
        except UserError as exc:
            job_log(job, f"Comment scan skipped: {exc.message}", "warn")
            warnings.append({"level": "info", "message": "Comment timestamp scan failed, using heatmap only."})
    check_cancel(job)
    job_progress(job, 70, "Finding replay peaks")

    segs = [(float(h["start_time"]), float(h["end_time"]), float(h.get("value") or 0)) for h in heat]
    overlap = [i for i, s in enumerate(segs) if s[1] > rs and s[0] < re_]
    if not heat:
        warnings.insert(0, {
            "level": "warn", "code": "no_heatmap",
            "message": "This video has no 'Most Replayed' heatmap data. YouTube only shows it on videos "
                       "with enough views, and not on very new or very small videos."})
    elif not overlap:
        warnings.insert(0, {"level": "warn", "message": "The heatmap has no segments inside the chosen range."})
    moments = []
    timeline = None
    seg_len = 0.0

    if segs and overlap:
        seg_len = dur / len(segs)
        vmax = max(segs[i][2] for i in overlap) or 1.0
        cands = []
        ov = set(overlap)
        for i in overlap:
            if i < 1:
                continue                                   # skip segment 0: intro replays inflate it
            v = segs[i][2]
            prev = segs[i - 1][2]
            nxt = segs[i + 1][2] if i + 1 < len(segs) else -1
            if v > 0 and v >= prev and v >= nxt:
                cands.append(i)
        cands.sort(key=lambda i: segs[i][2], reverse=True)
        min_dist = max(MERGE_WINDOW, 1.5 * seg_len)
        picked = []
        for i in cands:
            mid = (segs[i][0] + segs[i][1]) / 2
            if all(abs(mid - (segs[j][0] + segs[j][1]) / 2) >= min_dist for j in picked):
                picked.append(i)
            if len(picked) >= max_clips * 2:
                break
        used = set()
        refined_count = 0
        for i in picked:
            s, e, v = segs[i]
            t = clamp((s + e) / 2, rs, re_)
            refined = False
            near = [k for k, c in enumerate(clusters) if s - 10 <= c["t"] <= e + 10 and k not in used]
            if near:
                k = max(near, key=lambda k: clusters[k]["likes"] + clusters[k]["n"] * 5)
                t = float(clusters[k]["t"])
                used.add(k)
                refined = True
                refined_count += 1
            reach = seg_len / 2 + 15
            hits = [c for c in clusters if abs(c["t"] - t) <= reach]
            n = sum(c["n"] for c in hits)
            norm = 100.0 * v / vmax
            bonus = min(15, round(4 * math.log2(1 + n))) if n else 0
            cm = []
            for c in sorted(hits, key=lambda c: c["likes"] + c["n"], reverse=True):
                cm.extend(c["comments"])
            moments.append({
                "t": round(t, 1), "score": int(min(100, round(norm + bonus))), "intensity": int(round(norm)),
                "mentions": n, "comments": cm[:3], "source": "heatmap", "refined": refined,
                "seg": [round(s, 1), round(e, 1)], "_n": n,
            })
        for k, c in enumerate(clusters):
            if k in used:
                continue
            if all(abs(c["t"] - m["t"]) > seg_len / 2 + 15 for m in moments) and (c["n"] >= 2 or c["likes"] >= 15):
                moments.append({
                    "t": float(c["t"]), "score": int(min(70, 30 + 8 * c["n"])), "intensity": None,
                    "mentions": c["n"], "comments": c["comments"][:3], "source": "comments",
                    "refined": False, "seg": None, "_n": c["n"],
                })
        if seg_len > 60:
            warnings.append({"level": "info", "code": "coarse_heatmap", "message":
                             f"On a video this long the heatmap is coarse (~{int(seg_len)}s per segment), so peak "
                             f"timestamps are approximate"
                             + (f"; {refined_count} were snapped to exact times viewers mentioned in comments."
                                if refined_count else ". Use the trim buttons or longer buffers to catch the moment.")})
        pts = [[round((segs[i][0] + segs[i][1]) / 2, 1), round(100 * segs[i][2] / vmax, 1)] for i in overlap]
        timeline = {"label": "Replay intensity", "points": pts, "duration": dur, "start": rs, "end": re_}

        def val_at(t):
            for i in overlap:
                s, e, v = segs[i]
                if s <= t <= e:
                    return round(100 * v / vmax, 1)
            return 0.0
        for m in moments:
            m["chart_y"] = float(m["intensity"] if m["intensity"] is not None else val_at(m["t"]))
    elif clusters:
        for c in clusters:
            if c["n"] >= 2 or c["likes"] >= 15:
                moments.append({
                    "t": float(c["t"]), "score": int(min(70, 30 + 8 * c["n"])), "intensity": None,
                    "mentions": c["n"], "comments": c["comments"][:3], "source": "comments",
                    "refined": False, "seg": None, "_n": c["n"], "chart_y": float(min(70, 30 + 8 * c["n"])),
                })
        span = max(1.0, re_ - rs)
        nb = int(clamp(span // 10 + 1, 10, 120))
        hist = [0] * nb
        for c in clusters:
            hist[min(nb - 1, int((c["t"] - rs) / span * nb))] += c["n"]
        hm = max(hist) or 1
        timeline = {"label": "Comment callouts",
                    "points": [[round(rs + (i + .5) * span / nb, 1), round(100 * h / hm, 1)] for i, h in enumerate(hist)],
                    "duration": dur, "start": rs, "end": re_}
        if moments:
            warnings.append({"level": "info", "message": "Showing moments viewers called out in comments instead."})

    moments.sort(key=lambda m: (m["score"], m.get("intensity") or 0, m["_n"]), reverse=True)
    moments = moments[:max_clips]
    for rank, m in enumerate(moments, start=1):
        m.pop("_n", None)
        m["id"] = f"m{rank}"
        m["rank"] = rank
        m["timestamp"] = fmt_hms(m["t"])
    return moments, timeline, warnings


# --------------------------------------------------------------------------
# Scan job
# --------------------------------------------------------------------------
def scan_worker(job, params):
    url = params["url"]
    platform, vid = detect_url(url)
    job["platform"] = platform
    max_clips = int(clamp(to_float(params.get("max_clips"), 15), 1, MAX_CLIPS_LIMIT))
    job_progress(job, 2, "Fetching video info")
    job_log(job, f"Detected {platform.title()} link ({vid}). Fetching metadata...")
    info = fetch_info(canonical_url(platform, vid))
    meta = build_meta(platform, vid, info)
    dur = meta["duration"]

    # ---- scan range (blank = whole VOD) ----
    rs = params.get("range_start") or 0.0
    re_ = params.get("range_end")
    extra_warnings = []
    if rs >= dur - 1:
        raise UserError(f"Scan From ({fmt_hms(rs)}) is at or past the end of this video ({meta['duration_hms']}).",
                        "bad_range")
    if re_ is None:
        re_ = dur
    elif re_ > dur:
        extra_warnings.append({"level": "info", "message":
                               f"Scan To ({fmt_hms(re_)}) is beyond the end of the video, using {meta['duration_hms']}."})
        re_ = dur
    if re_ - rs < 20:
        raise UserError("The scan range must be at least 20 seconds long.", "bad_range")
    custom = rs > 0.5 or re_ < dur - 0.5
    rng = {"start": rs, "end": re_, "custom": custom, "start_hms": fmt_hms(rs), "end_hms": fmt_hms(re_)}

    meta["export_folder"] = pick_export_folder(meta)
    job["meta"] = meta
    job_log(job, f"{meta['title']} - {meta['channel']} ({meta['duration_hms']})")
    if custom:
        job_log(job, f"Scan range: {fmt_hms(rs)} -> {fmt_hms(re_)}", "ok")
    job_progress(job, 5, "Analysing")
    check_cancel(job)

    if platform == "twitch":
        extra = parse_keywords(params.get("keywords"))
        moments, timeline, warnings = analyze_twitch(job, vid, meta, extra, max_clips,
                                                     bool(params.get("refresh_chat")), rs, re_)
    else:
        moments, timeline, warnings = analyze_youtube(job, meta["url"], info, meta, max_clips,
                                                      bool(params.get("use_comments", True)), rs, re_)
    warnings = extra_warnings + warnings
    if len(moments) < max_clips:
        warnings.append({"level": "info", "message":
                         f"Found {len(moments)} of the {max_clips} clips you asked for: that's every distinct peak in "
                         f"this {'range' if custom else 'VOD'} (moments closer than {MERGE_WINDOW}s are merged into one)."})

    # ---- saved scan JSON + already-clipped check ----
    key = scan_key(platform, vid)
    saved = read_scan_json(key) or {}
    records = saved.get("clips") or []
    attach_clips(meta, moments, records)
    scan_id = uuid.uuid4().hex[:12]
    scan = {"key": key, "meta": meta, "platform": platform, "moments": {m["id"]: m for m in moments},
            "range": rng, "timeline": timeline, "warnings": warnings, "clips": records,
            "created_at": saved.get("created_at") or datetime.now().isoformat(timespec="seconds"),
            "created": time.time(), "cam_detect": saved.get("cam_detect"), "max_clips": max_clips}
    SCANS[scan_id] = scan
    saved_ok = save_scan_safely(scan)
    n_clipped = sum(1 for m in moments if m.get("clipped"))
    job["result"] = scan_result_payload(scan_id, scan)
    job["result"]["saved"] = saved_ok
    job_log(job, f"Found {len(moments)} peak moments"
                 + (f" ({n_clipped} already clipped in exports/)." if n_clipped else "."), "ok")
    if saved_ok:
        job_log(job, f"Scan saved to scans/{key}.json")


# --------------------------------------------------------------------------
# Clip cutting + 9:16 split-screen rendering
# --------------------------------------------------------------------------
DEFAULT_CAM = {"x": 0.0, "y": 0.0, "w": 0.26, "h": 0.30}
DEFAULT_GAME = {"x": 0.20, "y": 0.0, "w": 0.60, "h": 1.0}


def clean_box(box, default):
    box = box if isinstance(box, dict) else {}
    w = clamp(to_float(box.get("w"), default["w"]), 0.05, 1.0)
    h = clamp(to_float(box.get("h"), default["h"]), 0.05, 1.0)
    x = clamp(to_float(box.get("x"), default["x"]), 0.0, 1.0 - w)
    y = clamp(to_float(box.get("y"), default["y"]), 0.0, 1.0 - h)
    return {"x": x, "y": y, "w": w, "h": h}


def clean_settings(s):
    s = s if isinstance(s, dict) else {}
    return {
        "split": clamp(to_float(s.get("split"), 0.35), 0.25, 0.60),
        "cam": clean_box(s.get("cam"), DEFAULT_CAM),
        "game": clean_box(s.get("game"), DEFAULT_GAME),
        "title": str(s.get("title") or "").strip()[:120],
        "cam_fit": "fill" if s.get("cam_fit") == "fill" else "fit",
        "aspect": aspect_of(s),
    }


def crop_filter(b):
    return (f"crop=w=trunc(iw*{b['w']:.5f}/2)*2:h=trunc(ih*{b['h']:.5f}/2)*2:"
            f"x=trunc(iw*{b['x']:.5f}):y=trunc(ih*{b['y']:.5f})")


def title_filters(title, work_dir, out_h=1920):
    """drawtext filters (one per line, each centred inside the safe area)."""
    title = re.sub(r"\s+", " ", (title or "").strip())
    if not title:
        return []
    fs, lines = 64, []
    for fs in (64, 56, 48, 42):
        max_chars = max(8, int((TITLE_W - 40) / (fs * 0.64)))
        lines = textwrap.wrap(title, width=max_chars, break_long_words=True)
        if len(lines) <= 2:
            break
    lines = lines[:3]
    font = find_font()
    font_opt = ""
    if font:
        shutil.copyfile(font, work_dir / "font.ttf")    # relative path => no Windows escaping trouble
        font_opt = "fontfile=font.ttf:"
    line_h = int(fs * 1.5)
    out = []
    for i, line in enumerate(lines):
        (work_dir / f"title_{i}.txt").write_text(line, encoding="utf-8")
        out.append(
            f"drawtext={font_opt}textfile=title_{i}.txt:fontsize={fs}:fontcolor=white:"
            f"borderw=3:bordercolor=black@0.9:box=1:boxcolor=black@0.55:boxborderw=16:"
            f"x={TITLE_X}+({TITLE_W}-text_w)/2:y={int(TITLE_Y * out_h / 1920) + i * line_h}")
    return out


def build_vertical_graph(settings, title, work_dir):
    out_h = out_height(aspect_of(settings))
    th = int(round(out_h * settings["split"] / 2.0)) * 2
    th = int(clamp(th, int(out_h * 400 / 1920) // 2 * 2, int(out_h * 1400 / 1920) // 2 * 2))
    bh = out_h - th
    if settings.get("cam_fit", "fit") == "fill":
        # fill: cam covers the whole TOP ZONE, overflow is cropped
        top = [f"[s1]{crop_filter(settings['cam'])},scale=1080:{th}:force_original_aspect_ratio=increase:flags=lanczos,"
               f"crop=1080:{th},setsar=1[top]"]
    else:
        # fit: the WHOLE cam crop is shown (nothing cut off); any leftover space gets a blurred copy of the cam
        top = [f"[s1]{crop_filter(settings['cam'])},setsar=1,split=2[ca][cb]",
               f"[ca]scale=1080:{th}:force_original_aspect_ratio=increase,crop=1080:{th},boxblur=24:2,"
               f"eq=brightness=-0.12[cbg]",
               f"[cb]scale=1080:{th}:force_original_aspect_ratio=decrease:flags=lanczos[cfg]",
               "[cbg][cfg]overlay=x=(W-w)/2:y=(H-h)/2,setsar=1[top]"]
    parts = [
        "[0:v]split=2[s1][s2]",
        *top,
        f"[s2]{crop_filter(settings['game'])},scale=1080:{bh}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop=1080:{bh},setsar=1[bot]",
        "[top][bot]vstack=inputs=2[stk]",
    ]
    chain = title_filters(title, work_dir, out_h)
    parts.append("[stk]" + ",".join(chain + ["format=yuv420p"]) + "[v]")
    return ";".join(parts)


def download_segment(job, scan, start, end, work_dir):
    require_ytdlp()
    ff = find_ffmpeg()
    lg = YtLogger("YT-DLP", job)
    url = scan["meta"]["url"]
    opts = {
        "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True, "verbose": True,
        "format": FORMAT_SELECTOR, "format_sort": FORMAT_SORT, "merge_output_format": "mp4",
        "outtmpl": str(work_dir / "seg.%(ext)s"),
        "download_ranges": download_range_func(None, [(start, end)]),
        "force_keyframes_at_cuts": True,      # frame-accurate start, no frozen first frames
        "retries": 5, "fragment_retries": 5, "socket_timeout": 30, "overwrites": True,
        "logger": lg,
    }
    if ff:
        opts["ffmpeg_location"] = ff
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as exc:
        lg.dump(f"section {start:.0f}-{end:.0f}s of {url} failed")
        log_exception("YT-DLP", exc, f"section download {start:.0f}-{end:.0f}s of {url} failed: ")
        raise UserError("Download failed: " + clean_err(exc), "download_failed",
                        hint="Update yt-dlp (venv\\Scripts\\python -m pip install -U yt-dlp) and try again. "
                             "The full yt-dlp output is printed in the console window.")
    path = None
    try:
        path = (info.get("requested_downloads") or [{}])[0].get("filepath")
    except Exception:
        path = None
    if not path or not os.path.isfile(path):
        files = [p for p in work_dir.glob("seg*")
                 if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov") and ".f" not in p.stem[3:]]
        if not files:
            files = [p for p in work_dir.glob("*") if p.suffix.lower() in (".mp4", ".mkv", ".webm")]
        if not files:
            lg.dump("no output file produced")
            console_log("YT-DLP", f"work dir contents: {[p.name for p in work_dir.iterdir()]}")
            raise UserError("yt-dlp finished but no video file was produced.", "download_failed")
        path = str(max(files, key=lambda p: p.stat().st_size))
    return path


def run_ffmpeg(job, args, duration, p0, p1, stage, cwd):
    ff = find_ffmpeg()
    if not ff:
        raise UserError("FFmpeg was not found.", "ffmpeg_missing", hint=FFMPEG_HINT)
    # -n: never overwrite an existing file
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-n"] + args
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=str(cwd),
                                creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        log_exception("FFMPEG", exc, f"could not start {ff}: ")
        raise UserError(f"Could not start FFmpeg: {exc}", "ffmpeg_failed", hint=FFMPEG_HINT)
    skip = {"frame", "fps", "bitrate", "total_size", "out_time", "out_time_ms", "out_time_us",
            "dup_frames", "drop_frames", "speed", "progress"}
    lines = deque(maxlen=400)
    for line in proc.stdout:
        if job.get("cancel"):
            proc.kill()
            proc.wait()
            raise Cancelled()
        line = line.strip()
        if "=" in line:
            k, v = line.split("=", 1)
            if k in ("out_time_us", "out_time_ms"):
                try:
                    frac = clamp(int(v) / 1e6 / max(duration, 0.1), 0, 1)
                    job_progress(job, p0 + (p1 - p0) * frac, stage)
                except ValueError:
                    pass
                continue
            if k.startswith("stream_") or k in skip:
                continue
        if line:
            lines.append(line)
    rc = proc.wait()
    if rc != 0:
        console_log("FFMPEG", f"FAILED (exit code {rc})\ncommand: {subprocess.list2cmdline(cmd)}\n"
                              f"stderr:\n" + "\n".join(lines))
        raise UserError("FFmpeg failed: " + " | ".join(list(lines)[-15:])[-500:], "ffmpeg_failed",
                        hint="The full FFmpeg command and stderr are printed in the console window.")


def render_outputs(job, src, ss, dur, mode, folder, stem, settings, title, work, base, span, label, as_is=False,
                   as_is_tag="9x16"):
    """Encode one clip from a source file into the requested format(s). ss = start offset inside the source
    (None = whole source). Returns {variant: file_info}. Never overwrites: a taken name gets _v2, _v3..."""
    steps = (["vertical"] if mode in ("vertical", "both") else []) + (["raw"] if mode in ("raw", "both") else [])
    seek = ["-ss", f"{ss:.3f}", "-t", f"{dur:.3f}"] if ss is not None else []
    files = {}
    lo = 0.45
    per = (0.98 - lo) / len(steps)
    for k, step in enumerate(steps):
        p0 = base + span * (lo + per * k)
        p1 = base + span * (lo + per * (k + 1))
        if step == "vertical" and as_is:                 # already 9:16: trim only, keep the picture as it is
            out = unique_path(folder / f"shorts_{as_is_tag}" / f"{stem}_{as_is_tag}.mp4")
            out.parent.mkdir(parents=True, exist_ok=True)
            args = seek + ["-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                           "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p",
                           "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)]
            job_log(job, f"Trimming the 9:16 clip for {label}...")
            run_ffmpeg(job, args, dur, p0, p1, f"Trimming 9:16 - {label}", work)
        elif step == "vertical":
            tag = ASPECTS[aspect_of(settings)][1]
            out = folder / f"shorts_{tag}" / f"{stem}_{tag}.mp4"
            out.parent.mkdir(parents=True, exist_ok=True)
            out = unique_path(out)
            graph = build_vertical_graph(settings, title or settings["title"], work)
            args = seek + ["-i", str(src), "-filter_complex", graph, "-map", "[v]", "-map", "0:a:0?",
                           "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-profile:v", "high",
                           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)]
            job_log(job, f"Rendering {aspect_of(settings)} split-screen for {label}...")
            run_ffmpeg(job, args, dur, p0, p1, f"Rendering {aspect_of(settings)} - {label}", work)
        else:
            out = folder / "raw" / f"{stem}_raw.mp4"
            out.parent.mkdir(parents=True, exist_ok=True)
            out = unique_path(out)
            args = seek + ["-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                           "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p",
                           "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)]
            job_log(job, f"Encoding raw 16:9 clip for {label}...")
            run_ffmpeg(job, args, dur, p0, p1, f"Encoding raw - {label}", work)
        files[step] = file_info(out)
        job_log(job, f"Saved {out.name}", "ok")
    return files


# --------------------------------------------------------------------------
# Clip library + editor (re-render exported clips: trim, format, layout)
# --------------------------------------------------------------------------
def sources_dir():                           # downloaded footage kept for re-edits (size-capped)
    return CACHE_DIR / "sources"
CLIPS_INDEX_NAME = "clips_index.json"        # cache/clips_index.json: how every exported file was made
SOURCES_MAX_BYTES = 8 * 1024 ** 3
INDEX_LOCK = threading.Lock()
OLD_DIR_NAME = "_old"                        # exports/_old/ holds files replaced by an edit
VARIANT_OF_DIR = {"shorts_9x16": "vertical", "shorts_4x5": "vertical", "shorts_1x1": "vertical", "raw": "raw"}
QUICK_NAME_RE = re.compile(r"^quick_(\d{2})h(\d{2})m(\d{2})s-(\d{2})h(\d{2})m(\d{2})s_(9x16|4x5|1x1|raw)(?:_v\d+)?\.mp4$", re.I)
SHORT_TAG_RE = re.compile(r"_(9x16|4x5|1x1)(?:_v\d+)?\.mp4$", re.I)


def clips_index_path():
    return CACHE_DIR / CLIPS_INDEX_NAME


def read_clip_index():
    p = clips_index_path()
    if not p.is_file():
        return {}
    try:
        with open(p, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception as exc:
        log_exception("LIBRARY", exc, "clips index unreadable: ")
        return {}


def index_clips(entries):
    """entries: {rel: info}. Merged into the index (atomic write)."""
    if not entries:
        return
    with INDEX_LOCK:
        d = read_clip_index()
        d.update(entries)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = clips_index_path().with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, clips_index_path())


def prune_sources():
    try:
        files = sorted((p for p in sources_dir().glob("*") if p.is_file()), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while files and total > SOURCES_MAX_BYTES:
            p = files.pop(0)
            total -= p.stat().st_size
            p.unlink(missing_ok=True)
    except Exception as exc:
        log_exception("LIBRARY", exc, "pruning cache/sources failed: ")


def keep_source(seg, platform, vid, start, end):
    """Move the downloaded section into cache/sources so the clip can be re-edited without downloading again."""
    try:
        sources_dir().mkdir(parents=True, exist_ok=True)
        seg = Path(seg)
        dest = sources_dir() / f"{platform}_{vid}_{int(round(start * 10))}-{int(round(end * 10))}{seg.suffix or '.mp4'}"
        if not dest.exists():
            shutil.move(str(seg), str(dest))
        prune_sources()
        return dest.relative_to(CACHE_DIR).as_posix() if dest.exists() else None
    except Exception as exc:
        log_exception("LIBRARY", exc, "could not keep the source footage: ")
        return None


def media_duration(path):
    """Duration in seconds via 'ffmpeg -i' (ffprobe isn't always there on Windows)."""
    ff = find_ffmpeg()
    if not ff:
        return None
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=20,
                           creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", r.stderr or "")
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None
    except Exception:
        return None


def variant_of(rel):
    parts = rel.split("/")
    v = VARIANT_OF_DIR.get(parts[-2]) if len(parts) >= 2 else None
    if v:
        return v
    return "vertical" if SHORT_TAG_RE.search(rel) else "raw"


def legacy_clip_info(rel):
    """Clips made before the index existed: look them up in saved scans, or read times from a Quick Clip name."""
    name = rel.split("/")[-1]
    m = QUICK_NAME_RE.match(name)
    if m:
        g = [int(x) for x in m.groups()[:6]]
        return {"start": g[0] * 3600 + g[1] * 60 + g[2], "end": g[3] * 3600 + g[4] * 60 + g[5]}
    if SCANS_DIR.is_dir():
        for f in SCANS_DIR.glob("scan_*.json"):
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    d = json.load(fh)
            except Exception:
                continue
            for rec in d.get("clips") or []:
                for fi in (rec.get("files") or {}).values():
                    if fi.get("rel") == rel:
                        meta = d.get("meta") or {}
                        return {"start": rec.get("start"), "end": rec.get("end"), "url": meta.get("url"),
                                "platform": meta.get("platform"), "video_id": meta.get("video_id"),
                                "channel": meta.get("channel"), "title": meta.get("title"), "scan_key": d.get("key")}
    return {}


def clip_info(rel, index=None):
    index = read_clip_index() if index is None else index
    info = dict(index.get(rel) or {})
    if not info.get("start") and info.get("start") != 0:
        for k, v in legacy_clip_info(rel).items():
            info.setdefault(k, v)
    info["rel"] = rel
    info["variant"] = variant_of(rel)
    return info


def find_local_source(info, start, end, index):
    """A file on disk that covers [start, end] of the VOD: kept source footage, or a raw 16:9 export of it."""
    tol = 0.25
    cands = []
    if info.get("source"):
        cands.append((CACHE_DIR / info["source"], info.get("src_start", info.get("start")), info.get("src_end", info.get("end"))))
    vid = info.get("video_id")
    for rel, e in index.items():                    # any kept source / raw export of the same VOD covering it
        if vid and e.get("video_id") == vid and e.get("start") is not None:
            if e.get("source"):
                cands.append((CACHE_DIR / e["source"], e.get("src_start", e["start"]), e.get("src_end", e["end"])))
            if e.get("variant") == "raw":
                cands.append((EXPORT_DIR / rel, e["start"], e["end"]))
    if info.get("variant") == "raw" and info.get("start") is not None:
        cands.append((EXPORT_DIR / info["rel"], info["start"], info["end"]))
    for path, s0, e0 in cands:
        if s0 is None or e0 is None or not path.is_file():
            continue
        if s0 - tol <= start and end <= e0 + tol:
            return path, max(0.0, start - s0)
    return None, None


def list_library():
    index = read_clip_index()
    out = []
    if not EXPORT_DIR.is_dir():
        return out
    for p in EXPORT_DIR.rglob("*.mp4"):
        try:
            rel = p.relative_to(EXPORT_DIR).as_posix()
        except ValueError:
            continue
        if rel.split("/")[0] == OLD_DIR_NAME:
            continue
        info = clip_info(rel, index)
        st = p.stat()
        start, end = info.get("start"), info.get("end")
        local_raw = info["variant"] == "raw"
        has_src = bool(info.get("source")) and (CACHE_DIR / info["source"]).is_file()
        out.append({
            "rel": rel, "url": "/exports/" + quote(rel) + f"?v={int(st.st_mtime)}", "size": st.st_size,
            "mtime": st.st_mtime, "variant": info["variant"], "folder": rel.split("/")[0],
            "channel": info.get("channel") or rel.split("/")[0].rsplit("_", 1)[0].replace("_", " "),
            "title": info.get("title") or "", "start": start, "end": end,
            "length": round(end - start, 1) if (start is not None and end is not None) else None,
            "vod_url": info.get("url"), "mode_made": info.get("mode"), "kind": info.get("kind"),
            "aspect": ({"9x16": "9:16", "4x5": "4:5", "1x1": "1:1"}[SHORT_TAG_RE.search(rel).group(1).lower()]
                       if SHORT_TAG_RE.search(rel) else "16:9"),
            "editable_without_download": has_src or local_raw,
            "can_download": bool(info.get("url")) and start is not None,
        })
    out.sort(key=lambda c: c["mtime"], reverse=True)
    return out


def edit_clip_worker(job, p):
    """Re-render an exported clip: new trim, format and/or layout. Uses kept footage or a raw 16:9 copy when they
    cover the new times (no download), otherwise downloads only that part again."""
    rel = p["rel"]
    index = read_clip_index()
    info = clip_info(rel, index)
    orig = EXPORT_DIR / rel
    folder = EXPORT_DIR / rel.split("/")[0]
    name = rel.split("/")[-1]
    stem = re.sub(r"_(9x16|4x5|1x1|raw)(?:_v\d+)?\.mp4$", "", name, flags=re.I)
    tag_m = SHORT_TAG_RE.search(name)
    known = info.get("start") is not None and info.get("end") is not None
    work = Path(tempfile.mkdtemp(prefix="edit_", dir=str(CACHE_DIR)))
    try:
        job_progress(job, 2, "Finding the footage", True)
        as_is = False
        if p["relative"] or not known:
            # times are inside this file (no VOD times known): only a raw 16:9 file has the full frame
            length = media_duration(orig) or 0
            s, e = clamp(p["start"], 0, max(0, length - 1)), clamp(p["end"], 0, length or p["end"])
            if e - s < 1:
                raise UserError("The edited clip must be at least 1 second long.", "bad_range")
            as_is = info["variant"] != "raw"
            if as_is and p["mode"] != "vertical":
                raise UserError("This 9:16 clip has no saved full-frame footage and PeakCuts doesn't know which VOD "
                                "it came from, so it can only be trimmed (kept as 9:16), not turned into 16:9.", "no_source",
                                hint="Re-cut it from its moment card or with Quick Clip, then every format works.")
            src, ss, abs_s, abs_e = orig, s, None, None
            job_log(job, f"Re-rendering {name} from {fmt_hms(s)} to {fmt_hms(e)} of the file itself (no download).")
        else:
            s, e = p["start"], p["end"]
            if e - s < 1:
                raise UserError("The edited clip must be at least 1 second long.", "bad_range")
            src, ss = find_local_source(info, s, e, index)
            if src is None and e - s > QUICK_MAX_LEN:
                raise UserError(f"A downloaded edit can be at most {QUICK_MAX_LEN // 60} minutes long.", "bad_range")
            abs_s, abs_e = s, e
            if src is not None:
                job_log(job, f"Using footage already on your PC ({src.name}) - no download needed.", "ok")
            else:
                if not info.get("url"):
                    raise UserError("The new times go outside the footage on your PC and PeakCuts doesn't know the "
                                    "video link to download more.", "no_source",
                                    hint="Keep the trim inside the original clip, or re-cut it with Quick Clip.")
                job_log(job, f"Downloading just {fmt_hms(s)} -> {fmt_hms(e)} again from {info['url']}")
                job_progress(job, 5, "Downloading section", True)
                seg = download_segment(job, {"meta": {"url": info["url"]}}, s, e, work)
                src, ss = Path(seg), None
                kept = keep_source(seg, info.get("platform"), info.get("video_id"), s, e)   # next edit: no download
                if kept:
                    src = CACHE_DIR / kept
                    info.update({"source": kept, "src_start": s, "src_end": e})
        settings = p["settings"]
        layout = "your current layout"
        if p["layout"] == "clip" and info.get("settings"):
            settings = clean_settings({**info["settings"], "title": settings["title"], "aspect": settings["aspect"]})
            layout = "the layout this clip was made with"
        elif p["layout"] == "clip" and info.get("channel"):
            pr = get_preset(info.get("platform"), info["channel"])
            if pr and pr.get("cam"):
                settings = clean_settings({"split": pr.get("split"), "cam": pr["cam"], "game": pr.get("game"),
                                           "cam_fit": pr.get("cam_fit"), "title": settings["title"],
                                           "aspect": settings["aspect"]})
                layout = f"{info['channel']}'s saved preset"
        if p["mode"] in ("vertical", "both"):
            job_log(job, f"9:16 layout: {layout}")
        check_cancel(job)
        job_progress(job, 40, "Encoding", False)
        title = p["title"] if p["title"] is not None else (info.get("hook_title") or "")
        if abs_s is not None and stem.lower().startswith("quick_"):     # Quick Clip names carry their times
            stem = f"quick_{fmt_file(abs_s)}-{fmt_file(abs_e)}"
        with RENDER_LOCK:
            files = render_outputs(job, src, ss, e - s, p["mode"], folder, stem, settings, title, work,
                                   0.0, 100.0, f"edit of {name}", as_is=as_is,
                                   as_is_tag=tag_m.group(1).lower() if tag_m else "9x16")
        moved = None
        if p["replace"]:
            dest = unique_path(EXPORT_DIR / OLD_DIR_NAME / rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(orig), str(dest))
            moved = dest.relative_to(EXPORT_DIR).as_posix()
            job_log(job, f"Old file moved to exports/{moved}", "ok")
        new_entries = {}
        for v, f in files.items():
            new_entries[f["rel"]] = {**{k: info.get(k) for k in ("url", "platform", "video_id", "channel", "title",
                                                                  "scan_key", "moment_id", "source", "src_start",
                                                                  "src_end")},
                                     "start": abs_s, "end": abs_e, "variant": v, "mode": p["mode"],
                                     "settings": {"split": settings["split"], "cam": settings["cam"],
                                                  "game": settings["game"], "cam_fit": settings.get("cam_fit"), "aspect": aspect_of(settings)},
                                     "hook_title": title, "edited_from": rel,
                                     "created": datetime.now().isoformat(timespec="seconds")}
            if abs_s is None:                     # times unknown: remember it was trimmed from this file
                new_entries[f["rel"]]["note"] = f"trimmed {fmt_hms(s)}-{fmt_hms(e)} of {name}"
        index_clips(new_entries)
        job["result"] = {"files": files, "moved": moved, "layout": layout if p["mode"] != "raw" else None,
                         "start": s, "end": e, "folder": folder.relative_to(EXPORT_DIR).as_posix()}
        job_log(job, f"Done - edited clip saved ({', '.join(f['rel'] for f in files.values())})", "ok")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def process_clips(job, scan, clips, settings):
    ff = find_ffmpeg()
    if not ff:
        raise UserError("FFmpeg was not found.", "ffmpeg_missing", hint=FFMPEG_HINT)
    CACHE_DIR.mkdir(exist_ok=True)
    meta = scan["meta"]
    folder = EXPORT_DIR / (meta.get("export_folder") or pick_export_folder(meta))
    n = len(clips)
    job_progress(job, 0, "Waiting for render slot" if RENDER_LOCK.locked() else "Starting", True)
    if RENDER_LOCK.locked():
        job_log(job, "Another render is running - waiting for it to finish...")
    results, failures = [], []
    with RENDER_LOCK:
        for idx, clip in enumerate(clips):
            check_cancel(job)
            m = scan["moments"][clip["moment_id"]]
            base = 100.0 * idx / n
            span = 100.0 / n
            label = f"clip {idx + 1}/{n} (#{m['rank']} @ {m['timestamp']})"
            work = Path(tempfile.mkdtemp(prefix="cut_", dir=str(CACHE_DIR)))
            try:
                dur = clip["end"] - clip["start"]
                job_log(job, f"Downloading only the needed section for {label}: "
                             f"{fmt_hms(clip['start'])} -> {fmt_hms(clip['end'])} ({int(dur)}s)")
                job_progress(job, base + span * 0.02, f"Downloading section - {label}", True)
                seg = download_segment(job, scan, clip["start"], clip["end"], work)
                check_cancel(job)
                job_progress(job, base + span * 0.45, f"Encoding - {label}", False)
                mode = clip["mode"]
                stem = m.get("file_stem") or f"{m['rank']:02d}_{fmt_file(m['t'])}_hype{m['score']}"
                title = clip["title"] or settings["title"]
                files = render_outputs(job, seg, None, dur, mode, folder, stem, settings, title, work, base, span, label)
                # keep the footage + remember how each file was made, so it can be edited later without downloading
                src_rel = keep_source(seg, meta.get("platform"), meta.get("video_id"), clip["start"], clip["end"])
                made = {"url": meta.get("url"), "platform": meta.get("platform"), "video_id": meta.get("video_id"),
                        "channel": meta.get("channel"), "title": meta.get("title"), "scan_key": scan.get("key"),
                        "moment_id": clip["moment_id"], "start": round(clip["start"], 3), "end": round(clip["end"], 3),
                        "source": src_rel, "src_start": round(clip["start"], 3), "src_end": round(clip["end"], 3),
                        "mode": mode, "hook_title": title,
                        "settings": {"split": settings["split"], "cam": settings["cam"], "game": settings["game"],
                                     "cam_fit": settings.get("cam_fit"), "aspect": aspect_of(settings)},
                        "created": datetime.now().isoformat(timespec="seconds")}
                try:
                    index_clips({f["rel"]: {**made, "variant": v} for v, f in files.items()})
                except Exception as exc:
                    log_exception("LIBRARY", exc, "could not update the clips index: ")
                record_clip(scan, m, clip, mode, files)
                results.append({"moment_id": clip["moment_id"], "rank": m["rank"], "files": files})
            except Cancelled:
                raise
            except UserError as exc:
                log_exception("CUT", exc, f"{label} failed [{exc.code}]: ")
                failures.append({"moment_id": clip["moment_id"], "message": exc.message})
                job_log(job, f"Failed {label}: {exc.message}", "error")
                if exc.code in ("ffmpeg_missing", "ytdlp_missing"):
                    raise
            except Exception as exc:  # noqa
                log_exception("CUT", exc, f"{label} crashed: ")
                failures.append({"moment_id": clip["moment_id"], "message": f"Unexpected error: {exc}"})
                job_log(job, f"Failed {label}: {exc}", "error")
            finally:
                shutil.rmtree(work, ignore_errors=True)
    if not results:
        raise UserError(failures[0]["message"] if failures else "Nothing was exported.", "export_failed")
    job["result"] = {"clips": results, "failures": failures, "folder": folder.relative_to(EXPORT_DIR).as_posix()}
    job_log(job, f"Done - {len(results)} clip(s) exported to exports/{job['result']['folder']}", "ok")


QUICK_MAX_LEN = 600     # longest Quick Clip, seconds


def quick_layout(job, meta, url, t_center, settings, client_channel):
    """9:16 layout for a Quick Clip: the streamer's saved preset > the current layout if it's the same streamer >
    webcam auto-detection at that moment > the current layout."""
    title = settings["title"]
    p = get_preset(meta["platform"], meta["channel"])
    if p and p.get("cam"):
        s = clean_settings({"split": p.get("split"), "cam": p["cam"], "game": p.get("game"),
                            "cam_fit": p.get("cam_fit"), "title": title, "aspect": settings["aspect"]})
        return s, f"{meta['channel']}'s saved preset", p.get("cam_mode")
    if client_channel and str(client_channel).casefold() == str(meta["channel"]).casefold():
        return settings, "your current layout (same streamer)", None
    try:
        job_progress(job, 3, "Detecting the webcam for the 9:16 layout", True)
        job_log(job, f"No saved preset for {meta['channel']} - auto-detecting the webcam at {fmt_hms(t_center)}...")
        res = detect_cam(url, max(0.0, t_center - 1.6), None, None, settings["aspect"])
        s = clean_settings({"split": res["split"], "cam": res["cam"], "game": res["game"],
                            "cam_fit": res.get("cam_fit"), "title": title, "aspect": settings["aspect"]})
        return s, f"auto-detected {'Boxed Cam' if res['mode'] == 'boxed_cam' else 'Green-Screen Cam'}", res["mode"]
    except UserError as exc:
        job_log(job, f"Webcam auto-detect skipped ({exc.message}) - using your current layout.", "warn")
        return settings, "your current layout", None


def quick_clip_worker(job, p):
    """Quick Clip: any link + timestamp -> cut (and render) just that part, no scan needed."""
    platform, vid = detect_url(p["url"])
    url = canonical_url(platform, vid)
    job_progress(job, 1, "Fetching video info", True)
    info = fetch_info(url)
    meta = build_meta(platform, vid, info)
    meta["export_folder"] = pick_export_folder(meta)
    job["meta"] = meta
    dur = meta["duration"]
    start, end = p["start"], p["end"]
    if start >= dur - 1:
        raise UserError(f"{fmt_hms(p.get('typed', start))} is past the end of this video ({meta['duration_hms']}).", "bad_range")
    end = min(end, dur)
    job_log(job, f"{meta['title']} - {meta['channel']}: clipping {fmt_hms(start)} -> {fmt_hms(end)} "
                 f"({int(round(end - start))}s)")
    settings, layout, cam_mode = p["settings"], None, None
    if p["mode"] in ("vertical", "both"):
        settings, layout, cam_mode = quick_layout(job, meta, url, p["t"], p["settings"], p.get("client_channel"))
        job_log(job, f"9:16 layout: {layout}", "ok")
    moment = {"id": "q1", "rank": 0, "t": float(p["t"]), "timestamp": fmt_hms(p["t"]), "score": 0,
              "file_stem": f"quick_{fmt_file(start)}-{fmt_file(end)}"}
    scan = {"key": None, "meta": meta, "platform": platform, "moments": {"q1": moment}, "ephemeral": True, "clips": []}
    clip = {"moment_id": "q1", "start": float(start), "end": float(end), "mode": p["mode"], "title": p["title"]}
    process_clips(job, scan, [clip], settings)
    job["result"].update({"meta": meta, "start": start, "end": end, "layout": layout, "cam_mode": cam_mode,
                          "settings": {"split": settings["split"], "cam": settings["cam"], "game": settings["game"],
                                       "cam_fit": settings.get("cam_fit")}})


def cut_worker(job, scan_id, clips, settings):
    scan = SCANS[scan_id]
    process_clips(job, scan, clips, settings)


# --------------------------------------------------------------------------
# Webcam auto-detection (boxed overlay or borderless green-screen) - OpenCV
# --------------------------------------------------------------------------
CAM_FRAMES = 5
CAM_SPACING = 0.8           # seconds between analysed frames
DETECT_VERSION = 3          # bump when detection changes: older stored detections / presets get re-detected
ANALYSIS_WIDTH = 960        # frames are analysed at this width (results are normalised anyway)
FACE_CASCADE_NAME = "haarcascade_frontalface_default.xml"
OPENCV_HINT = ("Run setup.bat again (it installs opencv-python-headless + numpy), or: "
               "venv\\Scripts\\python -m pip install \"opencv-python-headless>=4.8,<5\" numpy")
_CASCADE = None


def find_face_cascade():
    cands = []
    try:
        cands.append(Path(cv2.data.haarcascades) / FACE_CASCADE_NAME)
    except Exception:
        pass
    cands += [BASE_DIR / FACE_CASCADE_NAME, BASE_DIR / "data" / FACE_CASCADE_NAME]
    for c in cands:
        if c.is_file():
            return str(c)
    return None


def require_opencv():
    if cv2 is None or np is None:
        raise UserError("OpenCV (cv2) / NumPy are not installed, so the webcam can't be auto-detected.",
                        "opencv_missing", hint=OPENCV_HINT)
    if not find_face_cascade():
        raise UserError("OpenCV is installed but haarcascade_frontalface_default.xml was not found.",
                        "opencv_missing",
                        hint="Install opencv-python-headless 4.x (it ships the file), or download "
                             "haarcascade_frontalface_default.xml from https://github.com/opencv/opencv/tree/4.x/data/haarcascades "
                             "and put it next to app.py.")


def face_cascade():
    global _CASCADE
    if _CASCADE is None:
        _CASCADE = cv2.CascadeClassifier(find_face_cascade())
        if _CASCADE.empty():
            _CASCADE = None
            raise UserError("The face detector file could not be loaded.", "opencv_missing", hint=OPENCV_HINT)
    return _CASCADE


def norm_box(x0, y0, x1, y1, W, H):
    x0, x1 = clamp(min(x0, x1), 0, W), clamp(max(x0, x1), 0, W)
    y0, y1 = clamp(min(y0, y1), 0, H), clamp(max(y0, y1), 0, H)
    x0, x1, y0, y1, W, H = (float(v) for v in (x0, x1, y0, y1, W, H))
    return {"x": round(x0 / W, 4), "y": round(y0 / H, 4),
            "w": round(max(1.0, x1 - x0) / W, 4), "h": round(max(1.0, y1 - y0) / H, 4)}


def gameplay_crop(W, H, split, cam=None, out_h=1920):
    """Crop with exactly the BOTTOM ZONE's aspect ratio (1080 x bottom height). Centred on the screen, but slid
    sideways away from the webcam when that keeps more of the cam out - the screen centre (crosshair) always
    stays well inside the crop."""
    th = int(round(out_h * split / 2.0)) * 2
    th = int(clamp(th, int(out_h * 400 / 1920) // 2 * 2, int(out_h * 1400 / 1920) // 2 * 2))
    aspect = 1080.0 / (out_h - th)
    w = min(1.0, aspect * H / W)
    h = min(1.0, (W * w / aspect) / H)
    x = (1 - w) / 2
    if cam and w < 0.999:
        cx0, cx1 = cam["x"], cam["x"] + cam["w"]
        lo, hi = max(0.0, 0.5 - 0.85 * w), min(1.0 - w, 0.5 - 0.15 * w)   # centre stays 15-85 % across the crop
        def overlap(xx):
            return max(0.0, min(xx + w, cx1) - max(xx, cx0))
        best = x
        for cand in (x, clamp(cx1, lo, hi), clamp(cx0 - w, lo, hi)):
            if overlap(cand) < overlap(best) - 1e-6 or (abs(overlap(cand) - overlap(best)) < 1e-6 and abs(cand - x) < abs(best - x)):
                best = cand
        x = best
    return {"x": round(x, 4), "y": round((1 - h) / 2, 4), "w": round(w, 4), "h": round(h, 4)}


EXTRA_CASCADES = ("haarcascade_frontalface_alt2.xml", "haarcascade_profileface.xml")
_EXTRA_CASCADES = None


def extra_cascades():
    """frontalface_alt2 + profileface (shipped with opencv-python) - they find tilted / laughing faces
    the default model misses. Missing files are simply skipped."""
    global _EXTRA_CASCADES
    if _EXTRA_CASCADES is None:
        _EXTRA_CASCADES = []
        base = Path(find_face_cascade()).parent
        for n in EXTRA_CASCADES:
            for p in (base / n, BASE_DIR / n):
                if p.is_file():
                    c = cv2.CascadeClassifier(str(p))
                    if not c.empty():
                        _EXTRA_CASCADES.append(("profile" if "profile" in n else "alt2", c))
                        break
    return _EXTRA_CASCADES


def _longest_run(v):
    """Length of the longest run of True in a 1-D bool array."""
    v = np.asarray(v, dtype=np.int8)
    if not v.any():
        return 0
    d = np.diff(np.concatenate(([0], v, [0])))
    starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
    return int((ends - starts).max())


def detect_streamer_face(grays, colors=None):
    """Step 1 - anchor. Three face models (frontal, frontal-alt2, profile both ways) vote. The streamer's face:
    stays in place across frames, contains skin, and is ALIVE (changes between frames: talking, laughing).
    HUD portraits are frozen, gameplay 'faces' jump around or have no skin."""
    H, W = grays[0].shape
    lo, hi = max(24, int(0.045 * H)), int(0.55 * H)
    detectors = [("default", face_cascade())] + extra_cascades()
    dets = []
    for i, g in enumerate(grays):
        eq = cv2.equalizeHist(g)
        for name, casc in detectors:
            mn = 5 if name == "default" else 4
            for flip in ((False, True) if name == "profile" else (False,)):
                img = cv2.flip(eq, 1) if flip else eq
                faces = casc.detectMultiScale(img, scaleFactor=1.08, minNeighbors=mn, minSize=(lo, lo), maxSize=(hi, hi))
                for (x, y, w, h) in faces:
                    if flip:
                        x = W - x - w
                    dets.append((i, float(x), float(y), float(w), float(h), name))
    clusters = []
    for d in dets:
        cx, cy = d[1] + d[3] / 2, d[2] + d[4] / 2
        for cl in clusters:
            if abs(cx - cl["cx"]) < 0.6 * cl["w"] and abs(cy - cl["cy"]) < 0.6 * cl["w"]:
                cl["items"].append(d)
                n = len(cl["items"])
                cl["cx"] += (cx - cl["cx"]) / n
                cl["cy"] += (cy - cl["cy"]) / n
                break
        else:
            clusters.append({"cx": cx, "cy": cy, "w": d[3], "items": [d]})
    if not clusters:
        return None, 0
    stack = np.stack(grays).astype(np.float32)
    skin = None
    if colors:
        skin = [cv2.inRange(cv2.cvtColor(c, cv2.COLOR_BGR2YCrCb), (0, 135, 85), (255, 180, 135)) > 0 for c in colors]
    for cl in clusters:
        frontal = [d for d in cl["items"] if d[5] != "profile"] or cl["items"]
        cl["box"] = tuple(float(v) for v in np.median(np.array([d[1:5] for d in frontal]), axis=0))
        cl["frames"] = len({d[0] for d in cl["items"]})
        cl["models"] = len({d[5] for d in cl["items"]})
        x, y, w, h = (int(round(v)) for v in cl["box"])
        x0, y0, x1, y1 = max(0, x + w // 5), max(0, y + h // 5), min(W, x + w - w // 5), min(H, y + h - h // 5)
        core = stack[:, y0:y1, x0:x1]
        cl["motion"] = float(core.std(axis=0).mean()) if core.size else 0.0
        cl["skin"] = max((float(s[y0:y1, x0:x1].mean()) for s in skin), default=1.0) if (skin and core.size) else 1.0
        cl["size"] = w
    need = min(2, len(grays))
    good = [c for c in clusters if c["frames"] >= need]
    if not good:                       # only faces that jump around between frames = gameplay, not the streamer
        return None, 0
    any_live = any(c["motion"] >= 1.5 for c in good)
    best = max(good, key=lambda c: (c["skin"] >= 0.2,                          # a face has skin
                                    (c["motion"] >= 1.5) if any_live else True,  # and is alive
                                    min(c["models"], 2), c["frames"], c["size"]))
    if best["skin"] < 0.2 and any(c["skin"] >= 0.2 for c in clusters):
        return None, 0
    return best["box"], best["frames"]


def edge_maps(grays):
    """Edges that stay in place in (almost) every frame = overlay borders, not moving content.
    Split into vertical-ish (Sobel x) and horizontal-ish (Sobel y) edges of the mean frame."""
    k3 = np.ones((3, 3), np.uint8)
    masks = [cv2.dilate(cv2.Canny(cv2.GaussianBlur(g, (3, 3), 0), 40, 120), k3) > 0 for g in grays]
    persistent = np.sum(masks, axis=0) >= max(2, int(round(0.8 * len(grays))))
    mean = np.mean(np.stack(grays).astype(np.float32), axis=0)
    gx = np.abs(cv2.Sobel(mean, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(mean, cv2.CV_32F, 0, 1, ksize=3))
    ev = (persistent & (gx > 40) & (gx > 0.8 * gy)).astype(np.uint8)
    eh = (persistent & (gy > 40) & (gy > 0.8 * gx)).astype(np.uint8)
    ev = cv2.dilate(ev, np.ones((1, 3), np.uint8))      # 1 px tolerance across the line
    eh = cv2.dilate(eh, np.ones((3, 1), np.uint8))
    # cumulative sums -> O(1) coverage of any line segment
    cv_ = np.vstack([np.zeros((1, ev.shape[1]), np.int32), np.cumsum(ev, axis=0, dtype=np.int32)])
    ch_ = np.hstack([np.zeros((eh.shape[0], 1), np.int32), np.cumsum(eh, axis=1, dtype=np.int32)])
    return cv_, ch_


def _vcov(cv_, c, r0, r1):
    c = int(clamp(c, 0, cv_.shape[1] - 1)); r0 = int(clamp(r0, 0, cv_.shape[0] - 1)); r1 = int(clamp(r1, 0, cv_.shape[0] - 1))
    return 0.0 if r1 - r0 < 4 else float(cv_[r1, c] - cv_[r0, c]) / (r1 - r0)


def _hcov(ch_, r, c0, c1):
    r = int(clamp(r, 0, ch_.shape[0] - 1)); c0 = int(clamp(c0, 0, ch_.shape[1] - 1)); c1 = int(clamp(c1, 0, ch_.shape[1] - 1))
    return 0.0 if c1 - c0 < 4 else float(ch_[r, c1] - ch_[r, c0]) / (c1 - c0)


def _candidates(profile, positions, k=6, thr=0.35):
    """Local maxima of an edge-projection profile, strongest first."""
    out = []
    n = len(profile)
    for i in range(n):
        v = profile[i]
        if v < thr:
            continue
        if (i > 0 and profile[i - 1] > v) or (i + 1 < n and profile[i + 1] >= v):
            continue
        out.append((v, positions[i]))
    out.sort(reverse=True)
    return [p for _v, p in out[:k]]


def find_boxed_cam(grays, face):
    """Step 2 - snap to the OUTER edges of a rectangular webcam overlay around the face."""
    H, W = grays[0].shape
    fx, fy, fw, fh = face
    cv_, ch_ = edge_maps(grays)
    W1, H1 = W - 1, H - 1

    def vcands(side):
        r0, r1 = fy, fy + fh                                  # rows that are surely inside the cam
        if side == "L":
            a, b = max(0, int(fx - 5.5 * fw)), int(fx - 0.25 * fw)
        else:
            a, b = int(fx + 1.25 * fw), min(W1, int(fx + fw + 5.5 * fw))
        pos = list(range(a, b + 1))
        cands = _candidates([_vcov(cv_, c, r0, r1) for c in pos], pos) if pos else []
        cands = [(c, "line") for c in cands]
        if (side == "L" and a <= 0) or (side == "R" and b >= W1):
            cands.append((0 if side == "L" else W1, "edge"))
        return cands

    def hcands(side):
        c0, c1 = fx, fx + fw
        if side == "T":
            a, b = max(0, int(fy - 4.5 * fh)), int(fy - 0.15 * fh)
        else:
            a, b = int(fy + 1.5 * fh), min(H1, int(fy + fh + 7.5 * fh))
        pos = list(range(a, b + 1))
        cands = _candidates([_hcov(ch_, r, c0, c1) for r in pos], pos) if pos else []
        cands = [(r, "line") for r in cands]
        if (side == "T" and a <= 0) or (side == "B" and b >= H1):
            cands.append((0 if side == "T" else H1, "edge"))
        return cands

    Ls, Rs, Ts, Bs = vcands("L"), vcands("R"), hcands("T"), hcands("B")
    best = None
    for L, lk in Ls:
        for R, rk in Rs:
            w = R - L
            if w < 2.2 * fw or w > 0.78 * W:
                continue
            for T, tk in Ts:
                for B, bk in Bs:
                    h = B - T
                    if h < 2.0 * fh or h > 0.9 * H or not (0.45 <= w / h <= 2.9):
                        continue
                    kinds = (lk, rk, tk, bk)
                    if sum(k == "line" for k in kinds) < 2:
                        continue
                    cov = [0.85 if lk == "edge" else _vcov(cv_, L, T + 2, B - 2),
                           0.85 if rk == "edge" else _vcov(cv_, R, T + 2, B - 2),
                           0.85 if tk == "edge" else _hcov(ch_, T, L + 2, R - 2),
                           0.85 if bk == "edge" else _hcov(ch_, B, L + 2, R - 2)]
                    # every drawn border line must be long and unbroken (real overlays measure ~0.95)
                    if any(k == "line" and v < 0.7 for k, v in zip(kinds, cov)):
                        continue
                    # A real overlay border runs UNBROKEN right above the head and right under the face/torso.
                    # A gameplay line behind a green-screen streamer is hidden by their body there -> reject.
                    if bk == "line" and _hcov(ch_, B, fx, fx + fw) < 0.7:
                        continue
                    if tk == "line" and _hcov(ch_, T, fx, fx + fw) < 0.7:
                        continue
                    score = (cov[0] * h + cov[1] * h + cov[2] * w + cov[3] * w) / (2 * h + 2 * w)
                    if score < 0.75:
                        continue
                    area = w * h
                    nlines = sum(k == "line" for k in kinds)
                    # near-equal scores: a drawn border line beats the screen edge behind it; among equals prefer
                    # the OUTER rectangle (the overlay border, not a door frame inside the cam)
                    better = best is None or score > best["score"] + 0.04
                    if not better and score > best["score"] - 0.04:
                        better = (nlines, area) > (best["nlines"], best["area"])
                    if better:
                        best = {"box": (L, T, R, B), "score": score, "area": area, "kinds": kinds, "cov": cov,
                                "nlines": nlines}
    return best


def segment_person(colors, face, W, H):
    """GrabCut the keyed streamer (hair, head, headphones, shoulders, body) in 3 of the frames and keep
    the pixels that are 'person' in at least 2 of them. Returns (x0, y0, x1, y1, contour) or None."""
    fx, fy, fw, fh = face
    fcx = fx + fw / 2
    rx0, rx1 = int(max(0, fcx - 3.4 * fw)), int(min(W, fcx + 3.4 * fw))
    ry0, ry1 = int(max(0, fy - 1.4 * fh)), int(min(H, fy + fh + 6.0 * fh))
    pad = int(0.6 * fw)
    ox0, oy0, ox1, oy1 = max(0, rx0 - pad), max(0, ry0 - pad), min(W, rx1 + pad), min(H, ry1 + pad)
    if ox1 - ox0 < 20 or oy1 - oy0 < 20:
        return None
    idx = sorted({0, len(colors) // 2, len(colors) - 1})
    acc = np.zeros((oy1 - oy0, ox1 - ox0), np.uint8)
    used = 0
    for i in idx:
        img = np.ascontiguousarray(colors[i][oy0:oy1, ox0:ox1])
        m = np.full(img.shape[:2], cv2.GC_BGD, np.uint8)

        def put(x0, y0, x1, y1, v):
            a, b = int(clamp(x0 - ox0, 0, m.shape[1])), int(clamp(x1 - ox0, 0, m.shape[1]))
            c, d = int(clamp(y0 - oy0, 0, m.shape[0])), int(clamp(y1 - oy0, 0, m.shape[0]))
            m[c:d, a:b] = v
        put(rx0, ry0, rx1, ry1, cv2.GC_PR_BGD)
        put(fcx - 1.3 * fw, fy + 0.9 * fh, fcx + 1.3 * fw, fy + fh + 3.0 * fh, cv2.GC_PR_FGD)   # shoulders/chest
        put(fx - 0.2 * fw, fy - 0.5 * fh, fx + 1.2 * fw, fy + fh, cv2.GC_PR_FGD)              # head + hair (maybe)
        put(fx + 0.25 * fw, fy + 0.45 * fh, fx + 0.75 * fw, fy + 0.85 * fh, cv2.GC_FGD)        # mouth / chin
        put(fcx - 0.2 * fw, fy + fh, fcx + 0.2 * fw, fy + 1.45 * fh, cv2.GC_FGD)               # neck
        if not ((m == cv2.GC_BGD) | (m == cv2.GC_PR_BGD)).any():
            continue
        bgd, fgd = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
        try:
            cv2.grabCut(img, m, None, bgd, fgd, 4, cv2.GC_INIT_WITH_MASK)
        except cv2.error as exc:
            console_log("DETECT", f"grabCut failed on frame {i}: {exc}")
            continue
        acc += ((m == cv2.GC_FGD) | (m == cv2.GC_PR_FGD)).astype(np.uint8)
        used += 1
    if not used:
        return None
    stable = (acc >= (2 if used >= 2 else 1)).astype(np.uint8)
    stable = cv2.morphologyEx(stable, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    stable = cv2.morphologyEx(stable, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    n, lab, stats, _c = cv2.connectedComponentsWithStats(stable, 8)
    if n <= 1:
        return None
    cx, cy = int(clamp(fcx - ox0, 0, lab.shape[1] - 1)), int(clamp(fy + fh / 2 - oy0, 0, lab.shape[0] - 1))
    k = lab[cy, cx]
    if k == 0:                                        # face centre not segmented: biggest blob touching the face
        fb = lab[int(max(0, fy - oy0)):int(fy + fh - oy0), int(max(0, fx - ox0)):int(fx + fw - ox0)]
        vals, counts = np.unique(fb[fb > 0], return_counts=True)
        if not len(vals):
            return None
        k = int(vals[np.argmax(counts)])
    comp = (lab == k)
    cols, rows = comp.sum(axis=0), comp.sum(axis=1)
    col_ok = np.where(cols >= max(2, 0.08 * fh))[0]   # ignore thin spurs / stray hair lines
    row_ok = np.where(rows >= max(2, 0.08 * fw))[0]
    if not len(col_ok) or not len(row_ok):
        return None
    contours, _h = cv2.findContours(comp.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contour = (max(contours, key=cv2.contourArea) + np.array([[ox0, oy0]])) if contours else None
    return {"box": (ox0 + int(col_ok[0]), oy0 + int(row_ok[0]), ox0 + int(col_ok[-1]) + 1, oy0 + int(row_ok[-1]) + 1),
            "contour": contour, "mask": comp, "off": (ox0, oy0)}


def silhouette_cuts(seg, face):
    """Which sides of the keyed silhouette are cut by a STRAIGHT line = the edge of the camera image
    (e.g. the top of the head cut flat, a shoulder cut vertically). Those are exact camera borders."""
    fx, fy, fw, fh = face
    comp = seg["mask"]
    ox, oy = seg["off"]
    x0, y0, x1, y1 = seg["box"]
    lx0, ly0, lx1, ly1 = x0 - ox, y0 - oy, x1 - ox, y1 - oy
    band = 3
    top = max(_longest_run(comp[r, lx0:lx1]) for r in range(ly0, min(ly1, ly0 + band)))
    bot = max(_longest_run(comp[r, lx0:lx1]) for r in range(max(ly0, ly1 - band), ly1))
    left = max(_longest_run(comp[ly0:ly1, c]) for c in range(lx0, min(lx1, lx0 + band)))
    right = max(_longest_run(comp[ly0:ly1, c]) for c in range(max(lx0, lx1 - band), lx1))
    return {"top": top >= 0.35 * fw, "bottom": bot >= 0.35 * fw, "left": left >= 0.35 * fh, "right": right >= 0.35 * fh}


def _strip_jump(lab, r0, r1, a0, a1, b0, b1):
    """Colour difference (Lab) between two vertical strips over rows r0..r1."""
    H, W = lab.shape[:2]
    r0, r1 = int(max(0, r0)), int(min(H, r1))
    A = lab[r0:r1, int(max(0, a0)):int(min(W, a1))].reshape(-1, 3)
    B = lab[r0:r1, int(max(0, b0)):int(min(W, b1))].reshape(-1, 3)
    return float(np.linalg.norm(A.mean(0) - B.mean(0))) if len(A) and len(B) else 0.0


def snap_camera_edges(colors, face, box, seg, W, H):
    """Refine a green-screen cam box to the camera image's real borders: straight edges that cut the streamer
    (top of the head cut flat, a shoulder cut vertically, the body cut horizontally). A cut has person on the
    inside, no person/skin on the outside, and runs straight across the face / body."""
    fx, fy, fw, fh = face
    x0, y0, x1, y1 = box
    mean = np.mean(np.stack([cv2.cvtColor(c, cv2.COLOR_BGR2GRAY) for c in colors]).astype(np.float32), axis=0)
    gx = np.abs(cv2.Sobel(mean, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(mean, cv2.CV_32F, 0, 1, ksize=3))
    eh = cv2.dilate(((gy > 28) & (gy > gx)).astype(np.uint8), np.ones((3, 1), np.uint8)) > 0
    ev = cv2.dilate(((gx > 28) & (gx > gy)).astype(np.uint8), np.ones((1, 3), np.uint8)) > 0
    mid = colors[len(colors) // 2]
    skin = cv2.inRange(cv2.cvtColor(mid, cv2.COLOR_BGR2YCrCb), (0, 135, 85), (255, 180, 135)) > 0
    lab = cv2.cvtColor(mid, cv2.COLOR_BGR2LAB).astype(np.float32)
    fg = np.zeros((H, W), bool)
    if seg is not None:
        ox, oy = seg["off"]
        m = seg["mask"]
        fg[oy:oy + m.shape[0], ox:ox + m.shape[1]] = m
    person = fg | skin

    def frac(a, r0, r1, c0, c1):
        r0, r1, c0, c1 = int(max(0, r0)), int(min(H, r1)), int(max(0, c0)), int(min(W, c1))
        return float(a[r0:r1, c0:c1].mean()) if (r1 > r0 and c1 > c0) else 0.0

    def jump(r0a, r1a, r0b, r1b, c0, c1):
        A = lab[int(max(0, r0a)):int(max(0, r1a)), int(c0):int(c1)].reshape(-1, 3)
        B = lab[int(min(H, r0b)):int(min(H, r1b)), int(c0):int(c1)].reshape(-1, 3)
        return float(np.linalg.norm(A.mean(0) - B.mean(0))) if len(A) and len(B) else 0.0

    snapped = []
    k = max(3, int(0.15 * fh))
    # TOP - a straight cut through the head (forehead / hair cut off by the camera image)
    c0, c1 = int(fx + 0.1 * fw), int(fx + 0.9 * fw)
    best = None
    for r in range(int(max(y0, fy - 0.35 * fh, k + 1)), int(min(H - k - 2, fy + 0.5 * fh))):
        cov = float(eh[r, c0:c1].mean())
        if cov < 0.75:
            continue
        above, below = frac(skin, r - k, r - 1, c0, c1), frac(skin, r + 2, r + k, c0, c1)
        j = jump(r - k, r - 1, r + 2, r + k, c0, c1)
        if below >= 0.35 and above <= 0.15 and j >= 40 and (best is None or cov * j > best[0]):
            best = (cov * j, r)
    if best and best[1] > y0:
        y0 = best[1]
        snapped.append("top")
    # SIDES - a straight vertical cut through the shoulder / arm (lower part of the body)
    ra, rb = max(y0, fy + 1.2 * fh, y1 - 1.2 * fh), y1          # lower body, where shoulders meet the cam edge
    if rb - ra >= 0.4 * fh:
        kk = max(3, int(0.15 * fw))
        for side in ("left", "right"):
            edge = x0 if side == "left" else x1
            lo_c, hi_c = (edge - 0.1 * fw, edge + 0.7 * fw) if side == "left" else (edge - 0.7 * fw, edge + 0.1 * fw)
            lo_c, hi_c = int(max(kk + 1, lo_c)), int(min(W - kk - 2, hi_c))
            if (side == "left" and x0 <= 0) or (side == "right" and x1 >= W):
                continue                                  # already on the screen edge
            cands = []
            for c in range(lo_c, hi_c + 1):
                cov = float(ev[int(ra):int(rb), c].mean())
                if cov < 0.65:
                    continue
                if side == "right":
                    inner = frac(fg, ra, rb, c - kk, c - 1)
                    j = _strip_jump(lab, ra, rb, c - kk, c - 1, c + 2, c + kk)
                else:
                    inner = frac(fg, ra, rb, c + 2, c + kk)
                    j = _strip_jump(lab, ra, rb, c + 2, c + kk, c - kk, c - 1)
                if inner >= 0.5 and j >= 30:              # person inside, a clear colour change across the line
                    cands.append((cov, c))
            if cands:
                top_cov = max(v for v, _c in cands)
                close = [c for v, c in cands if v >= top_cov - 0.05]
                c = max(close) if side == "right" else min(close)  # outermost of the strongest lines
                if side == "right":
                    x1 = c + 1
                else:
                    x0 = c
                snapped.append(side)
    # BOTTOM - body cut horizontally by the camera image (when it doesn't reach the screen bottom)
    if y1 < H:
        c0, c1 = int(max(x0, fx - 0.8 * fw)), int(min(x1, fx + 1.8 * fw))
        best = None
        for r in range(int(max(fy + 1.5 * fh, y1 - 0.6 * fh)), int(min(H - k - 2, y1 + 0.1 * fh))):
            cov = float(eh[r, c0:c1].mean())
            if cov < 0.7:
                continue
            inner = frac(fg, r - k, r - 1, c0, c1)
            j = jump(r - k, r - 1, r + 2, r + k, c0, c1)
            if inner >= 0.5 and j >= 30 and (best is None or cov > best[0]):
                best = (cov, r)
        if best:
            y1 = best[1] + 1
            snapped.append("bottom")
    return (x0, y0, x1, y1), snapped


def find_greenscreen_cam(colors, face, W, H, seg=None):
    """Step 3 - no border: the webcam = the keyed streamer. Crop to the silhouette; sides where the silhouette
    is cut by a straight line are the camera image's own edges and are used exactly (no padding, no headroom),
    so only as much gameplay is included as the keyed cam itself shows."""
    fx, fy, fw, fh = face
    fcx = fx + fw / 2
    if seg is None:
        seg = segment_person(colors, face, W, H)
    method, cuts = "framing", {}
    if seg is not None:
        sx0, sy0, sx1, sy1 = seg["box"]
        if (sx1 - sx0) >= 1.2 * fw and (sy1 - sy0) >= 1.2 * fh and sx0 <= fx + fw and sx1 >= fx:
            method = "silhouette"
    if method == "silhouette":
        cuts = silhouette_cuts(seg, face)
        x0 = sx0 - (0 if cuts["left"] else 0.06 * fw)
        x1 = sx1 + (0 if cuts["right"] else 0.06 * fw)
        y0 = sy0 - (0 if cuts["top"] else 0.08 * fh)       # small hair margin only for a round (uncut) head top
        y1 = sy1 + (0 if cuts["bottom"] else 0.05 * fh)
        if x0 < 0.12 * fw:                                  # touching the screen edges -> the camera does too
            x0 = 0
        if W - x1 < 0.12 * fw:
            x1 = W
        if y0 < 0.12 * fh:
            y0 = 0
        if H - y1 < 0.12 * fh:
            y1 = H
        if x1 - x0 > 6.5 * fw:                              # runaway segmentation: cap around the face
            x0, x1 = max(x0, fcx - 3.25 * fw), min(x1, fcx + 3.25 * fw)
        if y1 - y0 > 8.0 * fh:
            y1 = y0 + 8.0 * fh
        (x0, y0, x1, y1), snapped = snap_camera_edges(colors, face, (x0, y0, x1, y1), seg, W, H)
        cuts["snapped"] = snapped
    else:
        x0, x1 = fcx - 2.0 * fw, fcx + 2.0 * fw
        y0, y1 = fy - 0.6 * fh, fy + fh + 2.4 * fh
    # clip to the frame - never slide the box (sliding drags gameplay into the cam zone)
    x0, x1 = clamp(x0, 0, W), clamp(x1, 0, W)
    y0, y1 = clamp(y0, 0, H), clamp(y1, 0, H)
    return (x0, y0, x1, y1), {"method": method, "straight_cuts": [k for k, v in cuts.items() if v is True],
                              "snapped_to_camera_edges": cuts.get("snapped", []),
                              "width_x_face": round(float((x1 - x0) / fw), 2)}


def recommended_split(cam_w_px, cam_h_px, out_h=1920):
    """TOP ZONE height that shows the whole cam at full width (1080 px), as a share of the output height."""
    if cam_w_px <= 0 or cam_h_px <= 0:
        return 0.35
    th = 1080.0 * cam_h_px / cam_w_px
    return round(clamp(th / float(out_h), 0.25, 0.60), 3)


def draw_detection(frame, scale, face, cam_px, game, mode, contour=None):
    """Annotated copy of a frame: cam box (violet), gameplay box (green), face (yellow), silhouette (cyan)."""
    img = frame.copy()
    H0, W0 = img.shape[:2]
    s = 1.0 / scale
    t = max(2, int(round(W0 / 480)))
    if contour is not None:
        cv2.drawContours(img, [np.round(contour * s).astype(np.int32)], -1, (255, 255, 0), t)
    gx0, gy0 = int(game["x"] * W0), int(game["y"] * H0)
    cv2.rectangle(img, (gx0, gy0), (int(gx0 + game["w"] * W0) - 1, int(gy0 + game["h"] * H0) - 1), (129, 185, 16), t)
    fx, fy, fw, fh = face
    cv2.rectangle(img, (int(fx * s), int(fy * s)), (int((fx + fw) * s), int((fy + fh) * s)), (0, 220, 255), t)
    x0, y0, x1, y1 = (int(round(v * s)) for v in cam_px)
    cv2.rectangle(img, (x0, y0), (min(W0 - 1, x1), min(H0 - 1, y1)), (246, 92, 139), t + 1)
    label = "BOXED CAM" if mode == "boxed_cam" else "GREEN-SCREEN CAM"
    org = (x0 + 6, max(28, y0 - 10)) if y0 > 40 else (x0 + 6, y0 + 34)
    cv2.putText(img, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.9 * t / 2, (0, 0, 0), t + 3, cv2.LINE_AA)
    cv2.putText(img, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.9 * t / 2, (246, 92, 139), t, cv2.LINE_AA)
    return img


def analyze_cam_frames(frames_bgr, split=None, aspect="9:16"):
    """frames_bgr: list of BGR images. Returns TOP (cam) + BOTTOM (gameplay) crops, the split that fits the
    whole cam, and an annotated debug frame. split=None -> recommend one from the cam's shape."""
    require_opencv()
    if len(frames_bgr) < 2:
        raise UserError("Not enough video frames could be read to detect the webcam.", "detect_failed")
    h0, w0 = frames_bgr[0].shape[:2]
    scale = ANALYSIS_WIDTH / float(w0) if w0 > ANALYSIS_WIDTH else 1.0
    colors, grays = [], []
    for f in frames_bgr:
        if f.shape[:2] != (h0, w0):
            f = cv2.resize(f, (w0, h0))
        if scale != 1.0:
            f = cv2.resize(f, (int(round(w0 * scale)), int(round(h0 * scale))), interpolation=cv2.INTER_AREA)
        colors.append(f)
        grays.append(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY))
    H, W = grays[0].shape
    face, face_frames = detect_streamer_face(grays, colors)
    if face is None:
        raise UserError("No streamer face was found in the sampled frames, so the webcam couldn't be located.",
                        "no_face",
                        hint="Try Auto-Detect again from another moment (open a card's Instant Preview, then "
                             "press Auto-Detect Cam there), or set the TOP ZONE crop with a preset / the sliders.")
    boxed = find_boxed_cam(grays, face)
    contour = None
    if boxed:
        L, T, R, B = boxed["box"]
        cam_px = (L, T, R + 1, B + 1)
        mode = "boxed_cam"
        info = {"score": round(boxed["score"], 3),
                "sides": dict(zip(("left", "right", "top", "bottom"), boxed["kinds"]))}
    else:
        seg = segment_person(colors, face, W, H)
        contour = seg["contour"] if seg else None
        cam_px, info = find_greenscreen_cam(colors, face, W, H, seg)
        mode = "greenscreen_cam"
    x0, y0, x1, y1 = cam_px
    out_h = out_height(aspect if aspect in ASPECTS else "9:16")
    rec = recommended_split(x1 - x0, y1 - y0, out_h)
    use_split = rec if split is None else clamp(split, 0.25, 0.60)
    cam = norm_box(x0, y0, x1, y1, W, H)
    cam["mode"] = mode
    game = gameplay_crop(W, H, use_split, cam, out_h)
    face_n = norm_box(face[0], face[1], face[0] + face[2], face[1] + face[3], W, H)
    src_w, src_h = w0, h0
    info["cam_px_in_source"] = [int(round(cam["w"] * src_w)), int(round(cam["h"] * src_h))]
    debug = draw_detection(frames_bgr[len(frames_bgr) // 2], scale, face, cam_px, game, mode, contour)
    return {"cam": cam, "game": game, "mode": mode, "split": round(use_split, 3), "recommended_split": rec,
            "cam_fit": "fit", "aspect": aspect if aspect in ASPECTS else "9:16", "face": face_n, "face_frames": face_frames, "frames": len(grays),
            "analysis_size": [W, H], "details": info, "debug_image": debug, "version": DETECT_VERSION}


def grab_frames(url, t, out_dir):
    """Read 5 frames 0.8 s apart starting at t: first by seeking the stream directly (nothing downloaded
    to exports/), falling back to a tiny yt-dlp section download."""
    require_ytdlp()
    ff = find_ffmpeg()
    if not ff:
        raise UserError("FFmpeg was not found.", "ffmpeg_missing", hint=FFMPEG_HINT)
    vf = f"fps={1.0 / CAM_SPACING:.4f},scale='min(1280,iw)':-2"

    def ffmpeg_frames(src, ss, headers=None):
        for p in out_dir.glob("f_*.jpg"):
            p.unlink()
        cmd = [ff, "-hide_banner", "-loglevel", "error", "-y"]
        if headers:
            cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
        cmd += ["-ss", f"{ss:.2f}", "-i", src, "-vf", vf, "-frames:v", str(CAM_FRAMES), "-q:v", "3",
                str(out_dir / "f_%02d.jpg")]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW,
                                 encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            console_log("DETECT", "ffmpeg frame grab timed out")
            return []
        if res.returncode != 0:
            shown = [c if not c.startswith("http") else c[:80] + "..." for c in cmd]
            console_log("FFMPEG", f"frame grab FAILED (exit {res.returncode})\ncommand: {subprocess.list2cmdline(shown)}\n"
                                  f"stderr:\n{res.stderr}")
        return sorted(out_dir.glob("f_*.jpg"))

    files = []
    lg = YtLogger("YT-DLP")
    try:
        opts = ydl_base_opts()
        opts.update({"skip_download": True, "format": "bv*[height<=1080]/b[height<=1080]/bv*/b",
                     "logger": lg, "verbose": True})
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        fmt = (info.get("requested_formats") or [info])[0]
        stream = fmt.get("url") or info.get("url")
        if stream:
            files = ffmpeg_frames(stream, t, fmt.get("http_headers") or info.get("http_headers"))
    except Exception as exc:
        lg.dump("stream URL lookup for cam detection failed")
        log_exception("DETECT", exc, "direct stream seek failed, falling back to a section download: ")
    if len(files) < 2:
        console_log("DETECT", "direct seek gave too few frames - downloading a 6 s section instead")
        job = new_job("detect")
        seg = download_segment(job, {"meta": {"url": url}}, t, t + CAM_FRAMES * CAM_SPACING + 1.5, out_dir)
        files = ffmpeg_frames(seg, 0.0)
    frames = [cv2.imread(str(p)) for p in files]
    frames = [f for f in frames if f is not None]
    if len(frames) < 2:
        raise UserError("Could not read frames from the video at that time.", "detect_failed",
                        hint="Check the console window for the yt-dlp / FFmpeg output.")
    return frames


def default_detect_time(url, scan):
    if scan and scan.get("moments"):
        first = min(scan["moments"].values(), key=lambda m: m.get("rank", 999))
        return float(first["t"])
    platform, vid = detect_url(url)
    if platform:
        data = read_scan_json(scan_key(platform, vid))
        if data and data.get("moments"):
            return float(min(data["moments"], key=lambda m: m.get("rank", 999))["t"])
    return None


def store_cam_detect(scan, url, result):
    """Remember the detection in the VOD's saved scan so a refresh doesn't re-run it."""
    keep = {k: result.get(k) for k in ("cam", "game", "mode", "split", "cam_fit", "aspect", "version", "timestamp",
                                       "frame_url", "debug_url", "detected_at")}
    if scan is not None:
        scan["cam_detect"] = keep
        save_scan_safely(scan)
        return
    platform, vid = detect_url(url)
    if not platform:
        return
    key = scan_key(platform, vid)
    with SCAN_FILE_LOCK:
        data = read_scan_json(key)
        if not data:
            return
        data["cam_detect"] = keep
        try:
            tmp = scan_file(key).with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, scan_file(key))
        except Exception as exc:
            log_exception("DETECT", exc, "could not store detection in the scan file: ")


def detect_cam(url, timestamp=None, scan=None, split=None, aspect="9:16"):
    require_opencv()
    platform, vid = detect_url(url)
    if not platform:
        raise UserError("That doesn't look like a Twitch VOD or YouTube link.", "bad_url")
    url = canonical_url(platform, vid)
    t = timestamp if timestamp is not None else default_detect_time(url, scan)
    if t is None:
        t = 300.0
    duration = (scan or {}).get("meta", {}).get("duration")
    if duration:
        t = clamp(t, 0, max(0, duration - CAM_FRAMES * CAM_SPACING - 1))
    DETECT_DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="detect_", dir=str(CACHE_DIR)))
    try:
        with DETECT_LOCK:
            console_log("DETECT", f"{url} @ {fmt_hms(t)}: grabbing {CAM_FRAMES} frames {CAM_SPACING}s apart")
            frames = grab_frames(url, t, work)
            res = analyze_cam_frames(frames, split, aspect)
        name = f"{platform}_{vid}.jpg"
        cv2.imwrite(str(DETECT_DIR / name), frames[len(frames) // 2], [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        dbg_name = f"{platform}_{vid}_detection.jpg"
        cv2.imwrite(str(DETECT_DIR / dbg_name), res.pop("debug_image"), [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        res.update({"timestamp": round(float(t), 1), "timestamp_hms": fmt_hms(t),
                    "frame_url": f"/detect-frames/{name}?v={int(time.time())}",
                    "debug_url": f"/detect-frames/{dbg_name}?v={int(time.time())}",
                    "detected_at": datetime.now().isoformat(timespec="seconds")})
        console_log("DETECT", f"-> {res['mode']} cam={res['cam']} game={res['game']} details={res['details']}")
        store_cam_detect(scan, url, res)
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------
# Per-streamer layout presets (presets.json)
# --------------------------------------------------------------------------
def streamer_key(platform, channel):
    return f"{(platform or '').strip().lower()}:{(channel or '').strip().casefold()}"


def read_presets():
    if not PRESETS_FILE.is_file():
        return {}
    try:
        with open(PRESETS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log_exception("PRESETS", exc, f"could not read {PRESETS_FILE}: ")
        return {}


def get_preset(platform, channel):
    if not channel:
        return None
    return read_presets().get(streamer_key(platform, channel))


def save_preset(platform, channel, settings, source, cam_mode=None, detect_version=None):
    if not channel:
        return None
    entry = {"platform": platform, "channel": channel, "split": round(settings["split"], 4),
             "cam": settings["cam"], "game": settings["game"], "cam_mode": cam_mode or None,
             "cam_fit": settings.get("cam_fit", "fit"), "aspect": aspect_of(settings),
             "detect_version": (int(detect_version) if str(detect_version or "").isdigit() else None) if cam_mode else None,
             "source": source, "updated_at": datetime.now().isoformat(timespec="seconds")}
    with PRESET_LOCK:
        data = read_presets()
        data[streamer_key(platform, channel)] = entry
        tmp = PRESETS_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, PRESETS_FILE)
    console_log("PRESETS", f"saved layout for {platform}:{channel} ({source})")
    return entry


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
def json_body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, description="Expected a JSON body.")
    return data


@app.errorhandler(400)
@app.errorhandler(404)
def handle_http_error(err):
    return jsonify({"ok": False, "error": getattr(err, "description", str(err))}), err.code


@app.errorhandler(Exception)
def handle_any_exception(err):
    if isinstance(err, HTTPException):
        return jsonify({"ok": False, "error": err.description}), err.code
    log_exception("HTTP", err, f"{request.method} {request.path}: ")
    return jsonify({"ok": False, "error": f"Server error: {err}"}), 500


@app.get("/")
def index():
    resp = send_from_directory(TEMPLATE_DIR, "index.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


def tool_version(path, args):
    try:
        out = subprocess.run([path] + args, capture_output=True, text=True, timeout=8,
                             creationflags=NO_WINDOW)
        return (out.stdout or out.stderr).splitlines()[0][:80]
    except Exception:
        return ""


@app.get("/api/status")
def api_status():
    cv_ok, cv_ver, cv_hint = False, "", OPENCV_HINT + (f" ({CV_ERROR})" if CV_ERROR else "")
    if cv2 is not None:
        cv_ver = cv2.__version__
        cv_ok = bool(find_face_cascade())
        if not cv_ok:
            cv_hint = "haarcascade_frontalface_default.xml is missing - install opencv-python-headless 4.x."
    ff = find_ffmpeg()
    tw = find_twitch_cli()
    ydl_ver = ""
    if yt_dlp is not None:
        try:
            ydl_ver = yt_dlp.version.__version__
        except Exception:
            ydl_ver = ""
    return jsonify({
        "ffmpeg": {"ok": bool(ff), "path": ff, "version": tool_version(ff, ["-version"]) if ff else "",
                   "hint": None if ff else FFMPEG_HINT},
        "yt_dlp": {"ok": yt_dlp is not None, "version": ydl_ver,
                   "hint": None if yt_dlp else "Run setup.bat to install it. " + str(YT_DLP_ERROR or "")},
        "twitch_cli": {"ok": bool(tw), "path": tw, "hint": None if tw else TWITCH_CLI_HINT},
        "opencv": {"ok": cv_ok, "version": cv_ver, "hint": None if cv_ok else cv_hint},
        "exports_dir": str(EXPORT_DIR), "scans_dir": str(SCANS_DIR),
    })


@app.post("/api/scan")
def api_scan():
    data = json_body()
    url = str(data.get("url") or "").strip()
    platform, vid = detect_url(url)
    if not platform:
        return jsonify({"ok": False, "error": "That doesn't look like a Twitch VOD (twitch.tv/videos/...) "
                                              "or YouTube video link."}), 400
    try:
        rs = parse_timestamp(data.get("scan_from"), "Scan From")
        re_ = parse_timestamp(data.get("scan_to"), "Scan To")
    except UserError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400
    if rs is not None and re_ is not None and re_ <= rs:
        return jsonify({"ok": False, "error": "Scan To must be later than Scan From."}), 400
    try:
        want = int(str(data.get("max_clips", 15)).strip())
    except ValueError:
        want = -1
    if not 1 <= want <= MAX_CLIPS_LIMIT:
        return jsonify({"ok": False, "error": f"Max Clips to Find must be a whole number from 1 to {MAX_CLIPS_LIMIT}."}), 400
    key = scan_key(platform, vid)
    if not data.get("force"):
        saved = read_scan_json(key)
        if saved and cached_scan_matches(saved, rs, re_, want):
            try:
                payload = load_saved_scan(key)
                payload["moments"] = [m for m in payload["moments"] if m.get("rank", 0) <= want]
                console_log("SCANS", f"loaded cached scan {key} (tick Force rescan to re-analyse)")
                return jsonify({"ok": True, "cached": True, "result": payload})
            except UserError as exc:
                log_exception("SCANS", exc, f"cached scan {key} unusable, rescanning: ")
    job = new_job("scan")
    job["platform"] = platform
    run_job(job, scan_worker, {
        "url": url, "max_clips": want, "keywords": data.get("keywords"),
        "use_comments": data.get("use_comments", True), "refresh_chat": data.get("refresh_chat", False),
        "range_start": rs, "range_end": re_,
    })
    return jsonify({"ok": True, "job_id": job["id"]})


@app.get("/api/scans")
def api_scans():
    return jsonify({"ok": True, "scans": list_saved_scans()})


@app.get("/api/scans/lookup")
def api_scan_lookup():
    """Is there a saved scan for this URL? Used to auto-load a VOD when the page is refreshed."""
    platform, vid = detect_url(request.args.get("url", ""))
    if not platform:
        return jsonify({"ok": True, "key": None})
    key = scan_key(platform, vid)
    return jsonify({"ok": True, "key": key if scan_file(key).is_file() else None})


@app.get("/api/scans/<key>")
def api_scan_load(key):
    if not KEY_RE.match(key):
        return jsonify({"ok": False, "error": "Invalid scan key."}), 400
    try:
        payload = load_saved_scan(key)
    except UserError as exc:
        log_exception("SCANS", exc, f"loading {key}: ")
        return jsonify({"ok": False, "error": exc.message}), 404
    return jsonify({"ok": True, "result": payload})


@app.post("/api/cut")
def api_cut():
    data = json_body()
    scan = SCANS.get(str(data.get("scan_id") or ""))
    if not scan:
        return jsonify({"ok": False, "error": "This scan is no longer in memory (the server restarted). "
                                              "Please scan the link again."}), 404
    duration = scan["meta"]["duration"]
    clips = []
    for c in (data.get("clips") or [])[:MAX_CLIPS_LIMIT]:
        if not isinstance(c, dict) or c.get("moment_id") not in scan["moments"]:
            continue
        start = clamp(to_float(c.get("start"), 0), 0, duration - 3)
        end = clamp(to_float(c.get("end"), start + 20), start + 3, duration)
        end = min(end, start + 600)
        mode = c.get("mode") if c.get("mode") in ("vertical", "raw", "both") else "vertical"
        clips.append({"moment_id": c["moment_id"], "start": start, "end": end, "mode": mode,
                      "title": str(c.get("title") or "").strip()[:120]})
    if not clips:
        return jsonify({"ok": False, "error": "No valid clips were requested."}), 400
    settings = clean_settings(data.get("settings"))
    if any(c["mode"] in ("vertical", "both") for c in clips):
        try:
            save_preset(scan["platform"], scan["meta"].get("channel"), settings, "export",
                        str(data.get("cam_mode") or "")[:30] or None, data.get("detect_version"))
        except Exception as exc:
            log_exception("PRESETS", exc, "could not save preset on export: ")
    job = new_job("cut")
    job["platform"] = scan["platform"]
    run_job(job, cut_worker, data["scan_id"], clips, settings)
    return jsonify({"ok": True, "job_id": job["id"]})


@app.get("/api/jobs/<jid>")
def api_job(jid):
    job = JOBS.get(jid)
    if not job:
        return jsonify({"ok": False, "error": "Unknown job (the server may have restarted)."}), 404
    since = int(to_float(request.args.get("since"), 0))
    finished = job["status"] in ("done", "error", "cancelled")
    return jsonify({
        "ok": True, "id": jid, "kind": job["kind"], "status": job["status"],
        "progress": job["progress"], "stage": job["stage"], "indeterminate": job["indeterminate"],
        "platform": job["platform"], "meta": job["meta"],
        "logs": job["logs"][since:], "log_count": len(job["logs"]),
        "error": job["error"], "result": job["result"] if finished else None,
    })


@app.post("/api/jobs/<jid>/cancel")
def api_cancel(jid):
    job = JOBS.get(jid)
    if not job:
        return jsonify({"ok": False, "error": "Unknown job."}), 404
    job["cancel"] = True
    job_log(job, "Cancel requested - stopping at the next safe point...", "warn")
    return jsonify({"ok": True})


@app.get("/api/clips")
def api_clips():
    return jsonify({"ok": True, "clips": list_library(), "exports_dir": str(EXPORT_DIR)})


@app.get("/api/clips/info")
def api_clip_info():
    rel = str(request.args.get("rel") or "")
    p = (EXPORT_DIR / rel).resolve()
    if not rel or not inside_exports(p) or not p.is_file():
        return jsonify({"ok": False, "error": "That clip file no longer exists."}), 404
    info = clip_info(rel)
    index = read_clip_index()
    local = None
    if info.get("start") is not None and info.get("end") is not None:
        src, _ss = find_local_source(info, info["start"], info["end"], index)
        local = src.name if src is not None else None
    return jsonify({"ok": True, "info": {
        "rel": rel, "variant": info["variant"], "start": info.get("start"), "end": info.get("end"),
        "vod_url": info.get("url"), "channel": info.get("channel"), "title": info.get("title"),
        "hook_title": info.get("hook_title") or "", "has_settings": bool(info.get("settings")),
        "file_length": media_duration(p), "local_source": local, "kind": info.get("kind"),
        "known_times": info.get("start") is not None and info.get("end") is not None}})


@app.post("/api/clips/edit")
def api_clip_edit():
    data = json_body()
    rel = str(data.get("rel") or "")
    p = (EXPORT_DIR / rel).resolve()
    if not rel or not inside_exports(p) or not p.is_file():
        return jsonify({"ok": False, "error": "That clip file no longer exists."}), 404
    try:
        s = parse_timestamp(data.get("start"), "Start")
        e = parse_timestamp(data.get("end"), "End")
    except UserError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400
    if s is None or e is None:
        return jsonify({"ok": False, "error": "Enter both Start and End."}), 400
    if e <= s:
        return jsonify({"ok": False, "error": "End must be later than Start."}), 400
    mode = data.get("mode") if data.get("mode") in ("vertical", "raw", "both") else "vertical"
    job = new_job("edit")
    title = data.get("title")
    run_job(job, edit_clip_worker, {"rel": rel, "start": s, "end": e, "mode": mode,
                                    "relative": bool(data.get("relative")),
                                    "title": None if title is None else str(title).strip()[:120],
                                    "settings": clean_settings(data.get("settings")),
                                    "layout": "clip" if data.get("layout") == "clip" else "current",
                                    "replace": bool(data.get("replace"))})
    return jsonify({"ok": True, "job_id": job["id"]})


# --------------------------------------------------------------------------
# Your own videos: upload -> webcam auto-detect -> 9:16 / 4:5 / 1:1 / 16:9
# --------------------------------------------------------------------------
UPLOAD_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".ts", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg"}
UPLOAD_ID_RE = re.compile(r"^[a-f0-9]{12}$")
UPLOADS_EXPORT_FOLDER = "My_Uploads"


def uploads_dir():
    return CACHE_DIR / "uploads"


def video_props(path):
    """(duration, width, height) via 'ffmpeg -i'."""
    ff = find_ffmpeg()
    if not ff:
        raise UserError("FFmpeg was not found.", "ffmpeg_missing", hint=FFMPEG_HINT)
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=30,
                           creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
    except Exception:
        return None, None, None
    err = r.stderr or ""
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", err)
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None
    v = re.search(r"Stream #.*Video:.*?(\d{2,5})x(\d{2,5})", err)
    return dur, (int(v.group(1)) if v else None), (int(v.group(2)) if v else None)


def read_upload(uid):
    if not UPLOAD_ID_RE.match(str(uid or "")):
        raise UserError("Unknown upload.", "upload_not_found")
    p = uploads_dir() / f"{uid}.json"
    try:
        with open(p, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except Exception:
        raise UserError("That uploaded video is no longer there - upload it again.", "upload_not_found")
    path = uploads_dir() / meta["file"]
    if not path.is_file():
        raise UserError("That uploaded video is no longer there - upload it again.", "upload_not_found")
    return meta, path


def upload_public(meta):
    return {**meta, "url": f"/uploads/{quote(meta['file'])}"}


def grab_frames_local(path, t, out_dir):
    ff = find_ffmpeg()
    if not ff:
        raise UserError("FFmpeg was not found.", "ffmpeg_missing", hint=FFMPEG_HINT)
    for p in out_dir.glob("f_*.jpg"):
        p.unlink()
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.2f}", "-i", str(path),
           "-vf", f"fps={1.0 / CAM_SPACING:.4f},scale='min(1280,iw)':-2", "-frames:v", str(CAM_FRAMES), "-q:v", "3",
           str(out_dir / "f_%02d.jpg")]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        console_log("FFMPEG", f"frame grab FAILED (exit {r.returncode})\ncommand: {subprocess.list2cmdline(cmd)}\n"
                              f"stderr:\n{r.stderr}")
    frames = [cv2.imread(str(p)) for p in sorted(out_dir.glob("f_*.jpg"))]
    frames = [f for f in frames if f is not None]
    if len(frames) < 2:
        raise UserError("Could not read frames from your video at that time.", "detect_failed",
                        hint="Try another time in the video, or check the console window for the FFmpeg output.")
    return frames


def detect_upload_cam(uid, t=None, aspect="9:16"):
    require_opencv()
    meta, path = read_upload(uid)
    dur = meta.get("duration") or 0
    span = CAM_FRAMES * CAM_SPACING
    if t is None:                                          # default: a third into the clip (past any intro)
        t = dur * 0.35 if dur > span + 2 else 0.0
    t = clamp(float(t), 0.0, max(0.0, dur - span - 0.2))
    DETECT_DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="detect_", dir=str(CACHE_DIR)))
    try:
        with DETECT_LOCK:
            console_log("DETECT", f"upload {meta['name']} @ {fmt_hms(t)}: grabbing {CAM_FRAMES} frames")
            frames = grab_frames_local(path, t, work)
            res = analyze_cam_frames(frames, None, aspect)
        name = f"upload_{uid}.jpg"
        cv2.imwrite(str(DETECT_DIR / name), frames[len(frames) // 2], [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        dbg = f"upload_{uid}_detection.jpg"
        cv2.imwrite(str(DETECT_DIR / dbg), res.pop("debug_image"), [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        res.update({"timestamp": round(t, 1), "timestamp_hms": fmt_hms(t),
                    "frame_url": f"/detect-frames/{name}?v={int(time.time())}",
                    "debug_url": f"/detect-frames/{dbg}?v={int(time.time())}",
                    "detected_at": datetime.now().isoformat(timespec="seconds")})
        meta["cam_detect"] = {k: res.get(k) for k in ("cam", "game", "mode", "split", "cam_fit", "aspect", "version",
                                                      "timestamp", "frame_url", "debug_url")}
        with open(uploads_dir() / f"{uid}.json", "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=1)
        console_log("DETECT", f"-> {res['mode']} cam={res['cam']} game={res['game']}")
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)


def upload_render_worker(job, p):
    meta, path = read_upload(p["upload_id"])
    dur = meta.get("duration") or media_duration(path) or 0
    s = clamp(p["start"] if p["start"] is not None else 0.0, 0.0, max(0.0, dur - 1))
    e = clamp(p["end"] if p["end"] is not None else dur, 0.0, dur)
    if e - s < 1:
        raise UserError("The clip must be at least 1 second long (check Start / End).", "bad_range")
    folder = EXPORT_DIR / UPLOADS_EXPORT_FOLDER
    whole = s <= 0.05 and e >= dur - 0.05
    stem = safe_name(Path(meta["name"]).stem, "upload")[:48] + ("" if whole else f"_{fmt_file(s)}-{fmt_file(e)}")
    settings = p["settings"]
    job_log(job, f"{meta['name']}: {fmt_hms(s)} -> {fmt_hms(e)} ({int(round(e - s))}s) as "
                 f"{ {'vertical': aspect_of(settings) + ' split-screen', 'raw': '16:9 original', 'both': aspect_of(settings) + ' + 16:9'}[p['mode']] }")
    work = Path(tempfile.mkdtemp(prefix="up_", dir=str(CACHE_DIR)))
    try:
        job_progress(job, 0, "Waiting for render slot" if RENDER_LOCK.locked() else "Starting", True)
        with RENDER_LOCK:
            job_progress(job, 40, "Encoding", False)
            files = render_outputs(job, path, s, e - s, p["mode"], folder, stem, settings, p["title"], work,
                                   0.0, 100.0, meta["name"])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    src_rel = path.relative_to(CACHE_DIR).as_posix()
    made = {"kind": "upload", "upload_id": meta["id"], "url": None, "platform": "upload",
            "video_id": f"upload_{meta['id']}", "channel": "My uploads", "title": meta["name"],
            "start": round(s, 3), "end": round(e, 3), "source": src_rel, "src_start": 0.0, "src_end": round(dur, 3),
            "mode": p["mode"], "hook_title": p["title"],
            "settings": {"split": settings["split"], "cam": settings["cam"], "game": settings["game"],
                         "cam_fit": settings.get("cam_fit"), "aspect": aspect_of(settings)},
            "created": datetime.now().isoformat(timespec="seconds")}
    try:
        index_clips({f["rel"]: {**made, "variant": v} for v, f in files.items()})
    except Exception as exc:
        log_exception("LIBRARY", exc, "could not update the clips index: ")
    job["result"] = {"files": files, "start": s, "end": e, "folder": UPLOADS_EXPORT_FOLDER, "name": meta["name"]}
    job_log(job, f"Done - saved to exports/{UPLOADS_EXPORT_FOLDER}", "ok")


@app.post("/api/upload")
def api_upload():
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"ok": False, "error": "No video file was received."}), 400
    name = Path(f.filename).name
    ext = Path(name).suffix.lower()
    if ext not in UPLOAD_EXTS:
        return jsonify({"ok": False, "error": f"'{ext or name}' isn't a supported video file. "
                                              f"Use one of: {', '.join(sorted(UPLOAD_EXTS))}."}), 400
    uploads_dir().mkdir(parents=True, exist_ok=True)
    uid = uuid.uuid4().hex[:12]
    dest = uploads_dir() / f"{uid}{ext}"
    try:
        f.save(str(dest))
        dur, w, h = video_props(dest)
    except UserError as exc:
        dest.unlink(missing_ok=True)
        return jsonify({"ok": False, "error": exc.message, "hint": exc.hint}), 400
    except Exception as exc:
        log_exception("UPLOAD", exc, f"saving {name} failed: ")
        dest.unlink(missing_ok=True)
        return jsonify({"ok": False, "error": f"Could not save the upload: {exc}"}), 500
    if not dur or not w:
        dest.unlink(missing_ok=True)
        return jsonify({"ok": False, "error": f"{name} couldn't be read as a video (no video stream found)."}), 400
    meta = {"id": uid, "name": name, "file": dest.name, "size": dest.stat().st_size, "duration": round(dur, 3),
            "width": w, "height": h, "created": datetime.now().isoformat(timespec="seconds")}
    with open(uploads_dir() / f"{uid}.json", "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
    console_log("UPLOAD", f"{name} -> cache/uploads/{dest.name} ({w}x{h}, {fmt_hms(dur)})")
    return jsonify({"ok": True, "upload": upload_public(meta)})


@app.get("/api/uploads")
def api_uploads():
    out = []
    if uploads_dir().is_dir():
        for p in sorted(uploads_dir().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                meta, _path = read_upload(p.stem)
                out.append(upload_public(meta))
            except UserError:
                continue
    return jsonify({"ok": True, "uploads": out})


@app.post("/api/uploads/<uid>/remove")
def api_upload_remove(uid):
    """Removes PeakCuts' own copy in cache/uploads (your original file is never touched)."""
    try:
        meta, path = read_upload(uid)
    except UserError as exc:
        return jsonify({"ok": False, "error": exc.message}), 404
    path.unlink(missing_ok=True)
    (uploads_dir() / f"{uid}.json").unlink(missing_ok=True)
    return jsonify({"ok": True})


@app.get("/uploads/<path:filename>")
def serve_upload(filename):
    return send_from_directory(uploads_dir(), filename, conditional=True, max_age=0)


@app.post("/api/upload/detect")
def api_upload_detect():
    data = json_body()
    try:
        t = data.get("timestamp")
        t = None if t in (None, "") else (parse_timestamp(t, "Time") if isinstance(t, str) and ":" in t else to_float(t, None))
        res = detect_upload_cam(str(data.get("upload_id") or ""), t,
                                data.get("aspect") if data.get("aspect") in ASPECTS else "9:16")
    except UserError as exc:
        log_exception("DETECT", exc, f"upload detection failed [{exc.code}]: ")
        return jsonify({"ok": False, "error": exc.message, "code": exc.code, "hint": exc.hint}), 422
    except Exception as exc:  # noqa
        log_exception("DETECT", exc, "upload detection crashed: ")
        return jsonify({"ok": False, "error": f"Detection failed: {exc}", "code": "internal"}), 500
    return jsonify({"ok": True, **res})


@app.post("/api/upload/render")
def api_upload_render():
    data = json_body()
    uid = str(data.get("upload_id") or "")
    try:
        read_upload(uid)
        s = parse_timestamp(data.get("start"), "Start")
        e = parse_timestamp(data.get("end"), "End")
    except UserError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400
    if s is not None and e is not None and e <= s:
        return jsonify({"ok": False, "error": "End must be later than Start."}), 400
    mode = data.get("mode") if data.get("mode") in ("vertical", "raw", "both") else "vertical"
    job = new_job("upload")
    run_job(job, upload_render_worker, {"upload_id": uid, "start": s, "end": e, "mode": mode,
                                        "title": str(data.get("title") or "").strip()[:120],
                                        "settings": clean_settings(data.get("settings"))})
    return jsonify({"ok": True, "job_id": job["id"]})


@app.post("/api/quick-clip")
def api_quick_clip():
    data = json_body()
    url = str(data.get("url") or "").strip()
    platform, _vid = detect_url(url)
    if not platform:
        return jsonify({"ok": False, "error": "That doesn't look like a Twitch VOD (twitch.tv/videos/...) "
                                              "or YouTube video link."}), 400
    try:
        start = parse_timestamp(data.get("start"), "Timestamp")
        end = parse_timestamp(data.get("end"), "End")
    except UserError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400
    if start is None:
        return jsonify({"ok": False, "error": "Enter the timestamp to clip (HH:MM:SS or MM:SS)."}), 400
    if end is None:                                   # one timestamp: clip around it with the buffers
        pre = clamp(to_float(data.get("pre"), 12), 0, 120)
        post = clamp(to_float(data.get("post"), 15), 1, 300)
        t_mid, s, e = start, max(0.0, start - pre), start + post
    else:
        if end <= start:
            return jsonify({"ok": False, "error": "End must be later than the start timestamp."}), 400
        t_mid, s, e = (start + end) / 2, start, end
    if e - s > QUICK_MAX_LEN:
        return jsonify({"ok": False, "error": f"A Quick Clip can be at most {QUICK_MAX_LEN // 60} minutes long."}), 400
    mode = data.get("mode") if data.get("mode") in ("vertical", "raw", "both") else "vertical"
    settings = clean_settings(data.get("settings"))
    job = new_job("quick")
    job["platform"] = platform
    run_job(job, quick_clip_worker, {"url": url, "start": s, "end": e, "t": t_mid, "typed": start, "mode": mode,
                                     "title": str(data.get("title") or "").strip()[:120], "settings": settings,
                                     "client_channel": data.get("client_channel")})
    return jsonify({"ok": True, "job_id": job["id"], "start": s, "end": e})


@app.post("/api/detect-cam")
def api_detect_cam():
    data = request.get_json(silent=True) or {}
    url = str(data.get("vod_url") or request.args.get("vod_url") or "").strip()
    scan = SCANS.get(str(data.get("scan_id") or ""))
    if not url and scan:
        url = scan["meta"]["url"]
    if not url:
        return jsonify({"ok": False, "error": "vod_url is required."}), 400
    ts = data.get("timestamp", request.args.get("timestamp"))
    try:
        t = None
        if ts not in (None, ""):
            t = to_float(ts, None) if not isinstance(ts, str) or ":" not in ts else parse_timestamp(ts, "timestamp")
        # by default the TOP ZONE height is chosen to fit the whole cam; lock_split keeps the user's split
        split = None
        if data.get("lock_split") and data.get("split") not in (None, ""):
            split = clamp(to_float(data.get("split"), 0.35), 0.25, 0.60)
        res = detect_cam(url, t, scan, split, data.get("aspect") if data.get("aspect") in ASPECTS else "9:16")
    except UserError as exc:
        log_exception("DETECT", exc, f"detection failed [{exc.code}]: ")
        return jsonify({"ok": False, "error": exc.message, "code": exc.code, "hint": exc.hint}), 422
    except Exception as exc:  # noqa
        log_exception("DETECT", exc, "detection crashed: ")
        return jsonify({"ok": False, "error": f"Detection failed: {exc}", "code": "internal"}), 500
    cam = res["cam"]
    return jsonify({"ok": True, **res, "x": cam["x"], "y": cam["y"], "w": cam["w"], "h": cam["h"],
                    "mode": res["mode"]})


@app.get("/detect-frames/<path:filename>")
def serve_detect_frame(filename):
    return send_from_directory(DETECT_DIR, filename, max_age=0)


@app.get("/api/presets")
def api_presets():
    return jsonify({"ok": True, "presets": read_presets()})


@app.get("/api/preset")
def api_preset_get():
    p = get_preset(request.args.get("platform"), request.args.get("channel"))
    return jsonify({"ok": True, "preset": p})


@app.post("/api/preset")
def api_preset_save():
    data = json_body()
    scan = SCANS.get(str(data.get("scan_id") or ""))
    platform = data.get("platform") or (scan or {}).get("platform")
    channel = data.get("channel") or ((scan or {}).get("meta") or {}).get("channel")
    if not platform or not channel:
        return jsonify({"ok": False, "error": "Scan or load a VOD first so PeakCuts knows which streamer this is."}), 400
    settings = clean_settings({"split": data.get("split"), "cam": data.get("cam"), "game": data.get("game"),
                               "cam_fit": data.get("cam_fit"), "aspect": data.get("aspect")})
    try:
        entry = save_preset(str(platform), str(channel), settings, "manual",
                            str(data.get("cam_mode") or "")[:30] or None, data.get("detect_version"))
    except Exception as exc:
        log_exception("PRESETS", exc, "saving preset failed: ")
        return jsonify({"ok": False, "error": f"Could not write presets.json: {exc}"}), 500
    return jsonify({"ok": True, "preset": entry})


@app.get("/exports/<path:filename>")
def serve_export(filename):
    return send_from_directory(EXPORT_DIR, filename, conditional=True, max_age=0)


@app.post("/api/open-exports")
def api_open_exports():
    data = request.get_json(silent=True) or {}
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    root = EXPORT_DIR.resolve()
    target, select = root, None
    rel = data.get("path")
    if rel:
        cand = (root / str(rel)).resolve()
        if cand != root and root not in cand.parents:
            return jsonify({"ok": False, "error": "Invalid path."}), 400
        if cand.is_file():
            select, target = cand, cand.parent
        elif cand.is_dir():
            target = cand
    open_file = select if (select and data.get("action") == "open") else None
    try:
        if IS_WINDOWS:
            if open_file:
                os.startfile(str(open_file))  # noqa  (plays in the default video player)
            elif select:
                subprocess.Popen(["explorer", "/select," + str(select)])
            else:
                os.startfile(str(target))  # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(open_file or target)])
        else:
            subprocess.Popen(["xdg-open", str(open_file or target)])
    except Exception as exc:
        log_exception("OPEN", exc, f"open {open_file or target}: ")
        return jsonify({"ok": False, "error": f"Could not open the folder: {exc}", "path": str(target)}), 500
    return jsonify({"ok": True, "path": str(target)})


def banner():
    ff, tw = find_ffmpeg(), find_twitch_cli()
    print("=" * 60)
    print("  PeakCuts Clip Hunter  -  LOCAL / UNLIMITED")
    print("=" * 60)
    print(f"  FFmpeg            : {'OK  ' + ff if ff else 'MISSING (see README / setup.bat)'}")
    print(f"  yt-dlp            : {'OK' if yt_dlp else 'MISSING - run setup.bat'}")
    print(f"  TwitchDownloader  : {'OK  ' + tw if tw else 'MISSING (needed for Twitch chat only)'}")
    print(f"  OpenCV (cam detect): {'OK ' + cv2.__version__ if (cv2 is not None and find_face_cascade()) else 'MISSING - run setup.bat'}")
    print(f"  Exports folder    : {EXPORT_DIR}")
    print(f"  Saved scans       : {SCANS_DIR} (scan_*.json)")
    print("  Open http://localhost:5000  (Ctrl+C to quit)")
    print("=" * 60)


if __name__ == "__main__":
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    SCANS_DIR.mkdir(parents=True, exist_ok=True)
    migrated = migrate_legacy_scans()
    banner()
    if migrated:
        print(f"  Migrated {migrated} saved scan(s) from scans/ into cache/ (old files kept).")
    app.run(host="127.0.0.1", port=5000, threaded=True, debug=False)
