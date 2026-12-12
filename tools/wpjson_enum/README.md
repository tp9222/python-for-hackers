# wpjson-enum

> Pentest-focused WordPress REST API (`/wp-json/`) enumerator — single file, zero dependencies.

`wpjson_enum.py` maps the WordPress REST API attack surface, saves every endpoint's raw
response to its own file for evidence, and writes a severity-ranked report (Markdown + JSON)
flagging user disclosure, broken authorization, and other common misconfigurations.

Built for authorized penetration testing and security assessments.

---

## Features

- **~25 endpoint probes** — REST index (incl. the `/?rest_route=/` fallback), users, posts,
  pages, media, comments, settings, plugins, themes, oEmbed proxy, Application Passwords,
  JWT auth, WooCommerce, and common plugin namespaces.
- **Per-endpoint evidence** — each response saved as `responses/<name>.txt` (URL, status,
  headers, body) plus a pretty-printed `responses/<name>.json` sidecar when the body is JSON.
- **Severity-ranked findings** — HIGH / MEDIUM / LOW / INFO, each with detail and evidence.
- **Two report formats** — `report.md` (human-readable) and `report.json` (machine-readable
  for pipelines/CI).
- **Zero dependencies** — pure Python standard library (`urllib`). Runs anywhere Python 3.8+ runs.
- **Rate-limit friendly** — configurable delay, timeout, custom User-Agent, and TLS-verify toggle.

## What it checks

| Check | Severity | Why it matters |
|-------|----------|----------------|
| `/wp/v2/users` returns accounts | **HIGH** | Harvests valid login usernames (names + slugs) for spraying / brute force |
| `/wp/v2/settings` readable unauth | **HIGH** | Admin-only data exposed → broken authorization |
| `/wp/v2/plugins` / `themes` readable unauth | **HIGH** | Leaks installed software + versions for targeted exploits |
| oEmbed proxy reachable | **MEDIUM** | Historic SSRF / info-disclosure surface |
| JWT auth token endpoint | **MEDIUM** | Test for weak secret and username brute force |
| WooCommerce REST API | **MEDIUM** | Check for leaked consumer keys / data exposure |
| Application Passwords endpoint | **INFO** | Alternative REST auth path |
| Namespace → plugin mapping | **INFO** | Fingerprints installed plugins |

## Requirements

- Python **3.8+**
- No `pip install` needed.

## Installation

```bash
git clone https://github.com/<you>/wpjson-enum.git
cd wpjson-enum
```

Or just download `wpjson_enum.py` — it's a single self-contained file.

## Usage

```bash
python wpjson_enum.py https://target.tld
```

With options:

```bash
# Custom output directory and a slower, politer scan
python wpjson_enum.py https://target.tld -o loot/target --delay 0.5

# Skip TLS verification (self-signed / staging) and raise the timeout
python wpjson_enum.py https://target.tld --insecure --timeout 20
```

### Options

| Flag | Default | Description |
|------|---------|-------------|
| `target` | *(required)* | Target site, e.g. `https://example.com` |
| `-o`, `--outdir` | `wpjson_<host>_<timestamp>` | Output directory |
| `--delay` | `0.3` | Seconds between requests |
| `--timeout` | `15` | Per-request timeout (seconds) |
| `--insecure` | off | Skip TLS certificate verification |
| `--ua` | built-in | Custom User-Agent string |

## Output

```
wpjson_target_20261021_153000/
├── report.md            # Human-readable pentest report
├── report.json          # Machine-readable findings + endpoint matrix
└── responses/
    ├── rest_index.txt    # Raw: URL, status, headers, body
    ├── rest_index.json   # Pretty-printed JSON (when applicable)
    ├── users.txt
    ├── users.json
    └── ...
```

The Markdown report includes a findings summary, site metadata, detected plugins/namespaces,
detailed findings with evidence, a full endpoint probe matrix, and remediation guidance.

## Example

```text
[*] Target: https://target.tld
[*] Output: /home/user/wpjson_target_20261021_153000
[>] rest_index            https://target.tld/wp-json/
[>] users                 https://target.tld/wp-json/wp/v2/users
...
[+] Done. Namespaces: 7  Routes: 142
[+] Findings: 1 HIGH, 2 MEDIUM, 0 LOW, 3 INFO
[+] Report:    wpjson_target_20261021_153000/report.md
```

## Remediation (summary)

- Restrict or remove `/wp/v2/users` to stop username harvesting.
- Ensure admin-only routes (settings, plugins, themes) enforce authentication + capabilities.
- Disable unused REST namespaces and public-facing plugins.
- Rate-limit `/wp-json/` and auth endpoints (JWT, login).
- Keep core and plugins patched — version disclosure feeds targeted exploits.

## Legal / Disclaimer

This tool performs **active, unauthenticated requests** against the target. Use it **only**
against systems you own or are explicitly authorized to test. Unauthorized scanning may be
illegal. The author assumes no liability for misuse.

## License

MIT — see `LICENSE` (add one if publishing).
