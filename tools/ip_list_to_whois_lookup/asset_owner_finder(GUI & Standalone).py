#!/usr/bin/env python3
"""
ASSET OWNER FINDER v1.0 - Flask Web GUI (single file)
Who really owns an IP / host? Multi-method evidence + confidence + optional AI review.

  Usage : python asset_owner_finder.py      then open http://127.0.0.1:5002
  Needs : pip install flask requests openpyxl cryptography
  AI    : optional - pip install anthropic (Anthropic API), or a local CLI
          (Claude Code / GitHub Copilot / Cursor / custom)

Methods (each one is independent evidence; agreement across families = confidence):
  registry : RDAP for the IP (structured, all 5 RIRs) + raw WHOIS on port 43 (cross-check)
  routing  : BGP origin AS via Team Cymru (who announces the prefix)
  dns      : forward DNS / CNAME chain, reverse DNS (PTR) with forward-confirmation
  tls      : certificate on 443 - Organization (CA-validated when chain is trusted) + SANs
  http     : final redirect domain, og:site_name, copyright line, title
  domain   : domain registration (RDAP registry + registrar, WHOIS fallback), name servers

"Network owner" (who holds the IP block) is reported separately from the "asset owner"
(who runs the service). Cloud / CDN / ISP networks never count as the asset owner when
tenant evidence exists - that was the main flaw of plain "OrgName" WHOIS parsing.

For authorised security assessments and scope validation.
"""
import os, re, json, time, queue, socket, ssl, uuid, shlex, shutil, threading, ipaddress
import subprocess, difflib, html as htmlmod
import concurrent.futures
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse

import requests, urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from flask import Flask, request, jsonify, Response, send_file

try:
    from cryptography import x509
    from cryptography.x509.oid import NameOID, ExtensionOID
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False

BASE_DIR = Path(__file__).resolve().parent
UPLOAD = BASE_DIR / "uploads"; UPLOAD.mkdir(exist_ok=True)
REPORTS = BASE_DIR / "reports"; REPORTS.mkdir(exist_ok=True)
AI_CONFIG_FILE = BASE_DIR / "owner_finder_ai_config.json"   # may hold an API key - keep private

app = Flask(__name__)
JOBS = {}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36",
      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
      "Accept-Language": "en-US,en;q=0.9"}

METHODS = {   # key: (label, family)
    "rdap":   ("RDAP - IP registry", "registry"),
    "whois":  ("WHOIS - RIR port 43", "registry"),
    "asn":    ("BGP origin AS (Team Cymru)", "routing"),
    "dns":    ("Forward DNS / CNAME", "dns"),
    "ptr":    ("Reverse DNS (PTR)", "dns"),
    "tls":    ("TLS certificate", "tls"),
    "http":   ("HTTP content", "http"),
    "domain": ("Domain registration", "domain"),
}

# ═══════════════════════════════════════════════════════════
# SMALL HELPERS
# ═══════════════════════════════════════════════════════════
_cache, _cache_lock, _key_locks = {}, threading.Lock(), {}
CACHE_TTL = 3600

def cached(key, fn):
    """Run fn() once per key (thread-safe, 1h TTL). Returns ('ok', value) or ('err', message)."""
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL: return hit[1]
        lk = _key_locks.setdefault(key, threading.Lock())
    with lk:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and time.time() - hit[0] < CACHE_TTL: return hit[1]
        try: val = ("ok", fn())
        except Exception as e: val = ("err", f"{type(e).__name__}: {e}"[:300])
        with _cache_lock: _cache[key] = (time.time(), val)
        return val

_bg = concurrent.futures.ThreadPoolExecutor(max_workers=48)
def with_timeout(fn, seconds, *a):
    """Some stdlib calls (gethostbyaddr) have no timeout on Windows."""
    return _bg.submit(fn, *a).result(timeout=seconds)

MULTI_SUFFIX = set("""co.uk org.uk ac.uk gov.uk ltd.uk plc.uk me.uk net.uk com.au net.au org.au edu.au gov.au
co.in net.in org.in gov.in ac.in res.in firm.in gen.in ind.in co.jp ne.jp or.jp ac.jp go.jp com.br net.br org.br
gov.br co.nz org.nz net.nz govt.nz co.za org.za gov.za com.mx org.mx gob.mx com.sg edu.sg gov.sg org.sg com.my
com.cn net.cn org.cn gov.cn com.hk org.hk com.tw org.tw co.kr or.kr com.ar com.co com.pe com.tr com.sa com.eg
co.il org.il com.pk com.ph com.vn co.id or.id ac.id com.ua co.th in.th com.ng""".split())

def apex(host):
    host = (host or "").strip().lower().rstrip(".")
    if not host or is_ip(host): return ""
    parts = host.split(".")
    if len(parts) < 2: return host
    if ".".join(parts[-2:]) in MULTI_SUFFIX and len(parts) >= 3: return ".".join(parts[-3:])
    return ".".join(parts[-2:])

def is_ip(s):
    try: ipaddress.ip_address(s); return True
    except ValueError: return False

LEGAL = set("""inc incorporated llc l l c ltd limited corp corporation co company gmbh plc pvt private pte sa ag bv nv
srl spa pty holdings holding group the llp lp kk oy ab sas sarl de cv sl as asa aps oyj se kg mbh ug""".split())

def norm(name):
    s = (name or "").lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return " ".join(t for t in s.split() if t not in LEGAL)

def acronym(name):
    toks = [t for t in re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower()).split() if t not in ("the", "of", "and", "for")]
    return "".join(t[0] for t in toks) if len(toks) >= 2 else ""

def same_cand(a, b):
    if same_entity(a["norm"], b["norm"]): return True
    for x, y in ((a, b), (b, a)):   # "BBC" <-> "British Broadcasting Corporation"
        xc = x["norm"].replace(" ", "")
        if len(xc) >= 3 and y.get("acr") and (xc == y["acr"] or xc == y["acr"][:len(xc)] and len(xc) >= len(y["acr"]) - 1):
            return True
    return False

RIR_ADMIN = re.compile(r"network coordination cent|ripe ncc|not managed by the ripe|american registry for internet|"
                       r"^arin\b|asia pacific network information|^apnic$|^lacnic|^afrinic|internet assigned numbers|"
                       r"^iana\b|latin american and caribbean ip|african network information", re.I)

def same_entity(a, b):
    """Do two normalized names refer to the same organization?"""
    if not a or not b: return False
    if a == b: return True
    ac, bc = a.replace(" ", ""), b.replace(" ", "")
    if ac == bc: return True
    short, long_ = sorted([ac, bc], key=len)
    if len(short) >= 5 and short in long_: return True
    at, bt = set(a.split()), set(b.split())
    if at and bt and (at <= bt or bt <= at) and len(short) >= 4: return True
    return difflib.SequenceMatcher(None, ac, bc).ratio() >= 0.88

PROVIDERS = [  # (regex on lower-case name or domain, canonical, type)
    (r"amazon|\baws\b|amazonaws|cloudfront", "Amazon Web Services", "cloud"),
    (r"microsoft|azure|\bmsft|windows\.net|azureedge|trafficmanager|azurefd|cloudapp\.net", "Microsoft / Azure", "cloud"),
    (r"google|googleusercontent|appspot|1e100\.net", "Google Cloud", "cloud"),
    (r"cloudflare", "Cloudflare", "cdn"), (r"akamai|edgekey|edgesuite", "Akamai", "cdn"),
    (r"fastly", "Fastly", "cdn"), (r"incapsula|imperva|incapdns", "Imperva", "cdn"),
    (r"sucuri", "Sucuri", "cdn"), (r"edgecast|edgio|limelight|llnw", "Edgio", "cdn"),
    (r"stackpath|highwinds", "StackPath", "cdn"), (r"cdn77", "CDN77", "cdn"), (r"bunny ?cdn|b-cdn", "BunnyCDN", "cdn"),
    (r"zscaler", "Zscaler", "cdn"), (r"gcore|g-core", "Gcore", "cdn"),
    (r"digitalocean", "DigitalOcean", "cloud"), (r"linode", "Linode", "cloud"), (r"\bovh", "OVHcloud", "cloud"),
    (r"hetzner", "Hetzner", "cloud"), (r"oracle ?cloud|oraclecloud|oracle public cloud", "Oracle Cloud", "cloud"),
    (r"alibaba|aliyun", "Alibaba Cloud", "cloud"), (r"tencent", "Tencent Cloud", "cloud"),
    (r"github", "GitHub", "cloud"), (r"heroku", "Heroku", "cloud"), (r"vercel", "Vercel", "cloud"),
    (r"netlify", "Netlify", "cloud"), (r"leaseweb", "Leaseweb", "cloud"), (r"rackspace", "Rackspace", "cloud"),
    (r"godaddy|secureserver", "GoDaddy", "cloud"), (r"hostgator|bluehost|newfold|unified layer", "Newfold Digital", "cloud"),
    (r"namecheap", "Namecheap", "cloud"), (r"contabo", "Contabo", "cloud"), (r"vultr|choopa|constant company", "Vultr", "cloud"),
    (r"scaleway", "Scaleway", "cloud"), (r"ionos|1and1|1&1", "IONOS", "cloud"), (r"hostinger", "Hostinger", "cloud"),
    (r"wpengine|wp engine", "WP Engine", "cloud"), (r"kinsta", "Kinsta", "cloud"), (r"squarespace", "Squarespace", "cloud"),
    (r"\bwix\b|wixsite", "Wix", "cloud"), (r"shopify", "Shopify", "cloud"), (r"salesforce|force\.com", "Salesforce", "cloud"),
    (r"softlayer|ibm cloud", "IBM Cloud", "cloud"), (r"equinix", "Equinix", "cloud"),
    (r"comcast|verizon|at&t|charter comm|cox comm|centurylink|lumen tech|level ?3|cogent|telia|\bntt\b|tata comm|"
     r"airtel|bharti|reliance jio|\bjio\b|vodafone|\bbsnl\b|sify|hathway|act fibernet|telstra|optus|rogers comm|"
     r"bell canada|shaw comm|telus|deutsche telekom|telefonica|british telecom|virgin media|china telecom|"
     r"china unicom|chinanet|kddi|softbank|singtel|hurricane electric|telecom|telekom|broadband|cablevision", None, "isp"),
]

def classify_provider(text, client_norms=()):
    t = (text or "").lower()
    if not t: return None
    n = norm(t)
    if any(same_entity(n, c) for c in client_norms): return None   # the client IS this provider
    for rx, canon, typ in PROVIDERS:
        if re.search(rx, t): return {"type": typ, "name": canon or text}
    return None

def redacted(v):
    return bool(re.search(r"redact|privacy|private|withheld|proxy|protected|not disclosed|gdpr|whoisguard|"
                          r"statutory masking|on behalf of|data protection|identity protect|domains by", v or "", re.I))

# ═══════════════════════════════════════════════════════════
# LOOKUP PRIMITIVES
# ═══════════════════════════════════════════════════════════
def rdap_get(url, timeout=12):
    for attempt in range(4):
        try:
            r = requests.get(url, timeout=timeout, headers={"Accept": "application/rdap+json, application/json", **UA})
        except requests.exceptions.ConnectionError:
            if attempt == 3: raise
            time.sleep(1.5 * (attempt + 1)); continue
        if r.status_code == 429:
            time.sleep(2 * (attempt + 1)); continue
        if r.status_code == 404: raise LookupError("not found in RDAP")
        r.raise_for_status()
        return r.json()
    raise RuntimeError("RDAP rate-limited (429)")

def whois_query(server, query, timeout=10):
    with socket.create_connection((server, 43), timeout=timeout) as s:
        s.settimeout(timeout); s.sendall((query + "\r\n").encode())
        chunks, total = [], 0
        while True:
            try: c = s.recv(8192)
            except socket.timeout: break
            if not c: break
            chunks.append(c); total += len(c)
            if total > 600000: break
    return b"".join(chunks).decode("utf-8", "replace").replace("\r", "")

def iana_refer(q, timeout=10):
    raw = whois_query("whois.iana.org", q, timeout)
    m = re.search(r"^refer:\s*(\S+)", raw, re.M | re.I)
    return m.group(1).strip() if m else None

def vcard(entity):
    """Return (fn, org, kind) from an RDAP entity's jCard."""
    fn = org = kind = ""
    try:
        for item in entity.get("vcardArray", [None, []])[1]:
            k, val = item[0], item[3]
            if k == "fn": fn = val if isinstance(val, str) else " ".join(map(str, val))
            elif k == "org": org = val if isinstance(val, str) else " ".join(map(str, val))
            elif k == "kind": kind = val
    except Exception: pass
    return fn.strip(), org.strip(), kind

def walk_entities(ents, out, depth=0):
    for e in ents or []:
        fn, org, kind = vcard(e)
        out.append({"roles": e.get("roles", []), "fn": fn, "org": org, "kind": kind,
                    "handle": e.get("handle", ""), "depth": depth})
        walk_entities(e.get("entities"), out, depth + 1)
    return out

def tls_fetch(ip, port, sni, timeout):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((ip, port), timeout=timeout) as s:
        with ctx.wrap_socket(s, server_hostname=sni or None) as ss:
            der = ss.getpeercert(binary_form=True)
    trusted = False
    try:   # second handshake: is the chain trusted by the OS store? (CA validated the O= field)
        ctx2 = ssl.create_default_context(); ctx2.check_hostname = False
        with socket.create_connection((ip, port), timeout=timeout) as s:
            with ctx2.wrap_socket(s, server_hostname=sni or None): trusted = True
    except Exception: pass
    return der, trusted

def http_fetch(target, timeout):
    last = None
    for scheme in ("https", "http"):
        try:
            r = requests.get(f"{scheme}://{target}", timeout=timeout, verify=False, allow_redirects=True,
                             headers=UA, stream=True)
            body = r.raw.read(400000, decode_content=True) or b""
            r.close()
            return {"status": r.status_code, "final_url": r.url, "server": r.headers.get("Server", ""),
                    "body": body.decode(r.encoding or "utf-8", "replace"),
                    "chain": [h.url for h in r.history] + [r.url]}
        except Exception as e: last = e
    raise RuntimeError(f"no HTTP(S) response ({type(last).__name__})")

GENERIC_TITLE = re.compile(r"^(?:\d{3}\b|forbidden|not found|error|access denied|unauthori|bad request|service unavail|"
                           r"iis windows|welcome to nginx|apache2|index of|login|log in|sign ?in|home|default|"
                           r"untitled|document|redirect|just a moment|attention required|blocked|loading|"
                           r"object moved|web server|test page|it works)", re.I)

# ═══════════════════════════════════════════════════════════
# METHODS - each returns a method record with candidates
# ═══════════════════════════════════════════════════════════
def M(key, status, summary, details=None, cands=None):
    label, fam = METHODS[key]
    return {"key": key, "label": label, "family": fam, "status": status, "summary": summary,
            "details": details or {}, "candidates": cands or []}

def cand(name, weight, key, role="owner", kind="org", why="", ctx=None):
    name = (name or "").strip(" .,;-")
    if not name or (kind == "org" and RIR_ADMIN.search(name)): return None   # registries administer, they don't own
    n = norm(name) if kind == "org" else norm(name.split(".")[0].replace("-", " "))
    if not n: return None
    prov = classify_provider(name, (ctx or {}).get("client_norms", ()))
    return {"name": name, "norm": n, "kind": kind, "weight": weight, "method": key, "family": METHODS[key][1],
            "role": role, "provider": prov, "why": why, "acr": acronym(name) if kind == "org" else ""}

def m_rdap_ip(ip, ctx):
    st, j = cached(("rdap_ip", ip), lambda: rdap_get(f"https://rdap.org/ip/{ip}", ctx["timeout"] + 6))
    if st == "err": return M("rdap", "error", j)
    ents = walk_entities(j.get("entities"), [])
    reg = [e for e in ents if "registrant" in e["roles"]]
    pick = None
    for e in sorted(reg, key=lambda e: e["depth"]):
        if e["fn"] or e["org"]: pick = e; break
    if not pick:
        for e in ents:
            if "administrative" in e["roles"] and e["kind"] == "org": pick = e; break
    nettype = j.get("type", "") or ""
    rng = f'{j.get("startAddress","")} - {j.get("endAddress","")}'
    owner = (pick["org"] or pick["fn"]) if pick else ""
    reassigned = bool(re.search(r"reassign|assigned pa|customer|sub-?allocat", nettype, re.I)) or \
                 bool(pick and re.match(r"^C\d{6,}", pick.get("handle", "")))
    d = {"server": j.get("port43", "") or urlparse(j.get("links", [{}])[0].get("href", "")).netloc,
         "net_name": j.get("name", ""), "net_type": nettype, "range": rng, "registrant": owner,
         "registrant_handle": pick["handle"] if pick else "", "country": j.get("country", ""),
         "parent": j.get("parentHandle", ""), "reassigned_to_customer": reassigned}
    cands = []
    if owner:
        cands.append(cand(owner, 30 if reassigned else 24, "rdap", "network",
                          why=f"IP block {'re-assigned to customer' if reassigned else 'registrant'} ({nettype or 'n/a'})", ctx=ctx))
    summ = f"{owner or '(no registrant)'} | net {d['net_name']} {rng} | {nettype}"
    return M("rdap", "ok" if owner else "none", summ, d, [c for c in cands if c])

def parse_whois_ip(raw):
    blocks = [b for b in re.split(r"\n\s*\n", raw) if b.strip()]
    def f(block, *names):
        for n in names:   # [ \t]* - an empty field must not swallow the next line
            for m in re.finditer(rf"^{n}:[ \t]*(\S.*)$", block, re.M | re.I):
                v = m.group(1).strip()
                if v and not RIR_ADMIN.search(v): return v
        return ""
    arin_nets = [b for b in blocks if re.search(r"^NetRange:", b, re.M)]
    if arin_nets:
        b = arin_nets[-1]   # "n +" lists parent first, most specific last
        org = f(b, "Customer", "Organization", "CustName", "OrgName")
        org = re.sub(r"\s*\([^)]*\)\s*$", "", org)
        if not org:
            for blk in reversed(blocks):
                org = f(blk, "CustName", "OrgName")
                if org: break
        return {"org": org, "net_name": f(b, "NetName"), "net_type": f(b, "NetType"),
                "range": f(b, "NetRange"), "cidr": f(b, "CIDR"), "source": "ARIN"}
    inet = next((b for b in blocks if re.search(r"^inet6?num:", b, re.M | re.I)), "")
    orgblk = next((b for b in blocks if re.search(r"^organisation:", b, re.M | re.I)), "")
    org = f(orgblk, "org-name") or f(inet, "owner", "org-name", "descr") or f(raw, "owner", "org-name", "OrgName")
    return {"org": org, "net_name": f(inet, "netname"), "net_type": f(inet, "status"),
            "range": f(inet, "inetnum", "inet6num"), "descr": f(inet, "descr"), "source": "RIR"}

def m_whois_ip(ip, ctx):
    def run():
        srv = iana_refer(ip, ctx["timeout"]) or "whois.arin.net"
        raw = whois_query(srv, f"n + {ip}" if "arin" in srv else ip, ctx["timeout"])
        m = re.search(r"ReferralServer:[ \t]*(\S+)", raw, re.I)   # "whois.ripe.net" or "whois://x:43"; skip rwhois
        ref = re.sub(r"^whois://|[:/].*$", "", m.group(1)).lower() if m and not m.group(1).lower().startswith("rwhois") else ""
        if ref and ref != srv.lower():
            srv = ref; raw = whois_query(srv, ip, ctx["timeout"])
        return srv, raw
    st, v = cached(("whois_ip", ip), run)
    if st == "err": return M("whois", "error", v)
    srv, raw = v
    p = parse_whois_ip(raw); p["server"] = srv
    p["raw_excerpt"] = raw[:3000]
    c = cand(p["org"], 18, "whois", "network", why=f"{srv} org field", ctx=ctx) if p["org"] else None
    return M("whois", "ok" if p["org"] else "none",
             f"{p['org'] or '(no org)'} | {p.get('net_name','')} {p.get('range','')} via {srv}", p, [c] if c else [])

def m_asn(ip, ctx):
    st, raw = cached(("cymru", ip), lambda: whois_query("whois.cymru.com", f" -v {ip}", ctx["timeout"]))
    if st == "err": return M("asn", "error", raw)
    rows = [l for l in raw.splitlines() if "|" in l and not l.strip().startswith("AS ")]
    if not rows or rows[0].split("|")[0].strip() in ("NA", ""):
        return M("asn", "none", "prefix not announced in BGP")
    p = [x.strip() for x in rows[0].split("|")]
    asn, prefix, cc, registry, asname = p[0], p[2], p[3], p[4], p[6] if len(p) > 6 else ""
    org = asname.split(" - ", 1)[1] if " - " in asname else asname
    org = re.sub(r",\s*[A-Z]{2}$", "", org).strip()
    d = {"asn": f"AS{asn}", "prefix": prefix, "country": cc, "registry": registry, "as_name": asname, "as_org": org}
    c = cand(org, 14, "asn", "network", why=f"AS{asn} announces {prefix}", ctx=ctx)
    return M("asn", "ok", f"AS{asn} {asname} | {prefix} {cc}", d, [c] if c else [])

def m_dns(host, ctx):
    if not host: return M("dns", "skipped", "input is an IP")
    try: canon, aliases, ips = with_timeout(socket.gethostbyname_ex, ctx["timeout"], host)
    except Exception as e: return M("dns", "error", f"does not resolve ({type(e).__name__})")
    chain = [a for a in [canon] + aliases if a and a.lower() != host.lower()]
    d = {"cname_chain": chain, "ips": ips, "host_apex": apex(host)}
    cands = []
    ha = apex(host)
    if ha:
        cands.append(cand(ha, 10, "dns", kind="domain", why=f"asset name is under {ha}", ctx=ctx))
    for a in chain:
        aa = apex(a)
        if aa and aa != ha:
            c = cand(aa, 8, "dns", kind="domain", why=f"CNAME points to {a}", ctx=ctx)
            if c: cands.append(c)
    summ = f"{host} -> {', '.join(ips)}" + (f" | CNAME {chain[0]}" if chain else "")
    return M("dns", "ok", summ, d, [c for c in cands if c])

def m_ptr(ip, ctx):
    st, v = cached(("ptr", ip), lambda: with_timeout(socket.gethostbyaddr, ctx["timeout"], ip)[0])
    if st == "err": return M("ptr", "none", "no PTR record")
    name = v
    try: confirmed = ip in with_timeout(socket.gethostbyname_ex, ctx["timeout"], name)[2]
    except Exception: confirmed = False
    generic = bool(re.search(r"\d{1,3}[-.]\d{1,3}[-.]\d{1,3}[-.]\d{1,3}", name)) or \
              bool(re.search(r"compute|ec2|static|dynamic|dsl|pool|dhcp|cust|client|broadband|ip-\d", name, re.I))
    a = apex(name)
    d = {"ptr": name, "forward_confirmed": confirmed, "generic_hosting_name": generic, "apex": a}
    c = None
    if a:
        w = 4 if generic else (14 if confirmed else 7)
        c = cand(a, w, "ptr", kind="domain",
                 why=f"PTR {name} ({'forward-confirmed' if confirmed else 'not forward-confirmed'}{', generic' if generic else ''})", ctx=ctx)
    return M("ptr", "ok", f"{name} ({'FCrDNS ok' if confirmed else 'not confirmed'})", d, [c] if c else [])

def m_tls(ip, host, port, ctx):
    if not HAS_CRYPTO: return M("tls", "skipped", "pip install cryptography to parse certificates")
    st, v = cached(("tls", ip, host, port), lambda: tls_fetch(ip, port, host, ctx["timeout"]))
    if st == "err": return M("tls", "none", f"no TLS on {port} ({v.split(':')[0]})")
    der, trusted = v
    try: cert = x509.load_der_x509_certificate(der)
    except Exception as e: return M("tls", "error", f"unparseable certificate: {e}")
    def attr(nm, oid):
        a = nm.get_attributes_for_oid(oid); return str(a[0].value) if a else ""
    O, CN = attr(cert.subject, NameOID.ORGANIZATION_NAME), attr(cert.subject, NameOID.COMMON_NAME)
    iO, iCN = attr(cert.issuer, NameOID.ORGANIZATION_NAME), attr(cert.issuer, NameOID.COMMON_NAME)
    try: sans = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value.get_values_for_type(x509.DNSName)
    except Exception: sans = []
    self_signed = cert.issuer == cert.subject
    try: exp = cert.not_valid_after_utc.strftime("%Y-%m-%d")
    except Exception: exp = ""
    names = [n.lstrip("*.") for n in ([CN] if CN else []) + list(sans)]
    apexes = list(dict.fromkeys(a for a in (apex(n) for n in names) if a))
    d = {"subject_O": O, "subject_CN": CN, "issuer": iO or iCN, "sans": sans[:40], "san_count": len(sans),
         "san_apexes": apexes[:20], "trusted_chain": trusted, "self_signed": self_signed, "expires": exp, "port": port}
    cands = []
    if O and not re.search(r"^(?:default|localhost|internet widgits|some-state|unknown|none)", O, re.I):
        w = 32 if trusted else (8 if self_signed else 16)
        cands.append(cand(O, w, "tls", why=f"cert Organization ({'CA-validated, trusted chain' if trusted else 'self-signed' if self_signed else 'untrusted chain'})", ctx=ctx))
    real = [a for a in apexes if not classify_provider(a, ctx["client_norms"])]
    for a in real[:6]:
        w = 16 if len(real) == 1 else max(3, round(16 / len(real)))
        cands.append(cand(a, w, "tls", kind="domain", why=f"certificate covers {a}", ctx=ctx))
    summ = (f"O={O or '-'} | CN={CN or '-'} | {len(sans)} SAN ({', '.join(apexes[:4])}) | "
            f"{'trusted' if trusted else 'self-signed' if self_signed else 'untrusted'} {iO or iCN}")
    return M("tls", "ok", summ, d, [c for c in cands if c])

def m_http(target, ctx):
    st, v = cached(("http", target), lambda: http_fetch(target, ctx["timeout"]))
    if st == "err": return M("http", "none", v)
    body = v["body"]
    t = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    title = htmlmod.unescape(re.sub(r"\s+", " ", t.group(1))).strip()[:120] if t else ""
    og = re.search(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)', body, re.I) or \
         re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:site_name', body, re.I)
    site = htmlmod.unescape(og.group(1)).strip()[:80] if og else ""
    text = htmlmod.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", body)))
    cm = re.search(r"(?:©|\(c\)|copyright)\s*(?:©)?\s*(?:\d{4}(?:\s*[-–]\s*\d{4})?\s*,?\s*)?"
                   r"([A-Za-z][A-Za-z0-9&.,'\- ]{2,60}?)(?:\.|\s+All rights|\s{2,}|\||$)", text, re.I | re.M)
    copyright_ = cm.group(1).strip(" .,") if cm else ""
    final_apex = apex(urlparse(v["final_url"]).hostname or "")
    d = {"status": v["status"], "final_url": v["final_url"], "redirect_chain": v["chain"], "server": v["server"],
         "title": title, "og_site_name": site, "copyright": copyright_, "final_apex": final_apex}
    cands = []
    if final_apex and not is_ip(urlparse(v["final_url"]).hostname or ""):
        cands.append(cand(final_apex, 9, "http", kind="domain", why=f"site ends up at {v['final_url'][:80]}", ctx=ctx))
    if site: cands.append(cand(site, 9, "http", why="og:site_name", ctx=ctx))
    if copyright_ and len(copyright_) > 2: cands.append(cand(copyright_, 9, "http", why="copyright notice", ctx=ctx))
    if title and not GENERIC_TITLE.search(title) and not site:
        cands.append(cand(title, 3, "http", why="page title (weak)", ctx=ctx))
    summ = f"{v['status']} {v['final_url'][:70]} | title: {title[:50] or '-'}" + (f" | © {copyright_}" if copyright_ else "")
    return M("http", "ok", summ, d, [c for c in cands if c])

def domain_lookup(dom, timeout):
    """RDAP registry (+ registrar via 'related' link), WHOIS fallback for registrant org."""
    out = {"domain": dom, "registrant": "", "registrant_redacted": False, "registrar": "", "created": "",
           "nameservers": [], "sources": []}
    try:
        j = rdap_get(f"https://rdap.org/domain/{dom}", timeout + 6); out["sources"].append("RDAP registry")
        docs = [j]
        for l in j.get("links", []) or []:
            if l.get("rel") == "related" and "rdap" in (l.get("type", "") + l.get("href", "")).lower():
                try: docs.append(rdap_get(l["href"], timeout + 6)); out["sources"].append("RDAP registrar")
                except Exception: pass
                break
        for doc in docs:
            for e in walk_entities(doc.get("entities"), []):
                name = e["org"] or e["fn"]
                if "registrar" in e["roles"] and name and not out["registrar"]: out["registrar"] = name
                if "registrant" in e["roles"] and name:
                    if redacted(name): out["registrant_redacted"] = True
                    elif not out["registrant"]: out["registrant"] = name
            for ev in doc.get("events", []) or []:
                if ev.get("eventAction") == "registration" and not out["created"]: out["created"] = ev.get("eventDate", "")[:10]
            for ns in doc.get("nameservers", []) or []:
                n = (ns.get("ldhName") or "").lower()
                if n and n not in out["nameservers"]: out["nameservers"].append(n)
    except Exception as e:
        out["rdap_error"] = str(e)[:150]
    if not out["registrant"]:
        try:
            srv = iana_refer(dom, timeout)
            if srv:
                raw = whois_query(srv, dom, timeout); out["sources"].append(f"WHOIS {srv}")
                m = re.search(r"Registrar WHOIS Server:\s*(\S+)", raw, re.I)
                if m and m.group(1).lower() not in (srv.lower(), ""):
                    try: raw = whois_query(re.sub(r"^\w+://", "", m.group(1)).strip("/"), dom, timeout); out["sources"].append(f"WHOIS {m.group(1)}")
                    except Exception: pass
                # [ \t]* keeps an empty "Registrant Organization:" from capturing the next line
                for pat in (r"^Registrant Organi[sz]ation:[ \t]*(\S.*)$", r"^Registrant:[ \t]*\n[ \t]+(\S.*)$",
                            r"^Registrant:[ \t]*(\S.*)$", r"^org-name:[ \t]*(\S.*)$", r"^Registrant Name:[ \t]*(\S.*)$",
                            r"^owner:[ \t]*(\S.*)$"):
                    mm = re.search(pat, raw, re.I | re.M)
                    if mm:
                        val = mm.group(1).strip()
                        if redacted(val): out["registrant_redacted"] = True
                        else: out["registrant"] = val
                        break
                if re.search(r"^Registrant (?:Name|Organi[sz]ation):[ \t]*\S*.*(?:privacy|proxy|redact)", raw, re.I | re.M):
                    out["registrant_redacted"] = True; out["registrant"] = ""
                if not out["registrar"]:
                    mm = re.search(r"^\s*Registrar:[ \t]*(\S.*)$", raw, re.I | re.M)
                    if mm: out["registrar"] = mm.group(1).strip()
        except Exception as e:
            out["whois_error"] = str(e)[:150]
    return out

def m_domain(dom, ctx):
    if not dom: return M("domain", "skipped", "no domain name for this asset")
    st, d = cached(("domain", dom), lambda: domain_lookup(dom, ctx["timeout"]))
    if st == "err": return M("domain", "error", d)
    cands = []
    if d["registrant"]:
        cands.append(cand(d["registrant"], 26, "domain", why=f"registrant of {dom}", ctx=ctx))
    ns_apex = list(dict.fromkeys(apex(n) for n in d["nameservers"] if apex(n)))
    if dom in ns_apex:
        cands.append(cand(dom, 6, "domain", kind="domain", why="domain runs its own name servers", ctx=ctx))
    d["ns_apexes"] = ns_apex
    reg = d["registrant"] or ("privacy-protected" if d["registrant_redacted"] else "not published")
    summ = f"{dom}: registrant {reg} | registrar {d['registrar'] or '-'} | created {d['created'] or '-'} | NS {', '.join(ns_apex[:3]) or '-'}"
    return M("domain", "ok" if d["registrant"] else "none", summ, d, [c for c in cands if c])

# ═══════════════════════════════════════════════════════════
# CORRELATION + CONFIDENCE
# ═══════════════════════════════════════════════════════════
def correlate(res, ctx):
    cands = [c for m in res["methods"] for c in m["candidates"] if c]
    clusters = []
    for c in sorted(cands, key=lambda c: -c["weight"]):
        for cl in clusters:
            if any(same_cand(c, o) for o in cl["members"]):
                cl["members"].append(c); break
        else:
            clusters.append({"members": [c]})
    for cl in clusters:
        ms = cl["members"]
        cl["weight"] = sum(m["weight"] for m in ms)
        cl["families"] = sorted({m["family"] for m in ms})
        cl["methods"] = sorted({m["method"] for m in ms})
        cl["provider"] = next((m["provider"] for m in ms if m["provider"]), None)
        orgs = [m for m in ms if m["kind"] == "org"]
        best = max(orgs, key=lambda m: (m["weight"], len(m["name"]))) if orgs else max(ms, key=lambda m: m["weight"])
        cl["client"] = any(same_entity(m["norm"], cn) for m in ms for cn in ctx["client_norms"]) or \
                       any(m["kind"] == "domain" and m["name"].lower() in ctx["client_domains"] for m in ms)
        cl["display"] = best["name"] if orgs else best["name"] + (" (client domain)" if cl["client"] else " (domain)")
        # A provider running its OWN service (Microsoft on 40.126.x, Google on 8.8.8.8, GitHub) shows up in
        # tenant-side evidence: a certificate Organization, site name/copyright or domain registrant.
        cl["self_operated"] = bool(cl["provider"]) and any(
            m["kind"] == "org" and m["family"] in ("tls", "http", "domain") for m in ms)

    # network owner: best registry/routing cluster
    net = [cl for cl in clusters if any(m["role"] == "network" for m in cl["members"])]
    net_cl = max(net, key=lambda c: sum(m["weight"] for m in c["members"] if m["role"] == "network")) if net else None
    res["network_owner"] = net_cl["display"] if net_cl else ""
    res["network_type"] = (net_cl["provider"]["type"] if net_cl and net_cl["provider"] else
                           ("organization" if net_cl else ""))
    if net_cl and net_cl["provider"] and net_cl["provider"]["type"] != "isp":
        res["hosting"] = net_cl["provider"]["name"]
    else:
        res["hosting"] = next((cl["provider"]["name"] for cl in clusters if cl["provider"] and cl["provider"]["type"] != "isp"), "")

    tenant = [cl for cl in clusters if not cl["provider"] or cl["self_operated"]]
    total = sum(cl["weight"] for cl in tenant)
    if tenant:
        top = max(tenant, key=lambda c: (c["weight"], len(c["families"])))
        share = top["weight"] / total if total else 0
        fams = len(top["families"])
        score = round(min(97, 26 * min(fams, 3) + 22 * share + min(top["weight"], 60) / 6))
        if fams == 1 and share < 0.6: score = min(score, 45)
        res["owner"] = top["display"]
        res["owner_type"] = ("Client" if top["client"] else
                             f"Provider's own service ({top['provider']['type']})" if top["provider"] else "Organization")
        res["confidence"] = score
        res["agreeing"] = [METHODS[k][0] for k in top["methods"]]
        res["families"] = top["families"]
        others = sorted((cl for cl in tenant if cl is not top), key=lambda c: -c["weight"])[:3]
        res["alternatives"] = [f'{cl["display"]} ({cl["weight"]})' for cl in others]
        conflict = [cl for cl in others if len(cl["families"]) >= 2 and cl["weight"] >= 0.6 * top["weight"]]
        if conflict:
            res["confidence"] = min(res["confidence"], 55)
            res["note"] = "conflicting evidence: " + ", ".join(cl["display"] for cl in conflict)
    else:
        prov = res["hosting"] or res["network_owner"]
        res["owner"] = f"Unknown tenant on {prov}" if prov else "Unknown"
        res["owner_type"] = "Hosting provider" if prov else "Unknown"
        res["confidence"] = 15 if prov else 0
        res["agreeing"], res["families"], res["alternatives"] = [], [], []
        if res.get("network_type") == "organization" and net_cl:   # shouldn't happen, kept for safety
            res["owner"] = net_cl["display"]
    c = res["confidence"]
    res["confidence_label"] = "High" if c >= 75 else "Medium" if c >= 50 else "Low"
    if ctx["client_norms"] or ctx["client_domains"]:
        if res["owner_type"] == "Client": res["match"] = "YES"
        elif tenant: res["match"] = "NO"
        else: res["match"] = "UNVERIFIED"
    else:
        res["match"] = "-"
    res["clusters"] = [{"name": cl["display"], "weight": cl["weight"], "families": cl["families"],
                        "provider": (cl["provider"] or {}).get("name", ""), "client": cl["client"],
                        "evidence": [f'{METHODS[m["method"]][0]}: {m["why"]} [{m["name"]}] +{m["weight"]}' for m in cl["members"]]}
                       for cl in sorted(clusters, key=lambda c: -c["weight"])]
    return res

# ═══════════════════════════════════════════════════════════
# PER-ASSET PIPELINE
# ═══════════════════════════════════════════════════════════
def parse_asset(raw):
    s = raw.strip().strip(",;")
    if not s or s.startswith("#"): return None
    port = None
    if "://" in s:
        u = urlparse(s); host = u.hostname or ""; port = u.port
    else:
        host = s.split("/")[0]
        if "/" in s and is_ip(host):   # CIDR -> network address
            try: host = str(ipaddress.ip_network(s, strict=False).network_address)
            except ValueError: pass
        if host.count(":") == 1:
            host, p = host.split(":"); port = int(p) if p.isdigit() else None
        host = host.strip("[]")
    host = host.lower().rstrip(".")
    if not host or (not is_ip(host) and "." not in host): return None
    return {"input": s, "host": host, "port": port}

def analyze(a, ctx, log):
    host = a["host"]; ip_input = is_ip(host)
    res = {"asset": a["input"], "host": "" if ip_input else host, "ip": host if ip_input else "",
           "all_ips": [], "methods": [], "note": ""}
    want = ctx["methods"]
    if not ip_input:
        md = m_dns(host, ctx); res["methods"].append(md)
        ips = md["details"].get("ips", [])
        if not ips:
            try: ips = [i[4][0] for i in socket.getaddrinfo(host, None, socket.AF_INET6)][:2]
            except Exception: ips = []
        res["all_ips"] = ips; res["ip"] = ips[0] if ips else ""
        if len(ips) > 1: res["note"] = f"{len(ips)} A records - network checks use {ips[0]}"
        if "dns" not in want: res["methods"] = []
    ip = res["ip"]; port = a["port"] or 443
    if ip:
        if "rdap" in want: res["methods"].append(m_rdap_ip(ip, ctx))
        if "whois" in want: res["methods"].append(m_whois_ip(ip, ctx))
        if "asn" in want: res["methods"].append(m_asn(ip, ctx))
        if "ptr" in want: res["methods"].append(m_ptr(ip, ctx))
        if "tls" in want: res["methods"].append(m_tls(ip, res["host"], port, ctx))
    elif not ip_input:
        res["note"] = "host does not resolve - only registration data available"
    if "http" in want and (ip or ip_input):
        target = (res["host"] or ip) + (f":{a['port']}" if a["port"] else "")
        res["methods"].append(m_http(target, ctx))
    if "domain" in want:
        dom = apex(res["host"]) if res["host"] else ""
        if not dom:   # IP asset: register-check the domain the IP's own evidence points to
            for m in res["methods"]:
                if m["key"] == "ptr" and m["details"].get("apex") and not m["details"].get("generic_hosting_name"):
                    dom = m["details"]["apex"]
            if not dom:
                tl = next((m for m in res["methods"] if m["key"] == "tls"), None)
                ap = [x for x in (tl["details"].get("san_apexes", []) if tl else []) if not classify_provider(x)]
                if len(ap) == 1: dom = ap[0]
        # the asset's own domain is always checked; domains inferred for a bare IP skip provider domains
        if dom and (res["host"] or not classify_provider(dom, ctx["client_norms"])):
            res["methods"].append(m_domain(dom, ctx))
    return correlate(res, ctx)

# ═══════════════════════════════════════════════════════════
# AI CONNECTIVITY (same providers as the report automators)
# ═══════════════════════════════════════════════════════════
DEFAULT_AI_CONFIG = {
    "provider": "anthropic",                 # anthropic | claude_code | codex | copilot | cursor | custom
    "anthropic_api_key": "",                 # blank = ANTHROPIC_API_KEY env var or `ant auth login` profile
    "anthropic_model": "claude-opus-5-5",
    "claude_code_cmd": "claude -p --output-format text",     # no {prompt} => prompt is sent on stdin
    # ChatGPT Codex CLI: read-only sandbox, no session files, answer written to {output_file}
    "codex_cmd": "codex exec --skip-git-repo-check --sandbox read-only --ephemeral --color never -o {output_file} -",
    "copilot_cmd": 'copilot -p "{prompt}"',
    "cursor_cmd": 'cursor-agent -p "{prompt}"',
    "custom_cmd": "",
    "timeout_seconds": 240,
    "batch_size": 8,
}
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1", "claude-sonnet-5-5"}
EFFORT_MODELS = re.compile(r"claude-(opus|sonnet|fable|mythos|haiku)-5|claude-opus-4-[5-8]|claude-sonnet-4-6")

def load_ai_config():
    cfg = dict(DEFAULT_AI_CONFIG)
    if AI_CONFIG_FILE.exists():
        try: cfg.update(json.loads(AI_CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception: pass
    return cfg

def save_ai_config(updates):
    cfg = load_ai_config()
    for k in DEFAULT_AI_CONFIG:
        if k in updates:
            if k == "anthropic_api_key" and not str(updates[k]).strip(): continue   # blank keeps saved key
            cfg[k] = updates[k]
    AI_CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg

AI_SYSTEM = ("You are an internet-asset attribution analyst supporting an authorised security assessment. "
             "Your job is to decide who owns or operates each asset from the collected evidence, and whether it "
             "belongs to the client. Distinguish the NETWORK owner (cloud, CDN, hosting or ISP that holds the IP "
             "block) from the TENANT that runs the service; a cloud IP belongs to the client only when tenant "
             "evidence (certificate organisation or names, DNS names, registrant, redirects, site content) points "
             "to the client. Weigh CA-validated certificate organisations, forward-confirmed DNS and domain "
             "registrants highest; page titles and copyright lines are weak. Never invent evidence. If the "
             "evidence is insufficient, say unknown and give low confidence.")

def build_ai_prompt(rows, ctx):
    items = []
    for r in rows:
        ev = [f'{m["label"]}: {m["summary"]}' for m in r["methods"] if m["status"] in ("ok", "none")]
        items.append({"asset": r["asset"], "resolved_ip": r["ip"], "other_ips": r["all_ips"][1:4],
                      "evidence": ev,
                      "tool_verdict": {"owner": r["owner"], "confidence": r["confidence"],
                                       "network_owner": r["network_owner"], "hosting": r["hosting"],
                                       "agreeing_methods": r["agreeing"], "alternatives": r["alternatives"],
                                       "note": r.get("note", "")}})
    client = {"names": ctx["client_names"], "domains": sorted(ctx["client_domains"])}
    return ("Client being assessed (may be empty): " + json.dumps(client) + "\n\n"
            "Assets with collected evidence:\n" + json.dumps(items, indent=1) + "\n\n"
            "Respond with ONLY a JSON array (no prose, no code fence), one object per asset, keys exactly:\n"
            '  "asset" (copy the input string), "owner" (organisation that operates the asset, or "unknown"),\n'
            '  "owner_type" (one of: client, third_party, hosting_provider, cdn, isp, unknown),\n'
            '  "belongs_to_client" (true, false, or null when no client was given or it cannot be decided),\n'
            '  "confidence" (integer 0-100), "agrees_with_tool" (true/false),\n'
            '  "reasoning" (max 2 sentences citing the decisive evidence), "next_step" (one concrete check to '
            'raise confidence, or "")')

def extract_json_array(text):
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.S)
    if fence: return json.loads(fence.group(1))
    s, e = text.find("["), text.rfind("]")
    if s < 0 or e <= s: raise ValueError("no JSON array in AI response: " + text[:200])
    return json.loads(text[s:e + 1])

def call_anthropic(prompt, cfg):
    try: import anthropic
    except ImportError: raise RuntimeError("Anthropic SDK not installed - run: pip install anthropic")
    key = (cfg.get("anthropic_api_key") or "").strip()
    model = (cfg.get("anthropic_model") or "claude-opus-5-5").strip()
    timeout = float(cfg.get("timeout_seconds") or 240)
    try: client = anthropic.Anthropic(api_key=key, timeout=timeout) if key else anthropic.Anthropic(timeout=timeout)
    except Exception as e: raise RuntimeError(f"Anthropic client setup failed ({e}). Add an API key in AI Settings, "
                                              "set ANTHROPIC_API_KEY, or run: ant auth login")
    kw = dict(model=model, max_tokens=16000, system=AI_SYSTEM, messages=[{"role": "user", "content": prompt}])
    if EFFORT_MODELS.search(model): kw["output_config"] = {"effort": "medium"}
    try:
        if model in FALLBACK_MODELS:   # server-side fallback if the model declines (refusal)
            resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                               extra_body={"fallbacks": "default"}, **kw)
        else:
            resp = client.messages.create(**kw)
    except anthropic.AuthenticationError:
        raise RuntimeError("Anthropic API: invalid or missing credentials (AI Settings key, ANTHROPIC_API_KEY, or ant auth login)")
    except anthropic.PermissionDeniedError as e: raise RuntimeError(f"Anthropic API: permission denied - {e.message}")
    except anthropic.NotFoundError: raise RuntimeError(f"Anthropic API: model '{model}' not found")
    except anthropic.RateLimitError: raise RuntimeError("Anthropic API: rate limited even after retries - try again later")
    except anthropic.APIStatusError as e: raise RuntimeError(f"Anthropic API error ({e.status_code}): {e.message}"[:400])
    except anthropic.APIConnectionError: raise RuntimeError("Could not reach the Anthropic API (network/proxy)")
    if resp.stop_reason == "refusal":
        cat = getattr(getattr(resp, "stop_details", None), "category", None)
        raise RuntimeError(f"Model declined the request (refusal{', ' + cat if cat else ''})")
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    if not text.strip(): raise RuntimeError("Anthropic API returned no text")
    return text

def call_cli(prompt, template, timeout):
    """Run a local AI CLI with no shell. Without a {prompt} placeholder the prompt goes in on stdin
    (best: no argv length limit, no quoting issues with .cmd wrappers on Windows). An {output_file}
    placeholder is replaced by a temp file whose contents are taken as the answer (codex exec -o)."""
    import tempfile
    if not (template or "").strip(): raise RuntimeError("No CLI command configured for this provider (AI Settings)")
    try: parts = shlex.split(template, posix=(os.name != "nt"))
    except ValueError as e: raise RuntimeError(f"Invalid CLI command: {e}")
    parts = [p[1:-1] if len(p) > 1 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]
    exe = shutil.which(parts[0]) or parts[0]
    use_stdin = not any("{prompt}" in p for p in parts)
    if not use_stdin and exe.lower().endswith((".cmd", ".bat")):
        raise RuntimeError(f"{Path(exe).name} is a .cmd wrapper - remove {{prompt}} from the command so the prompt is sent on stdin")
    work = tempfile.mkdtemp(prefix="aof_ai_")     # neutral cwd: the CLI never sees this project's files
    out_file = os.path.join(work, "answer.txt")
    args = [exe] + [p.replace("{prompt}", prompt).replace("{output_file}", out_file) for p in parts[1:]]
    try:
        try:
            r = subprocess.run(args, input=prompt if use_stdin else None, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout, shell=False, cwd=work)
        except FileNotFoundError: raise RuntimeError(f'Command not found: "{parts[0]}" - is it installed and on PATH?')
        except subprocess.TimeoutExpired: raise RuntimeError(f"CLI timed out after {timeout}s")
        answer = Path(out_file).read_text(encoding="utf-8", errors="replace") if os.path.exists(out_file) else ""
        answer = answer if answer.strip() else (r.stdout or "")
        if r.returncode != 0 and not answer.strip():
            err = (r.stderr or "").strip().splitlines()
            raise RuntimeError(f"CLI failed (exit {r.returncode}): {' | '.join(err[-4:])[:500]}")
        return answer
    finally:
        shutil.rmtree(work, ignore_errors=True)

def ai_dispatch(prompt, cfg):
    p = cfg.get("provider", "anthropic"); t = int(cfg.get("timeout_seconds") or 240)
    if p == "anthropic": return call_anthropic(prompt, cfg)
    if p in ("claude_code", "codex", "copilot", "cursor", "custom"): return call_cli(AI_SYSTEM + "\n\n" + prompt, cfg.get(f"{p}_cmd", ""), t)
    raise RuntimeError(f"Unknown AI provider: {p}")

def run_ai(job_id, emit):
    job = JOBS[job_id]; cfg = load_ai_config(); rows = job["results"]; ctx = job["ctx"]
    if not rows: emit("log", {"msg": "AI: no results to analyse", "level": "warn"}); return
    bs = max(1, int(cfg.get("batch_size") or 8))
    batches = [rows[i:i + bs] for i in range(0, len(rows), bs)]
    emit("log", {"msg": f"🤖 AI review via {cfg['provider']}"
                        f"{' / ' + cfg['anthropic_model'] if cfg['provider'] == 'anthropic' else ''}: "
                        f"{len(rows)} assets in {len(batches)} request(s)", "level": "info"})
    by_asset = {r["asset"]: r for r in rows}; ok = 0
    for i, b in enumerate(batches, 1):
        t0 = time.time()
        try:
            out = extract_json_array(ai_dispatch(build_ai_prompt(b, ctx), cfg))
            for item in out:
                r = by_asset.get(str(item.get("asset", "")).strip())
                if not r: continue
                r["ai"] = {k: item.get(k) for k in ("owner", "owner_type", "belongs_to_client", "confidence",
                                                     "agrees_with_tool", "reasoning", "next_step")}
                ok += 1
                emit("ai_result", {"asset": r["asset"], "ai": r["ai"]})
            emit("log", {"msg": f"  AI batch {i}/{len(batches)} done in {time.time()-t0:.1f}s", "level": "good"})
        except Exception as e:
            emit("log", {"msg": f"  AI batch {i}/{len(batches)} failed: {e}", "level": "error"})
    emit("log", {"msg": f"🤖 AI verdicts for {ok}/{len(rows)} assets", "level": "good" if ok else "warn"})

# ═══════════════════════════════════════════════════════════
# JOB RUNNER + EXPORT
# ═══════════════════════════════════════════════════════════
def public_row(r):
    return {k: r.get(k) for k in ("asset", "host", "ip", "all_ips", "owner", "owner_type", "confidence",
                                  "confidence_label", "network_owner", "network_type", "hosting", "match",
                                  "agreeing", "families", "alternatives", "note", "clusters", "ai")} | \
           {"methods": [{k: m[k] for k in ("label", "family", "status", "summary")} for m in r["methods"]]}

def run_job(job_id, assets, ctx, use_ai):
    job = JOBS[job_id]; q = job["queue"]
    def emit(ev, d): q.put(json.dumps({"event": ev, "data": d}, default=str))
    job["emit"] = emit
    t0 = time.time()
    emit("log", {"msg": f"Analysing {len(assets)} assets | methods: {', '.join(ctx['methods'])} | "
                        f"threads {ctx['workers']} | timeout {ctx['timeout']}s", "level": "info"})
    if ctx["client_names"] or ctx["client_domains"]:
        emit("log", {"msg": f"Client: {', '.join(ctx['client_names']) or '-'} | domains: {', '.join(sorted(ctx['client_domains'])) or '-'}", "level": "info"})
    if not HAS_CRYPTO: emit("log", {"msg": "⚠ cryptography not installed - TLS method disabled (pip install cryptography)", "level": "warn"})
    emit("progress", {"done": 0, "total": len(assets)})
    done = 0; results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=ctx["workers"]) as pool:
        futs = {pool.submit(analyze, a, ctx, None): a for a in assets}
        for f in concurrent.futures.as_completed(futs):
            a = futs[f]; done += 1
            try: r = f.result()
            except Exception as e:
                r = {"asset": a["input"], "host": a["host"], "ip": "", "all_ips": [], "methods": [], "owner": "ERROR",
                     "owner_type": "Unknown", "confidence": 0, "confidence_label": "Low", "network_owner": "",
                     "network_type": "", "hosting": "", "match": "-", "agreeing": [], "families": [],
                     "alternatives": [], "clusters": [], "note": f"analysis failed: {e}"}
            results.append(r)
            lvl = "good" if r["confidence"] >= 75 else "warn" if r["confidence"] >= 50 else "dim"
            emit("log", {"msg": f"[{done}/{len(assets)}] {r['asset']} → {r['owner']} ({r['confidence']}% {r['confidence_label']})"
                                f"{' | net: ' + r['network_owner'] if r['network_owner'] else ''}"
                                f"{' | match: ' + r['match'] if r['match'] != '-' else ''}", "level": lvl})
            for m in r["methods"]:
                emit("log", {"msg": f"     {'✔' if m['status']=='ok' else '·' if m['status'] in ('none','skipped') else '✖'} "
                                    f"{m['label']}: {m['summary'][:160]}", "level": "dim"})
            emit("result", public_row(r))
            emit("progress", {"done": done, "total": len(assets)})
    order = {a["input"]: i for i, a in enumerate(assets)}
    results.sort(key=lambda r: order.get(r["asset"], 0))
    job["results"] = results
    emit("log", {"msg": f"Lookups finished in {time.time()-t0:.1f}s", "level": "good"})
    if use_ai: run_ai(job_id, emit)
    finish_job(job_id, emit, t0)

def finish_job(job_id, emit, t0):
    job = JOBS[job_id]; results = job["results"]
    try:
        x = save_excel(job_id); job["xlsx"] = str(x)
        j = REPORTS / (x.stem + ".json")
        j.write_text(json.dumps([public_row(r) | {"raw_methods": r["methods"]} for r in results], indent=1, default=str), encoding="utf-8")
        job["json"] = str(j)
        emit("log", {"msg": f"📄 Saved {x.name} + {j.name} in {REPORTS}", "level": "good"})
    except Exception as e:
        emit("log", {"msg": f"Export error: {e}", "level": "error"})
    hi = sum(1 for r in results if r["confidence"] >= 75)
    emit("done", {"total": len(results), "high": hi, "elapsed": round(time.time() - t0, 1),
                  "client": sum(1 for r in results if r["match"] == "YES"),
                  "ai": sum(1 for r in results if r.get("ai"))})
    job["queue"].put(None)

def save_excel(job_id):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    job = JOBS[job_id]; rows = job["results"]
    wb = Workbook(); ws = wb.active; ws.title = "Ownership"
    hf = Font(name="Arial", bold=True, color="FFFFFF", size=10); hfl = PatternFill("solid", fgColor="1a1a2e")
    hdr = ["#", "Asset", "Resolved IP", "Asset owner (likely)", "Owner type", "Confidence %", "Confidence",
           "Client match", "Network owner (IP block)", "Network type", "Hosting / CDN", "Agreeing methods",
           "Alternatives", "Note", "AI owner", "AI type", "AI belongs to client", "AI confidence", "AI reasoning", "AI next step"]
    for c, h in enumerate(hdr, 1):
        cell = ws.cell(1, c, h); cell.font = hf; cell.fill = hfl; cell.alignment = Alignment(horizontal="center", wrap_text=True)
    fills = {"High": "E8F5E9", "Medium": "FFF8E1", "Low": "FFEBEE"}
    for i, r in enumerate(rows, 1):
        ai = r.get("ai") or {}
        vals = [i, r["asset"], r["ip"], r["owner"], r["owner_type"], r["confidence"], r["confidence_label"], r["match"],
                r["network_owner"], r["network_type"], r["hosting"], ", ".join(r["agreeing"]), "; ".join(r["alternatives"]),
                r.get("note", ""), ai.get("owner", ""), ai.get("owner_type", ""), str(ai.get("belongs_to_client", "")) if ai else "",
                ai.get("confidence", ""), ai.get("reasoning", ""), ai.get("next_step", "")]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(i + 1, c, v); cell.font = Font(name="Arial", size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=c in (12, 13, 14, 19, 20))
        ws.cell(i + 1, 7).fill = PatternFill("solid", fgColor=fills.get(r["confidence_label"], "FFFFFF"))
        ws.cell(i + 1, 4).font = Font(name="Arial", size=10, bold=True)
    for col, w in zip("ABCDEFGHIJKLMNOPQRST", [5, 38, 16, 34, 14, 12, 11, 11, 34, 13, 20, 40, 34, 30, 30, 16, 12, 11, 60, 40]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "C2"; ws.auto_filter.ref = ws.dimensions
    ev = wb.create_sheet("Evidence")
    for c, h in enumerate(["Asset", "Method", "Family", "Status", "Finding"], 1):
        cell = ev.cell(1, c, h); cell.font = hf; cell.fill = hfl
    rr = 2
    for r in rows:
        for m in r["methods"]:
            for c, v in enumerate([r["asset"], m["label"], m["family"], m["status"], m["summary"]], 1):
                ev.cell(rr, c, v).font = Font(name="Arial", size=9)
            rr += 1
    for col, w in zip("ABCDE", [36, 28, 10, 9, 120]): ev.column_dimensions[col].width = w
    ev.freeze_panes = "A2"
    cl = wb.create_sheet("Correlation")
    for c, h in enumerate(["Asset", "Entity", "Score", "Families", "Provider", "Client", "Evidence"], 1):
        cell = cl.cell(1, c, h); cell.font = hf; cell.fill = hfl
    rr = 2
    for r in rows:
        for k in r.get("clusters", []):
            for c, v in enumerate([r["asset"], k["name"], k["weight"], ", ".join(k["families"]), k["provider"],
                                   "yes" if k["client"] else "", "\n".join(k["evidence"])], 1):
                cell = cl.cell(rr, c, v); cell.font = Font(name="Arial", size=9); cell.alignment = Alignment(vertical="top", wrap_text=c == 7)
            rr += 1
    for col, w in zip("ABCDEFG", [34, 30, 8, 24, 18, 7, 110]): cl.column_dimensions[col].width = w
    out = REPORTS / f"asset_owner_{job_id[:8]}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    wb.save(str(out)); return out

def load_assets_file(fp):
    vals = []
    if fp.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(str(fp), data_only=True, read_only=True)
        for row in wb.active.iter_rows(min_col=1, max_col=1, values_only=True):
            vals.append(str(row[0] or ""))
        wb.close()
    else:
        for line in fp.read_text(encoding="utf-8", errors="replace").splitlines():
            vals.append(line.split(",")[0] if fp.suffix.lower() == ".csv" else line)
    return [v for v in vals if v.strip().lower() not in ("ip", "url", "host", "hostname", "domain", "asset", "ip address")]

# ═══════════════════════════════════════════════════════════
# ROUTES
# ═══════════════════════════════════════════════════════════
@app.route("/")
def index(): return HTML_PAGE

@app.route("/api/scan", methods=["POST"])
def start_scan():
    job_id = uuid.uuid4().hex[:12]
    raw = request.form.get("assets", "").splitlines()
    f = request.files.get("file")
    if f and f.filename:
        fp = UPLOAD / f"{job_id}_{Path(f.filename).name}"; f.save(str(fp)); raw += load_assets_file(fp)
    assets, seen = [], set()
    for line in raw:
        for tok in re.split(r"[\s,;]+", line.strip()):
            a = parse_asset(tok)
            if a and a["input"] not in seen: seen.add(a["input"]); assets.append(a)
    if not assets: return jsonify({"error": "No valid IPs / hosts / URLs provided"}), 400
    names = [n.strip() for n in re.split(r"[,\n;]+", request.form.get("client_names", "")) if n.strip()]
    doms = {apex(d.strip().lower()) or d.strip().lower() for d in re.split(r"[,\s;]+", request.form.get("client_domains", "")) if d.strip()}
    methods = [m for m in request.form.get("methods", ",".join(METHODS)).split(",") if m in METHODS] or list(METHODS)
    ctx = {"timeout": max(3, min(30, int(request.form.get("timeout", 8) or 8))),
           "workers": max(1, min(32, int(request.form.get("workers", 8) or 8))),
           "methods": methods, "client_names": names,
           "client_norms": [norm(n) for n in names if norm(n)] + [norm(d.split(".")[0]) for d in doms],
           "client_domains": doms}
    JOBS[job_id] = {"queue": queue.Queue(), "results": [], "ctx": ctx}
    threading.Thread(target=run_job, args=(job_id, assets, ctx, request.form.get("ai") == "1"), daemon=True).start()
    return jsonify({"job_id": job_id, "count": len(assets)})

@app.route("/api/stream/<job_id>")
def stream(job_id):
    if job_id not in JOBS: return jsonify({"error": "not found"}), 404
    def gen():
        q = JOBS[job_id]["queue"]
        while True:
            try:
                m = q.get(timeout=60)
                if m is None: yield f"data: {json.dumps({'event': 'end'})}\n\n"; break
                yield f"data: {m}\n\n"
            except queue.Empty: yield f"data: {json.dumps({'event': 'keepalive'})}\n\n"
    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.route("/api/ai/analyze/<job_id>", methods=["POST"])
def ai_later(job_id):
    job = JOBS.get(job_id)
    if not job or not job.get("results"): return jsonify({"error": "no finished results for this job"}), 404
    job["queue"] = queue.Queue()
    def go():
        q = job["queue"]
        def emit(ev, d): q.put(json.dumps({"event": ev, "data": d}, default=str))
        run_ai(job_id, emit); finish_job(job_id, emit, time.time())
    threading.Thread(target=go, daemon=True).start()
    return jsonify({"ok": True})

@app.route("/api/download/<job_id>/<kind>")
def download(job_id, kind):
    job = JOBS.get(job_id)
    p = job and job.get("xlsx" if kind == "xlsx" else "json")
    if p and Path(p).exists(): return send_file(p, as_attachment=True, download_name=Path(p).name)
    return jsonify({"error": "not ready"}), 404

@app.route("/api/ai/config", methods=["GET"])
def ai_cfg_get():
    cfg = load_ai_config(); has = bool((cfg.get("anthropic_api_key") or "").strip())
    cfg["anthropic_api_key"] = ""; cfg["anthropic_api_key_set"] = has
    try: import anthropic  # noqa
    except ImportError: cfg["sdk_missing"] = True
    return jsonify(cfg)

@app.route("/api/ai/config", methods=["POST"])
def ai_cfg_set():
    try: save_ai_config(request.get_json(force=True) or {})
    except Exception as e: return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True})

@app.route("/api/ai/test", methods=["POST"])
def ai_test():
    try:
        out = ai_dispatch('Reply with exactly this JSON and nothing else: [{"asset":"test","owner":"ok"}]', load_ai_config())
        extract_json_array(out)
        return jsonify({"ok": True, "reply": out.strip()[:200]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)[:400]})

HTML_PAGE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Asset Owner Finder</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
:root{--bg:#0a0a0f;--bg2:#12121a;--bg3:#1a1a28;--text:#e0e0e8;--dim:#7a7a8c;--border:#2a2a3a;--green:#00e87b;--red:#ff4455;--orange:#ffaa22;--blue:#00c8ff;--purple:#b480ff;--font:Consolas,'JetBrains Mono',monospace;--sans:'Segoe UI',system-ui,sans-serif}
body{background:var(--bg);color:var(--text);font-family:var(--sans);min-height:100vh}
.app{max-width:1400px;margin:0 auto;padding:20px}
.header{text-align:center;padding:24px 0 16px}
.header h1{font-family:var(--font);font-size:24px;letter-spacing:2px;background:linear-gradient(135deg,var(--green),var(--blue));-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.header .sub{font-size:11px;color:var(--dim);letter-spacing:1px;margin-top:4px}
.sec{background:var(--bg2);border:1px solid var(--border);border-radius:12px;padding:18px;margin-bottom:14px}
.sec h2{font-size:13px;color:var(--blue);margin-bottom:10px;font-family:var(--font)}
.row{display:flex;gap:12px;flex-wrap:wrap}.box{flex:1;min-width:260px}
label.t{font-size:10px;color:var(--dim);text-transform:uppercase;letter-spacing:1px;display:block;margin-bottom:5px}
textarea,input[type=text],input[type=password],select{width:100%;background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:8px 10px;color:var(--text);font-family:var(--font);font-size:11px}
textarea{height:120px;resize:vertical}
textarea:focus,input:focus,select:focus{outline:none;border-color:var(--blue)}
input[type=file]{width:100%;padding:10px;background:var(--bg);border:2px dashed var(--border);border-radius:8px;color:var(--dim);font-size:11px}
input[type=number]{width:60px;padding:4px 6px;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--text);font-family:var(--font);font-size:11px;text-align:center}
.cfg{display:flex;gap:12px;margin-top:12px;align-items:center;flex-wrap:wrap;font-size:11px;color:var(--dim)}
.chk{display:inline-flex;align-items:center;gap:4px;font-size:11px;color:var(--text);cursor:pointer}.chk input{accent-color:var(--green)}
.btn{padding:10px 26px;background:linear-gradient(135deg,var(--green),#00b86e);color:#000;border:none;border-radius:8px;font-family:var(--font);font-size:13px;font-weight:700;cursor:pointer;letter-spacing:1px}
.btn:disabled{opacity:.45;cursor:not-allowed}.btn.sm{padding:6px 14px;font-size:11px}
.btn.alt{background:var(--bg3);color:var(--text);border:1px solid var(--border)}.btn.ai{background:linear-gradient(135deg,var(--purple),#8a5cff);color:#fff}
.stats{display:flex;gap:8px;margin-bottom:14px}
.st{flex:1;background:var(--bg2);border:1px solid var(--border);border-radius:10px;padding:12px;text-align:center}
.st .v{font-family:var(--font);font-size:26px;font-weight:700}.st .l{font-size:9px;color:var(--dim);text-transform:uppercase;letter-spacing:1.5px}
.pbar{height:6px;background:var(--bg);border-radius:3px;overflow:hidden;margin:6px 0}
.pfill{height:100%;background:linear-gradient(90deg,var(--green),var(--blue));width:0;transition:width .3s}
.tw{max-height:62vh;overflow:auto}
table{width:100%;border-collapse:collapse}
th{background:var(--bg3);font-size:10px;color:var(--dim);text-transform:uppercase;letter-spacing:1px;padding:8px;text-align:left;font-family:var(--font);position:sticky;top:0;z-index:1}
td{padding:7px 8px;border-bottom:1px solid rgba(255,255,255,.04);font-size:11px;font-family:var(--font);vertical-align:top}
tr.r{cursor:pointer}tr.r:hover{background:rgba(0,200,255,.04)}
.own{font-weight:700;color:#fff}.dim{color:var(--dim)}
.pill{display:inline-block;padding:1px 8px;border-radius:10px;font-size:10px;font-weight:700}
.High{background:rgba(0,232,123,.15);color:var(--green)}.Medium{background:rgba(255,170,34,.15);color:var(--orange)}.Low{background:rgba(255,68,85,.15);color:var(--red)}
.YES{color:var(--green);font-weight:700}.NO{color:var(--red);font-weight:700}.UNVERIFIED{color:var(--orange);font-weight:700}
.det td{background:#0d0d14;padding:10px 14px}
.det .m{margin:2px 0;color:#bbb;white-space:pre-wrap;word-break:break-word}.det .ok{color:var(--green)}.det .bad{color:var(--red)}.det .no{color:var(--dim)}
.det h4{font-size:11px;color:var(--purple);margin:8px 0 4px}
.fb{padding:3px 10px;font-size:10px;background:var(--bg);border:1px solid var(--border);border-radius:20px;color:var(--dim);cursor:pointer;font-family:var(--font)}
.fb.on{background:var(--blue);color:#000;border-color:var(--blue)}
.clog{height:260px;overflow-y:auto;padding:10px;background:var(--bg);font-family:var(--font);font-size:10px;line-height:1.6;border-radius:8px}
.log-good{color:var(--green)}.log-warn{color:var(--orange)}.log-error{color:var(--red)}.log-info{color:#9a9aac}.log-dim{color:#55556a}
details summary{cursor:pointer;color:var(--purple);font-family:var(--font);font-size:13px}
.hint{font-size:10px;color:var(--dim);margin-top:6px;line-height:1.5}
.aiv{color:var(--purple)}
</style></head><body><div class="app">
<div class="header"><h1>⬡ ASSET OWNER FINDER</h1><div class="sub">RDAP · WHOIS · BGP · DNS/PTR · TLS · HTTP · DOMAIN REG · CORRELATED CONFIDENCE · OPTIONAL AI</div></div>

<div class="sec"><h2>📋 Assets</h2>
<div class="row">
 <div class="box"><label class="t">IPs / hosts / URLs (one per line)</label><textarea id="assets" placeholder="40.126.32.66&#10;appointments.example.com&#10;https://portal.example.com:8443"></textarea></div>
 <div class="box"><label class="t">Or upload (.txt / .csv / .xlsx - first column)</label><input type="file" id="file" accept=".txt,.csv,.xlsx">
  <label class="t" style="margin-top:12px">Client name(s) - optional, for the match verdict</label><input type="text" id="cnames" placeholder="Example Corp">
  <label class="t" style="margin-top:8px">Client domain(s) - optional</label><input type="text" id="cdomains" placeholder="example.com, example.org"></div>
</div>
<div class="cfg">Methods:
 <label class="chk"><input type="checkbox" class="mt" value="rdap" checked>RDAP</label>
 <label class="chk"><input type="checkbox" class="mt" value="whois" checked>WHOIS:43</label>
 <label class="chk"><input type="checkbox" class="mt" value="asn" checked>BGP/ASN</label>
 <label class="chk"><input type="checkbox" class="mt" value="dns" checked>DNS/CNAME</label>
 <label class="chk"><input type="checkbox" class="mt" value="ptr" checked>PTR</label>
 <label class="chk"><input type="checkbox" class="mt" value="tls" checked>TLS cert</label>
 <label class="chk"><input type="checkbox" class="mt" value="http" checked>HTTP</label>
 <label class="chk"><input type="checkbox" class="mt" value="domain" checked>Domain reg</label>
</div>
<div class="cfg">Threads <input type="number" id="w" value="8" min="1" max="32"> Timeout <input type="number" id="to" value="8" min="3" max="30">s
 <label class="chk" style="margin-left:10px"><input type="checkbox" id="useai">🤖 Send results to AI for a second opinion</label>
 <span style="margin-left:auto"></span><button class="btn" id="go" onclick="go()">▶ FIND OWNERS</button></div>
<div class="hint">Lookups go to the public registries (rdap.org → ARIN/RIPE/APNIC/LACNIC/AFRINIC, IANA/RIR WHOIS, Team Cymru) and connect to each target on 443 / HTTP. With AI enabled, the assets and the collected evidence are sent to the AI provider configured below.</div>
</div>

<div class="sec"><details id="aibox"><summary>🤖 AI Settings</summary>
<div class="row" style="margin-top:12px">
 <div class="box"><label class="t">Provider</label><select id="ai-provider" onchange="aiVis()">
  <option value="anthropic">Anthropic API</option><option value="claude_code">Claude Code CLI</option>
  <option value="codex">ChatGPT Codex CLI</option>
  <option value="copilot">GitHub Copilot CLI</option><option value="cursor">Cursor CLI</option><option value="custom">Custom CLI command</option></select></div>
 <div class="box"><label class="t">Timeout per request (s) / assets per request</label>
  <div style="display:flex;gap:8px"><input type="text" id="ai-timeout" value="240"><input type="text" id="ai-batch" value="8"></div></div>
</div>
<div id="ai-api" class="row" style="margin-top:10px">
 <div class="box"><label class="t">API key (blank = keep saved / use ANTHROPIC_API_KEY or ant auth login)</label><input type="password" id="ai-key" autocomplete="off" placeholder="sk-ant-..."></div>
 <div class="box"><label class="t">Model</label><input type="text" id="ai-model" value="claude-opus-5-5"></div>
</div>
<div id="ai-cli" style="margin-top:10px;display:none"><label class="t">CLI command - without {prompt} the prompt is sent on stdin (recommended); {output_file} = read the answer from a file</label><input type="text" id="ai-cmd"></div>
<div class="hint" id="ai-status"></div>
<div class="cfg"><button class="btn sm" onclick="saveAi()">💾 Save</button><button class="btn sm alt" onclick="testAi()">⚡ Test connection</button>
<span class="hint" style="margin:0">Saved locally in owner_finder_ai_config.json (contains the key - keep it private).</span></div>
</details></div>

<div class="stats">
 <div class="st"><div class="v" id="s-total" style="color:var(--blue)">—</div><div class="l">Assets</div></div>
 <div class="st"><div class="v" id="s-high" style="color:var(--green)">—</div><div class="l">High confidence</div></div>
 <div class="st"><div class="v" id="s-client" style="color:var(--purple)">—</div><div class="l">Client match</div></div>
 <div class="st"><div class="v" id="s-ai" style="color:var(--purple)">—</div><div class="l">AI verdicts</div></div>
 <div class="st"><div class="v" id="s-time" style="color:var(--orange)">—</div><div class="l">Seconds</div></div>
</div>

<div class="sec" id="res" style="display:none">
 <div style="display:flex;gap:8px;align-items:center;margin-bottom:8px">
  <h2 style="margin:0">📊 Ownership</h2>
  <span class="fb on" onclick="filt('all',this)">All</span><span class="fb" onclick="filt('YES',this)">Client</span>
  <span class="fb" onclick="filt('NO',this)">Not client</span><span class="fb" onclick="filt('Low',this)">Low confidence</span>
  <span style="margin-left:auto"></span>
  <button class="btn sm ai" id="ai-later" style="display:none" onclick="aiLater()">🤖 Analyze with AI</button>
  <button class="btn sm" id="dl-x" style="display:none" onclick="dl('xlsx')">⬇ Excel</button>
  <button class="btn sm alt" id="dl-j" style="display:none" onclick="dl('json')">⬇ JSON</button>
 </div>
 <div class="pbar"><div class="pfill" id="pf"></div></div>
 <div class="tw"><table><thead><tr><th>#</th><th>Asset</th><th>IP</th><th>Asset owner (likely)</th><th>Confidence</th><th>Client</th><th>Network owner</th><th>Hosting/CDN</th><th>Agreeing methods</th><th>AI verdict</th></tr></thead><tbody id="tb"></tbody></table></div>
 <div class="hint">Click a row for the full evidence. Confidence rises with the number of independent method families (registry · routing · dns · tls · http · domain) that name the same entity.</div>
</div>

<div class="sec"><h2>🖥 Console <button class="btn sm alt" style="float:right" onclick="document.getElementById('c').innerHTML=''">Clear</button></h2><div class="clog" id="c"><div class="log-dim">Ready.</div></div></div>
</div>
<script>
let J=null,R={},ORDER=[],F='all',OPEN={};
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function L(m,l='info'){const d=document.createElement('div');d.className='log-'+l;d.textContent='['+new Date().toLocaleTimeString()+'] '+m;$('c').appendChild(d);$('c').scrollTop=$('c').scrollHeight;}
function go(){
 const fd=new FormData();const t=$('assets').value.trim(),f=$('file').files[0];
 if(!t&&!f){L('Provide assets','error');return;}
 if(t)fd.append('assets',t);if(f)fd.append('file',f);
 fd.append('client_names',$('cnames').value);fd.append('client_domains',$('cdomains').value);
 fd.append('methods',[...document.querySelectorAll('.mt:checked')].map(x=>x.value).join(','));
 fd.append('workers',$('w').value);fd.append('timeout',$('to').value);if($('useai').checked)fd.append('ai','1');
 R={};ORDER=[];OPEN={};$('tb').innerHTML='';$('res').style.display='block';$('go').disabled=true;
 ['dl-x','dl-j','ai-later'].forEach(i=>$(i).style.display='none');$('pf').style.width='0';
 fetch('/api/scan',{method:'POST',body:fd}).then(r=>r.json()).then(d=>{
  if(d.error){L(d.error,'error');$('go').disabled=false;return;}
  J=d.job_id;$('s-total').textContent=d.count;L('Job '+J+': '+d.count+' assets');listen();
 }).catch(e=>{L('Failed: '+e,'error');$('go').disabled=false;});
}
function listen(){
 const es=new EventSource('/api/stream/'+J);
 es.onmessage=e=>{const m=JSON.parse(e.data);H(m);if(m.event==='end')es.close();};
 es.onerror=()=>{es.close();$('go').disabled=false;};
}
function H({event,data}){
 if(event==='log')L(data.msg,data.level);
 else if(event==='progress')$('pf').style.width=(data.total?100*data.done/data.total:0)+'%';
 else if(event==='result'){if(!R[data.asset])ORDER.push(data.asset);R[data.asset]=data;rend();}
 else if(event==='ai_result'){if(R[data.asset]){R[data.asset].ai=data.ai;rend();}}
 else if(event==='done'){$('s-high').textContent=data.high;$('s-client').textContent=data.client;$('s-ai').textContent=data.ai;
  $('s-time').textContent=data.elapsed;$('go').disabled=false;['dl-x','dl-j','ai-later'].forEach(i=>$(i).style.display='inline-block');}
}
function aiCell(a){if(!a)return '<span class="dim">—</span>';
 const b=a.belongs_to_client===true?' <span class="YES">client</span>':a.belongs_to_client===false?' <span class="NO">not client</span>':'';
 return '<span class="aiv">'+esc(a.owner)+'</span> <span class="dim">'+esc(a.confidence)+'%</span>'+b+(a.agrees_with_tool===false?' <span class="UNVERIFIED">≠ tool</span>':'');}
function rend(){
 let rows=ORDER.map(k=>R[k]);
 if(F==='YES'||F==='NO')rows=rows.filter(r=>r.match===F);else if(F==='Low')rows=rows.filter(r=>r.confidence_label==='Low');
 $('tb').innerHTML=rows.map((r,i)=>{
  const k=esc(r.asset);
  let h='<tr class="r" onclick="tog(\''+encodeURIComponent(r.asset)+'\')"><td class="dim">'+(i+1)+'</td><td>'+k+'</td><td class="dim">'+esc(r.ip)+'</td>'+
   '<td class="own">'+esc(r.owner)+'<div class="dim" style="font-weight:400">'+esc(r.owner_type)+(r.note?' · '+esc(r.note):'')+'</div></td>'+
   '<td><span class="pill '+r.confidence_label+'">'+r.confidence+'% '+r.confidence_label+'</span></td>'+
   '<td class="'+esc(r.match)+'">'+esc(r.match)+'</td><td>'+esc(r.network_owner)+'<div class="dim">'+esc(r.network_type)+'</div></td>'+
   '<td>'+esc(r.hosting)+'</td><td class="dim">'+esc((r.agreeing||[]).join(', '))+'</td><td>'+aiCell(r.ai)+'</td></tr>';
  if(OPEN[r.asset]){
   h+='<tr class="det"><td colspan="10"><h4>Evidence by method</h4>'+(r.methods||[]).map(m=>{
     const c=m.status==='ok'?'ok':m.status==='error'?'bad':'no';
     return '<div class="m"><span class="'+c+'">'+(m.status==='ok'?'✔':m.status==='error'?'✖':'·')+' '+esc(m.label)+'</span> ['+esc(m.family)+'] '+esc(m.summary)+'</div>';}).join('')+
    '<h4>Correlated entities (score = summed evidence weight)</h4>'+(r.clusters||[]).map(c=>
     '<div class="m"><b>'+esc(c.name)+'</b> — '+c.weight+' pts · families: '+esc(c.families.join(', '))+(c.provider?' · <span class="UNVERIFIED">provider: '+esc(c.provider)+'</span>':'')+(c.client?' · <span class="YES">client</span>':'')+
     '<div class="dim" style="margin-left:14px">'+c.evidence.map(esc).join('<br>')+'</div></div>').join('')+
    (r.alternatives&&r.alternatives.length?'<h4>Alternatives</h4><div class="m">'+esc(r.alternatives.join('; '))+'</div>':'')+
    (r.ai?'<h4>AI second opinion</h4><div class="m aiv">'+esc(r.ai.owner)+' ('+esc(r.ai.owner_type)+', '+esc(r.ai.confidence)+'%)</div><div class="m">'+esc(r.ai.reasoning)+'</div>'+(r.ai.next_step?'<div class="m dim">Next step: '+esc(r.ai.next_step)+'</div>':''):'')+
    '</td></tr>';}
  return h;}).join('');
}
function tog(k){k=decodeURIComponent(k);OPEN[k]=!OPEN[k];rend();}
function filt(f,b){F=f;document.querySelectorAll('.fb').forEach(x=>x.classList.remove('on'));b.classList.add('on');rend();}
function dl(k){if(J)location.href='/api/download/'+J+'/'+k;}
function aiLater(){if(!J)return;$('ai-later').style.display='none';
 fetch('/api/ai/analyze/'+J,{method:'POST'}).then(r=>r.json()).then(d=>{if(d.error){L(d.error,'error');return;}listen();});}
let AIC={};
function aiVis(){const p=$('ai-provider').value;$('ai-api').style.display=p==='anthropic'?'flex':'none';$('ai-cli').style.display=p==='anthropic'?'none':'block';
 if(p!=='anthropic')$('ai-cmd').value=AIC[p+'_cmd']||'';}
function loadAi(){fetch('/api/ai/config').then(r=>r.json()).then(c=>{AIC=c;$('ai-provider').value=c.provider;$('ai-model').value=c.anthropic_model;
 $('ai-timeout').value=c.timeout_seconds;$('ai-batch').value=c.batch_size;aiVis();
 $('ai-status').textContent=(c.anthropic_api_key_set?'An API key is saved (leave blank to keep it). ':'No API key saved - the SDK will use ANTHROPIC_API_KEY or an `ant auth login` profile. ')+
  (c.sdk_missing?'⚠ Anthropic SDK not installed: pip install anthropic (CLI providers work without it).':'');});}
function saveAi(silent){const p=$('ai-provider').value;const b={provider:p,anthropic_model:$('ai-model').value,timeout_seconds:+$('ai-timeout').value||240,batch_size:+$('ai-batch').value||8};
 if($('ai-key').value)b.anthropic_api_key=$('ai-key').value;if(p!=='anthropic')b[p+'_cmd']=$('ai-cmd').value;
 return fetch('/api/ai/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}).then(r=>r.json()).then(d=>{$('ai-key').value='';if(!silent)L(d.ok?'AI settings saved':'Save failed: '+d.error,d.ok?'good':'error');loadAi();});}
function testAi(){saveAi(true).then(()=>{L('Testing AI connection…');fetch('/api/ai/test',{method:'POST'}).then(r=>r.json()).then(d=>L(d.ok?'AI OK: '+d.reply:'AI test failed: '+d.error,d.ok?'good':'error'));});}
loadAi();
</script></body></html>"""

if __name__ == "__main__":
    import argparse, webbrowser
    ap = argparse.ArgumentParser(description="Asset Owner Finder")
    ap.add_argument("--port", type=int, default=5002)
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser on start")
    args = ap.parse_args()
    url = f"http://127.0.0.1:{args.port}"
    print("╔══════════════════════════════════════════════════════╗")
    print(f"║   ASSET OWNER FINDER v1.0  -  {url:<23}║")
    print("╚══════════════════════════════════════════════════════╝")
    if not HAS_CRYPTO: print("  ! pip install cryptography  (TLS certificate method)")
    if not args.no_browser and not os.environ.get("AOF_NO_BROWSER"):
        def _open():   # wait until the server actually answers, then open the default browser
            for _ in range(50):
                try:
                    with socket.create_connection(("127.0.0.1", args.port), timeout=0.3): break
                except OSError: time.sleep(0.2)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()
    app.run(host="127.0.0.1", port=args.port, debug=False, threaded=True)
