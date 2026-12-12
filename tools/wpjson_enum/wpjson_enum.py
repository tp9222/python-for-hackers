#!/usr/bin/env python3
"""
wpjson_enum.py - WordPress REST API (/wp-json/) enumerator for penetration testers.

Authorized testing only. Enumerates the WordPress REST API surface, saves each
endpoint's raw response to its own file, and writes a pentest-focused report
(Markdown + JSON) flagging user disclosure, info leaks and risky routes.

Stdlib only (urllib) - no external dependencies. Python 3.8+.

Usage:
    python wpjson_enum.py https://target.tld
    python wpjson_enum.py https://target.tld -o loot/target --delay 0.5
    python wpjson_enum.py https://target.tld --insecure --timeout 20

Only test systems you are explicitly authorized to assess.
"""

import argparse
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DEFAULT_UA = "Mozilla/5.0 (compatible; wpjson-enum/1.0; pentest)"


class C:
    """ANSI color codes; blanked out when color is disabled."""
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    GREY = "\033[90m"

    @classmethod
    def disable(cls):
        for name in ("RESET", "BOLD", "DIM", "RED", "GREEN", "YELLOW",
                     "BLUE", "MAGENTA", "CYAN", "GREY"):
            setattr(cls, name, "")


def setup_color(no_color):
    """Decide whether to colorize; enable ANSI on Windows consoles when possible."""
    if no_color or os.environ.get("NO_COLOR") is not None or not sys.stderr.isatty():
        C.disable()
        return
    if os.name == "nt":
        # Enable virtual-terminal processing on the Windows console.
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-12)  # STD_ERROR_HANDLE
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            C.disable()


# Severity -> color attribute name (resolved at print time so --no-color works).
SEV_COLOR = {"HIGH": "RED", "MEDIUM": "YELLOW", "LOW": "CYAN", "INFO": "GREY"}


def sev_c(sev):
    col = getattr(C, SEV_COLOR.get(sev, ""), "")
    return "{}{}{}".format(col, sev, C.RESET)


def status_c(status):
    """Colorize an HTTP status for the console."""
    if status is None:
        return "{}ERR{}".format(C.MAGENTA, C.RESET)
    if 200 <= status < 300:
        col = C.GREEN
    elif status in (401, 403):
        col = C.YELLOW
    elif 300 <= status < 400:
        col = C.CYAN
    else:
        col = C.RED
    return "{}{}{}".format(col, status, C.RESET)

# Endpoints probed beyond whatever the REST index advertises.
# (label, path) - path is appended to the site root.
PROBE_ENDPOINTS = [
    ("rest_index",          "/wp-json/"),
    ("rest_index_alt",      "/?rest_route=/"),
    ("wp_v2_root",          "/wp-json/wp/v2"),
    ("users",               "/wp-json/wp/v2/users"),
    ("users_alt",           "/?rest_route=/wp/v2/users"),
    ("users_page2",         "/wp-json/wp/v2/users?per_page=100&page=1"),
    ("posts",               "/wp-json/wp/v2/posts?per_page=5"),
    ("pages",               "/wp-json/wp/v2/pages?per_page=5"),
    ("comments",            "/wp-json/wp/v2/comments?per_page=5"),
    ("media",               "/wp-json/wp/v2/media?per_page=5"),
    ("categories",          "/wp-json/wp/v2/categories?per_page=5"),
    ("tags",                "/wp-json/wp/v2/tags?per_page=5"),
    ("taxonomies",          "/wp-json/wp/v2/taxonomies"),
    ("types",               "/wp-json/wp/v2/types"),
    ("statuses",            "/wp-json/wp/v2/statuses"),
    ("settings",            "/wp-json/wp/v2/settings"),
    ("themes",              "/wp-json/wp/v2/themes"),
    ("plugins",             "/wp-json/wp/v2/plugins"),
    ("search",              "/wp-json/wp/v2/search?search=a"),
    ("oembed_proxy",        "/wp-json/oembed/1.0/proxy?url=https://wordpress.org"),
    ("application_passwords","/wp-json/wp/v2/users/me/application-passwords"),
    ("jwt_auth",            "/wp-json/jwt-auth/v1/token"),
    ("woocommerce",         "/wp-json/wc/v3"),
    ("contact_form7",       "/wp-json/contact-form-7/v1/contact-forms"),
    ("yoast_sitemap",       "/wp-json/yoast/v1/get_head"),
]

# Namespaces worth a note if they show up in the index (known interesting plugins).
NOTABLE_NAMESPACES = {
    "wc/v1": "WooCommerce (older) REST API present",
    "wc/v2": "WooCommerce REST API present",
    "wc/v3": "WooCommerce REST API present",
    "jwt-auth/v1": "JWT auth plugin present - token endpoint; test for weak secret / brute force",
    "contact-form-7/v1": "Contact Form 7 present",
    "wpcf7/v1": "Contact Form 7 present",
    "yoast/v1": "Yoast SEO present",
    "akismet/v1": "Akismet present",
    "jetpack/v4": "Jetpack present",
    "buddypress/v1": "BuddyPress present",
    "bbpress/v1": "bbPress present",
    "elementor/v1": "Elementor present",
    "wpforms/v1": "WPForms present",
    "ninja-forms/v1": "Ninja Forms present",
}


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def normalize_root(url):
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    return url.rstrip("/")


def safe_name(label):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", label)


def build_opener(insecure):
    ctx = ssl.create_default_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    handler = urllib.request.HTTPSHandler(context=ctx)
    opener = urllib.request.build_opener(handler)
    return opener


def fetch(opener, url, timeout, ua):
    """Return dict with status, headers, body, error. Never raises."""
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json, */*"})
    out = {"url": url, "status": None, "headers": {}, "body": "", "error": None, "elapsed": None}
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            out["status"] = resp.status
            out["headers"] = {k: v for k, v in resp.headers.items()}
            out["body"] = raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        out["status"] = e.code
        out["headers"] = {k: v for k, v in (e.headers.items() if e.headers else [])}
        try:
            out["body"] = e.read().decode("utf-8", errors="replace")
        except Exception:
            out["body"] = ""
    except urllib.error.URLError as e:
        out["error"] = str(e.reason)
    except Exception as e:  # timeouts, ssl, etc.
        out["error"] = str(e)
    out["elapsed"] = round(time.time() - t0, 3)
    return out


def try_json(body):
    try:
        return json.loads(body)
    except Exception:
        return None


def analyze(root, results):
    """Produce a list of findings dicts: severity, title, detail, evidence."""
    findings = []

    def add(sev, title, detail, evidence=""):
        findings.append({"severity": sev, "title": title, "detail": detail, "evidence": evidence})

    # --- User enumeration ---
    users_hit = None
    for key in ("users", "users_alt", "users_page2"):
        r = results.get(key)
        if r and r["status"] == 200:
            data = try_json(r["body"])
            if isinstance(data, list) and data:
                users_hit = (key, data)
                break
    if users_hit:
        key, data = users_hit
        names = []
        for u in data:
            if isinstance(u, dict):
                names.append("{} (slug={}, id={})".format(
                    u.get("name", "?"), u.get("slug", "?"), u.get("id", "?")))
        add("HIGH", "User enumeration via REST API",
            "The /wp/v2/users endpoint returns {} account(s) unauthenticated. "
            "Slugs are valid login usernames and feed password spraying / brute force."
            .format(len(data)),
            "\n".join(names[:50]))
    else:
        add("INFO", "User endpoint not exposing accounts",
            "No user list returned unauthenticated (restricted, empty, or blocked).")

    # --- oEmbed user disclosure fallback ---
    # (index-based; handled where oembed data appears)

    # --- Settings leak (should require auth) ---
    r = results.get("settings")
    if r and r["status"] == 200 and try_json(r["body"]):
        add("HIGH", "Site settings readable unauthenticated",
            "/wp/v2/settings returned data without auth - usually only available to "
            "admins. Indicates broken auth/misconfiguration.",
            r["body"][:500])

    # --- Application passwords endpoint ---
    r = results.get("application_passwords")
    if r and r["status"] in (200, 401):
        add("INFO", "Application Passwords endpoint present",
            "Application Passwords feature is reachable (HTTP {}). If any app password "
            "leaks, REST auth is possible; check for exposed tokens.".format(r["status"]))

    # --- oEmbed proxy (SSRF surface) ---
    r = results.get("oembed_proxy")
    if r and r["status"] in (200, 404, 401, 403):
        if r["status"] == 200:
            add("MEDIUM", "oEmbed proxy reachable",
                "/oembed/1.0/proxy responded 200. This endpoint fetches remote URLs and "
                "has historically been abused for SSRF / information disclosure - test it.",
                r["body"][:300])

    # --- JWT auth ---
    r = results.get("jwt_auth")
    if r and r["status"] in (200, 400, 401, 403, 405):
        add("MEDIUM", "JWT auth token endpoint present",
            "jwt-auth token endpoint is reachable (HTTP {}). Test for weak/default JWT "
            "secret, username brute force and token handling.".format(r["status"]))

    # --- WooCommerce ---
    r = results.get("woocommerce")
    if r and r["status"] in (200, 401):
        add("MEDIUM", "WooCommerce REST API present",
            "WooCommerce API reachable (HTTP {}). Check for leaked consumer key/secret "
            "and orders/customers data exposure.".format(r["status"]))

    # --- Plugins / themes endpoints (admin-only; 200 = broken auth) ---
    for key, name in (("plugins", "plugins"), ("themes", "themes")):
        r = results.get(key)
        if not r:
            continue
        if r["status"] == 200 and try_json(r["body"]) not in (None, [], {}):
            add("HIGH", "{} list readable unauthenticated".format(name.capitalize()),
                "/wp/v2/{} returned data without auth. Reveals installed {} and versions "
                "for targeted exploitation; also implies broken authz.".format(name, name),
                r["body"][:500])

    # --- Index reachability baseline ---
    r = results.get("rest_index") or results.get("rest_index_alt")
    if not r or r["status"] != 200:
        add("INFO", "REST index not directly reachable",
            "The /wp-json/ index did not return 200 - API may be disabled, restricted, "
            "or behind a WAF. Individual routes were still probed.")

    return findings


def parse_index(results):
    """Extract namespaces, routes and site metadata from the REST index."""
    meta = {"name": None, "description": None, "url": None, "home": None,
            "gmt_offset": None, "timezone_string": None, "namespaces": [],
            "routes": [], "authentication": None, "notable": []}
    for key in ("rest_index", "rest_index_alt"):
        r = results.get(key)
        if not r or r["status"] != 200:
            continue
        data = try_json(r["body"])
        if not isinstance(data, dict):
            continue
        meta["name"] = data.get("name")
        meta["description"] = data.get("description")
        meta["url"] = data.get("url")
        meta["home"] = data.get("home")
        meta["gmt_offset"] = data.get("gmt_offset")
        meta["timezone_string"] = data.get("timezone_string")
        meta["namespaces"] = data.get("namespaces", []) or []
        meta["authentication"] = data.get("authentication")
        routes = data.get("routes", {})
        if isinstance(routes, dict):
            meta["routes"] = sorted(routes.keys())
        for ns in meta["namespaces"]:
            if ns in NOTABLE_NAMESPACES:
                meta["notable"].append((ns, NOTABLE_NAMESPACES[ns]))
        break
    return meta


SEV_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "INFO": 3}


def write_report(root, outdir, meta, results, findings, started, finished):
    findings_sorted = sorted(findings, key=lambda f: SEV_ORDER.get(f["severity"], 9))
    counts = {}
    for f in findings_sorted:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1

    # --- JSON machine-readable report ---
    report_json = {
        "target": root,
        "scanned_at_utc": started.isoformat(),
        "finished_at_utc": finished.isoformat(),
        "site_metadata": {k: meta[k] for k in ("name", "description", "url", "home",
                                               "timezone_string")},
        "namespaces": meta["namespaces"],
        "route_count": len(meta["routes"]),
        "finding_counts": counts,
        "findings": findings_sorted,
        "endpoints": [
            {"label": k, "url": v["url"], "status": v["status"],
             "error": v["error"], "bytes": len(v["body"])}
            for k, v in results.items()
        ],
    }
    with open(os.path.join(outdir, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report_json, fh, indent=2)

    # --- Markdown report ---
    lines = []
    lines.append("# WordPress REST API (`/wp-json/`) Enumeration Report")
    lines.append("")
    lines.append("**Target:** `{}`  ".format(root))
    lines.append("**Scan started (UTC):** {}  ".format(started.isoformat()))
    lines.append("**Scan finished (UTC):** {}".format(finished.isoformat()))
    lines.append("")
    lines.append("> Authorized testing only. This report documents the exposed REST API "
                 "surface and configuration weaknesses observed without authentication.")
    lines.append("")

    # Summary table
    lines.append("## Findings summary")
    lines.append("")
    lines.append("| Severity | Count |")
    lines.append("|----------|-------|")
    for sev in ("HIGH", "MEDIUM", "LOW", "INFO"):
        lines.append("| {} | {} |".format(sev, counts.get(sev, 0)))
    lines.append("")

    # Site metadata
    lines.append("## Site metadata")
    lines.append("")
    if meta["name"] or meta["description"]:
        lines.append("- **Name:** {}".format(meta["name"] or "-"))
        lines.append("- **Description:** {}".format(meta["description"] or "-"))
        lines.append("- **Home:** {}".format(meta["home"] or "-"))
        lines.append("- **Timezone:** {}".format(meta["timezone_string"] or "-"))
    else:
        lines.append("_REST index did not expose site metadata._")
    lines.append("- **Namespaces discovered:** {}".format(len(meta["namespaces"])))
    lines.append("- **Routes discovered:** {}".format(len(meta["routes"])))
    lines.append("")

    if meta["notable"]:
        lines.append("### Notable plugins / namespaces")
        lines.append("")
        for ns, note in meta["notable"]:
            lines.append("- `{}` - {}".format(ns, note))
        lines.append("")

    # Detailed findings
    lines.append("## Detailed findings")
    lines.append("")
    if not findings_sorted:
        lines.append("_No findings generated._")
    for i, f in enumerate(findings_sorted, 1):
        lines.append("### {}. [{}] {}".format(i, f["severity"], f["title"]))
        lines.append("")
        lines.append(f["detail"])
        if f["evidence"]:
            lines.append("")
            lines.append("```")
            lines.append(f["evidence"][:2000])
            lines.append("```")
        lines.append("")

    # Endpoint matrix
    lines.append("## Endpoint probe results")
    lines.append("")
    lines.append("| Endpoint | HTTP | Bytes | URL |")
    lines.append("|----------|------|-------|-----|")
    for k, v in results.items():
        status = v["status"] if v["status"] is not None else ("ERR: " + (v["error"] or "?"))
        lines.append("| {} | {} | {} | {} |".format(k, status, len(v["body"]), v["url"]))
    lines.append("")

    # Namespaces list
    if meta["namespaces"]:
        lines.append("## All namespaces")
        lines.append("")
        for ns in meta["namespaces"]:
            lines.append("- `{}`".format(ns))
        lines.append("")

    # Remediation
    lines.append("## Remediation guidance")
    lines.append("")
    lines.append("- Restrict `/wp/v2/users` to authenticated requests, or use a plugin/"
                 "filter (`rest_endpoints`) to remove it; this stops username harvesting.")
    lines.append("- Ensure admin-only routes (settings, plugins, themes) require "
                 "authentication and correct capability checks.")
    lines.append("- Disable unused REST namespaces and plugins that expose public routes.")
    lines.append("- Rate-limit `/wp-json/` and authentication endpoints (JWT, login) to "
                 "blunt brute force and enumeration.")
    lines.append("- Keep WordPress core and all plugins patched; version disclosure here "
                 "feeds targeted exploits.")
    lines.append("")
    lines.append("_Raw per-endpoint responses are saved alongside this report in the "
                 "`responses/` directory for evidence._")
    lines.append("")

    with open(os.path.join(outdir, "report.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


HTML_SEV = {
    "HIGH": ("#ff4d5e", "#3a1217"),
    "MEDIUM": ("#ffb020", "#3a2a0d"),
    "LOW": ("#38bdf8", "#0c2a3a"),
    "INFO": ("#94a3b8", "#1e293b"),
}


def _esc(s):
    return html.escape("" if s is None else str(s))


def write_html_report(root, outdir, meta, results, findings, started, finished):
    findings_sorted = sorted(findings, key=lambda f: SEV_ORDER.get(f["severity"], 9))
    counts = {s: 0 for s in ("HIGH", "MEDIUM", "LOW", "INFO")}
    for f in findings_sorted:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    duration = round((finished - started).total_seconds(), 1)

    # Summary stat cards.
    cards = []
    for sev in ("HIGH", "MEDIUM", "LOW", "INFO"):
        fg, bg = HTML_SEV[sev]
        cards.append(
            '<div class="card" style="--c:{fg};--cbg:{bg}">'
            '<div class="num">{n}</div><div class="lbl">{sev}</div></div>'
            .format(fg=fg, bg=bg, n=counts[sev], sev=sev))
    cards.append(
        '<div class="card" style="--c:#a78bfa;--cbg:#241b3a">'
        '<div class="num">{}</div><div class="lbl">NAMESPACES</div></div>'
        .format(len(meta["namespaces"])))
    cards.append(
        '<div class="card" style="--c:#34d399;--cbg:#0f2e26">'
        '<div class="num">{}</div><div class="lbl">ROUTES</div></div>'
        .format(len(meta["routes"])))

    # Findings.
    fblocks = []
    if not findings_sorted:
        fblocks.append('<p class="muted">No findings generated.</p>')
    for i, f in enumerate(findings_sorted, 1):
        fg, bg = HTML_SEV.get(f["severity"], HTML_SEV["INFO"])
        ev = ('<pre class="evidence">{}</pre>'.format(_esc(f["evidence"][:4000]))
              if f["evidence"] else "")
        fblocks.append(
            '<div class="finding" style="--c:{fg}">'
            '<div class="fhead"><span class="badge" style="background:{bg};color:{fg};'
            'border:1px solid {fg}55">{sev}</span>'
            '<h3>{num}. {title}</h3></div>'
            '<p>{detail}</p>{ev}</div>'
            .format(fg=fg, bg=bg, sev=f["severity"], num=i,
                    title=_esc(f["title"]), detail=_esc(f["detail"]), ev=ev))

    # Endpoint matrix rows.
    erows = []
    for k, v in results.items():
        st = v["status"]
        if st is None:
            cls, label = "err", "ERR"
        elif 200 <= st < 300:
            cls, label = "ok", str(st)
        elif st in (401, 403):
            cls, label = "warn", str(st)
        elif 300 <= st < 400:
            cls, label = "redir", str(st)
        else:
            cls, label = "bad", str(st)
        erows.append(
            '<tr><td class="mono">{k}</td><td><span class="pill {cls}">{lbl}</span></td>'
            '<td class="num-cell">{b}</td><td class="mono url">{u}</td></tr>'
            .format(k=_esc(k), cls=cls, lbl=label, b=len(v["body"]), u=_esc(v["url"])))

    # Notable plugins.
    notable = ""
    if meta["notable"]:
        items = "".join(
            '<li><code>{}</code> &mdash; {}</li>'.format(_esc(ns), _esc(note))
            for ns, note in meta["notable"])
        notable = ('<h2>Notable plugins / namespaces</h2>'
                   '<ul class="notable">{}</ul>'.format(items))

    # Namespace chips.
    chips = "".join('<span class="chip">{}</span>'.format(_esc(ns))
                    for ns in meta["namespaces"])
    chips_block = ('<h2>Namespaces</h2><div class="chips">{}</div>'.format(chips)
                   if meta["namespaces"] else "")

    meta_rows = "".join(
        '<tr><th>{}</th><td>{}</td></tr>'.format(_esc(k), _esc(val))
        for k, val in (
            ("Name", meta["name"]), ("Description", meta["description"]),
            ("Home", meta["home"]), ("Timezone", meta["timezone_string"]))
        if val)
    meta_block = ('<table class="kv">{}</table>'.format(meta_rows) if meta_rows
                  else '<p class="muted">REST index did not expose site metadata.</p>')

    doc = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wp-json report &middot; {host}</title>
<style>
:root{{--bg:#0b1020;--panel:#121a30;--panel2:#0f1526;--line:#233049;
--text:#e6edf6;--muted:#8da2c0;--accent:#6ea8fe;}}
*{{box-sizing:border-box}}
body{{margin:0;font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
background:radial-gradient(1200px 600px at 80% -10%,#1b2748 0,transparent 60%),var(--bg);color:var(--text)}}
.mono{{font-family:ui-monospace,SFMono-Regular,"Cascadia Code",Consolas,monospace;font-size:13px}}
.wrap{{max-width:1040px;margin:0 auto;padding:32px 20px 80px}}
header.hero{{border:1px solid var(--line);border-radius:18px;padding:28px 30px;
background:linear-gradient(135deg,#16213f,#0e1733);box-shadow:0 20px 60px rgba(0,0,0,.4)}}
.hero .eyebrow{{letter-spacing:.18em;font-size:12px;color:var(--accent);text-transform:uppercase;font-weight:600}}
.hero h1{{margin:.3em 0 .2em;font-size:28px}}
.hero .target{{font-family:ui-monospace,monospace;color:#cfe0ff;word-break:break-all}}
.hero .sub{{color:var(--muted);font-size:13px;margin-top:10px}}
.grid{{display:grid;grid-template-columns:repeat(6,1fr);gap:14px;margin:26px 0}}
.card{{background:var(--cbg);border:1px solid var(--line);border-top:3px solid var(--c);
border-radius:14px;padding:16px 14px;text-align:center}}
.card .num{{font-size:30px;font-weight:700;color:var(--c)}}
.card .lbl{{font-size:11px;letter-spacing:.1em;color:var(--muted);margin-top:4px}}
h2{{margin:36px 0 14px;font-size:19px;border-left:3px solid var(--accent);padding-left:12px}}
.finding{{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--c);
border-radius:12px;padding:18px 20px;margin:14px 0}}
.finding .fhead{{display:flex;align-items:center;gap:12px;flex-wrap:wrap}}
.finding h3{{margin:0;font-size:16px}}
.finding p{{color:#c7d4ea;margin:10px 0 0}}
.badge{{font-size:11px;font-weight:700;letter-spacing:.08em;padding:3px 9px;border-radius:999px}}
.evidence{{margin:12px 0 0;background:#060a16;border:1px solid var(--line);border-radius:10px;
padding:12px 14px;overflow:auto;white-space:pre-wrap;word-break:break-word;color:#9fd0ff;max-height:320px}}
table{{width:100%;border-collapse:collapse;background:var(--panel2);border:1px solid var(--line);
border-radius:12px;overflow:hidden}}
th,td{{text-align:left;padding:10px 14px;border-bottom:1px solid var(--line)}}
tr:last-child td{{border-bottom:none}}
thead th{{background:#172139;color:var(--muted);font-size:12px;letter-spacing:.06em;text-transform:uppercase}}
table.kv th{{width:160px;color:var(--muted);font-weight:600}}
.url{{color:var(--muted);max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.num-cell{{text-align:right;color:var(--muted)}}
.pill{{font-weight:700;font-size:12px;padding:2px 10px;border-radius:999px;border:1px solid}}
.pill.ok{{color:#34d399;border-color:#34d39955;background:#0f2e2644}}
.pill.warn{{color:#ffb020;border-color:#ffb02055;background:#3a2a0d44}}
.pill.redir{{color:#38bdf8;border-color:#38bdf855;background:#0c2a3a44}}
.pill.bad{{color:#ff4d5e;border-color:#ff4d5e55;background:#3a121744}}
.pill.err{{color:#c084fc;border-color:#c084fc55;background:#241b3a44}}
.chips{{display:flex;flex-wrap:wrap;gap:8px}}
.chip{{font-family:ui-monospace,monospace;font-size:12px;background:#172139;border:1px solid var(--line);
padding:4px 10px;border-radius:8px;color:#cfe0ff}}
.notable{{list-style:none;padding:0;margin:0}}
.notable li{{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:8px 0}}
.notable code,.hero code{{color:#ffd79a}}
.muted{{color:var(--muted)}}
.remed{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:8px 20px}}
footer{{margin-top:40px;color:var(--muted);font-size:12px;text-align:center;border-top:1px solid var(--line);padding-top:18px}}
@media(max-width:720px){{.grid{{grid-template-columns:repeat(2,1fr)}}}}
</style></head>
<body><div class="wrap">
<header class="hero">
<div class="eyebrow">WordPress REST API &middot; Pentest Report</div>
<h1>/wp-json/ enumeration</h1>
<div class="target">{target}</div>
<div class="sub">Scan started {start} UTC &middot; finished {finish} UTC &middot; {dur}s &middot;
{nfind} finding(s)</div>
</header>

<div class="grid">{cards}</div>

<h2>Site metadata</h2>
{meta_block}
{notable}

<h2>Detailed findings</h2>
{findings}

<h2>Endpoint probe results</h2>
<table><thead><tr><th>Endpoint</th><th>HTTP</th><th>Bytes</th><th>URL</th></tr></thead>
<tbody>{erows}</tbody></table>

{chips_block}

<h2>Remediation guidance</h2>
<div class="remed"><ul>
<li>Restrict or remove <code>/wp/v2/users</code> to stop username harvesting.</li>
<li>Ensure admin-only routes (settings, plugins, themes) enforce authentication and capability checks.</li>
<li>Disable unused REST namespaces and public-facing plugins.</li>
<li>Rate-limit <code>/wp-json/</code> and auth endpoints (JWT, login).</li>
<li>Keep WordPress core and plugins patched; version disclosure feeds targeted exploits.</li>
</ul></div>

<footer>Generated by wpjson-enum &middot; authorized testing only &middot;
raw responses saved under <code>responses/</code></footer>
</div></body></html>""".format(
        host=_esc(urllib.parse.urlparse(root).netloc),
        target=_esc(root), start=_esc(started.isoformat(timespec="seconds")),
        finish=_esc(finished.isoformat(timespec="seconds")), dur=duration,
        nfind=len(findings_sorted), cards="".join(cards), meta_block=meta_block,
        notable=notable, findings="".join(fblocks), erows="".join(erows),
        chips_block=chips_block)

    with open(os.path.join(outdir, "report.html"), "w", encoding="utf-8") as fh:
        fh.write(doc)


def main():
    p = argparse.ArgumentParser(
        description="Enumerate a WordPress /wp-json/ REST API (pentest-focused).")
    p.add_argument("target", help="Target site, e.g. https://example.com")
    p.add_argument("-o", "--outdir", default=None,
                   help="Output directory (default: wpjson_<host>_<timestamp>)")
    p.add_argument("--delay", type=float, default=0.3,
                   help="Delay between requests in seconds (default 0.3)")
    p.add_argument("--timeout", type=int, default=15, help="Per-request timeout (default 15)")
    p.add_argument("--insecure", action="store_true", help="Skip TLS certificate verification")
    p.add_argument("--ua", default=DEFAULT_UA, help="Custom User-Agent string")
    p.add_argument("--no-color", action="store_true", help="Disable colored console output")
    args = p.parse_args()

    setup_color(args.no_color)
    root = normalize_root(args.target)
    host = urllib.parse.urlparse(root).netloc.replace(":", "_")
    started = datetime.now(timezone.utc)

    if args.outdir:
        outdir = args.outdir
    else:
        outdir = "wpjson_{}_{}".format(safe_name(host), started.strftime("%Y%m%d_%H%M%S"))
    resp_dir = os.path.join(outdir, "responses")
    os.makedirs(resp_dir, exist_ok=True)

    log("{}{}  wpjson-enum  {}".format(C.BOLD, C.CYAN, C.RESET))
    log("{}[*]{} Target: {}{}{}".format(C.BLUE, C.RESET, C.BOLD, root, C.RESET))
    log("{}[*]{} Output: {}".format(C.BLUE, C.RESET, os.path.abspath(outdir)))

    opener = build_opener(args.insecure)
    results = {}

    for label, path in PROBE_ENDPOINTS:
        url = root + path
        r = fetch(opener, url, args.timeout, args.ua)
        results[label] = r
        log("{}[>]{} {:<22} {} {}{}{}".format(
            C.GREY, C.RESET, label, status_c(r["status"]), C.GREY, url, C.RESET))

        # Save raw response body to its own file.
        body_path = os.path.join(resp_dir, safe_name(label) + ".txt")
        with open(body_path, "w", encoding="utf-8") as fh:
            fh.write("# URL: {}\n".format(r["url"]))
            fh.write("# STATUS: {}\n".format(r["status"]))
            if r["error"]:
                fh.write("# ERROR: {}\n".format(r["error"]))
            fh.write("# ELAPSED: {}s\n".format(r["elapsed"]))
            fh.write("# --- HEADERS ---\n")
            for k, v in r["headers"].items():
                fh.write("{}: {}\n".format(k, v))
            fh.write("# --- BODY ---\n")
            fh.write(r["body"])

        # If JSON, also save a pretty .json sidecar.
        data = try_json(r["body"])
        if data is not None:
            with open(os.path.join(resp_dir, safe_name(label) + ".json"), "w",
                      encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)

        time.sleep(max(0.0, args.delay))

    meta = parse_index(results)
    findings = analyze(root, results)
    finished = datetime.now(timezone.utc)
    write_report(root, outdir, meta, results, findings, started, finished)
    write_html_report(root, outdir, meta, results, findings, started, finished)

    # Console summary
    counts = {}
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    log("")
    log("{}[+]{} Done. Namespaces: {}{}{}  Routes: {}{}{}".format(
        C.GREEN, C.RESET, C.BOLD, len(meta["namespaces"]), C.RESET,
        C.BOLD, len(meta["routes"]), C.RESET))
    log("{}[+]{} Findings: ".format(C.GREEN, C.RESET) + "  ".join(
        "{}{}{} {}".format(getattr(C, SEV_COLOR[s]), counts.get(s, 0), C.RESET, sev_c(s))
        for s in ("HIGH", "MEDIUM", "LOW", "INFO")))
    log("{}[+]{} HTML:      {}".format(C.GREEN, C.RESET, os.path.join(outdir, "report.html")))
    log("{}[+]{} Report:    {}".format(C.GREEN, C.RESET, os.path.join(outdir, "report.md")))
    log("{}[+]{} JSON:      {}".format(C.GREEN, C.RESET, os.path.join(outdir, "report.json")))
    log("{}[+]{} Responses: {}".format(C.GREEN, C.RESET, resp_dir))


if __name__ == "__main__":
    main()
