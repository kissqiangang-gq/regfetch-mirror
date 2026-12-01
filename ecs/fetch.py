#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GxVera 境外抓取器 — 服务器侧直连版（Python3 标准库，无第三方依赖）

与 fetch.mjs 同一套规则、同一份输出结构，可在阿里云 ECS 上直接跑：
  * 能直连的源（EMA / MFDS / PMDA / WHO / PIC-S / TGA / Health Canada）走本地出网
  * 明确不通的源（ICH 等）用 --proxy 指定境外出口；没有出口就先跳过，不污染结果

输出与 fetch.mjs 完全一致：out/latest.json、out/history/<ts>.json、out/text/<sid>/<pid>.txt、out/last-run.txt
摘要是"摘录式"（extractive-first-paragraph），不是官方摘要，字段里如实标注。

用法：
  python3 fetch.py                        # 全部源，直连
  python3 fetch.py --only ema,mfds        # 只抓指定源
  python3 fetch.py --proxy http://127.0.0.1:7890
  python3 fetch.py --skip ich             # 已知不通的源跳过（结果里标 skipped）
退出码：0 至少一页成功 / 1 全部失败
"""
import argparse
import base64
import gzip
import io
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from html import unescape

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
ENT = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": " ",
       "ndash": "–", "mdash": "—", "rsquo": "’", "lsquo": "‘", "rdquo": "”",
       "ldquo": "“", "hellip": "…", "copy": "©", "reg": "®", "trade": "™"}


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def decode_entities(s):
    s = re.sub(r"&#x([0-9a-fA-F]+);", lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), s)
    s = re.sub(r"&([a-zA-Z][a-zA-Z0-9]*);",
               lambda m: ENT.get(m.group(1).lower(), m.group(0)), s)
    return unescape(s)


def html_to_text(html):
    body = re.sub(r"<!--[\s\S]*?-->", " ", html)
    body = re.sub(r"<(script|style|noscript|svg|template|iframe)\b[\s\S]*?</\1>", " ", body, flags=re.I)
    body = re.sub(r"<br\s*/?>", "\n", body, flags=re.I)
    body = re.sub(r"</(p|div|h1|h2|h3|h4|h5|h6|li|tr|section|article|main|header|footer|td)>", "\n", body, flags=re.I)
    body = re.sub(r"<li\b[^>]*>", "\n• ", body, flags=re.I)
    body = re.sub(r"<[^>]+>", " ", body)
    body = decode_entities(body)
    lines = []
    for l in body.split("\n"):
        l = re.sub(r"[ \t\u00a0\u200b]+", " ", l).strip()
        if l:
            lines.append(l)
    return "\n".join(lines)


def main_slice(html):
    for pat in (r"<main\b[^>]*>([\s\S]*?)</main>",
                r"<article\b[^>]*>([\s\S]*?)</article>",
                r"<div[^>]+id=[\"'](?:content|main-content|main|wrapper)[\"'][^>]*>([\s\S]*?)</div>",
                r"<body\b[^>]*>([\s\S]*?)</body>"):
        m = re.search(pat, html, flags=re.I)
        if m and len(m.group(1)) > 400:
            return m.group(1)
    return html


def pick_title(html, text):
    m = re.search(r"<title[^>]*>([\s\S]*?)</title>", html, flags=re.I)
    if m:
        return re.sub(r"\s+", " ", decode_entities(m.group(1))).strip()[:200]
    m = re.search(r"<h1[^>]*>([\s\S]*?)</h1>", html, flags=re.I)
    if m:
        return html_to_text(m.group(1))[:200]
    return text.split("\n")[0][:200] if text else ""


NOISE = re.compile(r"^(home|menu|skip to|search|login|log in|contact|subscribe|newsletter|"
                   r"cookie|privacy|terms|accessibility|sitemap|share|print|download|"
                   r"back to top|français|english)\b", flags=re.I)


def digest_of(text, limit=420):
    picked = []
    for l in text.split("\n"):
        l = re.sub(r"^•\s*", "", l).strip()
        if len(l) < 60 or NOISE.match(l) or re.fullmatch(r"\W+", l):
            continue
        picked.append(l)
        if len(" ".join(picked)) >= limit:
            break
    return " ".join(picked)[:limit].strip()


def build_opener(proxy):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


OPENER = None


def fetch_page(url, timeout, tries):
    global OPENER
    last = None
    for attempt in range(1, tries + 1):
        t0 = time.time()
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate",
                "Cache-Control": "no-cache",
            })
            with OPENER.open(req, timeout=timeout) as r:
                raw = r.read()
                enc = (r.headers.get("Content-Encoding") or "").lower()
                if enc == "gzip":
                    raw = gzip.decompress(raw)
                elif enc == "deflate":
                    raw = zlib.decompress(raw)
                ct = r.headers.get("Content-Type") or ""
                # 某些 CDN 不回 Content-Type（如 CloudFront 的 WAF 拦截页），不能因此判成非文本
                is_text = bool(ct) is False or re.search(r"html|xml|text|json", ct, re.I)
                body = raw.decode("utf-8", "replace") if is_text else None
                # F5/CloudFront WAF 拦截页：HTTP 200 但正文是 "Sorry - <id>"，必须识别并重试
                if body and re.search(r"<title>\s*Sorry\s*-", body, re.I):
                    wait = 5.0
                    m = re.search(r"retry-after:\s*(\d+)", body, re.I)
                    try:
                        wait = float(r.headers.get("Retry-After") or (m.group(1) if m else 5))
                    except Exception:
                        pass
                    last = {"status": r.status, "ok": False, "bytes": len(raw),
                            "ms": int((time.time() - t0) * 1000), "content_type": ct, "etag": "",
                            "last_modified": "", "server": r.headers.get("Server") or "",
                            "body": None, "attempts": attempt,
                            "error": "blocked by waf (cloudfront sorry-page)"}
                    if attempt < tries:
                        time.sleep(min(wait, 15.0) + 0.9 * attempt)
                        continue
                    return last
                return {"status": r.status, "ok": 200 <= r.status < 300,
                        "bytes": len(raw), "ms": int((time.time() - t0) * 1000),
                        "content_type": ct, "etag": r.headers.get("ETag") or "",
                        "last_modified": r.headers.get("Last-Modified") or "",
                        "server": r.headers.get("Server") or "",
                        "body": body,
                        "attempts": attempt, "error": None}
        except urllib.error.HTTPError as e:
            return {"status": e.code, "ok": False, "bytes": 0, "ms": int((time.time() - t0) * 1000),
                    "content_type": "", "etag": "", "last_modified": "", "server": "",
                    "body": None, "attempts": attempt, "error": f"HTTP {e.code}"}
        except Exception as e:
            reason = getattr(e, "reason", None) or e
            last = {"status": 0, "ok": False, "bytes": 0, "ms": int((time.time() - t0) * 1000),
                    "content_type": "", "etag": "", "last_modified": "", "server": "",
                    "body": None, "attempts": attempt,
                    "error": f"{type(reason).__name__}: {reason}"[:160]}
            if attempt < tries:
                time.sleep(0.9 * attempt)
    return last


def load_prev(outdir):
    p = os.path.join(outdir, "latest.json")
    if not os.path.exists(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        return {}
    m = {}
    for s in doc.get("sources", []):
        for pg in s.get("pages", []):
            if pg.get("sha256"):
                m[f"{s['id']}/{pg['id']}"] = pg["sha256"]
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default="sources.json")
    ap.add_argument("--out", default="out")
    ap.add_argument("--only", default="")
    ap.add_argument("--skip", default="")
    ap.add_argument("--proxy", default=os.environ.get("GXVERA_PROXY", ""))
    ap.add_argument("--timeout", type=float, default=25.0)
    ap.add_argument("--tries", type=int, default=3)
    ap.add_argument("--history-keep", type=int, default=90)
    args = ap.parse_args()

    global OPENER
    OPENER = build_opener(args.proxy)

    here = os.path.dirname(os.path.abspath(__file__))
    src_path = args.sources if os.path.isabs(args.sources) else os.path.join(here, args.sources)
    with open(src_path, "r", encoding="utf-8") as f:
        registry = json.load(f)

    only = {x.strip().lower() for x in args.only.split(",") if x.strip()}
    skip = {x.strip().lower() for x in args.skip.split(",") if x.strip()}
    sources = [s for s in registry["sources"]
               if (not only or s["id"] in only)]
    if not sources:
        log(f"--only 未匹配任何源：{args.only}")
        return 1

    os.makedirs(os.path.join(args.out, "history"), exist_ok=True)
    prev = load_prev(args.out)
    started = datetime.now(timezone.utc)

    result = {
        "generated_at": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "registry_version": registry.get("version", ""),
        "runner": {"platform": sys.platform, "python": sys.version.split()[0],
                   "host": socket.gethostname(),
                   "egress": "ecs-direct" if not args.proxy else f"proxy:{args.proxy}",
                   "proxy": args.proxy},
        "sources": [],
    }

    for s in sources:
        entry = {"id": s["id"], "name": s["name"], "name_cn": s.get("name_cn", ""),
                 "country": s.get("country", ""), "regulator": s.get("regulator", ""),
                 "home": s.get("home", ""),
                 "blocked_from_cn": bool(s.get("blocked_from_cn")),
                 "no_official_abstract": bool(s.get("no_official_abstract")),
                 "ok": False, "skipped": s["id"] in skip, "pages": []}
        if entry["skipped"]:
            for pg in s["pages"]:
                entry["pages"].append({"id": pg["id"], "url": pg["url"], "kind": pg.get("kind", ""),
                                       "status": 0, "ok": False, "bytes": 0, "ms": 0,
                                       "error": "skipped (no egress)"})
            result["sources"].append(entry)
            log(f"[{s['id']}] skipped")
            continue

        for pg in s["pages"]:
            r = fetch_page(pg["url"], args.timeout, args.tries)
            rec = {"id": pg["id"], "url": pg["url"], "kind": pg.get("kind", ""),
                   "status": r["status"], "ok": False, "bytes": r["bytes"], "ms": r["ms"],
                   "attempts": r["attempts"], "error": r["error"],
                   "etag": r["etag"], "last_modified": r["last_modified"],
                   "server": r["server"], "min_bytes": pg.get("min_bytes", 0)}
            if r["ok"] and r["body"] and r["bytes"] >= pg.get("min_bytes", 0):
                text = html_to_text(main_slice(r["body"]))
                if len(text) < pg.get("min_text", 0):
                    rec["error"] = "text too short (%d < %d)" % (len(text), pg.get("min_text", 0))
                    entry["pages"].append(rec)
                    log(f"[{s['id']}/{pg['id']}] text too short ({len(text)})")
                    continue
                title = pick_title(r["body"], text)
                digest = digest_of(text)
                import hashlib
                h = hashlib.sha256(text.replace("\r", "").encode("utf-8")).hexdigest()
                rec.update({"ok": True, "title": title, "digest": digest,
                            "digest_source": "extractive-first-paragraph",
                            "sha256": h, "text_bytes": len(text.encode("utf-8")),
                            "changed": (prev.get(f"{s['id']}/{pg['id']}") != h
                                        if f"{s['id']}/{pg['id']}" in prev else None),
                            "keyword_hits": [k for k in s.get("keywords", [])
                                             if k.lower() in text.lower()]})
                tdir = os.path.join(args.out, "text", s["id"])
                os.makedirs(tdir, exist_ok=True)
                safe = re.sub(r"[^a-z0-9_-]+", "-", pg["id"].lower())[:40] or "page"
                with open(os.path.join(tdir, f"{safe}.txt"), "w", encoding="utf-8") as f:
                    f.write(text)
            elif r["ok"] and r["body"] and r["bytes"] < pg.get("min_bytes", 0):
                rec["error"] = f"body too small ({r['bytes']} < {pg.get('min_bytes', 0)})"
            elif r["ok"] and not r["body"]:
                rec["error"] = f"non-text content-type: {r['content_type']}"
            entry["pages"].append(rec)
            log(f"[{s['id']}/{pg['id']}] status={rec['status']} bytes={rec['bytes']} "
                f"ms={rec['ms']} ok={rec['ok']}" + (f" err={rec['error']}" if rec["error"] else ""))
        entry["ok"] = any(p["ok"] for p in entry["pages"])
        result["sources"].append(entry)

    pages = [p for s in result["sources"] for p in s["pages"]]
    counted = [p for p in pages if p.get("error") != "skipped (no egress)"]
    result["summary"] = {
        "sources_total": len(result["sources"]),
        "sources_ok": sum(1 for s in result["sources"] if s["ok"]),
        "sources_skipped": sum(1 for s in result["sources"] if s["skipped"]),
        "pages_total": len(pages),
        "pages_ok": sum(1 for p in pages if p["ok"]),
        "pages_failed": sum(1 for p in counted if not p["ok"]),
        "pages_changed": sum(1 for p in pages if p.get("changed") is True),
        "pages_new": sum(1 for p in pages if p.get("changed") is None and p["ok"]),
        "failed_sources": [s["id"] for s in result["sources"] if not s["ok"] and not s["skipped"]],
        "skipped_sources": [s["id"] for s in result["sources"] if s["skipped"]],
    }

    with open(os.path.join(args.out, "latest.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)

    ts = started.strftime("%Y%m%dT%H%M%SZ")
    snap = {"generated_at": result["generated_at"], "summary": result["summary"],
            "pages": [{"id": p["id"], "status": p["status"], "sha256": p.get("sha256", ""),
                       "changed": p.get("changed"), "ms": p["ms"]} for p in pages],
            "sources": [{"id": s["id"], "ok": s["ok"], "skipped": s["skipped"],
                         "page_ids": [p["id"] for p in s["pages"]]} for s in result["sources"]]}
    with open(os.path.join(args.out, "history", f"{ts}.json"), "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False)

    hist = sorted(os.listdir(os.path.join(args.out, "history")))
    for old in hist[:-args.history_keep]:
        try:
            os.remove(os.path.join(args.out, "history", old))
        except OSError:
            pass

    line = (f"[{result['generated_at']}] sources {result['summary']['sources_ok']}/"
            f"{result['summary']['sources_total']} pages {result['summary']['pages_ok']}/"
            f"{result['summary']['pages_total']} changed={result['summary']['pages_changed']} "
            f"new={result['summary']['pages_new']}")
    if result["summary"]["failed_sources"]:
        line += f" FAILED={','.join(result['summary']['failed_sources'])}"
    if result["summary"]["skipped_sources"]:
        line += f" SKIPPED={','.join(result['summary']['skipped_sources'])}"
    with open(os.path.join(args.out, "last-run.txt"), "w", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line)
    return 0 if result["summary"]["pages_ok"] > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
