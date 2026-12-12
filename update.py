#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
PeakCuts Clip Hunter - updater
==============================
Double-click update.bat (or run: venv\Scripts\python update.py) to get the latest PeakCuts from GitHub.

  * Downloads the newest version from https://github.com/Xerix35/peakcuts (branch main).
  * Checks it (the new app.py must compile) BEFORE changing anything.
  * Backs up every file it replaces into backups/backup_<YYYYMMDD_HHMMSS>/.
  * Only writes the program files listed in version.json - never touches exports/, cache/, presets.json,
    venv/, backups/, ffmpeg.exe or TwitchDownloaderCLI.exe.
  * Installs new Python packages into venv\ when requirements.txt changed.

Options:  --force   reinstall even if you're already up to date
          --no-pip  don't install Python packages
"""
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

REPO = "Xerix35/peakcuts"
BRANCH = "main"
DOWNLOAD_URLS = [
    f"https://codeload.github.com/{REPO}/zip/refs/heads/{BRANCH}",
    f"https://github.com/{REPO}/archive/refs/heads/{BRANCH}.zip",
]
# never written or deleted by the updater, whatever version.json says
PROTECTED = ("exports/", "cache/", "venv/", "backups/", "scans/", "presets.json", "ffmpeg.exe",
             "TwitchDownloaderCLI.exe")


def say(msg=""):
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode("ascii"), flush=True)


def download():
    last = None
    ctx = ssl.create_default_context()
    for url in DOWNLOAD_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "PeakCuts-Updater"})
            with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
                return r.read()
        except Exception as exc:  # noqa
            last = exc
    raise RuntimeError(f"Could not download the update from GitHub ({last}). Check your internet connection.")


def safe_rel(rel):
    rel = rel.replace("\\", "/").lstrip("/")
    if not rel or ".." in rel.split("/") or ":" in rel:
        return None
    low = rel.lower()
    if any(low == p.rstrip("/").lower() or low.startswith(p.lower()) for p in PROTECTED):
        return None
    return rel


def read_local_version(base):
    try:
        with open(base / "version.json", "r", encoding="utf-8") as fh:
            return json.load(fh).get("version")
    except Exception:
        return None


def peakcuts_running():
    try:
        with socket.create_connection(("127.0.0.1", 5000), timeout=0.5):
            return True
    except OSError:
        return False


def main():
    base = Path(__file__).resolve().parent
    os.chdir(base)
    force = "--force" in sys.argv[1:]
    skip_pip = "--no-pip" in sys.argv[1:]
    say("=" * 64)
    say("  PeakCuts Clip Hunter - updater")
    say(f"  Source  : github.com/{REPO} ({BRANCH})")
    say(f"  Folder  : {base}")
    say("=" * 64)
    local_ver = read_local_version(base)
    say(f"\n  Installed version: {local_ver or 'unknown (older install)'}")
    say("  Downloading the latest version...")
    blob = download()

    # ---- unpack into memory and validate before touching the disk ----
    zf = zipfile.ZipFile(io.BytesIO(blob))
    names = zf.namelist()
    root = names[0].split("/")[0] + "/" if names else ""
    files = {n[len(root):]: n for n in names if n.startswith(root) and not n.endswith("/")}
    if "version.json" not in files or "app.py" not in files:
        raise RuntimeError("The downloaded update is incomplete (no version.json / app.py). Try again later.")
    info = json.loads(zf.read(files["version.json"]).decode("utf-8"))
    new_ver = info.get("version", "?")
    say(f"  Latest version   : {new_ver}")
    if info.get("notes"):
        say("\n  What's new:")
        for line in info["notes"] if isinstance(info["notes"], list) else [info["notes"]]:
            say(f"    - {line}")
    compile(zf.read(files["app.py"]).decode("utf-8"), "app.py", "exec")   # raises if broken -> nothing written

    manifest = []
    for rel in info.get("files", []) + ["version.json"]:
        r = safe_rel(rel)
        if r and r in files and r not in manifest:
            manifest.append(r)
    payload = {rel: zf.read(files[rel]) for rel in manifest}
    changed = [rel for rel, data in payload.items()
               if not (base / rel).is_file() or (base / rel).read_bytes() != data]
    if not changed and not force:
        say("\n  You're already up to date - nothing to do.")
        return 0
    if peakcuts_running():
        say("\n  [!] PeakCuts seems to be running. The update will still install;")
        say("      restart run.bat afterwards so it takes effect.")

    # ---- back up, then write ----
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = base / "backups" / f"backup_{stamp}"
    backed = []
    for rel in changed:
        src = base / rel
        if src.is_file():
            dst = backup / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            backed.append(rel)
    for d in ("templates", "cache", "exports"):
        (base / d).mkdir(parents=True, exist_ok=True)
    order = sorted(changed, key=lambda r: (r == "version.json", r in ("update.py", "update.bat")))
    for rel in order:                     # version.json last: an interrupted update is retried next time
        dst = base / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".update_tmp")
        with open(tmp, "wb") as fh:
            fh.write(payload[rel])
        os.replace(tmp, dst)
    shutil.rmtree(base / "__pycache__", ignore_errors=True)

    # ---- packages ----
    pip_result = "not needed (requirements.txt unchanged)"
    if skip_pip:
        pip_result = "skipped (--no-pip)"
    elif "requirements.txt" in changed or force:
        venv_py = base / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if venv_py.is_file():
            say("\n  Installing / updating Python packages...")
            r = subprocess.run([str(venv_py), "-m", "pip", "install", "--disable-pip-version-check", "-q",
                                "-r", "requirements.txt"], cwd=str(base))
            pip_result = "OK" if r.returncode == 0 else f"FAILED (exit code {r.returncode}) - run setup.bat"
        else:
            pip_result = "venv not found - run setup.bat"

    say("\n" + "=" * 64)
    say(f"  UPDATED: {local_ver or 'older version'}  ->  {new_ver}")
    say("=" * 64)
    for rel in changed:
        say(f"     + {rel}")
    if backed:
        say(f"  Backup of the replaced files: backups/backup_{stamp}/")
    say(f"  Python packages: {pip_result}")
    say("  Untouched: exports/, cache/, presets.json, venv/, ffmpeg.exe, TwitchDownloaderCLI.exe")
    say("\n  NEXT: close the PeakCuts console window, start run.bat again,")
    say("        then press Ctrl + F5 in the browser on http://localhost:5000")
    say("=" * 64)
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:  # noqa
        say(f"\n[ERROR] Update failed: {exc}")
        say("Nothing was changed unless it is listed above.")
        code = 1
    sys.exit(code)
