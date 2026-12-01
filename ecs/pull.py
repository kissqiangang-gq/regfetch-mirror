#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GxVera 境外抓取器 — 服务器侧拉取（大陆出网，只依赖 api.github.com）

只做三件事：
  1. 从 GitHub 仓库 contents API 读 out/latest.json（走 api.github.com，无重定向、无 raw.githubusercontent）
  2. 校验新鲜度与逐源状态，必要时返回非零码
  3. 原子落盘到本地，供判据更新管道消费

用法：
  python3 pull.py                      # 用默认仓库
  python3 pull.py --repo o/r --hook /opt/gxvera/bin/ingest.sh
  python3 pull.py --verbose

退出码：0 全部正常 / 2 清单过期 / 3 有源失败 / 4 取数失败
"""
import argparse
import base64
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_REPO = "kissqiangang-gq/regfetch-mirror"
DEFAULT_DIR = "/root/gxvera-regfetch"
TOKEN_FILE = "/root/.gxvera-regfetch.token"
UA = "GxVera-RegFetch-Puller/1.0"


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def api_get(repo, path, ref, token=None):
    url = f"https://api.github.com/repos/{repo}/contents/{path}?ref={ref}"
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", UA)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def read_token():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            t = f.read().strip()
            return t or None
    except FileNotFoundError:
        return None


def age_hours(iso):
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except Exception:
        return 9999.0
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=os.environ.get("REGFLOW_REPO", DEFAULT_REPO))
    ap.add_argument("--ref", default=os.environ.get("REGFLOW_REF", "main"))
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--stale-hours", type=float, default=36.0)
    ap.add_argument("--hook", default="")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    if "__OWNER__" in args.repo:
        log("未配置仓库地址（--repo owner/name）")
        return 4

    os.makedirs(args.dir, exist_ok=True)
    token = read_token()

    try:
        payload = api_get(args.repo, "out/latest.json", args.ref, token)
        content = payload.get("content", "")
        raw = base64.b64decode(content)
    except urllib.error.HTTPError as e:
        log(f"取数失败 HTTP {e.code}：{args.repo}/out/latest.json")
        return 4
    except Exception as e:
        log(f"取数失败：{e}")
        return 4

    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception as e:
        log(f"清单不是合法 JSON：{e}")
        return 4

    gen = doc.get("generated_at", "")
    age = age_hours(gen)
    summary = doc.get("summary", {})
    log(f"清单时间 {gen}（{age:.1f} 小时前）  blob {payload.get('sha','')[:8]}")

    rows = []
    for s in doc.get("sources", []):
        pages = s.get("pages", [])
        okp = [p for p in pages if p.get("ok")]
        rows.append(
            {
                "id": s.get("id"),
                "ok": bool(okp),
                "pages": f"{len(okp)}/{len(pages)}",
                "max_ms": max([p.get("ms", 0) for p in pages] or [0]),
                "changed": sum(1 for p in pages if p.get("changed") is True),
                "note": "; ".join(
                    sorted({str(p.get("error")) for p in pages if not p.get("ok") and p.get("error")})
                )[:120],
            }
        )

    print(f"{'源':<6}{'状态':<6}{'页':<7}{'最慢ms':<9}{'变更':<6}备注")
    for r in rows:
        print(f"{r['id']:<6}{'OK' if r['ok'] else 'FAIL':<6}{r['pages']:<7}{r['max_ms']:<9}{r['changed']:<6}{r['note']}")

    # 原子落盘
    dst = os.path.join(args.dir, "latest.json")
    tmp = tempfile.NamedTemporaryFile(delete=False, dir=args.dir, suffix=".tmp")
    with tmp as f:
        f.write(raw)
    os.replace(tmp.name, dst)
    os.chmod(dst, 0o644)
    log(f"已写入 {dst}（{len(raw)} 字节）")

    stamp = re.sub(r"[^0-9]", "", gen)[:14] or time.strftime("%Y%m%d%H%M%S")
    keep = os.path.join(args.dir, f"latest-{stamp}.json")
    with open(keep, "wb") as f:
        f.write(raw)

    if args.hook:
        log(f"触发下游：{args.hook}")
        rc = os.system(args.hook)
        log(f"下游退出码 {rc}")

    if age > args.stale_hours:
        log(f"过期告警：清单已 {age:.1f} 小时未更新（阈值 {args.stale_hours}h），检查 GitHub Actions")
        return 2

    failed = [r["id"] for r in rows if not r["ok"]]
    if failed:
        log(f"源失败：{','.join(failed)}")
        return 3

    log(f"正常：{summary.get('sources_ok')}/{summary.get('sources_total')} 源、"
        f"{summary.get('pages_ok')}/{summary.get('pages_total')} 页，变更 {summary.get('pages_changed')} 页")
    return 0


if __name__ == "__main__":
    sys.exit(main())
