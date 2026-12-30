#!/usr/bin/env python3
"""Keep the TV Assistant catalog and official mirrors up to date.

Checks every configured upstream, downloads new APKs into a cache, validates
package / version / ABI / signature, uploads them to the store-mirror release,
then updates catalog.json, desktop_catalog.json and versions.json atomically.

Standard library only. APK inspection uses Android SDK build-tools (aapt2 and
apksigner); use --aapt2 / --apksigner or the corresponding environment vars.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import datetime as dt
import glob
import gzip
import hashlib
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = "INFINITY-WWW/tvhelper"
BRANCH = "main"
RELEASE_TAG = "store-mirror"
MIRROR_BASE = f"https://github.com/{REPO}/releases/download/{RELEASE_TAG}/"
UA = "Mozilla/5.0 TVAssistant-CatalogSync/1.0"
UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TOKEN = ""
OPENER = urllib.request.build_opener()


def log(*a):
    print(*a, flush=True)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


CATALOG_FILES = ("catalog.json", "desktop_catalog.json", "versions.json")


def _contents_api(path: str):
    return f"https://api.github.com/repos/{REPO}/contents/{path}"


def _contents_request(url: str, method: str = "GET", body=None):
    headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
               "User-Agent": "TVAssistant-CatalogSync/1.0"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read().decode("utf-8"))


def pull_catalogs(repo: Path):
    """Start each scheduled run from the cloud copy, never from a stale working tree."""
    if not TOKEN:
        raise RuntimeError("--publish/--pull needs GITHUB_TOKEN")
    repo.mkdir(parents=True, exist_ok=True)
    for fn in CATALOG_FILES:
        obj = _contents_request(_contents_api(fn) + "?ref=" + BRANCH)
        raw = base64.b64decode(obj["content"])
        read_json_from_bytes = json.loads(raw.decode("utf-8"))
        if not isinstance(read_json_from_bytes, dict):
            raise RuntimeError("cloud catalog is not a JSON object: " + fn)
        (repo / fn).write_bytes(raw)
        log(f"pulled cloud {fn} sha {obj.get('sha','')[:12]} ({len(raw)} bytes)")


def publish_catalogs(repo: Path):
    """Push only changed catalogs through the Contents API (works without git)."""
    for fn in CATALOG_FILES:
        raw = (repo / fn).read_bytes()
        cur = _contents_request(_contents_api(fn) + "?ref=" + BRANCH)
        old = base64.b64decode(cur.get("content", ""))
        if old == raw:
            log(f"cloud {fn} already current")
            continue
        body = {"message": "chore(catalog): auto-sync official latest versions",
                "content": base64.b64encode(raw).decode("ascii"), "sha": cur["sha"], "branch": BRANCH}
        out = _contents_request(_contents_api(fn), "PUT", body)
        log(f"published {fn}: commit {out.get('commit',{}).get('sha','')[:12]} ({len(raw)} bytes)")


def write_json(path: Path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def http_bytes(url: str, timeout=45, headers=None, retries=2):
    err = None
    for i in range(retries + 1):
        try:
            h = {"User-Agent": UA_BROWSER, "Accept": "*/*"}
            if headers:
                h.update(headers)
            req = urllib.request.Request(url, headers=h)
            with OPENER.open(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return raw
        except Exception as e:
            err = e
            if i < retries:
                time.sleep(1 + i)
    raise RuntimeError(f"GET {url}: {err}")


def http_text(url: str, timeout=45):
    return http_bytes(url, timeout=timeout).decode("utf-8", "replace")


def gh_json(path: str):
    sep = "&" if "?" in path else "?"
    url = path if path.startswith("http") else f"https://api.github.com{path}"
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    # API failures must not look like an empty upstream.
    raw = http_bytes(url + ("" if "api.github.com" in url and "?" in url else sep + "x=1") if False else url, timeout=45, headers=h, retries=2)
    return json.loads(raw.decode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def github_mirror_urls(url):
    # Direct GitHub release-assets often stalls here on large files; use responsive
    # mirrors first and keep direct as the last fallback.
    return ["https://gh-proxy.com/" + url, "https://gh-proxy.org/" + url,
            "https://ghproxy.net/" + url, url]


def probe_remote_size(url: str) -> int:
    """Ask for one byte and read Content-Range; works even when HEAD is stripped."""
    curl_exe = shutil.which("curl") or shutil.which("curl.exe")
    for u in github_mirror_urls(url) if url.startswith("https://github.com/") else [url]:
        try:
            cp = subprocess.run([curl_exe, "-sS", "-L", "--connect-timeout", "10", "--max-time", "25",
                                 "-r", "0-0", "-D", "-", "-o", os.devnull, "-A", UA_BROWSER, u],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
            m = re.search(r"(?im)^content-range:\s*bytes\s+\d+-\d+/(\d+)", cp.stdout.decode("latin1", "replace"))
            if m:
                return int(m.group(1))
        except Exception:
            pass
    return 0


def download_in_ranges(url: str, dest: Path, expected_sha: str, total: int) -> str:
    """Parallel HTTP ranges for large GitHub assets; every byte is length-checked."""
    curl_exe = shutil.which("curl") or shutil.which("curl.exe")
    if not curl_exe:
        raise RuntimeError("curl is required for large downloads")
    n = 8 if total >= 40 * 1024 * 1024 else 4
    chunk_size = (total + n - 1) // n
    parts = dest.parent / (dest.name + ".ranges")
    shutil.rmtree(parts, ignore_errors=True)
    parts.mkdir(parents=True, exist_ok=True)
    urls = github_mirror_urls(url) if url.startswith("https://github.com/") else [url]
    # A single stalled whole-file stream can still work well when split into small
    # ranges; try the official host first per range, then fall back to mirrors.
    if len(urls) > 1:
        urls = [url] + [u for u in urls if u != url]

    def fetch(idx):
        start = idx * chunk_size
        end = min(total - 1, (idx + 1) * chunk_size - 1)
        if start > end:
            return idx, True
        want = end - start + 1
        part = parts / f"{idx:02d}.part"
        for u in urls:
            try:
                cp = subprocess.run([curl_exe, "-fLsS", "-L", "-r", f"{start}-{end}",
                                     "--connect-timeout", "15", "--speed-time", "40", "--speed-limit", "1024",
                                     "--max-time", "900", "-A", UA_BROWSER, "-o", str(part), u],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=960)
                if cp.returncode == 0 and part.exists() and part.stat().st_size == want:
                    log(f"  range {idx + 1}/{n} ok ({want} bytes) via {u.split('/')[2]}")
                    return idx, True
            except Exception:
                pass
            try:
                part.unlink()
            except Exception:
                pass
        return idx, False

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
            results = list(pool.map(fetch, range(n)))
        if not all(ok for _, ok in results):
            raise RuntimeError("one or more ranges failed: " + str([i for i, ok in results if not ok]))
        joined = dest.with_suffix(dest.suffix + ".joined")
        with open(joined, "wb") as out:
            for idx in range(n):
                p = parts / f"{idx:02d}.part"
                if p.exists():
                    with open(p, "rb") as src:
                        shutil.copyfileobj(src, out, 1024 * 1024)
        size = joined.stat().st_size
        digest = sha256_file(joined)
        if size != total or (expected_sha and digest != expected_sha):
            joined.unlink(missing_ok=True)
            raise RuntimeError(f"range download verification failed: size {size}/{total}, sha {digest}")
        os.replace(joined, dest)
        log(f"  downloaded {dest.name} ({size} bytes, {n} ranges)")
        return digest
    finally:
        shutil.rmtree(parts, ignore_errors=True)


def download(url: str, dest: Path, expected_sha="", timeout=120, label="", expected_size=0) -> str:
    """Stream to disk, resume only a truncated .part is not attempted; verify digest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if expected_sha and dest.exists() and dest.stat().st_size > 0 and sha256_file(dest) == expected_sha:
        log(f"  cache hit {dest.name}")
        return expected_sha
    if dest.exists() and expected_sha and sha256_file(dest) != expected_sha:
        dest.unlink()
    if expected_sha and dest.exists():
        return expected_sha
    total_hint = int(expected_size or 0)
    if not total_hint and url.startswith("https://github.com/"):
        total_hint = probe_remote_size(url)
    if total_hint >= 8 * 1024 * 1024 and not (expected_sha and dest.exists()):
        digest = download_in_ranges(url, dest, expected_sha, total_hint)
        if not expected_sha or digest == expected_sha:
            return digest
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"sha256 mismatch after ranged download: {digest} != {expected_sha}")
    part = dest.with_suffix(dest.suffix + ".part")
    last = None
    urls = github_mirror_urls(url) if url.startswith("https://github.com/") else [url]
    curl_exe = shutil.which("curl") or shutil.which("curl.exe")
    if not curl_exe:
        raise RuntimeError("curl is required for large downloads")
    for attempt, try_url in enumerate(urls):
        try:
            if attempt:
                log(f"  try mirror {try_url.split('/')[2]}…")
            # curl uses the OS network stack and is much more reliable than urllib for large GitHub assets here.
            cp = subprocess.run([curl_exe, "-fLsS", "-L", "--connect-timeout", "15",
                                 "--speed-time", "25", "--speed-limit", "2048",
                                 "--retry", "1", "--retry-delay", "2", "--max-time", "900",
                                 "-A", UA_BROWSER, "-o", str(part), try_url],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=960)
            if cp.returncode != 0:
                raise RuntimeError(cp.stdout.decode("utf-8", "replace")[-300:])
            total = part.stat().st_size
            if total > 260 * 1024 * 1024:
                raise RuntimeError("file exceeds 260MB safety cap")
            digest = sha256_file(part)
            if expected_sha and digest != expected_sha:
                raise RuntimeError(f"sha256 mismatch: got {digest}, expected {expected_sha}")
            os.replace(part, dest)
            log(f"  downloaded {dest.name} ({total} bytes)")
            return digest
        except Exception as e:
            last = e
            try:
                part.unlink()
            except Exception:
                pass
            if attempt + 1 < len(urls):
                time.sleep(1)
    raise RuntimeError(f"download failed {url}: {last}")


def find_tool(name: str, explicit: str = "") -> str:
    env = os.environ.get("SYNC_" + name.upper().replace(".", "_"), "")
    candidates = [explicit, env, os.environ.get(name.upper(), "")]
    if name == "aapt2":
        candidates += [os.environ.get("AAPT2", "")]
    if name == "apksigner":
        candidates += [os.environ.get("APKSIGNER", "")]
    w = shutil.which(name)
    if w:
        candidates.append(w)
    sdk_root = os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME") or ""
    if sdk_root:
        for pat in (f"build-tools/*/{name}.exe", f"build-tools/*/{name}", f"build-tools/*/{name}.bat", f"build-tools/*/{name}.jar"):
            candidates += sorted(glob.glob(os.path.join(sdk_root, *pat.split("/"))), reverse=True)
    for c in candidates:
        if c and Path(c).is_file():
            return c
    raise RuntimeError(f"Android build tool not found: {name} (set SYNC_{name.upper()} or ANDROID_HOME)")


def run_tool(exe: str, args):
    if os.name == "nt" and exe.lower().endswith((".bat", ".cmd")):
        cmd = ["cmd", "/c", exe] + args
    else:
        cmd = [exe] + args
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)


def inspect_apk(path: Path, aapt2: str, apksigner: str):
    r = run_tool(aapt2, ["dump", "badging", str(path)])
    text = r.stdout.decode("utf-8", "replace")
    m = re.search(r"package:\s+name='([^']+)'\s+versionCode='([^']+)'\s+versionName='([^']*)'", text)
    if not m:
        raise RuntimeError("aapt2 could not read package/version")
    pkg, code_s, name = m.groups()
    try:
        code = int(code_s)
    except ValueError:
        raise RuntimeError("invalid versionCode: " + code_s)
    sd = re.search(r"(?:^|\n)sdkVersion:'(\d+)'", text)
    abi = re.findall(r"native-code:\s*(.+)", text)
    abi_list = re.findall(r"'([^']+)'", abi[-1]) if abi else []
    r2 = run_tool(apksigner, ["verify", "--print-certs", str(path)])
    cert_text = r2.stdout.decode("utf-8", "replace")
    c = re.search(r"Signer #1 certificate SHA-256 digest:\s*([0-9a-fA-F:]{64,95})", cert_text)
    if not c or "DOES NOT VERIFY" in cert_text:
        raise RuntimeError("apksigner verification failed: " + cert_text[:300].replace("\n", " | "))
    cert = c.group(1).replace(":", "").lower()
    return {"package": pkg, "versionCode": code, "versionName": name, "minSdk": int(sd.group(1)) if sd else 0,
            "nativeCode": abi_list, "signerSha256": cert}


def github_releases(repo: str):
    return gh_json(f"/repos/{repo}/releases?per_page=30")


def resolve_github(spec, rel_cache):
    repo = spec["repo"]
    if repo not in rel_cache:
        rel_cache[repo] = github_releases(repo)
    releases = rel_cache[repo]
    prefix = spec.get("tag_prefix")
    rr = [r for r in releases if isinstance(r, dict) and not r.get("draft") and (not prefix or (r.get("tag_name") or "").startswith(prefix))]
    if not rr:
        raise RuntimeError(f"{repo}: no matching release")
    rr.sort(key=lambda r: (r.get("published_at") or r.get("created_at") or "", r.get("tag_name") or ""), reverse=True)
    rel = rr[0]
    assets = [a for a in rel.get("assets", []) if re.search(spec["asset_regex"], a.get("name", ""))]
    if not assets:
        raise RuntimeError(f"{repo} {rel.get('tag_name')}: no asset matches {spec['asset_regex']}")
    assets.sort(key=lambda a: a.get("name", ""))
    a = assets[0]
    digest = (a.get("digest") or "")
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1].lower()
    elif digest:
        digest = ""
    return {"url": a["browser_download_url"], "digest": digest, "size": a.get("size", 0),
            "upstreamName": a["name"], "upstreamId": a.get("id"), "tag": rel.get("tag_name")}


def resolve_api(spec):
    j = json.loads(http_text(spec["api"]))
    items = j.get("items") or []
    if spec.get("item_id"):
        x = next((x for x in items if x.get("id") == spec["item_id"]), None)
    else:
        x = next((x for x in items if x.get("platform") == spec["platform"] and x.get("status") == "available" and ".apk" in (x.get("download_url") or "").lower()), None)
    if not x or not x.get("download_url"):
        raise RuntimeError(f"official API missing {spec.get('platform')}/{spec.get('item_id')}")
    return {"url": x["download_url"], "digest": "", "size": 0, "upstreamName": x.get("title", ""),
            "upstreamId": x.get("id"), "tag": str(j.get("revision", ""))}


def resolve_scrape(spec):
    raw = http_text(spec["page"])
    raw = raw.replace("\\/", "/")
    found = re.findall(spec["url_regex"], raw)
    found = list(dict.fromkeys(found))
    if not found:
        raise RuntimeError(f"official page contains no matching APK URL: {spec['page']}")
    found.sort(key=lambda u: tuple(int(x) for x in re.findall(r"\d+", u.split("/")[-1].split("?")[0])[:3]), reverse=True)
    return {"url": found[0], "digest": "", "size": 0, "upstreamName": found[0].rsplit("/", 1)[-1], "upstreamId": "", "tag": ""}


def resolve_source(kind, spec, rel_cache):
    if kind == "github":
        return resolve_github(spec, rel_cache)
    if kind == "official_api":
        return resolve_api(spec)
    if kind == "official_page":
        return resolve_scrape(spec)
    raise RuntimeError("unknown source kind " + kind)


# GitHub-backed store apps.  Regexes select exactly the universal / requested ABI build.
STORE_GITHUB = {
    "chaichai-emby": {"repo": "dh374374/ChaiChaiEmbyTV", "asset_regex": r"(?i).*-arm64-v8a\.apk$"},
    "cjzb": {"repo": "mycjzb/com.hd.zhibo", "asset_regex": r"(?i)^CJZB-v[0-9.]+-[0-9]+\.Apk$"},
    "aliiptv": {"repo": "mycjzb/com.hd.zhibo", "asset_regex": r"(?i)^ALIIPTV-ali-v[0-9.]+-[0-9]+\.Apk$"},
    "hongguotv": {"repo": "N3urda/hongguoTV", "asset_regex": r"(?i)^hongguotv-kotlin-.*-android5\.apk$"},
    "hgtv": {"repo": "pan8664716/HGTV", "asset_regex": r"(?i)^HGTV_[0-9.]+\.apk$"},
    "childhood-arcade": {"repo": "TT-csk/childhood-arcade", "asset_regex": r"(?i)release-arm64\.apk$"},
    "phonekb": {"repo": "linxun314/phonekb", "asset_regex": r"(?i).*\.apk$"},
    "mydouyin-tv": {"repo": "margbug01/MyDouyin", "tag_prefix": "mobile-v", "asset_regex": r"(?i)^mydouyin-tv-.*-arm64-v8a\.apk$"},
    "mydouyin-phone": {"repo": "margbug01/MyDouyin", "tag_prefix": "mobile-v", "asset_regex": r"(?i)^mydouyin-tv-.*-universal\.apk$"},
}
STORE_API = {
    "sojuai-tv": {"api": "https://www.souju.ai/v1/app-downloads", "item_id": "tv-android-apk-live"},
    "sojuai-phone": {"api": "https://www.souju.ai/v1/app-downloads", "item_id": "android0913"},
    "kanjuai-tv": {"api": "https://kanju.ai/v1/app-downloads", "item_id": "tv-android"},
    "kanjuai-phone": {"api": "https://kanju.ai/v1/app-downloads", "item_id": "Android0913"},
}
STORE_SCRAPE = {
    "railux": {"page": "https://railux.top/", "url_regex": r"https://download\.railux\.top/downloads/tv/railux-tv-v[0-9.]+-[0-9]+-[0-9a-f]+\.apk"},
    "entryway-tv": {"page": "https://entryway.top/", "url_regex": r"https://download\.entryway\.top/android-tv-v[0-9.]+/Entryway-tv-release-[0-9.]+-armeabi-v7a\.apk"},
    "capyplayer-tv": {"page": "https://capyplayer.feifeiduck.com/zh/download", "url_regex": r"https://app\.capyplayer\.feifeiduck\.com/tv/capyplayer-tv-[0-9.]+-[0-9]+\.apk"},
}
MANUAL_STORE = {
    "senplayer-tv": "官方仅 Telegram 通知频道 t.me/SenPlayerNews；无稳定公开版本接口，需人工核对",
}
DESKTOP_GITHUB = {
    "acplus-standard": {"repo": "alienwaregf/AC-Plus-TV", "asset_regex": r"^ACPlus-TV-Launcher\.apk$"},
    "gentv-standard": {"repo": "Elaine-Lynn/GenTV", "asset_regex": r"^gentv-tv-v[0-9.]+-code[0-9]+\.apk$"},
    "quiettv-standard": {"repo": "BeatsAD/quiet-tv", "asset_regex": r"^QuietTV_[0-9.]+-[0-9]+_Android5\.0AndAbove_Release\.apk$"},
    "quiettv-old": {"repo": "BeatsAD/quiet-tv", "asset_regex": r"^QuietTV_[0-9.]+-[0-9]+_Android4\.0-4\.4_Release\.apk$"},
}
DESKTOP_PINNED = {
    # The shared directory only exposes a generic filename; there is no official release API.
    "com-huanxi-tvhome": "https://tvdesktop-tools.app.workbuddy.host/desktop/____-v1.2.7_4bd8a47.apk?sharecode=AYDOJGBW5N",
}
DESC_OVERRIDE = {
    "appmgr-tv": "电视应用与文件管理，官方推荐公签版；支持应用提取、卸载、局域网传输",
}
# 官方明确更换包名时只允许这里列出的精确迁移；仍需通过旧版/新版签名一致性校验。
# 新包会与旧包并存，Android 不允许跨包名原地覆盖，固件也不会自动迁移旧版数据。
PACKAGE_CHANGES = {
    "childhood-arcade": {"from": "org.childhood.arcade", "to": "org.childhood.hall"},
}
# 官方签名与目录里人工定制版不同：不自动替换、不把任务标成失败，保留旧版等人工决定。
# railux 旧版是本地同步/会员定制版（自有签名）；官方 1.5.0 使用开发者另一把签名密钥，
# 自动替换既不能覆盖安装，也会改变会员/同步行为，因此由维护者单独评估迁移。
MANUAL_REVIEW = {
    "railux": "official upstream uses a different signing key than the curated local-sync build; keep current until manual migration",
}


def asset_name(prefix: str, ver: str) -> str:
    v = re.sub(r"[^0-9A-Za-z._-]+", "-", ver).strip("-._")
    return f"{prefix}-{v}.apk"


def release_info():
    rel = gh_json(f"/repos/{REPO}/releases/tags/{RELEASE_TAG}")
    return rel, {a["name"]: a for a in rel.get("assets", [])}


def upload_asset(rel, path: Path, name: str, existing: dict):
    a = existing.get(name)
    digest = sha256_file(path)
    if a and a.get("size") == path.stat().st_size and digest == ((a.get("digest") or "").replace("sha256:", "")):
        log(f"  asset already present: {name}")
        return a["browser_download_url"]
    if a:
        raise RuntimeError(f"asset {name} exists with different content/size; refusing silent replace")
    import http.client
    log(f"  uploading {name} ({path.stat().st_size} bytes)…")
    conn = http.client.HTTPSConnection("uploads.github.com", timeout=300)
    path_q = f"/repos/{REPO}/releases/{rel['id']}/assets?name={urllib.parse.quote(name)}"
    conn.putrequest("POST", path_q)
    conn.putheader("Authorization", f"Bearer {TOKEN}")
    conn.putheader("Accept", "application/vnd.github+json")
    conn.putheader("Content-Type", "application/vnd.android.package-archive")
    conn.putheader("Content-Length", str(path.stat().st_size))
    conn.putheader("User-Agent", "TVAssistant-CatalogSync")
    conn.endheaders()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            conn.send(b)
    r = conn.getresponse()
    body = r.read()
    conn.close()
    if r.status not in (200, 201):
        raise RuntimeError(f"upload {name} failed HTTP {r.status}: {body[:300]!r}")
    j = json.loads(body)
    existing[name] = j
    log(f"  uploaded {name}: asset {j.get('id')}, digest {j.get('digest')}")
    return j["browser_download_url"]


# ---- App Manager's official Lanzou share (password protected, JS challenge) ----
LANZOU_POS = [0xf,0x23,0x1d,0x18,0x21,0x10,0x1,0x26,0xa,0x9,0x13,0x1f,0x28,0x1b,0x16,0x17,0x19,0xd,0x6,0xb,0x27,0x12,0x14,0x8,0xe,0x15,0x20,0x1a,0x2,0x1e,0x7,0x4,0x11,0x5,0x3,0x1c,0x22,0x25,0xc,0x24]
LANZOU_KEY = "3000176000856006061501533003690027800375"


def lanzou_solve(arg1):
    q = [""] * len(LANZOU_POS)
    for x, ch in enumerate(arg1):
        for z, pos in enumerate(LANZOU_POS):
            if pos == x + 1:
                q[z] = ch
    u = "".join(q)
    return "".join(f"{int(u[i:i+2],16) ^ int(LANZOU_KEY[i:i+2],16):02x}" for i in range(0, min(len(u), len(LANZOU_KEY)), 2))


class LanzouClient:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def get(self, url, data=None, headers=None, timeout=45):
        h = {"User-Agent": UA_BROWSER, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9"}
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, data=data, headers=h)
        with self.opener.open(req, timeout=timeout) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return r.geturl(), r.headers, raw

    def solved(self, url):
        final, h, raw = self.get(url)
        s = raw.decode("utf-8", "replace")
        m = re.search(r"var arg1='([0-9A-Fa-f]+)'", s)
        if m:
            v = lanzou_solve(m.group(1))
            self.opener.addheaders = [('Cookie', f'acw_sc__v2={v}')]
            final, h, raw = self.get(url, headers={"Cookie": f"acw_sc__v2={v}"})
            s = raw.decode("utf-8", "replace")
        return final, raw, s


def lanzou_resolve_download(dest: Path):
    c = LanzouClient()
    final, raw, s = c.solved("https://wwo.lanzouj.com/b048jxb9a")
    def var(text, name):
        m = re.search(r"\b" + re.escape(name) + r"\s*=\s*['\"]([^'\"]+)['\"]", text)
        return m.group(1) if m else ""
    def readvar(key):
        m = re.search(r"'" + key + r"'\s*:\s*(\w+)", s)
        return var(s, m.group(1)) if m else ""
    pm = re.search(r"'puid'\s*:\s*'([^']+)'", s)
    if not pm:
        raise RuntimeError("Lanzou folder page/challenge failed")
    form = {"lx":"2","fid":"8425050","uid":"3122845","puid":pm.group(1),"pg":"1","rep":"0","t":readvar("t"),"k":readvar("k"),"up":"1","ls":"1","pwd":"6666"}
    fin, h, b = c.get("https://apifile2.woozooo.com/ajaxfolder.php?file=8425050", urllib.parse.urlencode(form).encode(), {"Referer": final, "Origin": "https://www.lanzoum.com", "X-Requested-With": "XMLHttpRequest"})
    j = json.loads(b)
    if j.get("zt") != 1:
        raise RuntimeError("Lanzou folder API failed: " + str(j)[:200])
    target = "公签版.apk"
    x = next((x for x in j.get("text", []) if x.get("name_all") == target), None)
    if not x:
        raise RuntimeError("Lanzou folder no longer contains " + target)
    tag = ""
    for y in j.get("text", []):
        m = re.match(r"v([0-9.]+)_更新内容\.txt$", y.get("name_all", ""))
        if m:
            tag = m.group(1)
    fin, raw, s2 = c.solved("https://www.lanzoum.com/" + x["id"])
    m = re.search(r'<iframe[^>]+src="([^"]+)"', s2)
    if not m:
        raise RuntimeError("Lanzou file iframe missing")
    ifr = "https://www.lanzoum.com" + m.group(1)
    fin4, h4, b4 = c.get(ifr, headers={"Referer": fin})
    s4 = b4.decode("utf-8", "replace")
    fid = re.search(r"ajaxfiles\.php\?file=(\d+)", s4)
    sign = re.search(r"var wp_sign = '([^']+)'", s4)
    ad = re.search(r"var ajaxdata = '([^']+)'", s4)
    if not (fid and sign and ad):
        raise RuntimeError("Lanzou iframe variables missing")
    data = urllib.parse.urlencode({"action":"downprocess","websignkey":ad.group(1),"signs":ad.group(1),"sign":sign.group(1),"websign":"2","kd":"1","ves":"1"}).encode()
    fin5, h5, b5 = c.get("https://www.lanzoum.com/ajaxfiles.php?file=" + fid.group(1), data, {"Referer": ifr, "Origin": "https://www.lanzoum.com", "X-Requested-With": "XMLHttpRequest"})
    jj = json.loads(b5)
    if jj.get("zt") != 1:
        raise RuntimeError("Lanzou download ticket failed: " + str(jj)[:200])
    dl = jj["dom"].rstrip("/") + "/file/" + jj["url"]
    fin6, h6, raw = c.get(dl, headers={"Referer": "https://www.lanzoum.com/", "Accept": "*/*"}, timeout=180)
    if not raw.startswith(b"PK\x03\x04"):
        raise RuntimeError("Lanzou response is not an APK")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)
    return {"local": dest, "url": dl, "digest": hashlib.sha256(raw).hexdigest(), "size": len(raw),
            "upstreamName": target, "upstreamId": x["id"], "tag": tag}


def numeric_version(v: str):
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def main():
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-dir", required=True, type=Path)
    ap.add_argument("--cache-dir", required=True, type=Path)
    ap.add_argument("--apply", action="store_true", help="upload changed APKs and write catalog files")
    ap.add_argument("--aapt2", default="")
    ap.add_argument("--apksigner", default="")
    ap.add_argument("--only", default="", help="optional comma-separated item ids for debugging")
    ap.add_argument("--skip-launchers", action="store_true")
    ap.add_argument("--pull", action="store_true", help="fetch the three cloud catalogs before checking")
    ap.add_argument("--publish", action="store_true", help="push changed catalogs to GitHub main after a successful run")
    args = ap.parse_args()
    TOKEN = os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GH_TOKEN", "")
    if args.apply and not TOKEN:
        raise SystemExit("--apply requires GITHUB_TOKEN/GH_TOKEN")
    repo = args.repo_dir
    cache = args.cache_dir
    cache.mkdir(parents=True, exist_ok=True)
    if args.pull or args.publish:
        pull_catalogs(repo)
    aapt2 = find_tool("aapt2", args.aapt2)
    apksigner = find_tool("apksigner", args.apksigner)
    log("tools:", aapt2, apksigner)
    catalog = read_json(repo / "catalog.json")
    desktop = read_json(repo / "desktop_catalog.json")
    versions = read_json(repo / "versions.json")
    old_store = {x["id"]: x for x in catalog.get("apps", [])}
    old_desktop = {x["id"]: x for x in desktop.get("launchers", [])}
    rel, existing_assets = release_info() if args.apply else ({}, {})
    rel_cache = {}
    status = {"checkedAt": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"), "items": [], "errors": []}
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    changed_store = []
    changed_desktop = []
    old_cert_cache = {}

    def allowed(i):
        return not only or i in only

    def old_store_cert(old):
        """The old published APK is the trust anchor for an in-place store update."""
        i = old["id"]
        if i in old_cert_cache:
            return old_cert_cache[i]
        p = cache / "old" / f"{i}-{old.get('sha256','old')[:12]}.apk"
        sha = old.get("sha256", "")
        digest = download(old["tvApkUrl"], p, sha, label="old " + i)
        inf = inspect_apk(p, aapt2, apksigner)
        if old.get("pkg") and inf["package"] != old["pkg"]:
            raise RuntimeError(f"old {i}: package {inf['package']} != catalog {old['pkg']}")
        old_cert_cache[i] = inf
        return inf

    # ---------- store apps ----------
    for i, old in old_store.items():
        if not allowed(i):
            continue
        kind = None
        spec = None
        if i in STORE_GITHUB:
            kind, spec = "github", STORE_GITHUB[i]
        elif i in STORE_API:
            kind, spec = "official_api", STORE_API[i]
        elif i in STORE_SCRAPE:
            kind, spec = "official_page", STORE_SCRAPE[i]
        elif i == "appmgr-tv":
            kind, spec = "lanzou", {}
        elif i in MANUAL_STORE:
            status["items"].append({"type":"store","id":i,"current":old.get("version"),"status":"manual","note":MANUAL_STORE[i]})
            log(f"[manual] {i}: {MANUAL_STORE[i]}")
            continue
        else:
            msg = f"store {i}: no upstream source configured"
            status["errors"].append(msg); status["items"].append({"type":"store","id":i,"status":"error","error":msg}); continue
        try:
            log(f"[store] {i} …")
            if kind == "lanzou":
                # The small version note is free to read; skip the 18 MB APK download when current.
                # If there is any doubt, fall through to the full download + APK validation.
                seed_tag_guess = None
                existing_own = old.get("tvApkUrl", "").startswith(MIRROR_BASE)
                # Resolve and download together only when needed; a cached validated copy is reused.
                cand = None
                validated_cache = cache / "validated-lanzou.json"
                vinfo = read_json(validated_cache) if validated_cache.exists() else {}
                # Always fetch the full upstream once per run; its ordinary/public-sign APK is ~18 MB.
                dest = cache / "new" / f"appmgr-{int(time.time())}.apk"
                cand = lanzou_resolve_download(dest)
                info = inspect_apk(dest, aapt2, apksigner)
                log(f"  metadata: pkg={info['package']} code={info['versionCode']} ver={info['versionName']} abi={info['nativeCode']}")
                info["path"] = dest
                digest = cand["digest"]
            elif kind == "github" and old.get("tvApkUrl", "").startswith(MIRROR_BASE) and old.get("sha256"):
                cand = resolve_github(spec, rel_cache)
                if cand["digest"] and cand["digest"] == old["sha256"]:
                    a = existing_assets.get(old["tvApkUrl"].rsplit("/", 1)[-1], {})
                    if not args.apply or (a.get("size") == old.get("size") and cand["digest"] == old["sha256"]):
                        log(f"  current at {old['version']} ({old['versionCode']})")
                        status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":old.get("version"),"status":"current"})
                        continue
                info, info_path, digest = None, None, None
            else:
                cand = resolve_source(kind, spec, rel_cache)

            if kind != "lanzou":
                # Fast path for API/scrape that did not change since last verification.
                if (kind == "official_api" and old.get("upstreamRevision") == cand.get("tag") and old.get("sha256")
                        and old.get("tvApkUrl", "").startswith(MIRROR_BASE)):
                    log(f"  current at {old['version']} (upstream revision unchanged)")
                    status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":old.get("version"),"status":"current"})
                    continue
                if (kind == "official_page" and old.get("upstreamUrl") == cand.get("url") and old.get("sha256")
                        and old.get("tvApkUrl", "").startswith(MIRROR_BASE)):
                    log(f"  current at {old['version']} (upstream URL unchanged)")
                    status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":old.get("version"),"status":"current"})
                    continue
                expected = cand.get("digest") or ""
                if old.get("sha256") and expected and expected != old["sha256"] and old.get("tvApkUrl", "").startswith(MIRROR_BASE):
                    log("  upstream digest changed; will download new build")
                if old.get("sha256") and expected and expected == old["sha256"]:
                    mirrored = old.get("tvApkUrl", "").startswith(MIRROR_BASE)
                    asset = existing_assets.get(old.get("tvApkUrl", "").rsplit("/", 1)[-1], {})
                    if not mirrored or not args.apply or asset.get("size") == old.get("size"):
                        # 上游的不可变资产摘要没变，就不必每轮重复下载几十/上百 MB。
                        log(f"  current at {old['version']} (upstream digest unchanged)")
                        status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":old.get("version"),"status":"current"})
                        continue
                # Cache path keyed by upstream SHA when provided, else per item.
                if expected:
                    dest = cache / "new" / f"{i}-{expected[:16]}.apk"
                else:
                    dest = cache / "new" / f"{i}-live.apk"
                    if dest.exists():
                        dest.unlink()
                digest = download(cand["url"], dest, expected, label=f"new {i}", expected_size=cand.get("size", 0))
                info = inspect_apk(dest, aapt2, apksigner)
                log(f"  metadata: pkg={info['package']} code={info['versionCode']} ver={info['versionName']} abi={info['nativeCode']}")
                same = bool(old.get("sha256") == digest and old.get("tvApkUrl", "").startswith(MIRROR_BASE))
                if kind == "github" and same:
                    status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":old.get("version"),"status":"current"})
                    continue
            package_change = PACKAGE_CHANGES.get(i)
            if info["package"] != old["pkg"]:
                if not (package_change and package_change["from"] == old["pkg"]
                        and package_change["to"] == info["package"]):
                    raise RuntimeError(f"package mismatch: got {info['package']}, expected {old['pkg']}")
                log(f"  approved official package migration: {old['pkg']} -> {info['package']}")
            if info["versionCode"] < int(old.get("versionCode", 0)):
                raise RuntimeError(f"versionCode went backwards: {info['versionCode']} < {old.get('versionCode')}")
            if info["versionCode"] == int(old.get("versionCode", 0)):
                # Same build bytes are safe to re-mirror; metadata (upstream URL/revision) may also be refreshed.
                if old.get("sha256") and digest == old.get("sha256"):
                    new = dict(old)
                    if kind == "official_api":
                        new["upstreamRevision"] = cand.get("tag", "")
                    elif kind == "official_page":
                        new["upstreamUrl"] = cand.get("url", "")
                    elif kind == "github":
                        new["upstreamTag"] = cand.get("tag", "")
                        new["upstreamAssetId"] = cand.get("upstreamId")
                    if old.get("tvApkUrl", "").startswith(MIRROR_BASE) and existing_assets.get(old["tvApkUrl"].rsplit("/", 1)[-1]) or not args.apply:
                        if new != old:
                            old_store[i] = new
                            changed_store.append(i)
                        log(f"  current at {old['version']}")
                        status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":old.get("version"),"status":"current"})
                        continue
                else:
                    raise RuntimeError(f"same versionCode {info['versionCode']} but content differs; manual review required")
            # For a first migration, compare the signer with the old published APK.
            if old.get("signerSha256"):
                if info["signerSha256"] != old["signerSha256"]:
                    if i in MANUAL_REVIEW:
                        log(f"  manual review: {MANUAL_REVIEW[i]}")
                        status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":info["versionName"],"status":"manual","note":MANUAL_REVIEW[i]})
                        continue
                    raise RuntimeError("signer changed from catalog signerSha256")
            else:
                old_info = old_store_cert(old)
                if info["signerSha256"] != old_info["signerSha256"]:
                    if i in MANUAL_REVIEW:
                        log(f"  manual review: {MANUAL_REVIEW[i]}")
                        status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":info["versionName"],"status":"manual","note":MANUAL_REVIEW[i]})
                        continue
                    raise RuntimeError(f"signer changed: old {old_info['signerSha256']} new {info['signerSha256']}")
            name = asset_name(i, info["versionName"])
            final_url = MIRROR_BASE + name
            if args.apply:
                final_url = upload_asset(rel, dest, name, existing_assets)
            new = dict(old)
            new.update({"version": info["versionName"], "versionCode": info["versionCode"], "sha256": digest,
                        "size": dest.stat().st_size, "tvApkUrl": final_url, "signerSha256": info["signerSha256"]})
            if package_change and info["package"] == package_change["to"]:
                new["pkg"] = info["package"]
            if i in DESC_OVERRIDE:
                new["desc"] = DESC_OVERRIDE[i]
            if i == "mydouyin-tv":
                basev = re.sub(r"-.*$", "", info["versionName"])
                new["desc"] = re.sub(r"官方 [0-9.]+ 电视版", f"官方 {basev} 电视版", old.get("desc", new["desc"]))
            if kind == "official_api":
                new["upstreamRevision"] = cand.get("tag", "")
            elif kind == "official_page":
                new["upstreamUrl"] = cand.get("url", "")
            elif kind == "github":
                new["upstreamTag"] = cand.get("tag", "")
                new["upstreamAssetId"] = cand.get("upstreamId")
            elif kind == "lanzou":
                new["upstreamName"] = "官方公签版.apk"
                new["upstreamVersionHint"] = cand.get("tag", "")
            if info.get("nativeCode"):
                new["nativeCode"] = info["nativeCode"]
            old_store[i] = new
            changed_store.append(i)
            status["items"].append({"type":"store","id":i,"from":old.get("version"),"latest":info["versionName"],"versionCode":info["versionCode"],"status":"updated" if args.apply else "would-update","apk":name})
        except Exception as e:
            msg = f"store {i}: {type(e).__name__}: {e}"
            log("  ERROR:", msg)
            status["errors"].append(msg)
            status["items"].append({"type":"store","id":i,"status":"error","error":str(e)})

    # ---------- cloud desktop launchers ----------
    for i, old in old_desktop.items():
        if not allowed(i):
            continue
        try:
            log(f"[desktop] {i} …")
            if i in DESKTOP_PINNED:
                cand = {"url": DESKTOP_PINNED[i], "digest": "", "size": 0, "upstreamName": "", "upstreamId": "", "tag": ""}
                kind = "pinned"
            elif i in DESKTOP_GITHUB:
                kind = "github"; spec = DESKTOP_GITHUB[i]
                cand = resolve_github(spec, rel_cache)
                if cand["digest"] and cand["digest"] == old.get("sha256") and old.get("url", "").startswith(MIRROR_BASE):
                    a = existing_assets.get(old["url"].rsplit("/", 1)[-1], {})
                    if not args.apply or a.get("size") == old.get("size"):
                        log(f"  current at {old.get('ver')}")
                        status["items"].append({"type":"desktop","id":i,"from":old.get("ver"),"latest":old.get("ver"),"status":"current"})
                        continue
            else:
                raise RuntimeError("no desktop source configured")
            if kind == "pinned" and old.get("sha256") and old.get("url", "").startswith(MIRROR_BASE) and old.get("sha256") == old.get("upstreamDigest"):
                # Already mirrored and the upstream file has no machine-readable update index.
                status["items"].append({"type":"desktop","id":i,"from":old.get("ver"),"latest":old.get("ver"),"status":"manual","note":"第三方静态镜像，无版本接口；当前文件已镜像"})
                continue
            if kind == "github":
                expected = cand.get("digest") or ""
                dest = cache / "new" / f"desktop-{i}-{expected[:16] if expected else int(time.time())}.apk"
            else:
                expected = ""
                dest = cache / "new" / f"desktop-{i}-pinned.apk"
            digest = download(cand["url"], dest, expected, expected_size=cand.get("size", 0))
            info = inspect_apk(dest, aapt2, apksigner)
            log(f"  metadata: pkg={info['package']} code={info['versionCode']} ver={info['versionName']} abi={info['nativeCode']} sdk={info['minSdk']}")
            if info["package"] != old["pkg"]:
                raise RuntimeError(f"package mismatch: got {info['package']}, expected {old['pkg']}")
            if numeric_version(info["versionName"]) < numeric_version(old.get("ver", "")):
                raise RuntimeError(f"version went backwards: {info['versionName']} < {old.get('ver')}")
            if old.get("sha256") and digest != old.get("sha256") and numeric_version(info["versionName"]) == numeric_version(old["ver"]):
                raise RuntimeError("same version but upstream bytes changed; manual review required")
            # Preserve old minSdk when it is intentionally older than the APK's declared floor? Both must be compatible.
            if old.get("minSdk") and info["minSdk"] and int(old["minSdk"]) < info["minSdk"]:
                raise RuntimeError(f"minSdk increased from {old['minSdk']} to {info['minSdk']}; catalog description must be reviewed")
            name = asset_name("desktop-" + i, info["versionName"])
            final_url = MIRROR_BASE + name
            if args.apply:
                final_url = upload_asset(rel, dest, name, existing_assets)
            new = dict(old)
            new.update({"ver": info["versionName"], "versionCode": info["versionCode"], "pkg": info["package"],
                        "minSdk": str(old.get("minSdk") or info["minSdk"]), "url": final_url,
                        "sha256": digest, "size": dest.stat().st_size, "signerSha256": info["signerSha256"],
                        "source": "官方发布镜像（自动校验）" if kind == "github" else "官方分享镜像（人工核对，自动校验）"})
            if kind == "pinned":
                new["upstreamDigest"] = digest
                new["upstreamUrl"] = cand["url"]
            else:
                new["upstreamTag"] = cand.get("tag", "")
            old_desktop[i] = new
            changed_desktop.append(i)
            status["items"].append({"type":"desktop","id":i,"from":old.get("ver"),"latest":info["versionName"],"versionCode":info["versionCode"],"status":"updated" if args.apply else "would-update","apk":name})
        except Exception as e:
            msg = f"desktop {i}: {type(e).__name__}: {e}"
            log("  ERROR:", msg)
            status["errors"].append(msg)
            status["items"].append({"type":"desktop","id":i,"status":"error","error":str(e)})

    # ---------- RemoteVersions data (used by the button upgrade logic) ----------
    launchers_out = dict(versions.get("launchers", {}))
    if not args.skip_launchers and not only:
        try:
            log("[versions] probing latest Aerial/Halo versionNames from official APKs…")
            # Official launcher releases are already checked/used by the app's fixed entry.
            gprobe = {
                "aerial": ("pengchujin/aerial-tv", {"standard": r"^aerial-standard\.apk$", "guard": r"^aerial-guard\.apk$", "lite": r"^aerial-lite\.apk$"}),
                "halo": ("Null9797/halo-tv", {"standard": r"^HaloTV-[0-9.]+-standard\.apk$", "guard": r"^HaloTV-[0-9.]+-guard\.apk$", "lite": r"^HaloTV-[0-9.]+-lite\.apk$"}),
            }
            for fam, (repo_l, pats) in gprobe.items():
                vals = {}
                for var, pat in pats.items():
                    cand = resolve_github({"repo": repo_l, "asset_regex": pat}, rel_cache)
                    dest = cache / "launchers" / f"{fam}-{var}-{cand['digest'][:12] if cand['digest'] else 'latest'}.apk"
                    digest = download(cand["url"], dest, cand.get("digest") or "", expected_size=cand.get("size", 0))
                    inf = inspect_apk(dest, aapt2, apksigner)
                    m = re.match(r"\d+(?:\.\d+)*", inf["versionName"])
                    if not m:
                        raise RuntimeError(f"unexpected launcher versionName {inf['versionName']!r}")
                    vals[var] = m.group(0)
                    log(f"  {fam}/{var}: {inf['versionName']} (code {inf['versionCode']}, signer {inf['signerSha256'][:12]}…)")
                launchers_out[fam] = vals
        except Exception as e:
            msg = f"launchers probe: {type(e).__name__}: {e}"
            log("  ERROR:", msg)
            status["errors"].append(msg)

    store_out = list(old_store.values())
    desktop_out = list(old_desktop.values())
    # Map package -> latest version. For shared packages (MyDouyin TV/phone), the TV row is used by RemoteVersions.
    appver = {}
    for e in store_out:
        if e.get("target") == "phone":
            appver.setdefault(e["pkg"], e["version"])
        else:
            appver[e["pkg"]] = e["version"]
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    if changed_store or changed_desktop or (not args.skip_launchers and args.apply and not only):
        updated = dict(catalog)
        updated["apps"] = store_out
        if args.apply:
            updated["v"] = int(catalog.get("v", 1)) + 1
            updated["updated"] = now.date().isoformat()
            updated["checkedAt"] = now.isoformat().replace("+00:00", "Z")
        desktop_new = dict(desktop)
        desktop_new["launchers"] = desktop_out
        if args.apply:
            desktop_new["updated"] = now.date().isoformat()
            desktop_new["checkedAt"] = now.isoformat().replace("+00:00", "Z")
        versions_new = dict(versions)
        versions_new["apps"] = appver
        versions_new["launchers"] = launchers_out
        if args.apply:
            versions_new["updatedAt"] = now.isoformat().replace("+00:00", "Z")
            versions_new["note"] = "桌面与应用的最新版本清单（由官方源/官方APK自动核对；App 用它判断可升级，修改后最多6小时生效）。"
        if args.apply:
            write_json(repo / "catalog.json", updated)
            write_json(repo / "desktop_catalog.json", desktop_new)
            write_json(repo / "versions.json", versions_new)
            log("wrote catalog.json, desktop_catalog.json, versions.json")
        # Always produce a human-readable check summary in cache.
        (cache / "sync-status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    (cache / "sync-status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    (cache / "sync-status.md").write_text(
        "# 目录同步结果\n\n检查时间：" + status["checkedAt"] + "\n\n"
        + ("成功" if not status["errors"] else "有错误，详见下方") + "\n\n"
        + "\n".join(f"- {x.get('type')}/{x.get('id')}: {x.get('status')} {x.get('from','')} → {x.get('latest','')} {x.get('note','')}" for x in status["items"])
        + ("\n\n## 错误\n\n" + "\n".join("- " + e for e in status["errors"]) if status["errors"] else "") + "\n",
        encoding="utf-8",
    )
    log(f"done: changed store={changed_store}, desktop={changed_desktop}, errors={len(status['errors'])}")
    if status["errors"]:
        log("PARTIAL/FAILED; see sync-status.json")
        return 2
    if args.publish:
        publish_catalogs(repo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
