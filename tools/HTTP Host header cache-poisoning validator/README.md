# host-cache-check

A **WCVS-style HTTP Host header cache-poisoning validator**. It reproduces the two-request pattern that [Web Cache Vulnerability Scanner (WCVS)](https://github.com/Hackmanit/Web-Cache-Vulnerability-Scanner) uses to flag Host-header cache poisoning, then saves machine-readable evidence so you can confirm (or disprove) the finding.

> ⚠️ **Authorized testing only.** Run this solely against endpoints you own or are explicitly permitted to test. The **first request may populate a shared cache**, which can affect other users of the target.

---

## How it works

The script sends two requests to the **same URL with the same cache-buster**, on separate TCP/TLS connections:

1. **Modified Host** — `GET` the URL with a poisoned `Host` header (e.g. `www.example.com:31337`).
2. **Normal Host** — `GET` the same URL again with the legitimate `Host`.

It then checks whether the **second** (normal-Host) response contains the poisoned Host value. If it does, the modified value *persisted* — strong evidence that a shared cache stored and re-served the poisoned response.

The script deliberately:
- does **not** follow redirects (`allow_redirects=False`)
- does **not** send `Cache-Control: no-cache`
- uses a fresh connection per request with the supplied cookie

so the request pattern matches what WCVS originally sent.

---

## Requirements

- **Python 3**
- **[requests](https://pypi.org/project/requests/)**

```bash
py -m pip install requests
```

---

## Usage

```bash
py host_cache_check.py --url "<affected-url>" --poison-host "<host:port>" [--cookie "<cookie>"]
```

### Example (matching a WCVS finding)

```bash
py host_cache_check.py ^
  --url "https://www.example.com/page?cb=1" ^
  --poison-host "www.example.com:31337" ^
  --cookie "ASP.NET_SessionId=YOUR_AUTHORIZED_TEST_SESSION"
```

If the endpoint does not need a session cookie, omit `--cookie`.

### Options

| Option | Default | Description |
|---|---|---|
| `--url` | *(required)* | Exact affected URL from WCVS / Burp |
| `--poison-host` | *(required)* | Modified Host header, e.g. `www.example.com:31337` |
| `--cookie` | *(none)* | Cookie header value, e.g. `ASP.NET_SessionId=...` |
| `--cachebuster-name` | `cbwcvs` | Query-parameter name used as the cache-buster |
| `--cachebuster-value` | *(generated)* | Fixed cache-buster value; otherwise a random one is generated |
| `--user-agent` | `WebCacheVulnerabilityScanner v2.0.0` | User-Agent to send |
| `--timeout` | `20` | Per-request timeout (seconds) |
| `--delay` | `1` | Delay between the two requests (seconds) |
| `--insecure` | *(off)* | Disable TLS certificate verification |
| `--output` | `host_cache_wcvs_evidence.json` | Path for the JSON evidence file |

---

## Output

Console output reports the status, body length, and the number of times the poison value appears in each response, plus cache-related headers (`Age`, `X-Cache`, `CF-Cache-Status`, `Cache-Control`, `Vary`, `Via`, `ETag`, …) from the verification response.

A JSON evidence file is written containing both request/response stages, the cache-buster used, matched snippets around the poison value, and one of two assessments:

- **PERSISTENCE REPRODUCED** — the normal-Host response contained the modified Host value.
- **NOT REPRODUCED** — it did not; re-check endpoint, cookie/session, cache-buster and Host value.

Sensitive response headers (`Set-Cookie`, `Authorization`, `Proxy-Authenticate`) are redacted in the saved evidence.

---

## Interpreting results

Persistence in the **second** response is strong evidence, but it is not the whole story:

- A poison value reflected in the **first** response alone is **not** sufficient to prove cache poisoning — that is just reflection.
- Confirm the persisted response was actually served **by a shared cache** (inspect `Age`, `X-Cache`/`CF-Cache-Status`, `Via`) before assigning final severity.

---

## Disclaimer

Provided for **authorized security testing and educational purposes only**. The author assumes no liability for misuse. Obtain explicit written permission before testing any system you do not own — and be aware that poisoning a shared cache can impact other users of the target.
