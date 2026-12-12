# 📦 Project Backup

A local, single-file web app to **reclaim disk space when a project is finished** — shrink videos and images, find duplicate files, and flag oversized files, all from one intelligent folder scan. Nothing leaves your machine; it runs a small Flask server on `127.0.0.1` and opens your browser.

![Python](https://img.shields.io/badge/python-3.9%2B-blue) ![Platform](https://img.shields.io/badge/platform-Windows-lightgrey) ![License](https://img.shields.io/badge/license-MIT-green)

---

## ✨ Features

- **One smart scan** of any folder finds, in a single pass:
  - 🎬 **Videos** — re-encoded with HandBrake at constant-quality RF (near-transparent).
  - 🖼️ **Images** — re-compressed with Pillow (JPEG/PNG quality, or convert to WebP).
  - 🔁 **Duplicates** — byte-identical files grouped (size + SHA-256); pick which copy to keep.
  - ⚠️ **Large files** — anything over a threshold (default 50 MB) that isn't a video.
- **Choose what to look for** — per-operation toggles (Videos / Images / Duplicates / Large files).
- **Quality presets** — one click sets everything:
  | Preset | Codec | Notes |
  |---|---|---|
  | 🗜️ Max space saving | CPU x265 RF26 | smallest files |
  | ⚖️ Balanced | CPU x265 RF22 | recommended default |
  | 💎 High quality | CPU x265 RF20 | near-transparent |
  | ⚡ Fast | CPU x265 RF24 | quick encode |
  | 🖥️ Compatibility | CPU x264 RF21, mp4 | plays everywhere |
  | 📺 GUI Fast 1080p30 | CPU x264 RF22, ≤1080p, ≤30 fps | mirrors HandBrake's preset |
- **GPU acceleration** — auto-detects HandBrake hardware encoders (NVIDIA **NVENC**, Intel **QSV**, AMD **VCE**). *Faster, but larger files than CPU — a speed/size trade-off.*
- **Multithreading** — parallel image compression and parallel duplicate hashing (configurable worker count).
- **Scale & framerate caps** — optional max width/height and max fps (downscale only if the source is larger).
- **Safe by default** — originals are **kept**; re-encodes are discarded unless they beat a minimum-saving threshold.
- **Post-job cleanup** — after encoding, choose to **delete** the kept originals (Recycle Bin) or **move** them to a folder.
- **Native folder/file pickers**, saved settings, and preset path chips.

> 🔒 **Deletes never hard-delete.** They go to the **Recycle Bin** (via Send2Trash) or a `.shrink_backup` folder. Duplicate removal always keeps at least one copy.

---

## 📋 Requirements

**Python packages** (see [`requirements.txt`](requirements.txt)):

```bash
pip install -r requirements.txt
```

**External programs** (not pip packages):

| Tool | Purpose | Install (Windows) |
|---|---|---|
| **HandBrakeCLI** | video shrinking (required for video) | `winget install --id HandBrake.HandBrake.CLI -e` |
| **ffprobe** | optional — flags already-HEVC videos in the scan | `winget install --id Gyan.FFmpeg -e` |

After installing HandBrakeCLI, either restart the app (so it picks up PATH) or paste its path in **Advanced settings → HandBrakeCLI path**.

---

## 🚀 Usage

### Web app (default)

```bash
python project_backup.py
```

Your browser opens to **http://127.0.0.1:5090**. Pick a quality preset, choose a folder, hit **Scan**, tick what to shrink/delete, and go.

Start without auto-opening the browser:

```bash
python project_backup.py --no-browser
```

### Command line (video only)

```bash
# Preview what would be shrunk
python project_backup.py cli "D:\Videos" --dry-run

# Shrink in place, keeping originals
python project_backup.py cli "D:\Videos"

# Replace originals (smaller file wins; original -> Recycle Bin / backup)
python project_backup.py cli "D:\Videos" --replace
```

---

## 🧠 How it decides to keep a re-encode

For each file the app encodes to a temporary output, then compares sizes:

- If the new file is **smaller by at least the "minimum saving %"**, it's kept (both files, or replace mode).
- Otherwise the re-encode is **discarded** and the original is left untouched.

This means running it on already-compressed files is safe — it simply won't produce bloated copies.

---

## ⚡ GPU vs CPU — which to use?

| | CPU (x264 / x265) | GPU (NVENC / QSV / VCE) |
|---|---|---|
| **Speed** | slower | much faster |
| **File size** | **smaller** (more efficient) | larger at the same quality |
| **Best for** | saving space | bulk/fast encoding |

The quality presets all use **CPU** for predictable, smallest-size results. Turn on GPU in **Advanced settings → Performance** only when you want speed over size.

> ⚠️ **Don't downscale screen recordings** you need as evidence — dropping below native resolution blurs on-screen text.

---

## ⚙️ Settings

All settings persist to `space_saver_settings.json` next to the script. Quality presets write the video **and** image fields at once. Everything is editable under **⚙️ Advanced settings**; the top of the page stays simple (quality + operations + folder).

---

## 📁 Files

| File | Purpose |
|---|---|
| `project_backup.py` | the entire app (web UI, API, and `cli` sub-command) |
| `requirements.txt` | Python dependencies |
| `space_saver_settings.json` | your saved settings (created on first run) |

---

## ⚠️ Disclaimer

Re-encoding is **lossy** — quality is reduced, and re-encoding an already-compressed file compounds that loss. Keep backups of anything irreplaceable. Deletes go to the Recycle Bin by default, but you are responsible for what you remove.

---

## 📄 License

MIT — use at your own risk.
