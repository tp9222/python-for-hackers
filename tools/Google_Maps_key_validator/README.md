# 🗺️ Google Maps API Key Validator

A small **GUI proof-of-concept** for authorized security testing and asset inventory: given a Google Maps Platform API key found during recon, code review, or supplied by a client, it determines whether the key is **currently live** and captures **independently verifiable proof** — the raw HTTP responses from Google's own servers.

> Pure Python standard library (tkinter + urllib). **No pip packages required.**

![Python](https://img.shields.io/badge/python-3.8%2B-blue) ![Deps](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen) ![Use](https://img.shields.io/badge/use-authorized%20testing%20only-red)

---

## ⚠️ Authorized use only

Only test keys you are **authorized** to assess — a key from your own assets, an engagement with scope, or a client who provided it. This tool makes real, billable (free-tier) requests to Google's APIs using the key. You are responsible for staying within the law and your rules of engagement.

---

## 🔍 How it decides "valid"

No single Google endpoint universally confirms a key — each Maps Platform API is enabled per-key, and keys can be IP / referrer / app restricted. So the tool runs **three independent, read-only probes** and interprets Google's own documented status codes:

| Probe | Signal for **VALID** | Signal for **INVALID** |
|---|---|---|
| **Geocoding API** | `OK`, `OVER_QUERY_LIMIT`, `OVER_DAILY_LIMIT` (recognized & billed, just throttled) | `REQUEST_DENIED` |
| **Static Maps API** | HTTP 200 + a real PNG/JPEG image body | HTTP 403 + `InvalidKeyMapError` / `ApiNotActivatedMapError` |
| **Directions API** | same status vocabulary as Geocoding | `REQUEST_DENIED` |

**Overall verdict:**
- **VALID** if *any* probe returns a positive signal — a restricted key is still a live, billable key, which is the security-relevant fact ("is this leaked key still armed?").
- **INVALID** only if *every* probe explicitly denies it.
- **INCONCLUSIVE** for anything else (transient errors, mixed signals) — shown with the raw evidence so a human decides.

### Referrer-restricted keys
A `REQUEST_DENIED` caused specifically by a **referrer restriction** is flagged separately. Server-side APIs can never send a browser `Referer`, so that denial does **not** mean the key is dead — it means the restriction type doesn't fit a server-side probe. The UI and report call this out explicitly so it's never misread as proof the key is dead.

---

## 🔒 Credential safety

The key is **partially redacted everywhere** (first 6 + last 4 characters, with length) in the UI, logs, and saved report — so screenshots of the "proof" can be shared without leaking the credential.

---

## 🚀 Usage

```bash
python Google_Maps_key_validator.py
```

1. Paste the API key.
2. Click **Validate** — each probe runs and shows its HTTP status, verdict, interpretation, and raw response.
3. For Static Maps, the returned map image is displayed as visual proof.
4. Click **Save report** to write the evidence to disk.

Runs on Windows / macOS / Linux with any Python 3.8+ that includes tkinter (standard on Windows and macOS python.org builds; on Linux install `python3-tk`).

---

## 📄 Proof report

**Save report** writes a timestamped `.txt` containing:

- Generation time, redacted key, and overall verdict.
- For each probe: the URL used, HTTP status, verdict, interpretation, any note, and the **full raw response body**.

If a Static Maps image was returned, it is saved alongside as a `.png` for separate visual proof.

Default filename: `gmaps_key_validation_proof_YYYYMMDD_HHMMSS.txt`

---

## 📁 Files

| File | Purpose |
|---|---|
| `Google_Maps_key_validator.py` | the entire app (stdlib-only tkinter GUI) |
| `README.md` | this file |

---

## 📝 Notes & limitations

- Probes are **read-only** and hit free / near-free endpoints, but they are **real requests** billed to the key's project.
- A key restricted by IP or app (not referrer) may show `REQUEST_DENIED` from your host even though it is live elsewhere — the raw message from Google usually indicates which restriction applied.
- `UNKNOWN_ERROR` / transient 5xx responses are treated as **inconclusive**, not as proof either way.

## 📄 License

MIT — authorized security testing only.
