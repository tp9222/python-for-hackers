#!/usr/bin/env python3
"""
Space Saver -- a local Flask web app that reclaims disk space from finished
projects by re-encoding their video files with HandBrakeCLI (quality-based RF),
without noticeable quality loss.

FEATURES
--------
* Pick any folder to scan, or click a saved preset path.
* Manage preset paths (add / remove) -- a few are seeded for you.
* Full encoding settings (codec, quality RF, speed preset, container, audio).
* All settings AND preset paths are persisted to space_saver_settings.json.
* Scans recursively, lists every video with its size.
* Select which files to shrink, watch live progress, see space saved.
* Safe by default: originals are kept; with "Replace" on they go to the
  Recycle Bin (if `send2trash` is installed) or a .shrink_backup folder.

This single file merges three tools:
  * the Flask web app (default),
  * the Burp "Save copy of project" GUI cleaner (inlined below), and
  * the command-line video shrinker (the `cli` sub-command).

RUN
---
    py -m pip install flask          (and optionally: py -m pip install send2trash)

    # Web app (default):
    py space_saver_app.py
    open http://127.0.0.1:5090

    # Command-line shrinker (no server):
    py space_saver_app.py cli "D:\\Videos" --dry-run
    py space_saver_app.py cli "D:\\Videos" --replace

Requires HandBrakeCLI (the command-line build, separate from the GUI):
https://handbrake.fr/downloads2.php  -- set its path in Settings if not found.
Burp cleaning additionally needs:  py -m pip install pyautogui pywin32

This server binds to 127.0.0.1 only. It performs real file operations
(re-encoding and, if enabled, moving/deleting originals) on THIS machine.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from flask import Flask, jsonify, request, render_template_string

APP_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = APP_DIR / "space_saver_settings.json"
PORT = 5090

# --- Optional GUI-automation deps for the Burp cleaner -------------------- #
# Imported lazily/guarded so the web app and CLI still run without them.
try:
    import pyautogui
    import win32gui
    import win32con
    import win32clipboard
    pyautogui.FAILSAFE = True   # mouse to a screen corner aborts
    pyautogui.PAUSE = 0.15
    _BURP_GUI_OK = True
    _BURP_GUI_ERR = ""
except Exception as _exc:        # noqa: BLE001
    _BURP_GUI_OK = False
    _BURP_GUI_ERR = str(_exc)

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v",
    ".mpg", ".mpeg", ".m2ts", ".ts", ".vob", ".webm", ".3gp", ".ogv",
}
IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff",
}
# Files we never flag as "large" in the big-file alert (handled by their own
# tools / expected to be large).
BIG_ALERT_SKIP_EXT = VIDEO_EXTENSIONS | {".burp"}
WINDOWS_HINTS = [
    r"C:\Program Files\HandBrake\HandBrakeCLI.exe",
    r"C:\Program Files (x86)\HandBrake\HandBrakeCLI.exe",
]

DEFAULT_SETTINGS = {
    "handbrake_path": "",       # blank = auto-detect
    "encoder": "x265",
    "quality": 22,
    "preset": "medium",
    "container": "mkv",
    "audio": "copy",
    "audio_bitrate": 160,
    "min_size_mb": 50,
    "min_saving_pct": 10,
    "suffix": ".shrunk",
    "skip_hevc": True,
    "ffprobe_path": "",
    "replace": False,
    "backup": True,
    "recursive": True,
    "preset_paths": [],
    "mode": "videos",
    "burp_check_inscope": True,
    "burp_set_name": True,
    "burp_countdown": 3,
    "burp_overwrite": False,
    # Images
    "image_quality": 82,          # JPEG/WebP quality
    "image_min_size_kb": 300,     # skip images smaller than this
    "image_min_saving_pct": 10,   # keep re-compress only if this much smaller
    "image_to_webp": False,       # convert everything to .webp (bigger savings)
    "image_suffix": ".small",
    "image_replace": False,
    "image_backup": True,
    # Duplicates / big-file alert
    "large_file_mb": 50,          # warn about non-video/.burp files over this
    # Which operations the smart scan runs (user-selectable)
    "scan_videos": True,
    "scan_images": True,
    "scan_dupes": True,
    "scan_big": True,
    # Performance
    "hw_encoder": "",             # "" = CPU; else "nvenc" / "qsv" / "vce"
    "image_workers": 0,           # 0 = auto (CPU count, capped)
    # Scale / framerate (0 = keep source; downscale only if larger)
    "max_width": 0,
    "max_height": 0,
    "fps_limit": 0,               # 0 = source fps; else cap at this (peak framerate)
}


def default_workers():
    return max(2, min(8, (os.cpu_count() or 4)))


# --------------------------------------------------------------------------- #
#  Settings persistence
# --------------------------------------------------------------------------- #
def seed_preset_paths():
    home = Path.home()
    candidates = [home / "Videos", home / "Downloads", home / "Desktop"]
    return [str(p) for p in candidates if p.exists()]


def load_settings():
    data = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        try:
            data.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    else:
        data["preset_paths"] = seed_preset_paths()
        save_settings(data)
    # make sure every key exists
    for k, v in DEFAULT_SETTINGS.items():
        data.setdefault(k, v)
    return data


def save_settings(data):
    clean = {k: data.get(k, DEFAULT_SETTINGS[k]) for k in DEFAULT_SETTINGS}
    SETTINGS_FILE.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    return clean


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def human(nbytes):
    size = float(nbytes or 0)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024


def find_handbrake(explicit):
    if explicit:
        return explicit if Path(explicit).is_file() else None
    found = shutil.which("HandBrakeCLI") or shutil.which("HandBrakeCLI.exe")
    if found:
        return found
    for hint in WINDOWS_HINTS:
        if Path(hint).is_file():
            return hint
    return None


def find_ffprobe(explicit):
    if explicit:
        return explicit if Path(explicit).is_file() else None
    return shutil.which("ffprobe") or shutil.which("ffprobe.exe")


def pick_path(kind):
    """Open a native folder/file picker on THIS machine and return the choice.
    Runs tkinter in a short-lived subprocess so it never clashes with Flask's
    worker threads. Returns "" when the user cancels."""
    dialogs = {
        "dir": 'filedialog.askdirectory(title="Select a folder")',
        "handbrake": ('filedialog.askopenfilename(title="Select HandBrakeCLI.exe",'
                      'filetypes=[("Executable","*.exe"),("All files","*.*")])'),
        "ffprobe": ('filedialog.askopenfilename(title="Select ffprobe.exe",'
                    'filetypes=[("Executable","*.exe"),("All files","*.*")])'),
    }
    call = dialogs.get(kind, dialogs["dir"])
    script = (
        "import tkinter as tk\n"
        "from tkinter import filedialog\n"
        "r = tk.Tk(); r.withdraw()\n"
        "try:\n"
        "    r.attributes('-topmost', True)\n"
        "except Exception:\n"
        "    pass\n"
        f"p = {call}\n"
        "r.destroy()\n"
        "import sys; sys.stdout.write(p or '')\n"
    )
    try:
        res = subprocess.run([sys.executable, "-c", script],
                             capture_output=True, text=True, timeout=180)
        return (res.stdout or "").strip()
    except Exception:
        return ""


def is_hevc(codec):
    c = (codec or "").lower()
    return ("265" in c) or ("hevc" in c)


def detect_codec(path, hb, ffprobe):
    """Return the lowercased video codec name, or None if undetermined.
    Prefers ffprobe (fast); falls back to a HandBrake scan when hb is given."""
    if ffprobe:
        try:
            out = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_name",
                 "-of", "default=nokey=1:noprint_wrappers=1", str(path)],
                capture_output=True, text=True, timeout=30).stdout.strip()
            if out:
                return out.splitlines()[0].strip().lower()
        except Exception:
            pass
    if hb:
        try:
            res = subprocess.run(
                [hb, "-i", str(path), "-t", "1", "--scan", "--json"],
                capture_output=True, text=True, timeout=90, errors="replace")
            blob = (res.stdout or "") + "\n" + (res.stderr or "")
            marker = "JSON Title Set:"
            i = blob.find(marker)
            if i >= 0:
                obj, _ = json.JSONDecoder().raw_decode(blob[i + len(marker):].lstrip())
                titles = obj.get("TitleList") or []
                if titles:
                    return (titles[0].get("VideoCodec") or "").strip().lower()
        except Exception:
            pass
    return None


def scan_folder(path, recursive, min_size_bytes, suffix):
    root = Path(path)
    if not root.exists():
        return None, "Path does not exist."
    if root.is_file():
        candidates = [root]
    else:
        candidates = root.rglob("*") if recursive else root.glob("*")
    files = []
    for p in candidates:
        try:
            if not p.is_file() or p.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if suffix and p.stem.endswith(suffix):
                continue
            size = p.stat().st_size
            if size < min_size_bytes:
                continue
            files.append({"path": str(p), "size": size, "size_h": human(size)})
        except OSError:
            continue
    files.sort(key=lambda f: f["size"], reverse=True)
    return files, None


_HW_CACHE = {}
# HandBrake hardware-encoder families -> the encoder tokens they expose.
HW_FAMILIES = {
    "nvenc": ("NVIDIA NVENC", {"x265": "nvenc_h265", "x264": "nvenc_h264"}),
    "qsv":   ("Intel QuickSync", {"x265": "qsv_h265", "x264": "qsv_h264"}),
    "vce":   ("AMD VCE", {"x265": "vce_h265", "x264": "vce_h264"}),
}


def detect_hw_encoders(hb):
    """Return the list of hardware families HandBrake can actually use on this
    machine (parsed from `HandBrakeCLI --help`; cached per binary)."""
    if not hb:
        return []
    if hb in _HW_CACHE:
        return _HW_CACHE[hb]
    found = []
    try:
        res = subprocess.run([hb, "--help"], capture_output=True, text=True,
                             timeout=30, errors="replace")
        blob = (res.stdout or "") + (res.stderr or "")
        for fam, (_label, codecs) in HW_FAMILIES.items():
            if any(tok in blob for tok in codecs.values()):
                found.append(fam)
    except Exception:
        pass
    _HW_CACHE[hb] = found
    return found


def resolve_video_encoder(hb, codec, hw):
    """Pick the HandBrake --encoder token. Falls back to software x264/x265 when
    the requested GPU family isn't available. Returns (token, is_hardware)."""
    codec = "x265" if codec == "x265" else "x264"
    if hw and hw in HW_FAMILIES and hw in detect_hw_encoders(hb):
        return HW_FAMILIES[hw][1][codec], True
    return codec, False


def build_command(hb, src, dst, s):
    enc, is_hw = resolve_video_encoder(hb, s["encoder"], s.get("hw_encoder", ""))
    cmd = [
        hb, "--input", str(src), "--output", str(dst),
        "--encoder", enc,
        "--quality", str(s["quality"]),
    ]
    # Software x264/x265 take the speed preset; hardware encoders use their own
    # tuning, so we skip --encoder-preset there to avoid "invalid preset" errors.
    if not is_hw:
        cmd += ["--encoder-preset", s["preset"]]
    # Scale down only if the source is larger (HandBrake keeps aspect ratio).
    mw = int(s.get("max_width") or 0)
    mh = int(s.get("max_height") or 0)
    if mw:
        cmd += ["--maxWidth", str(mw)]
    if mh:
        cmd += ["--maxHeight", str(mh)]
    # Cap frame rate (peak framerate: never above this, lower passes through).
    fps = float(s.get("fps_limit") or 0)
    if fps > 0:
        rate = int(fps) if fps == int(fps) else fps
        cmd += ["--rate", str(rate), "--pfr"]
    cmd += ["--optimize"]
    if s["audio"] == "copy":
        cmd += ["--aencoder", "copy", "--audio-fallback", "av_aac"]
    else:
        cmd += ["--aencoder", "av_aac", "--ab", str(s["audio_bitrate"])]
    cmd += ["--all-audio", "--all-subtitles"]
    return cmd


def backup_original(path, use_backup):
    if not use_backup:
        path.unlink()
        return "deleted permanently"
    try:
        from send2trash import send2trash
        send2trash(str(path))
        return "Recycle Bin"
    except Exception:
        backup_dir = path.parent / ".shrink_backup"
        backup_dir.mkdir(exist_ok=True)
        target = backup_dir / path.name
        n = 1
        while target.exists():
            target = backup_dir / f"{path.stem}({n}){path.suffix}"
            n += 1
        shutil.move(str(path), str(target))
        return f".shrink_backup folder"


# --------------------------------------------------------------------------- #
#  Job engine
# --------------------------------------------------------------------------- #
JOBS = {}
JOB_LOCK = threading.Lock()
PCT_RE = re.compile(r"(\d{1,3}\.\d{1,2})\s*%")


class Job:
    def __init__(self, files, settings, hb):
        self.id = uuid.uuid4().hex[:12]
        self.files = files
        self.settings = settings
        self.hb = hb
        self._ffprobe = find_ffprobe(settings.get("ffprobe_path", ""))
        self.status = "running"      # running | done | cancelled | error
        self.total = len(files)
        self.done = 0
        self.current_file = ""
        self.current_pct = 0.0
        self.log = []
        self.before = 0
        self.after = 0
        self.kept = 0
        self.nogain = 0
        self.errors = 0
        self.skipped = 0
        self.originals = []          # kept-both originals, for post-job cleanup
        self.error = None
        self._cancel = False
        self._proc = None

    def overall_pct(self):
        if not self.total:
            return 100
        return round((self.done + self.current_pct / 100.0) / self.total * 100, 1)

    def as_dict(self):
        return {
            "id": self.id, "status": self.status, "total": self.total,
            "done": self.done, "current_file": self.current_file,
            "current_pct": round(self.current_pct, 1), "overall_pct": self.overall_pct(),
            "log": self.log[-200:], "before": self.before, "after": self.after,
            "before_h": human(self.before), "after_h": human(self.after),
            "saved": self.before - self.after, "saved_h": human(self.before - self.after),
            "saved_pct": round((self.before - self.after) / self.before * 100, 1) if self.before else 0,
            "kept": self.kept, "nogain": self.nogain, "errors": self.errors,
            "skipped": self.skipped, "originals": len(self.originals),
            "error": self.error,
        }

    def say(self, msg):
        self.log.append(msg)

    def cancel(self):
        self._cancel = True
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass

    def run(self):
        s = self.settings
        out_ext = ".mkv" if s["container"] == "mkv" else ".mp4"
        enc, is_hw = resolve_video_encoder(self.hb, s["encoder"], s.get("hw_encoder", ""))
        self.say(f"Encoder: {enc}  ({'GPU — hardware accelerated' if is_hw else 'CPU'})")
        if s.get("hw_encoder") and not is_hw:
            self.say(f"[note] GPU '{s.get('hw_encoder')}' not available in HandBrake; using CPU.")
        caps = []
        if int(s.get("max_width") or 0) or int(s.get("max_height") or 0):
            caps.append(f"max {s.get('max_width') or '∞'}×{s.get('max_height') or '∞'}")
        if float(s.get("fps_limit") or 0) > 0:
            caps.append(f"≤{s.get('fps_limit')} fps")
        if caps:
            self.say("Scale/fps: " + ", ".join(caps) + " (downscale only if larger)")
        try:
            for src_str in self.files:
                if self._cancel:
                    break
                src = Path(src_str)
                self.current_file = src.name
                self.current_pct = 0.0
                if not src.exists():
                    self.say(f"[skip] missing: {src}")
                    self.done += 1
                    continue
                if s.get("skip_hevc"):
                    codec = detect_codec(src, self.hb, self._ffprobe)
                    if is_hevc(codec):
                        self.skipped += 1
                        self.say(f"[skip] already HEVC ({codec}); left unchanged.")
                        self.done += 1
                        continue
                dst = src.with_name(f"{src.stem}{s['suffix']}{out_ext}")
                if dst.exists():
                    dst.unlink(missing_ok=True)
                original_size = src.stat().st_size
                self.say(f"[encode] {src.name}  ({human(original_size)})")

                cmd = build_command(self.hb, src, dst, s)
                self._proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, bufsize=1, encoding="utf-8",
                    errors="replace")
                buf = ""
                while True:
                    ch = self._proc.stdout.read(1)
                    if ch == "":
                        if self._proc.poll() is not None:
                            break
                        continue
                    if ch in ("\r", "\n"):
                        m = PCT_RE.search(buf)
                        if m:
                            self.current_pct = float(m.group(1))
                        buf = ""
                    else:
                        buf += ch
                rc = self._proc.wait()
                self._proc = None

                if self._cancel:
                    dst.unlink(missing_ok=True)
                    self.say("[cancelled] current encode discarded.")
                    break
                if rc != 0 or not dst.exists():
                    self.errors += 1
                    dst.unlink(missing_ok=True)
                    self.say(f"[error] HandBrake exit {rc}; original kept.")
                    self.done += 1
                    continue

                new_size = dst.stat().st_size
                saved = original_size - new_size
                pct = (saved / original_size * 100) if original_size else 0
                self.say(f"   -> {human(new_size)}  ({pct:+.1f}%)")

                if pct < s["min_saving_pct"]:
                    dst.unlink(missing_ok=True)
                    self.nogain += 1
                    self.say(f"   [no gain] below {s['min_saving_pct']}% threshold; re-encode discarded.")
                else:
                    self.before += original_size
                    self.after += new_size
                    self.kept += 1
                    if s["replace"]:
                        where = backup_original(src, use_backup=s["backup"])
                        final = src.with_suffix(out_ext)
                        if final.exists() and final != dst:
                            pass  # keep the .shrunk name to avoid clobber
                        else:
                            dst.rename(final)
                        self.say(f"   [replaced] original -> {where}")
                    else:
                        self.originals.append(str(src))
                        self.say(f"   [kept both] new file: {dst.name}")

                self.current_pct = 100.0
                self.done += 1

            if self._cancel:
                self.status = "cancelled"
            else:
                self.status = "done"
                self.current_file = ""
                self.say("Finished.")
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)
            self.say(f"[fatal] {exc}")


def active_job():
    for j in JOBS.values():
        if j.status == "running":
            return j
    return None


def trash_file(path, use_backup=True, backup_name=".shrink_backup"):
    """Send a file to the Recycle Bin (send2trash) or a backup folder.
    Returns a short description of where it went. Never hard-deletes unless
    use_backup is False."""
    path = Path(path)
    if not use_backup:
        path.unlink()
        return "deleted permanently"
    try:
        from send2trash import send2trash
        send2trash(str(path))
        return "Recycle Bin"
    except Exception:
        backup_dir = path.parent / backup_name
        backup_dir.mkdir(exist_ok=True)
        target = backup_dir / path.name
        n = 1
        while target.exists():
            target = backup_dir / f"{path.stem}({n}){path.suffix}"
            n += 1
        shutil.move(str(path), str(target))
        return f"{backup_name} folder"


# --------------------------------------------------------------------------- #
#  Image compression engine (Pillow)
# --------------------------------------------------------------------------- #
IMAGE_JOBS = {}

try:
    from PIL import Image as _PILImage
    _PIL_OK = True
    _PIL_ERR = ""
except Exception as _pexc:       # noqa: BLE001
    _PIL_OK = False
    _PIL_ERR = str(_pexc)


def scan_images(path, recursive, min_size_bytes, suffix):
    root = Path(path)
    if not root.exists():
        return None, "Path does not exist."
    candidates = ([root] if root.is_file()
                  else (root.rglob("*") if recursive else root.glob("*")))
    files = []
    for p in candidates:
        try:
            if not p.is_file() or p.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            if suffix and p.stem.endswith(suffix):
                continue
            size = p.stat().st_size
            if size < min_size_bytes:
                continue
            files.append({"path": str(p), "size": size, "size_h": human(size),
                          "ext": p.suffix.lower()})
        except OSError:
            continue
    files.sort(key=lambda f: f["size"], reverse=True)
    return files, None


def compress_image(src, dst, quality, to_webp):
    """Re-encode one image smaller. Returns the new size in bytes.
    Strips metadata; keeps format unless to_webp is set."""
    with _PILImage.open(src) as im:
        fmt = "WEBP" if to_webp else None
        params = {}
        target_ext = dst.suffix.lower()
        if to_webp or target_ext == ".webp":
            params = {"quality": int(quality), "method": 6}
            im2 = im.convert("RGBA") if im.mode in ("RGBA", "LA", "P") else im.convert("RGB")
            im2.save(dst, "WEBP", **params)
        elif target_ext in (".jpg", ".jpeg"):
            im2 = im.convert("RGB")
            im2.save(dst, "JPEG", quality=int(quality), optimize=True, progressive=True)
        elif target_ext == ".png":
            im.save(dst, "PNG", optimize=True)
        else:  # bmp/tiff -> re-save optimized in place-format
            im.save(dst)
    return dst.stat().st_size


class ImageJob:
    def __init__(self, files, settings):
        self.id = uuid.uuid4().hex[:12]
        self.files = files
        self.settings = settings
        self.status = "running"
        self.total = len(files)
        self.done = 0
        self.current_file = ""
        self.log = []
        self.before = 0
        self.after = 0
        self.kept = 0
        self.nogain = 0
        self.errors = 0
        self.originals = []          # kept-both originals, for post-job cleanup
        self.error = None
        self._cancel = False

    def say(self, msg):
        self.log.append(str(msg))

    def cancel(self):
        self._cancel = True

    def overall_pct(self):
        return 100 if not self.total else round(self.done / self.total * 100, 1)

    def as_dict(self):
        return {
            "id": self.id, "status": self.status, "total": self.total,
            "done": self.done, "current_file": self.current_file,
            "overall_pct": self.overall_pct(), "log": self.log[-200:],
            "before": self.before, "after": self.after,
            "saved": self.before - self.after,
            "saved_h": human(self.before - self.after),
            "saved_pct": round((self.before - self.after) / self.before * 100, 1) if self.before else 0,
            "kept": self.kept, "nogain": self.nogain, "errors": self.errors,
            "originals": len(self.originals), "error": self.error,
        }

    def run(self):
        s = self.settings
        q = int(s.get("image_quality", 82))
        to_webp = bool(s.get("image_to_webp"))
        suffix = s.get("image_suffix", ".small")
        min_saving = float(s.get("image_min_saving_pct", 10))
        workers = int(s.get("image_workers") or 0) or default_workers()
        workers = max(1, min(workers, 32))
        lock = threading.Lock()

        def work(src_str):
            if self._cancel:
                return
            src = Path(src_str)
            if not src.exists():
                with lock:
                    self.current_file = src.name
                    self.say(f"[skip] missing: {src}")
                    self.done += 1
                return
            out_ext = ".webp" if to_webp else src.suffix.lower()
            dst = src.with_name(f"{src.stem}{suffix}{out_ext}")
            try:
                if dst.exists():
                    dst.unlink(missing_ok=True)
            except OSError:
                pass
            orig = src.stat().st_size
            try:
                new_size = compress_image(src, dst, q, to_webp)
            except Exception as exc:
                with lock:
                    self.errors += 1
                    try:
                        dst.unlink(missing_ok=True)
                    except OSError:
                        pass
                    self.current_file = src.name
                    self.say(f"[error] {src.name}: {exc}; original kept.")
                    self.done += 1
                return
            saved = orig - new_size
            pct = (saved / orig * 100) if orig else 0
            with lock:
                self.current_file = src.name
                self.say(f"[image] {src.name}  {human(orig)} -> {human(new_size)}  ({pct:+.1f}%)")
                if pct < min_saving:
                    try:
                        dst.unlink(missing_ok=True)
                    except OSError:
                        pass
                    self.nogain += 1
                    self.say(f"   [no gain] below {min_saving:.0f}%; discarded.")
                else:
                    self.before += orig
                    self.after += new_size
                    self.kept += 1
                    if s.get("image_replace"):
                        where = trash_file(src, use_backup=s.get("image_backup", True))
                        if not to_webp and dst.suffix.lower() == src.suffix.lower():
                            try:
                                dst.replace(src)
                            except OSError:
                                pass
                            self.say(f"   [replaced] original -> {where}")
                        else:
                            self.say(f"   [replaced] original -> {where}; new: {dst.name}")
                    else:
                        self.originals.append(str(src))
                        self.say(f"   [kept both] new file: {dst.name}")
                self.done += 1

        try:
            self.say(f"Compressing {self.total} image(s) using {workers} worker thread(s)…")
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(work, f) for f in self.files]
                for _ in as_completed(futs):
                    if self._cancel:
                        break
            self.status = "cancelled" if self._cancel else "done"
            if not self._cancel:
                self.current_file = ""
                self.say("Finished.")
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)
            self.say(f"[fatal] {exc}")


def active_image_job():
    for j in IMAGE_JOBS.values():
        if j.status == "running":
            return j
    return None


# --------------------------------------------------------------------------- #
#  Duplicate finder + big-file alert
# --------------------------------------------------------------------------- #
def _hash_file(path, chunk=1 << 20):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def find_duplicates(path, recursive, large_bytes):
    """Walk a folder once; return (duplicate groups, big-file alerts).
    Duplicates are grouped by size then content hash. In each group the file
    with the shortest path is marked keep; the rest are deletable."""
    root = Path(path)
    if not root.exists():
        return None, None, "Path does not exist."
    walker = root.rglob("*") if recursive else root.glob("*")
    by_size = {}
    big = []
    for p in walker:
        try:
            if not p.is_file():
                continue
            size = p.stat().st_size
        except OSError:
            continue
        by_size.setdefault(size, []).append(p)
        if size >= large_bytes and p.suffix.lower() not in BIG_ALERT_SKIP_EXT:
            big.append({"path": str(p), "size": size, "size_h": human(size),
                        "ext": p.suffix.lower() or "(none)"})

    groups = []
    for size, paths in by_size.items():
        if size == 0 or len(paths) < 2:
            continue
        by_hash = {}
        for p in paths:
            try:
                by_hash.setdefault(_hash_file(p), []).append(p)
            except OSError:
                continue
        for digest, dup in by_hash.items():
            if len(dup) < 2:
                continue
            dup_sorted = sorted(dup, key=lambda x: (len(str(x)), str(x)))
            keep = dup_sorted[0]
            others = dup_sorted[1:]
            groups.append({
                "hash": digest[:12], "size": size, "size_h": human(size),
                "count": len(dup), "keep": str(keep),
                "dupes": [str(p) for p in others],
                "reclaimable": size * len(others),
                "reclaimable_h": human(size * len(others)),
            })
    groups.sort(key=lambda g: g["reclaimable"], reverse=True)
    big.sort(key=lambda f: f["size"], reverse=True)
    return groups, big, None


# --------------------------------------------------------------------------- #
#  Burp project cleaning (GUI automation of "Save copy of project")
#
#  Burp has NO command-line / headless way to save a scope-filtered project copy
#  (confirmed against PortSwigger docs). The only way is the GUI dialog, so the
#  functions below drive that dialog: they find the "Save copy of project"
#  window, scale a set of reference click points (measured from a 720x518
#  screenshot of page 1) onto the live window rect, tick "Save in-scope items
#  only", set the name, and click Next. The page-2 (file location) step is
#  best-effort until that screen is calibrated.
#
#  SAFETY: pyautogui FAILSAFE is on (slam the mouse into a screen corner to
#  abort); a countdown runs before any click; the caller passes a non-clobbering
#  output path.
# --------------------------------------------------------------------------- #
BURP_DIALOG_TITLE = "Save copy of project"

# Reference frame (720x518 screenshot of page 1, title bar included) and the
# pixel coords of the controls we act on, as (x, y) in that frame.
BURP_REF = {
    "size": (720, 518),
    "inscope_checkbox": (60, 321),   # "Save in-scope items only" checkbox
    "name_field": (335, 372),        # "New project name" text field
    "next_btn": (668, 491),          # "Next" button
}


def _burp_set_clipboard(text):
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()


def burp_find_dialog(title=BURP_DIALOG_TITLE):
    """Return the hwnd of the visible window whose title matches, else None."""
    matches = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            t = (win32gui.GetWindowText(hwnd) or "").strip()
            if t.lower() == title.lower():
                matches.append(hwnd)

    win32gui.EnumWindows(cb, None)
    return matches[0] if matches else None


def _burp_foreground(hwnd):
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass


def burp_points_for(hwnd, ref=BURP_REF):
    """Map the reference control coords onto the live window's screen rect."""
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    w, h = right - left, bottom - top
    rw, rh = ref["size"]
    sx, sy = w / rw, h / rh
    pts = {}
    for key, (x, y) in ref.items():
        if key == "size":
            continue
        pts[key] = (int(left + x * sx), int(top + y * sy))
    return pts, (left, top, right, bottom)


def burp_dialog_status(ref=BURP_REF):
    """Report whether the dialog is open and where its click points land."""
    hwnd = burp_find_dialog()
    if not hwnd:
        return {"found": False}
    pts, rect = burp_points_for(hwnd, ref)
    return {"found": True, "rect": list(rect), "points": pts}


def burp_preview(log=print, ref=BURP_REF):
    """Dry run: move the mouse to each click point WITHOUT clicking."""
    hwnd = burp_find_dialog()
    if not hwnd:
        raise RuntimeError(f'Could not find the "{BURP_DIALOG_TITLE}" window. '
                           f'Open it in Burp first.')
    _burp_foreground(hwnd)
    time.sleep(0.3)
    pts, rect = burp_points_for(hwnd, ref)
    log(f"Dialog window rect: {rect}")
    for name in ("inscope_checkbox", "name_field", "next_btn"):
        x, y = pts[name]
        log(f"  would click {name} at ({x}, {y})")
        pyautogui.moveTo(x, y, duration=0.45)
        time.sleep(0.35)
    log("Dry run complete -- no clicks were sent. Adjust BURP_REF points if the "
        "cursor did not land on the controls.")
    return pts


def burp_clean_dialog(orig_path, output_path, set_name=True, check_inscope=True,
                      countdown=3, page2_delay=1.8, log=print, ref=BURP_REF):
    """Automate the dialog to write output_path. Returns (ok, new_size_bytes)."""
    out = Path(output_path)
    hwnd = burp_find_dialog()
    if not hwnd:
        raise RuntimeError(
            f'Could not find the "{BURP_DIALOG_TITLE}" window. In Burp, open the '
            f'project, then Burp menu -> Save copy of project, then retry.')

    for i in range(int(countdown), 0, -1):
        log(f"Starting in {i}...  (slam the mouse into a screen corner to abort)")
        time.sleep(1)

    _burp_foreground(hwnd)
    time.sleep(0.4)
    pts, _ = burp_points_for(hwnd, ref)

    if check_inscope:
        log('Ticking "Save in-scope items only".')
        pyautogui.click(*pts["inscope_checkbox"])
        time.sleep(0.3)

    if set_name:
        log(f'Setting project name to "{out.stem}".')
        pyautogui.click(*pts["name_field"])
        time.sleep(0.2)
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.1)
        _burp_set_clipboard(out.stem)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.2)

    log("Clicking Next.")
    pyautogui.click(*pts["next_btn"])
    time.sleep(page2_delay)

    # ---- Page 2: file location (best-effort; layout not captured) ----
    log(f"Entering output path: {out}")
    _burp_set_clipboard(str(out))
    pyautogui.hotkey("ctrl", "a")
    time.sleep(0.1)
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.3)
    pyautogui.press("enter")
    time.sleep(0.6)

    for _ in range(60):
        if out.exists() and out.stat().st_size > 0:
            size = out.stat().st_size
            log(f"Done. Wrote {out.name} ({size:,} bytes).")
            return True, size
        time.sleep(0.5)

    log("Could not confirm the file was written within 30s. The page-2 (file "
        "location) step may need calibration -- share a screenshot of that "
        "screen so the automation can be made exact.")
    return False, 0


BURP_JOBS = {}


def burp_output_path(orig_path, overwrite=False):
    p = Path(orig_path)
    out = p.with_name(f"{p.stem}_clean{p.suffix}")
    if overwrite:
        return out
    n = 2
    while out.exists():
        out = p.with_name(f"{p.stem}_clean_{n}{p.suffix}")
        n += 1
    return out


class BurpJob:
    def __init__(self):
        self.id = uuid.uuid4().hex[:12]
        self.status = "running"      # running | done | error
        self.log = []
        self.ok = None
        self.saved = 0
        self.new_path = ""
        self.error = None

    def say(self, msg):
        self.log.append(str(msg))

    def as_dict(self):
        return {
            "id": self.id, "status": self.status, "log": self.log[-200:],
            "success": self.ok, "saved": self.saved, "saved_h": human(self.saved),
            "new_path": self.new_path, "error": self.error,
        }


def run_burp(job, orig, out, s, dry):
    if not _BURP_GUI_OK:
        job.status = "error"
        job.error = (f"GUI automation unavailable: {_BURP_GUI_ERR}. "
                     f"Run: pip install pyautogui pywin32")
        job.say(job.error)
        return
    try:
        if dry:
            burp_preview(log=job.say)
            job.ok = True
            job.status = "done"
            return
        orig_size = Path(orig).stat().st_size if Path(orig).exists() else 0
        ok, new_size = burp_clean_dialog(
            orig, out,
            set_name=bool(s.get("burp_set_name", True)),
            check_inscope=bool(s.get("burp_check_inscope", True)),
            countdown=int(s.get("burp_countdown", 3)),
            log=job.say)
        job.ok = ok
        if ok:
            job.new_path = str(out)
            job.saved = max(0, orig_size - new_size)
            job.status = "done"
        else:
            job.status = "error"
            job.error = ("Could not confirm the cleaned file. The page-2 file "
                         "dialog likely needs calibration.")
    except Exception as exc:
        job.status = "error"
        job.error = str(exc)
        job.say(f"[error] {exc}")


# --------------------------------------------------------------------------- #
#  Flask app
# --------------------------------------------------------------------------- #
app = Flask(__name__)


@app.route("/")
def index():
    return render_template_string(PAGE, port=PORT)


@app.route("/api/settings", methods=["GET"])
def api_get_settings():
    s = load_settings()
    hb = find_handbrake(s["handbrake_path"])
    hw = detect_hw_encoders(hb)
    hw_list = [{"id": k, "label": HW_FAMILIES[k][0]} for k in hw]
    return jsonify({"settings": s, "handbrake": hb, "handbrake_ok": bool(hb),
                    "hw_available": hw_list, "default_workers": default_workers()})


@app.route("/api/settings", methods=["POST"])
def api_save_settings():
    incoming = request.get_json(force=True) or {}
    current = load_settings()
    current.update(incoming)
    saved = save_settings(current)
    hb = find_handbrake(saved["handbrake_path"])
    return jsonify({"ok": True, "settings": saved, "handbrake": hb, "handbrake_ok": bool(hb)})


@app.route("/api/presets", methods=["POST"])
def api_presets():
    body = request.get_json(force=True) or {}
    action = body.get("action")
    path = (body.get("path") or "").strip()
    s = load_settings()
    presets = s.get("preset_paths", [])
    if action == "add" and path and path not in presets:
        presets.append(path)
    elif action == "remove" and path in presets:
        presets.remove(path)
    s["preset_paths"] = presets
    save_settings(s)
    return jsonify({"ok": True, "preset_paths": presets})


@app.route("/api/browse", methods=["POST"])
def api_browse():
    body = request.get_json(force=True) or {}
    kind = (body.get("kind") or "dir").strip()
    path = pick_path(kind)
    return jsonify({"ok": True, "path": path})


@app.route("/api/scan", methods=["POST"])
def api_scan():
    body = request.get_json(force=True) or {}
    path = (body.get("path") or "").strip()
    s = load_settings()
    if not path:
        return jsonify({"ok": False, "error": "Enter a folder path."})
    min_bytes = int(float(s["min_size_mb"]) * 1024 * 1024)
    files, err = scan_folder(path, s["recursive"], min_bytes, s["suffix"])
    if err:
        return jsonify({"ok": False, "error": err})
    ffprobe = find_ffprobe(s.get("ffprobe_path", ""))
    fast_detect = bool(s.get("skip_hevc")) and bool(ffprobe)
    for f in files:
        codec = detect_codec(f["path"], None, ffprobe) if fast_detect else None
        f["codec"] = codec or ""
        f["is_hevc"] = is_hevc(codec)
    if not s.get("skip_hevc"):
        detect_mode = "off"
    elif ffprobe:
        detect_mode = "ffprobe"
    else:
        detect_mode = "handbrake-at-encode"
    total = sum(f["size"] for f in files)
    return jsonify({"ok": True, "files": files, "count": len(files),
                    "total": total, "total_h": human(total),
                    "detect_mode": detect_mode})


@app.route("/api/run", methods=["POST"])
def api_run():
    body = request.get_json(force=True) or {}
    files = body.get("files") or []
    if not files:
        return jsonify({"ok": False, "error": "No files selected."})
    if active_job():
        return jsonify({"ok": False, "error": "A job is already running."})
    s = load_settings()
    hb = find_handbrake(s["handbrake_path"])
    if not hb:
        return jsonify({"ok": False, "error":
                        "HandBrakeCLI not found. Set its path in Settings."})
    with JOB_LOCK:
        job = Job(files, s, hb)
        JOBS[job.id] = job
    threading.Thread(target=job.run, daemon=True).start()
    return jsonify({"ok": True, "job_id": job.id})


@app.route("/api/job/<job_id>")
def api_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "No such job."})
    return jsonify({"ok": True, **job.as_dict()})


@app.route("/api/job/<job_id>/cancel", methods=["POST"])
def api_cancel(job_id):
    job = JOBS.get(job_id)
    if job:
        job.cancel()
    return jsonify({"ok": True})


# ---- Images ------------------------------------------------------------- #
@app.route("/api/image/scan", methods=["POST"])
def api_image_scan():
    body = request.get_json(force=True) or {}
    path = (body.get("path") or "").strip()
    if not path:
        return jsonify({"ok": False, "error": "Enter a folder path."})
    if not _PIL_OK:
        return jsonify({"ok": False, "error": f"Pillow not available: {_PIL_ERR}. "
                                              f"Run: pip install pillow"})
    s = load_settings()
    min_bytes = int(float(s["image_min_size_kb"]) * 1024)
    files, err = scan_images(path, s["recursive"], min_bytes, s["image_suffix"])
    if err:
        return jsonify({"ok": False, "error": err})
    total = sum(f["size"] for f in files)
    return jsonify({"ok": True, "files": files, "count": len(files),
                    "total": total, "total_h": human(total)})


@app.route("/api/image/run", methods=["POST"])
def api_image_run():
    body = request.get_json(force=True) or {}
    files = body.get("files") or []
    if not files:
        return jsonify({"ok": False, "error": "No images selected."})
    if not _PIL_OK:
        return jsonify({"ok": False, "error": f"Pillow not available: {_PIL_ERR}"})
    if active_image_job():
        return jsonify({"ok": False, "error": "An image job is already running."})
    s = load_settings()
    job = ImageJob(files, s)
    IMAGE_JOBS[job.id] = job
    threading.Thread(target=job.run, daemon=True).start()
    return jsonify({"ok": True, "job_id": job.id})


@app.route("/api/image/job/<job_id>")
def api_image_job(job_id):
    job = IMAGE_JOBS.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "No such job."})
    return jsonify({"ok": True, **job.as_dict()})


@app.route("/api/image/job/<job_id>/cancel", methods=["POST"])
def api_image_cancel(job_id):
    job = IMAGE_JOBS.get(job_id)
    if job:
        job.cancel()
    return jsonify({"ok": True})


# ---- Duplicates + big-file alert ---------------------------------------- #
@app.route("/api/dupes/scan", methods=["POST"])
def api_dupes_scan():
    body = request.get_json(force=True) or {}
    path = (body.get("path") or "").strip()
    if not path:
        return jsonify({"ok": False, "error": "Enter a folder path."})
    s = load_settings()
    large_bytes = int(float(s["large_file_mb"]) * 1024 * 1024)
    groups, big, err = find_duplicates(path, s["recursive"], large_bytes)
    if err:
        return jsonify({"ok": False, "error": err})
    reclaim = sum(g["reclaimable"] for g in groups)
    return jsonify({"ok": True, "groups": groups, "big_files": big,
                    "group_count": len(groups),
                    "reclaimable": reclaim, "reclaimable_h": human(reclaim),
                    "large_mb": s["large_file_mb"]})


@app.route("/api/dupes/delete", methods=["POST"])
def api_dupes_delete():
    body = request.get_json(force=True) or {}
    paths = body.get("paths") or []
    s = load_settings()
    use_backup = bool(s.get("backup", True))
    freed, deleted, errs = 0, 0, []
    for ps in paths:
        p = Path(ps)
        try:
            size = p.stat().st_size if p.exists() else 0
            trash_file(p, use_backup=use_backup)
            freed += size
            deleted += 1
        except Exception as exc:
            errs.append(f"{p.name}: {exc}")
    return jsonify({"ok": True, "deleted": deleted, "freed": freed,
                    "freed_h": human(freed), "errors": errs,
                    "where": "Recycle Bin" if use_backup else "permanently deleted"})


# ---- Smart scan: one folder walk finds videos + images + duplicates ----- #
SMART_VIDEO_FLOOR = 200 * 1024     # ignore videos under 200 KB (thumbnails etc.)
SMART_IMAGE_FLOOR = 50 * 1024      # ignore images under 50 KB (icons etc.)


@app.route("/api/smartscan", methods=["POST"])
def api_smartscan():
    body = request.get_json(force=True) or {}
    path = (body.get("path") or "").strip()
    if not path:
        return jsonify({"ok": False, "error": "Enter a folder path."})
    root = Path(path)
    if not root.exists():
        return jsonify({"ok": False, "error": "Path does not exist."})
    s = load_settings()
    # Which operations to run (body overrides saved settings).
    do_v = bool(body.get("videos", s.get("scan_videos", True)))
    do_i = bool(body.get("images", s.get("scan_images", True)))
    do_d = bool(body.get("dupes", s.get("scan_dupes", True)))
    do_b = bool(body.get("big", s.get("scan_big", True)))
    recursive = s["recursive"]
    large_bytes = int(float(s["large_file_mb"]) * 1024 * 1024)
    vsuffix = s.get("suffix", ".shrunk")
    isuffix = s.get("image_suffix", ".small")
    hb = find_handbrake(s["handbrake_path"])
    ffprobe = find_ffprobe(s.get("ffprobe_path", ""))

    walker = root.rglob("*") if recursive else root.glob("*")
    videos, images, big = [], [], []
    by_size = {}
    for p in walker:
        try:
            if not p.is_file():
                continue
            ext = p.suffix.lower()
            size = p.stat().st_size
        except OSError:
            continue
        if do_d:                      # only need size buckets for duplicate hashing
            by_size.setdefault(size, []).append(p)
        if do_b and size >= large_bytes and ext not in BIG_ALERT_SKIP_EXT:
            big.append({"path": str(p), "size": size, "size_h": human(size),
                        "ext": ext or "(none)"})
        if do_v and ext in VIDEO_EXTENSIONS and size >= SMART_VIDEO_FLOOR:
            if not (vsuffix and p.stem.endswith(vsuffix)):
                videos.append({"path": str(p), "size": size, "size_h": human(size)})
        elif do_i and ext in IMAGE_EXTENSIONS and size >= SMART_IMAGE_FLOOR:
            if not (isuffix and p.stem.endswith(isuffix)):
                images.append({"path": str(p), "size": size, "size_h": human(size),
                               "ext": ext})

    # Codec detection for videos (only the fast ffprobe path, to stay snappy).
    for v in videos:
        codec = detect_codec(v["path"], None, ffprobe) if ffprobe else None
        v["codec"] = codec or ""
        v["is_hevc"] = is_hevc(codec)
    if not s.get("skip_hevc"):
        detect_mode = "off"
    elif ffprobe:
        detect_mode = "ffprobe"
    else:
        detect_mode = "handbrake-at-encode"

    # Duplicate groups: hash same-size files in parallel (hashing is the slow
    # part, and it is I/O-bound, so a thread pool helps a lot on many files).
    groups = []
    candidates = [(size, p) for size, paths in by_size.items()
                  if size > 0 and len(paths) >= 2 for p in paths]
    if candidates:
        hw = max(4, min((os.cpu_count() or 4) * 4, 64))

        def _hash_one(item):
            size, p = item
            try:
                return (size, _hash_file(p), str(p))
            except OSError:
                return None

        buckets = {}
        with ThreadPoolExecutor(max_workers=hw) as ex:
            for r in ex.map(_hash_one, candidates):
                if r is None:
                    continue
                size, digest, p = r
                buckets.setdefault((size, digest), []).append(p)
        for (size, digest), dup in buckets.items():
            if len(dup) < 2:
                continue
            dup_sorted = sorted(dup, key=lambda x: (len(x), x))
            groups.append({
                "hash": digest[:12], "size": size, "size_h": human(size),
                "count": len(dup),
                "files": dup_sorted,                      # all copies; UI picks keeper
                "reclaimable": size * (len(dup) - 1),     # if exactly one kept
                "reclaimable_h": human(size * (len(dup) - 1)),
            })

    videos.sort(key=lambda f: f["size"], reverse=True)
    images.sort(key=lambda f: f["size"], reverse=True)
    groups.sort(key=lambda g: g["reclaimable"], reverse=True)
    big.sort(key=lambda f: f["size"], reverse=True)
    vtotal = sum(f["size"] for f in videos)
    itotal = sum(f["size"] for f in images)
    reclaim = sum(g["reclaimable"] for g in groups)
    return jsonify({
        "ok": True,
        "videos": videos, "video_total_h": human(vtotal), "detect_mode": detect_mode,
        "handbrake_ok": bool(hb),
        "images": images, "image_total_h": human(itotal), "pillow_ok": _PIL_OK,
        "groups": groups, "reclaimable_h": human(reclaim),
        "big_files": big, "large_mb": s["large_file_mb"],
    })


# ---- Post-conversion: delete / move the kept originals ------------------- #
@app.route("/api/originals/<job_id>")
def api_originals(job_id):
    job = JOBS.get(job_id) or IMAGE_JOBS.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "No such job."})
    origs = [o for o in getattr(job, "originals", []) if Path(o).exists()]
    total = sum(Path(o).stat().st_size for o in origs)
    return jsonify({"ok": True, "originals": origs, "count": len(origs),
                    "total": total, "total_h": human(total)})


@app.route("/api/originals/cleanup", methods=["POST"])
def api_originals_cleanup():
    body = request.get_json(force=True) or {}
    job_id = body.get("job_id")
    action = (body.get("action") or "").strip()   # "delete" | "move"
    dest = (body.get("dest") or "").strip()
    job = JOBS.get(job_id) or IMAGE_JOBS.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "No such job."})
    origs = [o for o in getattr(job, "originals", []) if Path(o).exists()]
    if not origs:
        return jsonify({"ok": False, "error": "No original files remain."})
    s = load_settings()
    done, freed, errs = 0, 0, []
    if action == "move":
        if not dest:
            return jsonify({"ok": False, "error": "Choose a destination folder."})
        dpath = Path(dest)
        try:
            dpath.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Cannot create folder: {exc}"})
        for o in origs:
            src = Path(o)
            try:
                target = dpath / src.name
                n = 1
                while target.exists():
                    target = dpath / f"{src.stem}({n}){src.suffix}"
                    n += 1
                freed += src.stat().st_size
                shutil.move(str(src), str(target))
                done += 1
            except Exception as exc:
                errs.append(f"{src.name}: {exc}")
        msg = f"moved to {dest}"
    elif action == "delete":
        use_backup = bool(s.get("backup", True))
        for o in origs:
            src = Path(o)
            try:
                freed += src.stat().st_size
                trash_file(src, use_backup=use_backup)
                done += 1
            except Exception as exc:
                errs.append(f"{src.name}: {exc}")
        msg = "Recycle Bin" if use_backup else "permanently deleted"
    else:
        return jsonify({"ok": False, "error": "Unknown action."})
    # Drop handled originals so a second click is a no-op.
    job.originals = [o for o in getattr(job, "originals", []) if Path(o).exists()]
    return jsonify({"ok": True, "done": done, "freed": freed,
                    "freed_h": human(freed), "errors": errs, "where": msg})


@app.route("/api/burp/scan", methods=["POST"])
def api_burp_scan():
    body = request.get_json(force=True) or {}
    path = (body.get("path") or "").strip()
    if not path:
        return jsonify({"ok": False, "error": "Enter a folder path."})
    root = Path(path)
    if not root.exists():
        return jsonify({"ok": False, "error": "Path does not exist."})
    s = load_settings()
    overwrite = bool(s.get("burp_overwrite"))
    files = []
    srcs = [root] if root.is_file() else sorted(root.glob("*.burp"))
    for p in srcs:
        try:
            if not p.is_file() or p.suffix.lower() != ".burp":
                continue
            if p.stem.endswith("_clean") or "_clean_" in p.stem:
                continue
            size = p.stat().st_size
            out = burp_output_path(p, overwrite)
            files.append({"path": str(p), "name": p.name, "size": size,
                          "size_h": human(size), "out_name": out.name,
                          "out_path": str(out)})
        except OSError:
            continue
    return jsonify({"ok": True, "files": files, "count": len(files)})


@app.route("/api/burp/dialog")
def api_burp_dialog():
    if not _BURP_GUI_OK:
        return jsonify({"ok": False, "found": False,
                        "error": f"GUI automation unavailable: {_BURP_GUI_ERR}. "
                                 f"Run: pip install pyautogui pywin32"})
    try:
        return jsonify({"ok": True, **burp_dialog_status()})
    except Exception as exc:
        return jsonify({"ok": False, "found": False, "error": str(exc)})


@app.route("/api/burp/clean", methods=["POST"])
def api_burp_clean():
    body = request.get_json(force=True) or {}
    dry = bool(body.get("dry_run"))
    orig = (body.get("orig_path") or "").strip()
    s = load_settings()
    if not dry and (not orig or not Path(orig).exists()):
        return jsonify({"ok": False, "error": "Select an existing .burp file."})
    out = burp_output_path(orig, bool(s.get("burp_overwrite"))) if orig else ""
    job = BurpJob()
    BURP_JOBS[job.id] = job
    threading.Thread(target=run_burp, args=(job, orig, str(out), s, dry),
                     daemon=True).start()
    return jsonify({"ok": True, "job_id": job.id})


@app.route("/api/burp/job/<job_id>")
def api_burp_job(job_id):
    job = BURP_JOBS.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "No such job."})
    return jsonify({"ok": True, **job.as_dict()})


# --------------------------------------------------------------------------- #
#  Front-end (single page)
# --------------------------------------------------------------------------- #
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Space Saver</title>
<style>
  :root{
    --bg:#0f1420; --panel:#171e2e; --panel2:#1e2740; --line:#2a3550;
    --text:#e6ebf5; --muted:#8a97b5; --accent:#4f8cff; --accent2:#2bd4a0;
    --warn:#ffb020; --danger:#ff5a5a; --radius:12px;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);
    font:14px/1.5 system-ui,Segoe UI,Roboto,sans-serif}
  header{padding:18px 24px;border-bottom:1px solid var(--line);
    display:flex;align-items:center;gap:14px;background:var(--panel)}
  header h1{font-size:18px;margin:0;font-weight:650}
  header .tag{color:var(--muted);font-size:12px}
  .hb{margin-left:auto;font-size:12px;padding:6px 12px;border-radius:999px;
    border:1px solid var(--line)}
  .hb.ok{color:var(--accent2);border-color:#1f6b53;background:#10241d}
  .hb.bad{color:var(--danger);border-color:#6b1f1f;background:#241010}
  main{max-width:1100px;margin:0 auto;padding:22px;display:grid;gap:20px}
  .panel{background:var(--panel);border:1px solid var(--line);
    border-radius:var(--radius);padding:18px}
  .panel h2{margin:0 0 14px;font-size:15px;font-weight:600;
    display:flex;align-items:center;gap:8px}
  h3{margin:18px 0 8px;font-size:14px;font-weight:600}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:14px}
  label{display:block;font-size:12px;color:var(--muted);margin-bottom:5px}
  input,select{width:100%;background:var(--panel2);border:1px solid var(--line);
    color:var(--text);padding:9px 11px;border-radius:8px;font-size:13px}
  input[type=checkbox],input[type=radio]{width:auto}
  .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  .chk{display:flex;align-items:center;gap:8px;background:var(--panel2);
    border:1px solid var(--line);padding:9px 11px;border-radius:8px;font-size:13px}
  .chk label{margin:0;color:var(--text)}
  button{background:var(--accent);color:#fff;border:0;padding:9px 16px;
    border-radius:8px;font-size:13px;font-weight:600;cursor:pointer}
  button.ghost{background:transparent;border:1px solid var(--line);color:var(--text)}
  button.ok{background:var(--accent2);color:#06241b}
  button.danger{background:var(--danger)}
  button.small{padding:5px 10px;font-size:12px}
  button:disabled{opacity:.45;cursor:not-allowed}
  .qbtn.active{background:var(--accent);color:#fff;border-color:var(--accent)}
  .chips{display:flex;flex-wrap:wrap;gap:8px}
  .chip{background:var(--panel2);border:1px solid var(--line);border-radius:999px;
    padding:6px 10px 6px 12px;font-size:12px;display:flex;align-items:center;gap:8px}
  .chip .go{cursor:pointer}
  .chip .x{cursor:pointer;color:var(--muted);font-weight:700}
  .chip .x:hover{color:var(--danger)}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line)}
  th{color:var(--muted);font-weight:600}
  td.size{text-align:right;white-space:nowrap;color:var(--accent2)}
  .scroll{max-height:300px;overflow:auto;border:1px solid var(--line);border-radius:8px}
  .bar{height:14px;background:var(--panel2);border-radius:999px;overflow:hidden;border:1px solid var(--line)}
  .bar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--accent),var(--accent2));transition:width .3s}
  pre{background:#0b0f18;border:1px solid var(--line);border-radius:8px;padding:12px;
    max-height:260px;overflow:auto;font-size:12px;margin:0;white-space:pre-wrap}
  .muted{color:var(--muted)}
  .stat{display:flex;gap:22px;flex-wrap:wrap;margin-top:4px}
  .stat b{font-size:18px;display:block}
  .note{font-size:12px;color:var(--muted);margin-top:8px}
  .sec{border-top:1px solid var(--line);padding-top:6px;margin-top:10px}
  .toolbar{display:flex;gap:8px;align-items:center;margin:6px 0}
  details>summary{cursor:pointer;font-size:14px;list-style:none}
  details>summary::-webkit-details-marker{display:none}
  details>summary::before{content:"▸ ";color:var(--muted)}
  details[open]>summary::before{content:"▾ "}
  .dgroup{background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:8px}
  .warn{border-color:#6b5a1f;background:#241f10}
  .toast{position:fixed;bottom:20px;right:20px;background:var(--panel2);
    border:1px solid var(--line);padding:12px 16px;border-radius:10px;opacity:0;
    transition:opacity .3s;max-width:320px}
  .toast.show{opacity:1}
</style>
</head>
<body>
<header>
  <h1>🗜️ Space Saver</h1>
  <span class="tag">Reclaim disk space from finished projects</span>
  <span id="hbStatus" class="hb">checking…</span>
</header>
<main>

  <!-- SCAN -->
  <section class="panel">
    <h2>🔍 Scan a folder</h2>
    <label>Quality — one click sets how hard videos &amp; images are compressed</label>
    <div id="qpresets" class="chips"></div>
    <label style="margin-top:16px">Find — choose what to look for</label>
    <div class="row">
      <span class="chk"><input id="scan_videos" type="checkbox"><label for="scan_videos">🎬 Videos</label></span>
      <span class="chk"><input id="scan_images" type="checkbox"><label for="scan_images">🖼️ Images</label></span>
      <span class="chk"><input id="scan_dupes" type="checkbox"><label for="scan_dupes">🔁 Duplicates</label></span>
      <span class="chk"><input id="scan_big" type="checkbox"><label for="scan_big">⚠ Large files</label></span>
    </div>
    <div class="row" style="margin-top:14px">
      <input id="scanPath" placeholder="Folder to scan (videos, images &amp; duplicates)" style="flex:1;min-width:260px">
      <button class="ghost" onclick="browse('scanPath','dir')">📁 Browse</button>
      <button onclick="smartScan()">Scan</button>
    </div>
    <div id="chips" class="chips" style="margin-top:12px"></div>
    <div class="row" style="margin-top:8px">
      <input id="newPreset" placeholder="Save a folder as a quick preset…" style="flex:1;min-width:220px">
      <button class="ghost small" onclick="browse('newPreset','dir')">📁</button>
      <button class="ghost small" onclick="addPreset()">+ Save preset</button>
    </div>
    <div id="scanInfo" class="note"></div>
  </section>

  <!-- ADVANCED -->
  <section class="panel">
    <details id="adv">
      <summary><b>⚙️ Advanced settings</b> <span class="muted">— the quality buttons above set these for you</span></summary>
      <div style="margin-top:16px">
        <div style="margin-bottom:14px">
          <label>HandBrakeCLI path (leave blank to auto-detect)</label>
          <div class="row"><input id="handbrake_path" placeholder="C:\Program Files\HandBrake\HandBrakeCLI.exe" style="flex:1;min-width:240px">
            <button class="ghost" onclick="browse('handbrake_path','handbrake')">📁 Browse</button></div>
        </div>
        <div style="margin-bottom:14px">
          <label>ffprobe path (optional — flags &quot;already HEVC&quot; videos in the list)</label>
          <div class="row"><input id="ffprobe_path" placeholder="leave blank to auto-detect / fall back to HandBrake" style="flex:1;min-width:240px">
            <button class="ghost" onclick="browse('ffprobe_path','ffprobe')">📁 Browse</button></div>
        </div>
        <h3>🎬 Video</h3>
        <div class="grid">
          <div><label>Video codec</label><select id="encoder"><option value="x265">x265 / HEVC (smaller)</option><option value="x264">x264 / H.264 (compatible)</option></select></div>
          <div><label>Quality RF (lower = better &amp; bigger)</label><input id="quality" type="number" step="0.5" min="0" max="51"></div>
          <div><label>Encoder speed preset</label><select id="preset"><option>ultrafast</option><option>superfast</option><option>veryfast</option><option>faster</option><option>fast</option><option>medium</option><option>slow</option><option>slower</option><option>veryslow</option></select></div>
          <div><label>Output container</label><select id="container"><option>mkv</option><option>mp4</option></select></div>
          <div><label>Audio</label><select id="audio"><option value="copy">Copy original (best)</option><option value="aac">Re-encode to AAC</option></select></div>
          <div><label>AAC bitrate (kbps)</label><input id="audio_bitrate" type="number" min="64" max="640"></div>
          <div><label>Keep video only if smaller by (%)</label><input id="min_saving_pct" type="number" min="0" max="99"></div>
          <div><label>Video name suffix</label><input id="suffix"></div>
          <div><label>Max width (0 = keep source)</label><input id="max_width" type="number" min="0"></div>
          <div><label>Max height (0 = keep source)</label><input id="max_height" type="number" min="0"></div>
          <div><label>Max frame rate (0 = keep source)</label><input id="fps_limit" type="number" min="0" step="1"></div>
          <div><label>(video scan floor — info)</label><input id="min_size_mb" type="number" min="0"></div>
        </div>
        <div class="note">Scale/fps caps downscale only when the source is bigger (aspect kept). Great for phone/4K footage; <b>avoid downscaling screen recordings</b> — it blurs text.</div>
        <h3>🖼️ Image</h3>
        <div class="grid">
          <div><label>Image quality (1–100, lower = smaller)</label><input id="image_quality" type="number" min="1" max="100"></div>
          <div><label>Skip images smaller than (KB)</label><input id="image_min_size_kb" type="number" min="0"></div>
          <div><label>Keep image only if smaller by (%)</label><input id="image_min_saving_pct" type="number" min="0" max="99"></div>
          <div><label>Image name suffix</label><input id="image_suffix"></div>
          <div><label>Alert on files over (MB)</label><input id="large_file_mb" type="number" min="1"></div>
        </div>
        <h3>⚡ Performance</h3>
        <div class="grid">
          <div>
            <label>GPU acceleration (video)</label>
            <select id="hw_encoder"><option value="">Off — CPU (x264 / x265)</option></select>
          </div>
          <div>
            <label>Parallel image workers (0 = auto)</label>
            <input id="image_workers" type="number" min="0" max="32">
          </div>
        </div>
        <div id="hwNote" class="note"></div>
        <div class="row" style="margin-top:14px">
          <span class="chk"><input id="skip_hevc" type="checkbox"><label for="skip_hevc">Skip videos already in HEVC / x265</label></span>
          <span class="chk"><input id="recursive" type="checkbox"><label for="recursive">Scan subfolders</label></span>
          <span class="chk"><input id="image_to_webp" type="checkbox"><label for="image_to_webp">Convert images to WebP</label></span>
          <span class="chk"><input id="replace" type="checkbox"><label for="replace">Replace original videos</label></span>
          <span class="chk"><input id="image_replace" type="checkbox"><label for="image_replace">Replace original images</label></span>
          <span class="chk"><input id="backup" type="checkbox"><label for="backup">Replaced videos → Recycle Bin / backup</label></span>
          <span class="chk"><input id="image_backup" type="checkbox"><label for="image_backup">Replaced images → Recycle Bin / backup</label></span>
          <button class="ok" onclick="saveSettings()">💾 Save settings</button>
        </div>
        <div class="note">Saved to <code>space_saver_settings.json</code> and reused next time.</div>
      </div>
    </details>
  </section>

  <!-- RESULTS -->
  <section class="panel" id="resultsPanel" style="display:none">
    <h2>📊 What we found</h2>
    <div id="summary" class="note"></div>

    <div class="sec" id="secVideos" style="display:none">
      <h3>🎬 Videos <span id="vCount" class="muted"></span></h3>
      <div class="toolbar">
        <button class="ghost small" onclick="selectAll('v',true)">Select all</button>
        <button class="ghost small" onclick="selectAll('v',false)">Select none</button>
        <span id="vDetect" class="muted" style="font-size:12px"></span>
      </div>
      <div id="videoResults"></div>
      <div class="row" style="margin-top:10px">
        <button class="ok" id="runBtn" onclick="runVideos()">▶ Shrink selected videos</button>
        <span id="selInfo" class="muted"></span>
      </div>
    </div>

    <div class="sec" id="secImages" style="display:none">
      <h3>🖼️ Images <span id="iCount" class="muted"></span></h3>
      <div class="toolbar">
        <button class="ghost small" onclick="selectAll('i',true)">Select all</button>
        <button class="ghost small" onclick="selectAll('i',false)">Select none</button>
      </div>
      <div id="imageResults"></div>
      <div class="row" style="margin-top:10px">
        <button class="ok" id="imgRunBtn" onclick="runImages()">▶ Shrink selected images</button>
        <span id="imgSel" class="muted"></span>
      </div>
    </div>

    <div class="sec" id="secDupes" style="display:none">
      <h3>🔁 Duplicate files <span id="dCount" class="muted"></span></h3>
      <div class="toolbar">
        <button class="ghost small" onclick="selectAllDupes(true)">Select all groups</button>
        <button class="ghost small" onclick="selectAllDupes(false)">Select none</button>
        <span class="muted" style="font-size:12px">Pick which copy to <b>keep</b> in each group; the rest get deleted.</span>
      </div>
      <div id="dupResults"></div>
      <div class="row" style="margin-top:10px">
        <button class="danger" id="dupDelBtn" onclick="deleteDupes()">🗑 Delete selected duplicates</button>
        <span id="dupSel" class="muted"></span>
      </div>
    </div>

    <div class="sec" id="secBig" style="display:none">
      <h3>⚠ Large files <span id="bCount" class="muted"></span></h3>
      <div id="bigFiles"></div>
    </div>
  </section>

  <!-- VIDEO PROGRESS -->
  <section class="panel" id="jobPanel" style="display:none">
    <h2>📊 Video progress <button class="danger small" style="margin-left:auto" onclick="cancelJob()">Stop</button></h2>
    <div class="muted" id="curFile"></div>
    <div class="bar" style="margin:8px 0"><i id="barFill"></i></div>
    <div class="stat">
      <div><b id="sDone">0/0</b><span class="muted">files</span></div>
      <div><b id="sSaved">0 B</b><span class="muted">saved</span></div>
      <div><b id="sPct">0%</b><span class="muted">reduction</span></div>
      <div><b id="sKept">0</b><span class="muted">kept</span></div>
      <div><b id="sNogain">0</b><span class="muted">no gain</span></div>
      <div><b id="sSkip">0</b><span class="muted">skipped</span></div>
      <div><b id="sErr">0</b><span class="muted">errors</span></div>
    </div>
    <pre id="log" style="margin-top:12px"></pre>
    <div id="origV" class="note" style="display:none;margin-top:14px;border-top:1px solid var(--line);padding-top:14px">
      <b>Done.</b> <span id="origVInfo"></span> &nbsp;What should happen to the original videos you kept?
      <div class="row" style="margin-top:10px">
        <button class="danger" onclick="cleanupOrigs('video','delete')">🗑 Delete originals (Recycle Bin)</button>
        <input id="origVDest" placeholder="…or move them to this folder" style="flex:1;min-width:220px">
        <button class="ghost" onclick="browse('origVDest','dir')">📁 Browse</button>
        <button class="ok" onclick="cleanupOrigs('video','move')">📦 Move originals</button>
      </div>
    </div>
  </section>

  <!-- IMAGE PROGRESS -->
  <section class="panel" id="imgJobPanel" style="display:none">
    <h2>📊 Image progress <button class="danger small" style="margin-left:auto" onclick="cancelImg()">Stop</button></h2>
    <div class="muted" id="imgCur"></div>
    <div class="bar" style="margin:8px 0"><i id="imgBar"></i></div>
    <div class="stat">
      <div><b id="iDone">0/0</b><span class="muted">images</span></div>
      <div><b id="iSaved">0 B</b><span class="muted">saved</span></div>
      <div><b id="iPct">0%</b><span class="muted">reduction</span></div>
      <div><b id="iKept">0</b><span class="muted">kept</span></div>
      <div><b id="iNogain">0</b><span class="muted">no gain</span></div>
      <div><b id="iErr">0</b><span class="muted">errors</span></div>
    </div>
    <pre id="imgLog" style="margin-top:12px"></pre>
    <div id="origI" class="note" style="display:none;margin-top:14px;border-top:1px solid var(--line);padding-top:14px">
      <b>Done.</b> <span id="origIInfo"></span> &nbsp;What should happen to the original images you kept?
      <div class="row" style="margin-top:10px">
        <button class="danger" onclick="cleanupOrigs('image','delete')">🗑 Delete originals (Recycle Bin)</button>
        <input id="origIDest" placeholder="…or move them to this folder" style="flex:1;min-width:220px">
        <button class="ghost" onclick="browse('origIDest','dir')">📁 Browse</button>
        <button class="ok" onclick="cleanupOrigs('image','move')">📦 Move originals</button>
      </div>
    </div>
  </section>

</main>
<div id="toast" class="toast"></div>

<script>
let VIDEOS=[], IMAGES=[], DUPGROUPS=[];
let JOB=null, POLL=null, IMGJOB=null, IMGPOLL=null;
const $ = id => document.getElementById(id);
const esc = s => (s||"").replace(/</g,"&lt;");
const SKEYS = ["handbrake_path","ffprobe_path","encoder","quality","preset","container","audio",
  "audio_bitrate","min_size_mb","min_saving_pct","suffix",
  "image_quality","image_min_size_kb","image_min_saving_pct","image_suffix","large_file_mb",
  "hw_encoder","image_workers","max_width","max_height","fps_limit"];
const BKEYS = ["skip_hevc","recursive","replace","backup","image_to_webp","image_replace","image_backup",
  "scan_videos","scan_images","scan_dupes","scan_big"];
const NUMK = ["quality","audio_bitrate","min_size_mb","min_saving_pct","image_quality","image_min_size_kb","image_min_saving_pct","large_file_mb","image_workers","max_width","max_height","fps_limit"];

const QPRESETS = {
  "🗜️ Max space saving": {encoder:"x265", quality:26, preset:"slow",    container:"mkv", audio:"aac",  audio_bitrate:128, min_saving_pct:5,  image_quality:70, image_to_webp:true,  max_width:0,max_height:0,fps_limit:0, hw_encoder:"", _d:"Smallest files (CPU x265, keeps resolution)"},
  "⚖️ Balanced":         {encoder:"x265", quality:22, preset:"medium",  container:"mkv", audio:"copy", min_saving_pct:10, image_quality:82, image_to_webp:false, max_width:0,max_height:0,fps_limit:0, hw_encoder:"", _d:"Recommended default"},
  "💎 High quality":     {encoder:"x265", quality:20, preset:"slower",  container:"mkv", audio:"copy", min_saving_pct:8,  image_quality:90, image_to_webp:false, max_width:0,max_height:0,fps_limit:0, hw_encoder:"", _d:"Near-transparent"},
  "⚡ Fast":             {encoder:"x265", quality:24, preset:"veryfast", container:"mkv", audio:"copy", min_saving_pct:10, image_quality:82, image_to_webp:false, max_width:0,max_height:0,fps_limit:0, hw_encoder:"", _d:"Quick encode (CPU)"},
  "🖥️ Compatibility":    {encoder:"x264", quality:21, preset:"medium",  container:"mp4", audio:"aac",  audio_bitrate:160, min_saving_pct:10, image_quality:85, image_to_webp:false, max_width:0,max_height:0,fps_limit:0, hw_encoder:"", _d:"Plays everywhere (H.264/mp4 + JPEG)"},
  "📺 GUI Fast 1080p30": {encoder:"x264", quality:22, preset:"veryfast", container:"mp4", audio:"aac",  audio_bitrate:160, min_saving_pct:0,  image_quality:85, image_to_webp:false, max_width:1920,max_height:1080,fps_limit:30, hw_encoder:"", _d:"Replicates HandBrake's Fast 1080p30 (CPU x264 RF22, ≤1080p, ≤30fps, mp4/AAC)"},
};

function toast(msg){const t=$("toast");t.textContent=msg;t.classList.add("show");
  setTimeout(()=>t.classList.remove("show"),2600);}
async function jpost(url,body){const r=await fetch(url,{method:"POST",
  headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})});return r.json();}

function renderQPresets(){
  const box=$("qpresets"); box.innerHTML="";
  Object.keys(QPRESETS).forEach(name=>{
    const b=document.createElement("button");
    b.className="ghost qbtn"; b.textContent=name; b.title=QPRESETS[name]._d;
    b.onclick=()=>applyPreset(name,b); box.appendChild(b);
  });
}
async function applyPreset(name,btn){
  const p=QPRESETS[name];
  for(const k in p){ if(k[0]==="_")continue;
    const el=$(k); if(!el)continue;
    if(el.type==="checkbox") el.checked=!!p[k]; else el.value=p[k];
  }
  document.querySelectorAll(".qbtn").forEach(b=>b.classList.remove("active"));
  if(btn)btn.classList.add("active");
  await jpost("/api/settings", collect());   // auto-save so scan/run use it
  toast(name.replace(/^[^ ]+ /,"")+" quality applied");
}
async function browse(targetId, kind){
  const d=await jpost("/api/browse",{kind:kind||"dir"});
  if(!d.ok){toast(d.error||"Browse failed");return;}
  if(!d.path)return;
  $(targetId).value=d.path;
  if(targetId==="scanPath") smartScan();
}
async function loadSettings(){
  const d = await (await fetch("/api/settings")).json();
  const s = d.settings;
  // Populate the GPU dropdown with whatever HandBrake actually supports here.
  const sel=$("hw_encoder");
  sel.innerHTML='<option value="">Off — CPU (x264 / x265)</option>';
  (d.hw_available||[]).forEach(h=>{
    const o=document.createElement("option");o.value=h.id;o.textContent="GPU — "+h.label;sel.appendChild(o);
  });
  $("hwNote").textContent=(d.hw_available&&d.hw_available.length)
    ? "GPU encoders detected: "+d.hw_available.map(h=>h.label).join(", ")+". Much faster; quality-per-size is a touch lower than CPU x265."
    : "No GPU video encoder detected by HandBrake — CPU only. (Needs an NVIDIA/Intel/AMD GPU + a HandBrake build with it enabled.)";
  if(d.default_workers) $("image_workers").placeholder="auto ≈ "+d.default_workers;
  SKEYS.forEach(k=>{if($(k))$(k).value = s[k];});
  BKEYS.forEach(k=>{if($(k))$(k).checked = !!s[k];});
  renderChips(s.preset_paths||[]);
  renderQPresets();
  setHb(d.handbrake_ok, d.handbrake);
}
function setHb(ok,path){
  const el=$("hbStatus");
  if(ok){el.className="hb ok";el.textContent="HandBrake ✓";el.title=path;}
  else{el.className="hb bad";el.textContent="HandBrakeCLI not set";el.title="Set its path in Advanced settings";}
}
function collect(){
  const s={};
  SKEYS.forEach(k=>{if(!$(k))return;let v=$(k).value;s[k]=NUMK.includes(k)?parseFloat(v):v;});
  BKEYS.forEach(k=>{if($(k))s[k]=$(k).checked;});
  return s;
}
async function saveSettings(){
  const d = await jpost("/api/settings", collect());
  setHb(d.handbrake_ok,d.handbrake);
  toast("Settings saved");
}
function renderChips(list){
  const box=$("chips");box.innerHTML="";
  if(!list.length){box.innerHTML='<span class="muted">No preset folders yet.</span>';}
  list.forEach(p=>{
    const c=document.createElement("span");c.className="chip";
    const go=document.createElement("span");go.className="go";go.textContent=p;
    go.title="Scan this folder";go.onclick=()=>{$("scanPath").value=p;smartScan();};
    const x=document.createElement("span");x.className="x";x.textContent="✕";
    x.title="Remove preset";x.onclick=()=>removePreset(p);
    c.appendChild(go);c.appendChild(x);box.appendChild(c);
  });
}
async function addPreset(){
  const p=$("newPreset").value.trim();if(!p)return;
  const d=await jpost("/api/presets",{action:"add",path:p});
  renderChips(d.preset_paths);$("newPreset").value="";toast("Preset saved");
}
async function removePreset(p){
  const d=await jpost("/api/presets",{action:"remove",path:p});
  renderChips(d.preset_paths);
}

// ===================== SMART SCAN =====================
async function smartScan(){
  const path=$("scanPath").value.trim(); if(!path){toast("Enter or Browse a folder");return;}
  const ops={videos:$("scan_videos").checked, images:$("scan_images").checked,
             dupes:$("scan_dupes").checked, big:$("scan_big").checked};
  if(!ops.videos && !ops.images && !ops.dupes && !ops.big){toast("Pick at least one thing to find");return;}
  await jpost("/api/settings", collect());
  const want=[]; if(ops.videos)want.push("videos"); if(ops.images)want.push("images");
  if(ops.dupes)want.push("duplicates"); if(ops.big)want.push("large files");
  $("scanInfo").textContent="Scanning for "+want.join(", ")+(ops.dupes?" (hashing for duplicates can take a moment)":"")+"…";
  $("resultsPanel").style.display="none";
  const d=await jpost("/api/smartscan",{path, ...ops});
  if(!d.ok){$("scanInfo").textContent="⚠ "+d.error;return;}
  VIDEOS=d.videos; IMAGES=d.images; DUPGROUPS=d.groups;
  $("scanInfo").textContent="";
  $("resultsPanel").style.display="block";
  const parts=[];
  if(VIDEOS.length) parts.push(`🎬 ${VIDEOS.length} video(s) · ${d.video_total_h}`);
  if(IMAGES.length) parts.push(`🖼️ ${IMAGES.length} image(s) · ${d.image_total_h}`);
  if(DUPGROUPS.length) parts.push(`🔁 ${DUPGROUPS.length} duplicate group(s) · up to ${d.reclaimable_h}`);
  if(d.big_files.length) parts.push(`⚠ ${d.big_files.length} large file(s)`);
  $("summary").innerHTML = parts.length ? parts.join(" &nbsp;·&nbsp; ")
    : '<span class="muted">Nothing to clean up here — no sizeable videos, images or duplicates found.</span>';
  renderVideos(d); renderImages(d); renderDupes(); renderBig(d);
  $("resultsPanel").scrollIntoView({behavior:"smooth"});
}
function renderVideos(d){
  const sec=$("secVideos");
  if(!VIDEOS.length){sec.style.display="none";return;}
  sec.style.display="block";
  $("vCount").textContent=`(${VIDEOS.length})`;
  $("vDetect").textContent = d.detect_mode==="handbrake-at-encode"
     ? "already-HEVC videos are skipped at encode time (add ffprobe to flag them here)"
     : (d.detect_mode==="ffprobe" ? "HEVC videos detected and left unticked" : "");
  let rows=VIDEOS.map((f,i)=>`<tr>
     <td><input type="checkbox" class="vpick" data-i="${i}" ${f.is_hevc?'':'checked'}></td>
     <td>${esc(f.path)}</td>
     <td class="muted">${f.codec?(f.is_hevc?f.codec+' · skip':f.codec):'—'}</td>
     <td class="size">${f.size_h}</td></tr>`).join("");
  $("videoResults").innerHTML=`<div class="scroll"><table>
     <thead><tr><th></th><th>File</th><th>Codec</th><th class="size">Size</th></tr></thead>
     <tbody>${rows}</tbody></table></div>`;
  document.querySelectorAll(".vpick").forEach(c=>c.onchange=updateVSel);
  if(!d.handbrake_ok) toast("Install HandBrakeCLI to shrink videos (Advanced settings)");
  updateVSel();
}
function renderImages(d){
  const sec=$("secImages");
  if(!IMAGES.length){sec.style.display="none";return;}
  sec.style.display="block";
  $("iCount").textContent=`(${IMAGES.length})`;
  let rows=IMAGES.map((f,i)=>`<tr>
     <td><input type="checkbox" class="ipick" data-i="${i}" checked></td>
     <td>${esc(f.path)}</td>
     <td class="muted">${f.ext}</td>
     <td class="size">${f.size_h}</td></tr>`).join("");
  $("imageResults").innerHTML=`<div class="scroll"><table>
     <thead><tr><th></th><th>File</th><th>Type</th><th class="size">Size</th></tr></thead>
     <tbody>${rows}</tbody></table></div>`;
  document.querySelectorAll(".ipick").forEach(c=>c.onchange=updateISel);
  if(!d.pillow_ok) toast("Pillow missing — can't shrink images");
  updateISel();
}
function renderDupes(){
  const sec=$("secDupes");
  if(!DUPGROUPS.length){sec.style.display="none";return;}
  sec.style.display="block";
  $("dCount").textContent=`(${DUPGROUPS.length})`;
  $("dupResults").innerHTML=DUPGROUPS.map((g,gi)=>{
    const files=g.files.map((p,fi)=>`<label style="display:block;margin:3px 0">
       <input type="radio" name="keep${gi}" class="dkeep" data-g="${gi}" value="${fi}" ${fi===0?'checked':''} onchange="dupUpdateSel()">
       <span class="muted">keep</span> ${esc(p)}</label>`).join("");
    return `<div class="dgroup">
       <div class="row"><label class="chk" style="padding:4px 10px"><input type="checkbox" class="dgrp" data-g="${gi}" checked onchange="dupUpdateSel()"> delete the others</label>
         <b>${g.size_h}</b> <span class="muted">× ${g.count} copies · reclaim ${g.reclaimable_h}</span></div>
       <div style="margin-top:6px">${files}</div></div>`;
  }).join("");
  dupUpdateSel();
}
function renderBig(d){
  const sec=$("secBig");
  if(!d.big_files.length){sec.style.display="none";return;}
  sec.style.display="block";
  $("bCount").textContent=`(over ${d.large_mb} MB, excluding videos & .burp)`;
  let rows=d.big_files.map(f=>`<tr><td>${esc(f.path)}</td><td class="muted">${f.ext}</td><td class="size">${f.size_h}</td></tr>`).join("");
  $("bigFiles").innerHTML=`<div class="panel warn" style="padding:10px"><div class="scroll"><table>
     <thead><tr><th>File</th><th>Type</th><th class="size">Size</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
}

// ---- selection helpers ----
function selectAll(kind,on){
  document.querySelectorAll(kind==="v"?".vpick":".ipick").forEach(c=>c.checked=on);
  (kind==="v"?updateVSel:updateISel)();
}
function selectAllDupes(on){
  document.querySelectorAll(".dgrp").forEach(c=>c.checked=on);
  dupUpdateSel();
}
function vSelected(){return [...document.querySelectorAll(".vpick:checked")].map(c=>VIDEOS[+c.dataset.i].path);}
function updateVSel(){const n=vSelected().length;$("selInfo").textContent=`${n} selected`;$("runBtn").disabled=n===0;}
function iSelected(){return [...document.querySelectorAll(".ipick:checked")].map(c=>IMAGES[+c.dataset.i].path);}
function updateISel(){const n=iSelected().length;$("imgSel").textContent=`${n} selected`;$("imgRunBtn").disabled=n===0;}
function dupDeletions(){
  const paths=[]; let bytes=0;
  DUPGROUPS.forEach((g,gi)=>{
    const grp=document.querySelector(`.dgrp[data-g="${gi}"]`);
    if(!grp||!grp.checked)return;
    const keepEl=document.querySelector(`.dkeep[data-g="${gi}"]:checked`);
    const keepIdx=keepEl?+keepEl.value:0;
    g.files.forEach((p,fi)=>{ if(fi!==keepIdx){paths.push(p);bytes+=g.size;} });
  });
  return {paths,bytes};
}
function dupUpdateSel(){
  const {paths,bytes}=dupDeletions();
  $("dupSel").textContent=`${paths.length} duplicate(s) selected · frees ${human(bytes)}`;
  $("dupDelBtn").disabled=paths.length===0;
}
function human(n){const u=["B","KB","MB","GB","TB"];let s=n||0,i=0;while(s>=1024&&i<u.length-1){s/=1024;i++;}return s.toFixed(1)+" "+u[i];}

// ===================== VIDEO RUN =====================
async function runVideos(){
  const files=vSelected();if(!files.length)return;
  if($("replace").checked && !confirm("Replace original videos is ON. Originals that shrink enough go to the Recycle Bin / backup. Continue?"))return;
  await jpost("/api/settings", collect());   // persist current Advanced choices (container, codec, GPU…) first
  const d=await jpost("/api/run",{files});
  if(!d.ok){toast(d.error);return;}
  JOB=d.job_id;$("origV").style.display="none";$("jobPanel").style.display="block";
  $("jobPanel").scrollIntoView({behavior:"smooth"});
  POLL=setInterval(poll,1000);poll();
}
async function poll(){
  if(!JOB)return;
  const d=await (await fetch("/api/job/"+JOB)).json();
  if(!d.ok)return;
  $("curFile").textContent=d.current_file?("Encoding: "+d.current_file+"  "+d.current_pct+"%"):"";
  $("barFill").style.width=d.overall_pct+"%";
  $("sDone").textContent=d.done+"/"+d.total;$("sSaved").textContent=d.saved_h;
  $("sPct").textContent=d.saved_pct+"%";$("sKept").textContent=d.kept;
  $("sNogain").textContent=d.nogain;$("sSkip").textContent=d.skipped;$("sErr").textContent=d.errors;
  $("log").textContent=d.log.join("\n");$("log").scrollTop=$("log").scrollHeight;
  if(["done","cancelled","error"].includes(d.status)){
    clearInterval(POLL);POLL=null;
    toast("Videos "+d.status+" — saved "+d.saved_h);
    maybeShowOrigs("video", JOB, d);
  }
}
async function cancelJob(){if(JOB)await jpost("/api/job/"+JOB+"/cancel",{});}

// ===================== IMAGE RUN =====================
async function runImages(){
  const files=iSelected();if(!files.length)return;
  if($("image_replace").checked && !confirm("Replace original images is ON. Originals that shrink enough go to the Recycle Bin / backup. Continue?"))return;
  await jpost("/api/settings", collect());
  const d=await jpost("/api/image/run",{files});
  if(!d.ok){toast(d.error);return;}
  IMGJOB=d.job_id;$("origI").style.display="none";$("imgJobPanel").style.display="block";
  $("imgJobPanel").scrollIntoView({behavior:"smooth"});
  IMGPOLL=setInterval(pollImg,800);pollImg();
}
async function pollImg(){
  if(!IMGJOB)return;
  const d=await (await fetch("/api/image/job/"+IMGJOB)).json();
  if(!d.ok)return;
  $("imgCur").textContent=d.current_file?("Compressing: "+d.current_file):"";
  $("imgBar").style.width=d.overall_pct+"%";
  $("iDone").textContent=d.done+"/"+d.total;$("iSaved").textContent=d.saved_h;
  $("iPct").textContent=d.saved_pct+"%";$("iKept").textContent=d.kept;
  $("iNogain").textContent=d.nogain;$("iErr").textContent=d.errors;
  $("imgLog").textContent=d.log.join("\n");$("imgLog").scrollTop=$("imgLog").scrollHeight;
  if(["done","cancelled","error"].includes(d.status)){
    clearInterval(IMGPOLL);IMGPOLL=null;
    toast("Images "+d.status+" — saved "+d.saved_h);
    maybeShowOrigs("image", IMGJOB, d);
  }
}
async function cancelImg(){if(IMGJOB)await jpost("/api/image/job/"+IMGJOB+"/cancel",{});}

// ---- originals cleanup (shared) ----
async function maybeShowOrigs(kind, jobId, d){
  const box=$(kind==="video"?"origV":"origI");
  const info=$(kind==="video"?"origVInfo":"origIInfo");
  if(!jobId || !d || !d.originals){ box.style.display="none"; return; }
  const r=await (await fetch("/api/originals/"+jobId)).json();
  if(!r.ok || !r.count){ box.style.display="none"; return; }
  info.textContent=`${r.count} original(s) totalling ${r.total_h} are still on disk alongside the new files.`;
  box.dataset.job=jobId; box.style.display="block";
}
async function cleanupOrigs(kind, action){
  const box=$(kind==="video"?"origV":"origI");
  const jobId=box.dataset.job; if(!jobId)return;
  let dest="";
  if(action==="move"){
    dest=$(kind==="video"?"origVDest":"origIDest").value.trim();
    if(!dest){toast("Choose a folder to move them to (Browse)");return;}
    if(!confirm("Move the original files to:\n"+dest+" ?"))return;
  }else{
    if(!confirm("Send the original files to the Recycle Bin (or backup folder)?\nThe smaller converted copies stay."))return;
  }
  const d=await jpost("/api/originals/cleanup",{job_id:jobId,action,dest});
  if(!d.ok){toast(d.error||"Failed");return;}
  toast(`${d.done} original(s) ${action==="move"?"moved":("→ "+d.where)} — freed ${d.freed_h}`);
  box.style.display="none";
}

// ===================== DUPLICATES DELETE =====================
async function deleteDupes(){
  const {paths}=dupDeletions();if(!paths.length)return;
  if(!confirm(`Delete ${paths.length} duplicate file(s)? They go to the Recycle Bin (or backup folder); the copy you marked "keep" in each group stays.`))return;
  const d=await jpost("/api/dupes/delete",{paths});
  if(!d.ok){toast(d.error||"Failed");return;}
  toast(`Deleted ${d.deleted} — freed ${d.freed_h} (${d.where})`);
  smartScan();
}

loadSettings();
</script>
</body>
</html>"""


# --------------------------------------------------------------------------- #
#  Command-line shrinker (the `cli` sub-command) -- no server
# --------------------------------------------------------------------------- #
def _cli_find_handbrake(explicit):
    hb = find_handbrake(explicit)
    if hb:
        return hb
    if explicit:
        sys.exit(f"[!] HandBrakeCLI not found at: {explicit}")
    sys.exit(
        "[!] HandBrakeCLI was not found.\n"
        "    Install it from https://handbrake.fr/downloads2.php (the CLI build),\n"
        "    add it to PATH, or pass its full path with --handbrake.")


def _cli_collect_videos(root, recursive, suffix, min_size_bytes):
    root = Path(root)
    if root.is_file():
        candidates = [root]
    else:
        pattern = "**/*" if recursive else "*"
        candidates = [p for p in root.glob(pattern) if p.is_file()]
    videos = []
    for path in candidates:
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        if suffix and path.stem.endswith(suffix):
            continue
        try:
            if path.stat().st_size < min_size_bytes:
                continue
        except OSError:
            continue
        videos.append(path)
    return sorted(videos)


def _cli_build_command(hb, src, dst, args):
    cmd = [
        hb, "--input", str(src), "--output", str(dst),
        "--encoder", "x265" if args.encoder == "x265" else "x264",
        "--quality", str(args.quality),
        "--encoder-preset", args.preset,
        "--optimize",
    ]
    if args.audio == "copy":
        cmd += ["--aencoder", "copy", "--audio-fallback", "av_aac"]
    else:
        cmd += ["--aencoder", "av_aac", "--ab", str(args.audio_bitrate)]
    cmd += ["--all-audio", "--all-subtitles"]
    return cmd


def _cli_process(path, hb, args):
    out_ext = ".mkv" if args.container == "mkv" else ".mp4"
    dst = path.with_name(f"{path.stem}{args.suffix}{out_ext}")
    original_size = path.stat().st_size

    if dst.exists() and not args.overwrite:
        print(f"    [skip] output already exists: {dst.name} (use --overwrite)")
        return 0, 0, "skipped"

    if args.dry_run:
        print(f"    [dry-run] would encode -> {dst.name}")
        return original_size, 0, "dry-run"

    cmd = _cli_build_command(hb, path, dst, args)
    try:
        result = subprocess.run(cmd, stdout=sys.stdout, stderr=sys.stderr)
    except KeyboardInterrupt:
        if dst.exists():
            dst.unlink(missing_ok=True)
        raise
    if result.returncode != 0:
        print(f"    [!] HandBrake failed (exit {result.returncode}); leaving original untouched.")
        if dst.exists():
            dst.unlink(missing_ok=True)
        return 0, 0, "error"
    if not dst.exists():
        print("    [!] HandBrake reported success but produced no file.")
        return 0, 0, "error"

    new_size = dst.stat().st_size
    saved = original_size - new_size
    pct = (saved / original_size * 100) if original_size else 0
    print(f"    original: {human(original_size)}  ->  new: {human(new_size)}  ({pct:+.1f}%)")

    if pct < args.min_saving:
        dst.unlink(missing_ok=True)
        print(f"    [keep original] saving {pct:.1f}% < {args.min_saving:.0f}% threshold; "
              f"discarded re-encode.")
        return 0, 0, "no-gain"

    if args.replace:
        where = backup_original(path, use_backup=not args.no_backup)
        final = path.with_suffix(out_ext)
        if final.exists() and final != dst:
            final = path.with_name(f"{path.stem}{args.suffix}{out_ext}")
        else:
            dst.rename(final)
            dst = final
        print(f"    [replaced] original -> {where}; kept {dst.name}")
    else:
        print(f"    [kept both] new file: {dst.name}")
    return original_size, new_size, "ok"


def cli_main(argv):
    ap = argparse.ArgumentParser(
        prog="space_saver_app.py cli",
        description="Auto-detect videos and shrink them with HandBrakeCLI "
                    "while preserving quality.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("path", nargs="?", default=".", help="File or folder to scan")
    ap.add_argument("--recursive", dest="recursive", action="store_true", default=True,
                    help="Scan subfolders (default)")
    ap.add_argument("--no-recursive", dest="recursive", action="store_false",
                    help="Only the top-level folder")
    ap.add_argument("--encoder", choices=["x265", "x264"], default="x265",
                    help="Video codec: x265=HEVC (smaller), x264=H.264 (max compatibility)")
    ap.add_argument("--quality", type=float, default=22,
                    help="RF constant-quality value; lower = better/bigger (x265 ~20-24)")
    ap.add_argument("--preset", default="medium",
                    help="Encoder speed preset (ultrafast..placebo)")
    ap.add_argument("--container", choices=["mkv", "mp4"], default="mkv",
                    help="Output container; mkv preserves all audio/subtitle tracks best")
    ap.add_argument("--audio", choices=["copy", "aac"], default="copy",
                    help="copy=keep original audio (fallback AAC); aac=re-encode audio")
    ap.add_argument("--audio-bitrate", type=int, default=160,
                    help="AAC bitrate (kbps) when --audio aac")
    ap.add_argument("--min-size", type=float, default=50,
                    help="Skip files smaller than this many MB")
    ap.add_argument("--min-saving", type=float, default=10,
                    help="Only keep/replace when the new file is at least this %% smaller")
    ap.add_argument("--suffix", default=".shrunk", help="Suffix added to output file names")
    ap.add_argument("--replace", action="store_true",
                    help="Replace originals when the re-encode is smaller enough")
    ap.add_argument("--no-backup", action="store_true",
                    help="With --replace, permanently delete the original instead "
                         "of recycling/backing it up (DANGEROUS)")
    ap.add_argument("--overwrite", action="store_true",
                    help="Overwrite an existing output file from a prior run")
    ap.add_argument("--dry-run", action="store_true",
                    help="List what would be done without encoding anything")
    ap.add_argument("--handbrake", default=None,
                    help="Full path to HandBrakeCLI if not on PATH")
    args = ap.parse_args(argv)

    hb = _cli_find_handbrake(args.handbrake)
    print(f"[*] HandBrakeCLI : {hb}")

    min_size_bytes = int(args.min_size * 1024 * 1024)
    videos = _cli_collect_videos(args.path, args.recursive, args.suffix, min_size_bytes)
    if not videos:
        print(f"[*] No video files found under: {args.path}")
        return

    print(f"[*] Found {len(videos)} video file(s) to process.")
    print(f"[*] Encoder={args.encoder} RF={args.quality} preset={args.preset} "
          f"container={args.container} audio={args.audio}")
    print(f"[*] Replace originals: {'YES' if args.replace else 'no (keeping both)'}"
          + ("  [NO BACKUP / HARD DELETE]" if args.replace and args.no_backup else ""))
    if args.dry_run:
        print("[*] DRY RUN -- nothing will be encoded or deleted.")
    print("-" * 70)

    total_before = total_after = 0
    stats = {"ok": 0, "no-gain": 0, "error": 0, "skipped": 0, "dry-run": 0}
    for index, path in enumerate(videos, 1):
        print(f"\n[{index}/{len(videos)}] {path}")
        try:
            before, after, status = _cli_process(path, hb, args)
        except KeyboardInterrupt:
            print("\n[!] Interrupted by user. Stopping.")
            break
        stats[status] = stats.get(status, 0) + 1
        if status == "ok":
            total_before += before
            total_after += after

    print("\n" + "=" * 70)
    print("SUMMARY")
    print(f"  Re-encoded (kept)   : {stats['ok']}")
    print(f"  No worthwhile gain  : {stats['no-gain']}")
    print(f"  Skipped (existing)  : {stats['skipped']}")
    print(f"  Errors              : {stats['error']}")
    if args.dry_run:
        print(f"  Would process       : {stats['dry-run']}")
    if total_before:
        saved = total_before - total_after
        pct = saved / total_before * 100
        print(f"  Space before        : {human(total_before)}")
        print(f"  Space after         : {human(total_after)}")
        print(f"  SAVED               : {human(saved)} ({pct:.1f}%)")
    print("=" * 70)


def run_web(open_browser=True):
    url = f"http://127.0.0.1:{PORT}"
    print(f"Space Saver running at  {url}")
    print(f"Settings file        :  {SETTINGS_FILE}")
    hb = find_handbrake(load_settings()["handbrake_path"])
    print(f"HandBrakeCLI         :  {hb or 'NOT FOUND -- set it in Settings'}")
    if not _BURP_GUI_OK:
        print(f"Burp GUI cleaner     :  deps missing ({_BURP_GUI_ERR}); "
              f"run: py -m pip install pyautogui pywin32")
    # Pop the default browser open once the server is accepting connections.
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=PORT, debug=False)


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv and argv[0] in ("cli", "shrink", "--cli"):
        cli_main(argv[1:])
    else:
        run_web(open_browser="--no-browser" not in argv)
