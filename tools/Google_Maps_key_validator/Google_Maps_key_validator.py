"""
Google Maps API Key Validator - GUI PoC
=========================================

Purpose
-------
Authorized security-testing / asset-inventory helper: given a Google Maps
Platform API key (found during recon, code review, or provided by the
client), determine whether the key is CURRENTLY VALID / LIVE, and capture
proof (raw HTTP responses from Google's own servers) that a reviewer or
report reader can independently verify.

How "valid" is determined
--------------------------
No single Google Maps endpoint universally confirms a key, because each
Google Maps Platform API must be individually enabled for a key, and a key
can be IP/referrer/app restricted. This tool therefore probes several
*read-only, free/near-free* endpoints and interprets Google's own
documented status codes:

1. Geocoding API   (maps.googleapis.com/maps/api/geocode/json)
     OK                      -> key valid, Geocoding API enabled, quota OK
     OVER_QUERY_LIMIT /
     OVER_DAILY_LIMIT        -> key valid (recognized + billed) but throttled
     REQUEST_DENIED          -> key invalid, disabled, or restricted away
                                  from this API/referrer/IP (message says which)
     INVALID_REQUEST         -> key accepted request validation; not a key issue
     UNKNOWN_ERROR           -> transient server-side error, inconclusive

2. Static Maps API (maps.googleapis.com/maps/api/staticmap)
     HTTP 200 + image/png|jpeg body with real byte length
                              -> key valid, Static Maps API enabled
     HTTP 403 + body text containing "InvalidKeyMapError" / "ApiNotActivatedMapError"
                              -> key invalid / API not enabled for this key
     Other 4xx/5xx            -> inconclusive, shown verbatim

3. Directions API  (maps.googleapis.com/maps/api/directions/json)
     Same status vocabulary as Geocoding; used as a second independent
     data point since restrictions are per-API.

A key is reported VALID overall if *any* probe returns a positive signal
(OK / a real image), since restricted keys are still live, billable keys -
exactly the security-relevant fact ("is this leaked key still armed?").
It is reported INVALID only if every probe explicitly denies it
(REQUEST_DENIED / InvalidKeyMapError). Anything else is INCONCLUSIVE and
shown with the raw evidence so a human can decide.

A REQUEST_DENIED caused specifically by a referrer restriction is flagged
separately: Google's server-side APIs can never honor a referrer-restricted
key (there is no browser "referer" on a server call), so that denial does
NOT mean the key is dead - it means the key's restriction type doesn't fit
a server-side probe. The UI and report call this out explicitly so it is
never misread as proof the key is dead.

The key itself is partially redacted everywhere in the UI/log/report
(first 6 + last 4 chars) so screenshots of the "proof" can be shared
without leaking the credential.

No external packages required - stdlib only (tkinter, urllib).
Run with:  python app.py
"""

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP_TITLE = "Google Maps API Key Validator - PoC"
USER_AGENT = "gmaps-key-validator-poc/1.0 (authorized security testing)"
TIMEOUT = 12

GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
DIRECTIONS_URL = "https://maps.googleapis.com/maps/api/directions/json"
STATICMAP_URL = "https://maps.googleapis.com/maps/api/staticmap"

# Static Maps proof image size - requested at exactly the pixel size the UI
# displays it at, so the real fetched image is shown in full, never cropped.
STATICMAP_W = 376
STATICMAP_H = 316

# ---------------------------------------------------------------- theme ---
C = {
    "bg": "#0f1216",
    "panel": "#151a21",
    "card": "#1b212b",
    "card_alt": "#212834",
    "border": "#2a3341",
    "text": "#e7ecf2",
    "muted": "#8b97a8",
    "accent": "#4f8cff",
    "accent_hover": "#3f78e6",
    "accent_dim": "#1c2a44",
    "success": "#22c55e",
    "success_bg": "#10281c",
    "danger": "#ef4444",
    "danger_bg": "#2e1416",
    "warn": "#f5a623",
    "warn_bg": "#2e2510",
}
F_TITLE = ("Segoe UI Semibold", 15)
F_SUB = ("Segoe UI", 9)
F_LABEL = ("Segoe UI", 9, "bold")
F_BODY = ("Segoe UI", 9)
F_MONO = ("Consolas", 9)
F_MONO_SM = ("Consolas", 8)
F_VERDICT = ("Segoe UI Semibold", 13)
F_VERDICT_SUB = ("Segoe UI", 9)


def redact(key: str) -> str:
    key = key.strip()
    if len(key) <= 10:
        return key[:2] + "…" + key[-2:] if len(key) > 4 else "…"
    return f"{key[:6]}…{key[-4:]} (len={len(key)})"


def http_get(url: str, params: dict, timeout: int = TIMEOUT):
    """Returns (status_code, headers_dict, body_bytes, error_str_or_None)."""
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return resp.status, dict(resp.headers), body, None
    except urllib.error.HTTPError as e:
        body = e.read() if e.fp else b""
        return e.code, dict(e.headers or {}), body, None
    except Exception as e:  # noqa: BLE001 - surfaced to user as proof/error text
        return None, {}, b"", str(e)


class Probe:
    """Result of one endpoint probe."""

    def __init__(self, name, url_used, status_code, verdict, detail, raw_text,
                 image_bytes=None, note=None):
        self.name = name
        self.url_used = url_used
        self.status_code = status_code
        self.verdict = verdict  # "VALID" | "INVALID" | "INCONCLUSIVE"
        self.detail = detail
        self.raw_text = raw_text
        self.image_bytes = image_bytes
        self.note = note  # optional caveat shown as a callout, e.g. referrer-restriction


def _denial_note(msg: str):
    low = (msg or "").lower()
    if "referer" in low or "referrer" in low:
        return ("This denial is EXPECTED for a referrer-restricted key queried from a server "
                "(there is no browser referer on a server call). It is not proof the key is dead - "
                "check the other probes, especially Static Maps.")
    if "not authorized to use this service or api" in low:
        return ("The key is recognized by Google but this specific API is not enabled for it. "
                "The key itself may still be live for other APIs - check the other probes.")
    return None


def probe_geocoding(api_key: str) -> Probe:
    params = {"address": "1600 Amphitheatre Parkway, Mountain View, CA", "key": api_key}
    code, headers, body, err = http_get(GEOCODE_URL, params)
    url_shown = GEOCODE_URL + "?address=...&key=" + redact(api_key)
    if err:
        return Probe("Geocoding API", url_shown, None, "INCONCLUSIVE", f"Network error: {err}", err)
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return Probe("Geocoding API", url_shown, code, "INCONCLUSIVE",
                      "Non-JSON response", body.decode("utf-8", "replace")[:2000])
    status = data.get("status", "UNKNOWN")
    msg = data.get("error_message", "")
    pretty = json.dumps(data, indent=2)[:4000]
    if status == "OK":
        return Probe("Geocoding API", url_shown, code, "VALID",
                      "status=OK -> key valid, Geocoding API enabled, quota available.", pretty)
    if status in ("OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"):
        return Probe("Geocoding API", url_shown, code, "VALID",
                      f"status={status} -> key is recognized/billed by Google but throttled.", pretty)
    if status == "REQUEST_DENIED":
        return Probe("Geocoding API", url_shown, code, "INVALID",
                      f"status=REQUEST_DENIED -> {msg or 'key invalid / disabled / restricted for this API.'}",
                      pretty, note=_denial_note(msg))
    return Probe("Geocoding API", url_shown, code, "INCONCLUSIVE", f"status={status} {msg}", pretty)


def probe_directions(api_key: str) -> Probe:
    params = {"origin": "Chicago,IL", "destination": "Los Angeles,CA", "key": api_key}
    code, headers, body, err = http_get(DIRECTIONS_URL, params)
    url_shown = DIRECTIONS_URL + "?origin=...&destination=...&key=" + redact(api_key)
    if err:
        return Probe("Directions API", url_shown, None, "INCONCLUSIVE", f"Network error: {err}", err)
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return Probe("Directions API", url_shown, code, "INCONCLUSIVE",
                      "Non-JSON response", body.decode("utf-8", "replace")[:2000])
    status = data.get("status", "UNKNOWN")
    msg = data.get("error_message", "")
    pretty = json.dumps(data, indent=2)[:4000]
    if status == "OK":
        return Probe("Directions API", url_shown, code, "VALID",
                      "status=OK -> key valid, Directions API enabled, quota available.", pretty)
    if status in ("OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"):
        return Probe("Directions API", url_shown, code, "VALID",
                      f"status={status} -> key is recognized/billed by Google but throttled.", pretty)
    if status == "REQUEST_DENIED":
        return Probe("Directions API", url_shown, code, "INVALID",
                      f"status=REQUEST_DENIED -> {msg or 'key invalid / disabled / restricted for this API.'}",
                      pretty, note=_denial_note(msg))
    return Probe("Directions API", url_shown, code, "INCONCLUSIVE", f"status={status} {msg}", pretty)


def probe_staticmap(api_key: str, width: int = STATICMAP_W, height: int = STATICMAP_H) -> Probe:
    # Google only accepts whole pixels and rejects/caps anything over its max;
    # clamp so the resizable UI can never ask for an invalid size.
    width = max(80, min(640, int(width)))
    height = max(80, min(640, int(height)))
    params = {
        "center": "40.714728,-73.998672",
        "zoom": "14",
        "size": f"{width}x{height}",
        "key": api_key,
    }
    code, headers, body, err = http_get(STATICMAP_URL, params)
    url_shown = (STATICMAP_URL + f"?center=...&zoom=14&size={width}x{height}"
                 "&key=" + redact(api_key))
    if err:
        return Probe("Static Maps API", url_shown, None, "INCONCLUSIVE", f"Network error: {err}", err)
    ctype = (headers.get("Content-Type") or "").lower()
    if code == 200 and ctype.startswith("image/") and len(body) > 500:
        return Probe("Static Maps API", url_shown, code, "VALID",
                      f"HTTP 200, Content-Type={ctype}, {len(body):,} bytes of real map imagery returned.",
                      f"HTTP {code} {ctype} {len(body):,} bytes (binary image - see visual proof panel)",
                      image_bytes=body)
    text = body.decode("utf-8", "replace")[:2000]
    if code in (403, 400) and ("InvalidKeyMapError" in text or "ApiNotActivatedMapError" in text
                                or "RequestDenied" in text or "invalid" in text.lower()):
        return Probe("Static Maps API", url_shown, code, "INVALID",
                      f"HTTP {code}: {text.strip()}", text, note=_denial_note(text))
    return Probe("Static Maps API", url_shown, code, "INCONCLUSIVE", f"HTTP {code}: {text.strip()[:300]}", text)


# ------------------------------------------------------------------ UI ----
class Card(tk.Frame):
    """A titled panel with a dark card background and thin border."""

    def __init__(self, parent, title, subtitle=None, **kw):
        super().__init__(parent, bg=C["card"], highlightbackground=C["border"],
                          highlightthickness=1, bd=0, **kw)
        head = tk.Frame(self, bg=C["card"])
        head.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(head, text=title, font=F_LABEL, bg=C["card"], fg=C["text"]).pack(side="left")
        self.header = head
        if subtitle:
            tk.Label(self, text=subtitle, font=F_SUB, bg=C["card"], fg=C["muted"],
                      wraplength=900, justify="left").pack(fill="x", padx=12, pady=(0, 4))
        self.body = tk.Frame(self, bg=C["card"])
        self.body.pack(fill="both", expand=True, padx=12, pady=(0, 12))


class PillButton(tk.Button):
    def __init__(self, parent, text, command, primary=True, **kw):
        bg = C["accent"] if primary else C["card_alt"]
        hover = C["accent_hover"] if primary else C["border"]
        fg = "#ffffff" if primary else C["text"]
        super().__init__(parent, text=text, command=command, bg=bg, fg=fg,
                          activebackground=hover, activeforeground=fg,
                          relief="flat", bd=0, padx=16, pady=7, font=F_LABEL,
                          cursor="hand2", disabledforeground=C["muted"], **kw)
        self._bg, self._hover = bg, hover
        self.bind("<Enter>", lambda e: self.configure(bg=self._hover) if self["state"] != "disabled" else None)
        self.bind("<Leave>", lambda e: self.configure(bg=self._bg) if self["state"] != "disabled" else None)


class ValidatorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(APP_TITLE)
        root.geometry("1200x840")
        root.minsize(1040, 680)
        root.configure(bg=C["bg"])

        self.api_key_var = tk.StringVar()
        self.show_key_var = tk.BooleanVar(value=False)
        self.raw_visible = tk.BooleanVar(value=True)
        self.last_probes = []
        self.last_key = ""
        self._tkimage = None  # keep reference alive

        self._setup_style()
        self._build_ui()

    def _setup_style(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Treeview", background=C["card"], fieldbackground=C["card"],
                         foreground=C["text"], rowheight=30, borderwidth=0, font=F_BODY)
        style.configure("Treeview.Heading", background=C["panel"], foreground=C["muted"],
                         font=F_LABEL, relief="flat", borderwidth=0)
        style.map("Treeview.Heading", background=[("active", C["panel"])])
        style.map("Treeview", background=[("selected", C["accent_dim"])],
                   foreground=[("selected", C["text"])])
        style.layout("Clean.Vertical.TScrollbar", style.layout("Vertical.TScrollbar"))
        style.configure("Clean.Vertical.TScrollbar", background=C["card_alt"],
                         troughcolor=C["card"], bordercolor=C["card"], arrowcolor=C["muted"])

    # ---------------------------------------------------------------- UI --
    def _build_ui(self):
        # ---- Header -------------------------------------------------
        header = tk.Frame(self.root, bg=C["panel"])
        header.pack(fill="x")
        inner = tk.Frame(header, bg=C["panel"])
        inner.pack(fill="x", padx=18, pady=(14, 12))
        tk.Label(inner, text="🗺  Google Maps API Key Validator", font=F_TITLE,
                 bg=C["panel"], fg=C["text"]).pack(anchor="w")
        tk.Label(inner, text="Live validation against Google's own servers — every verdict is backed by a "
                             "raw, re-checkable HTTP response.",
                 font=F_SUB, bg=C["panel"], fg=C["muted"]).pack(anchor="w", pady=(2, 0))

        # ---- Input bar ------------------------------------------------
        bar = tk.Frame(self.root, bg=C["bg"])
        bar.pack(fill="x", padx=18, pady=(14, 8))

        key_wrap = tk.Frame(bar, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        key_wrap.pack(side="left", fill="x", expand=True, ipady=4)
        tk.Label(key_wrap, text="API KEY", font=("Segoe UI", 8, "bold"), bg=C["card"],
                 fg=C["muted"]).pack(side="left", padx=(12, 8))
        self.key_entry = tk.Entry(key_wrap, textvariable=self.api_key_var, show="*",
                                   bg=C["card"], fg=C["text"], insertbackground=C["text"],
                                   relief="flat", font=F_MONO, bd=0)
        self.key_entry.pack(side="left", fill="x", expand=True, padx=(0, 8), ipady=4)

        self.show_btn = tk.Checkbutton(key_wrap, text="show", variable=self.show_key_var,
                                        command=self._toggle_show, bg=C["card"], fg=C["muted"],
                                        activebackground=C["card"], activeforeground=C["text"],
                                        selectcolor=C["card_alt"], relief="flat", font=F_SUB,
                                        cursor="hand2", bd=0, highlightthickness=0)
        self.show_btn.pack(side="left", padx=(0, 10))

        btns = tk.Frame(bar, bg=C["bg"])
        btns.pack(side="left", padx=(10, 0))
        self.run_btn = PillButton(btns, "▶  Validate Key", self.on_validate, primary=True)
        self.run_btn.pack(side="left")
        self.save_btn = PillButton(btns, "Save Proof Report…", self.on_save_report, primary=False)
        self.save_btn.pack(side="left", padx=(8, 0))
        self.save_btn.configure(state="disabled")

        # ---- Verdict banner --------------------------------------------
        self.verdict_frame = tk.Frame(self.root, bg=C["card_alt"])
        self.verdict_frame.pack(fill="x", padx=18, pady=(4, 12))
        vinner = tk.Frame(self.verdict_frame, bg=C["card_alt"])
        vinner.pack(fill="x", padx=16, pady=12)
        self.verdict_icon = tk.Label(vinner, text="🔎", font=("Segoe UI", 18), bg=C["card_alt"], fg=C["text"])
        self.verdict_icon.pack(side="left", padx=(0, 12))
        vtext = tk.Frame(vinner, bg=C["card_alt"])
        vtext.pack(side="left", fill="x", expand=True)
        self.verdict_title_var = tk.StringVar(value="Enter a key and click Validate")
        self.verdict_sub_var = tk.StringVar(value="No checks run yet.")
        tk.Label(vtext, textvariable=self.verdict_title_var, font=F_VERDICT, bg=C["card_alt"],
                 fg=C["text"], anchor="w").pack(fill="x")
        tk.Label(vtext, textvariable=self.verdict_sub_var, font=F_VERDICT_SUB, bg=C["card_alt"],
                 fg=C["muted"], anchor="w", justify="left", wraplength=820).pack(fill="x")

        # ---- Body: resizable panes - drag any divider to resize a box ---
        sash_kw = dict(bg=C["bg"], sashwidth=6, sashrelief="flat", bd=0,
                        sashpad=0, opaqueresize=True)
        body = tk.PanedWindow(self.root, orient="horizontal", **sash_kw)
        body.pack(fill="both", expand=True, padx=18, pady=(0, 16))

        left = tk.PanedWindow(body, orient="vertical", **sash_kw)
        right = tk.PanedWindow(body, orient="vertical", **sash_kw)
        body.add(left, minsize=360, stretch="always")
        body.add(right, minsize=240, stretch="always")
        self.body_pane, self.left_pane, self.right_pane = body, left, right

        # Results card
        results_card = Card(left, "VALIDATION RESULTS",
                             "Each row is an independent probe against a real Google Maps endpoint.")
        left.add(results_card, minsize=140, stretch="always")
        cols = ("probe", "http", "verdict", "detail")
        self.tree = ttk.Treeview(results_card.body, columns=cols, show="headings", height=3,
                                  style="Treeview")
        self.tree.heading("probe", text="PROBE")
        self.tree.heading("http", text="HTTP")
        self.tree.heading("verdict", text="VERDICT")
        self.tree.heading("detail", text="INTERPRETATION")
        self.tree.column("probe", width=140)
        self.tree.column("http", width=55, anchor="center")
        self.tree.column("verdict", width=100, anchor="center")
        self.tree.column("detail", width=420)
        self.tree.pack(fill="x")
        self.tree.tag_configure("VALID", foreground=C["success"])
        self.tree.tag_configure("INVALID", foreground=C["danger"])
        self.tree.tag_configure("INCONCLUSIVE", foreground=C["warn"])
        self.tree.bind("<<TreeviewSelect>>", self._on_select_row)

        # Caveat / note callout (shown only when a probe has a clarifying note) -
        # lives inside the results card itself so it never fights a pane for space.
        self.note_var = tk.StringVar(value="")
        self.note_label = tk.Label(results_card.body, textvariable=self.note_var, font=F_SUB,
                                    bg=C["warn_bg"], fg=C["warn"], anchor="w", justify="left",
                                    wraplength=760, padx=12, pady=8)

        # Raw proof card (collapsible, and its own resizable pane)
        raw_card = Card(left, "")
        left.add(raw_card, minsize=90, stretch="always")
        raw_card.header.pack_forget()
        raw_head = tk.Frame(raw_card, bg=C["card"])
        raw_head.pack(fill="x", padx=12, pady=(10, 0), before=raw_card.body)
        tk.Label(raw_head, text="RAW PROOF", font=F_LABEL, bg=C["card"], fg=C["text"]).pack(side="left")
        tk.Label(raw_head, text="  —  exact bytes Google returned for the selected probe", font=F_SUB,
                 bg=C["card"], fg=C["muted"]).pack(side="left")
        self.raw_toggle_btn = tk.Button(raw_head, text="Hide ▲", command=self._toggle_raw,
                                         bg=C["card"], fg=C["accent"], activebackground=C["card"],
                                         activeforeground=C["accent_hover"], relief="flat", bd=0,
                                         font=F_LABEL, cursor="hand2")
        self.raw_toggle_btn.pack(side="right")

        self.raw_container = tk.Frame(raw_card.body, bg=C["card"])
        self.raw_container.pack(fill="both", expand=True, pady=(8, 0))
        self.raw_text = tk.Text(self.raw_container, wrap="none", font=F_MONO, bg="#0a0d11",
                                 fg="#c7d6e5", relief="flat", bd=0, padx=10, pady=8,
                                 insertbackground=C["text"])
        ysb = ttk.Scrollbar(self.raw_container, orient="vertical", command=self.raw_text.yview,
                             style="Clean.Vertical.TScrollbar")
        self.raw_text.configure(yscrollcommand=ysb.set)
        self.raw_text.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

        # Static map visual proof card
        map_card = Card(right, "STATIC MAPS VISUAL PROOF",
                         "A real map tile fetched live with this key — the strongest evidence it works.")
        right.add(map_card, minsize=160, stretch="always")
        frame_box = tk.Frame(map_card.body, bg=C["border"])
        frame_box.pack(fill="both", expand=True, pady=(2, 8))
        self.map_frame_box = frame_box
        self.image_label = tk.Label(frame_box, bg="#05070a", fg=C["muted"], font=F_SUB,
                                     text="No image yet —\nrun a validation", justify="center")
        self.image_label.pack(fill="both", expand=True, padx=2, pady=2)
        self.image_caption_var = tk.StringVar(value="")
        tk.Label(map_card.body, textvariable=self.image_caption_var, font=F_MONO_SM, bg=C["card"],
                 fg=C["muted"], justify="left", wraplength=900).pack(fill="x", anchor="w")

        # Re-fetch the Static Map at the new pixel size whenever this panel is
        # resized (debounced), so the proof image actually grows/shrinks with
        # the box instead of staying pinned at its original dimensions.
        self._map_resize_job = None
        self._last_map_fetch_size = (STATICMAP_W, STATICMAP_H)
        frame_box.bind("<Configure>", self._on_map_frame_resize)

        # Run log card
        log_card = Card(right, "ACTIVITY LOG")
        right.add(log_card, minsize=90, stretch="always")
        log_wrap = tk.Frame(log_card.body, bg=C["card"])
        log_wrap.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_wrap, wrap="word", font=F_MONO_SM, bg="#0a0d11", fg="#9fb0c3",
                                 relief="flat", bd=0, padx=8, pady=8)
        lsb = ttk.Scrollbar(log_wrap, orient="vertical", command=self.log_text.yview,
                             style="Clean.Vertical.TScrollbar")
        self.log_text.configure(yscrollcommand=lsb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")

        # ---- Status bar --------------------------------------------------
        statusbar = tk.Frame(self.root, bg=C["panel"])
        statusbar.pack(fill="x", side="bottom")
        self.status_var = tk.StringVar(value="Ready.")
        tk.Label(statusbar, textvariable=self.status_var, bg=C["panel"], fg=C["muted"],
                 font=F_SUB, anchor="w", padx=14, pady=5).pack(fill="x")

        # Reasonable starting divider positions - every one of them is still
        # freely draggable by the user afterwards.
        self.root.after(80, self._set_initial_sashes)

    def _set_initial_sashes(self):
        try:
            self.root.update_idletasks()
            total_w = self.body_pane.winfo_width()
            if total_w > 100:
                self.body_pane.sash_place(0, max(total_w - 420, 300), 0)
            left_h = self.left_pane.winfo_height()
            if left_h > 100:
                self.left_pane.sash_place(0, 0, min(230, left_h - 120))
            right_h = self.right_pane.winfo_height()
            if right_h > 100:
                self.right_pane.sash_place(0, 0, min(STATICMAP_H + 140, right_h - 110))
        except tk.TclError:
            pass  # window not fully realized yet / already resized by the user

    # ------------------------------------------------------------ helpers --
    def _toggle_show(self):
        self.key_entry.configure(show="" if self.show_key_var.get() else "*")

    def _toggle_raw(self):
        if self.raw_visible.get():
            self.raw_container.pack_forget()
            self.raw_toggle_btn.configure(text="Show ▼")
            self.raw_visible.set(False)
        else:
            self.raw_container.pack(fill="both", expand=True, pady=(8, 0))
            self.raw_toggle_btn.configure(text="Hide ▲")
            self.raw_visible.set(True)

    def _log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_text.insert("end", f"[{ts}] {msg}\n")
        self.log_text.see("end")

    # ------------------------------------------------------------ actions --
    def on_validate(self):
        key = self.api_key_var.get().strip()
        if not key:
            messagebox.showwarning(APP_TITLE, "Enter an API key first.")
            return
        self.run_btn.configure(state="disabled")
        self.save_btn.configure(state="disabled")
        self.tree.delete(*self.tree.get_children())
        self.raw_text.delete("1.0", "end")
        self.note_label.pack_forget()
        self.image_label.configure(image="", text="Checking…")
        self.image_caption_var.set("")
        self.log_text.delete("1.0", "end")
        self.verdict_icon.configure(text="⏳")
        self.verdict_title_var.set("Checking against Google's servers…")
        self.verdict_sub_var.set("Running 3 independent probes.")
        self.verdict_frame.configure(bg=C["card_alt"])
        self.status_var.set("Running probes…")
        self._log(f"Target key: {redact(key)}")
        map_w, map_h = self._current_map_target_size()
        threading.Thread(target=self._run_probes, args=(key, map_w, map_h), daemon=True).start()

    def _current_map_target_size(self):
        """Pixel size of the live Static Maps panel right now, clamped to sane bounds."""
        try:
            w = self.map_frame_box.winfo_width() - 4
            h = self.map_frame_box.winfo_height() - 4
            if w > 60 and h > 60:
                return max(80, min(640, w)), max(80, min(640, h))
        except Exception:
            pass
        return STATICMAP_W, STATICMAP_H

    def _run_probes(self, key, map_w, map_h):
        probes = []
        for fn, label, kwargs in (
            (probe_geocoding, "Geocoding API", {}),
            (probe_staticmap, "Static Maps API", {"width": map_w, "height": map_h}),
            (probe_directions, "Directions API", {}),
        ):
            self.root.after(0, self._log, f"Querying {label} …")
            t0 = time.time()
            p = fn(key, **kwargs)
            dt = time.time() - t0
            self.root.after(0, self._log, f"{label}: HTTP {p.status_code} -> {p.verdict} ({dt:.2f}s)")
            probes.append(p)
        self._last_map_fetch_size = (map_w, map_h)
        self.root.after(0, self._finish, probes, key)

    # ------------------------------------------------------ live map resize --
    def _on_map_frame_resize(self, event):
        w, h = event.width - 4, event.height - 4
        if w < 60 or h < 60:
            return
        last_w, last_h = self._last_map_fetch_size
        if abs(w - last_w) < 20 and abs(h - last_h) < 20:
            return  # ignore tiny jitter so we don't refetch constantly
        if self._map_resize_job:
            self.root.after_cancel(self._map_resize_job)
        w = max(80, min(640, w))
        h = max(80, min(640, h))
        self._map_resize_job = self.root.after(400, lambda: self._refetch_map_at_size(w, h))

    def _refetch_map_at_size(self, w, h):
        self._map_resize_job = None
        if not self.last_key:
            return  # nothing validated yet - nothing to re-fetch
        self._last_map_fetch_size = (w, h)
        self._log(f"Resizing Static Maps proof to {w}x{h} …")
        threading.Thread(target=self._fetch_map_thread, args=(self.last_key, w, h), daemon=True).start()

    def _fetch_map_thread(self, key, w, h):
        p = probe_staticmap(key, width=w, height=h)
        self.root.after(0, self._apply_map_probe, p)

    def _apply_map_probe(self, p):
        # keep the results table / raw proof pane in sync with the freshly
        # re-fetched Static Maps probe, so Save Proof Report matches the screen
        for i, old in enumerate(self.last_probes):
            if old.name == "Static Maps API":
                self.last_probes[i] = p
                break
        for item in self.tree.get_children():
            vals = self.tree.item(item, "values")
            if vals and vals[0] == "Static Maps API":
                self.tree.item(item, values=(p.name, p.status_code, p.verdict, p.detail),
                                tags=(p.verdict,))
                break
        if p.image_bytes:
            try:
                tkimg = tk.PhotoImage(data=p.image_bytes)
                self._tkimage = tkimg
                self.image_label.configure(image=tkimg, text="")
            except Exception as e:
                self.image_label.configure(image="", text=f"Image decode failed:\n{e}")
        else:
            self.image_label.configure(image="", text="Could not refresh the map\nat this panel size.")
        self.image_caption_var.set(p.detail)
        sel = self.tree.selection()
        if sel:
            vals = self.tree.item(sel[0], "values")
            if vals and vals[0] == "Static Maps API":
                self._on_select_row(None)

    def _finish(self, probes, key):
        self.last_probes = probes
        self.last_key = key

        for p in probes:
            self.tree.insert("", "end", values=(p.name, p.status_code, p.verdict, p.detail),
                              tags=(p.verdict,))

        verdicts = {p.verdict for p in probes}
        if "VALID" in verdicts:
            overall = "VALID"
        elif verdicts == {"INVALID"}:
            overall = "INVALID"
        else:
            overall = "INCONCLUSIVE"

        meta = {
            "VALID": ("✅", C["success_bg"], "VALID / LIVE KEY",
                      "At least one Google Maps endpoint accepted this key and returned real data."),
            "INVALID": ("⛔", C["danger_bg"], "INVALID / DEAD KEY",
                        "Every probe explicitly denied this key — it is not usable on any tested API."),
            "INCONCLUSIVE": ("❓", C["warn_bg"], "INCONCLUSIVE",
                              "No probe gave a clean accept or deny — see per-probe detail below."),
        }
        icon, bg, title, sub = meta[overall]
        self.verdict_icon.configure(text=icon)
        self.verdict_title_var.set(f"{title}  —  {redact(key)}")
        self.verdict_sub_var.set(sub)
        self.verdict_frame.configure(bg=bg)
        for child in self.verdict_frame.winfo_children():
            self._recolor_bg(child, bg)
        self.status_var.set(f"Done. Overall verdict: {overall}")
        self._log(f"OVERALL VERDICT: {overall}")

        # surface a clarifying note (e.g. referrer-restriction) if any probe has one
        notes = [f"{p.name}: {p.note}" for p in probes if p.note]
        if notes:
            self.note_var.set("ℹ  " + "   |   ".join(notes))
            self.note_label.pack(fill="x", pady=(8, 0), before=None)
        else:
            self.note_label.pack_forget()

        # show static map image if we got one
        img_probe = next((p for p in probes if p.name == "Static Maps API" and p.image_bytes), None)
        if img_probe:
            try:
                tkimg = tk.PhotoImage(data=img_probe.image_bytes)
                self._tkimage = tkimg
                self.image_label.configure(image=tkimg, text="")
                self.image_caption_var.set(img_probe.detail)
            except Exception as e:
                self.image_label.configure(image="", text=f"Image decode failed:\n{e}")
        else:
            self.image_label.configure(image="", text="No live image —\nkey did not validate\nfor Static Maps")
            self.image_caption_var.set("")

        # select first row to populate raw proof pane
        if self.tree.get_children():
            first = self.tree.get_children()[0]
            self.tree.selection_set(first)
            self._on_select_row(None)

        self.run_btn.configure(state="normal")
        self.save_btn.configure(state="normal")

    def _recolor_bg(self, widget, bg):
        try:
            widget.configure(bg=bg)
        except Exception:
            pass
        for child in widget.winfo_children():
            self._recolor_bg(child, bg)

    def _on_select_row(self, _event):
        sel = self.tree.selection()
        if not sel:
            return
        idx = self.tree.index(sel[0])
        p = self.last_probes[idx]
        self.raw_text.delete("1.0", "end")
        header = (f"Probe:        {p.name}\n"
                  f"URL used:     {p.url_used}\n"
                  f"HTTP status:  {p.status_code}\n"
                  f"Verdict:      {p.verdict}\n"
                  f"Interpretation: {p.detail}\n")
        if p.note:
            header += f"Note:         {p.note}\n"
        header += f"{'-'*70}\n"
        self.raw_text.insert("end", header)
        self.raw_text.insert("end", p.raw_text)

    def on_save_report(self):
        if not self.last_probes:
            return
        default_name = f"gmaps_key_validation_proof_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        path = filedialog.asksaveasfilename(defaultextension=".txt", initialfile=default_name,
                                             filetypes=[("Text report", "*.txt")])
        if not path:
            return
        lines = []
        lines.append("GOOGLE MAPS API KEY VALIDATION - PROOF REPORT")
        lines.append("=" * 60)
        lines.append(f"Generated:        {datetime.now().isoformat()}")
        lines.append(f"Key tested:       {redact(self.last_key)}")
        verdicts = {p.verdict for p in self.last_probes}
        overall = "VALID" if "VALID" in verdicts else ("INVALID" if verdicts == {"INVALID"} else "INCONCLUSIVE")
        lines.append(f"Overall verdict:  {overall}")
        lines.append("")
        for p in self.last_probes:
            lines.append("-" * 60)
            lines.append(f"Probe:        {p.name}")
            lines.append(f"URL used:     {p.url_used}")
            lines.append(f"HTTP status:  {p.status_code}")
            lines.append(f"Verdict:      {p.verdict}")
            lines.append(f"Interpretation: {p.detail}")
            if p.note:
                lines.append(f"Note:         {p.note}")
            lines.append("Raw response:")
            lines.append(p.raw_text if isinstance(p.raw_text, str) else str(p.raw_text))
            lines.append("")
        Path(path).write_text("\n".join(lines), encoding="utf-8")

        # also save the static map image next to it as separate visual proof, if present
        img_probe = next((p for p in self.last_probes if p.name == "Static Maps API" and p.image_bytes), None)
        if img_probe:
            img_path = Path(path).with_suffix(".png")
            img_path.write_bytes(img_probe.image_bytes)
            messagebox.showinfo(APP_TITLE, f"Report saved:\n{path}\n\nVisual proof image saved:\n{img_path}")
        else:
            messagebox.showinfo(APP_TITLE, f"Report saved:\n{path}")
        self.status_var.set(f"Report saved to {path}")


def main():
    root = tk.Tk()
    ValidatorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
