#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GxVera 分源补齐（服务器侧，仅依赖 python3 标准库）

背景（2026-12-01 实测）：
  - ICH      : 大陆直连 100% 失败，境外机房/代理 100% 成功  -> 只能取 GitHub runner 的结果
  - TGA / HC : 大陆直连可达（有抖动），境外机房（OVH、Azure）被拒 -> 只能本地直连
  - EMA/MFDS/PMDA/WHO/PIC-S : 两边都能抓，优先本地（少一跳，取证链更短）

本脚本把「本地 fetch.py 结果」与「GitHub runner 的 out/latest.json」按源合并成一个
规范文件，下游只读这一个 latest.json。

用法：
  python3 merge.py                                  # 默认仓库 + 默认目录
  python3 merge.py --from-gh ich --dir /opt/gxvera-regfetch
  python3 merge.py --repo owner/name --stale-hours 36

退出码：0 正常 / 2 GitHub 取数失败（已回退本地结果）/ 3 清单过期 / 4 本地结果缺失
"""
import argparse
import base64
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_REPO = "kissqiangang-gq/regfetch-mirror"
DEFAULT_DIR = "/opt/gxvera-regfetch"
UA = "GxVera-RegFetch-Merge/1.0"


def log(m):
    print(f"[merge] {m}", flush=True)


def age_hours(iso):
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except Exception:
        return 9999.0
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


def fetch_gh(repo, ref):
    url = f"https://api.github.com/repos/{repo}/contents/out/latest.json?ref={ref}"
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", UA)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    with urllib.request.urlopen(req, timeout=40) as r:
        payload = json.loads(r.read().decode("utf-8"))
    raw = base64.b64decode(payload.get("content", ""))
    return json.loads(raw.decode("utf-8")), payload.get("sha", "")


def recompute(doc):
    srcs = doc.get("sources", [])
    pages = [p for s in srcs for p in s.get("pages", [])]
    counted = [p for p in pages if p.get("error") != "skipped (no egress)"]
    doc["summary"] = {
        "sources_total": len(srcs),
        "sources_ok": sum(1 for s in srcs if s.get("ok")),
        "sources_skipped": sum(1 for s in srcs if s.get("skipped")),
        "pages_total": len(pages),
        "pages_ok": sum(1 for p in pages if p.get("ok")),
        "pages_failed": sum(1 for p in counted if not p.get("ok")),
        "pages_changed": sum(1 for p in pages if p.get("changed") is True),
        "pages_new": sum(1 for p in pages if p.get("changed") is None and p.get("ok")),
        "failed_sources": [s.get("id") for s in srcs if not s.get("ok") and not s.get("skipped")],
        "skipped_sources": [s.get("id") for s in srcs if s.get("skipped")],
    }
    return doc


def write_atomic(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    os.chmod(path, 0o644)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=os.environ.get("REGFLOW_REPO", DEFAULT_REPO))
    ap.add_argument("--ref", default=os.environ.get("REGFLOW_REF", "main"))
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--from-gh", default="ich", help="从 GitHub runner 取的源 id，逗号分隔")
    ap.add_argument("--out-file", default="")
    ap.add_argument("--stale-hours", type=float, default=36.0)
    args = ap.parse_args()

    local_path = ""
    for cand in (os.path.join(args.dir, "out", "latest.json"), os.path.join(args.dir, "latest.json")):
        if os.path.exists(cand):
            local_path = cand
            break
    if not local_path:
        log(f"本地结果缺失（查过 {args.dir}/out/latest.json 与 {args.dir}/latest.json）")
        return 4

    with open(local_path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    log(f"本地结果 {local_path}（{doc.get('generated_at','')}）")

    out_file = args.out_file or os.path.join(args.dir, "latest.json")
    gh_ids = [x.strip().lower() for x in args.from_gh.split(",") if x.strip()]
    rc = 0
    merge_note = {"from_gh": [], "gh_sha": "", "gh_generated_at": ""}

    try:
        gh, sha = fetch_gh(args.repo, args.ref)
    except urllib.error.HTTPError as e:
        log(f"GitHub 取数失败 HTTP {e.code}，回退为本地结果（{','.join(gh_ids)} 将保持原状）")
        gh, sha = None, ""
        rc = 2
    except Exception as e:
        log(f"GitHub 取数失败：{e}，回退为本地结果")
        gh, sha = None, ""
        rc = 2

    if gh:
        grew = age_hours(gh.get("generated_at", ""))
        log(f"GitHub 清单 {gh.get('generated_at','')}（{grew:.1f} 小时前）sha {sha[:8]}")
        merge_note["gh_sha"] = sha
        merge_note["gh_generated_at"] = gh.get("generated_at", "")
        if grew > args.stale_hours:
            log(f"GitHub 清单已过期 {grew:.1f}h > {args.stale_hours}h，仍按可用源补齐，但请检查 Actions")
            rc = 3 if rc == 0 else rc
        by_id = {s.get("id"): s for s in gh.get("sources", [])}
        for sid in gh_ids:
            src = by_id.get(sid)
            if not src:
                log(f"GitHub 清单里没有源 {sid}，跳过")
                continue
            if not src.get("ok"):
                log(f"GitHub 上的 {sid} 也没抓成，保留本地结果")
                continue
            src = dict(src)
            src["skipped"] = False
            src["ok"] = True
            src["via"] = "github-runner"
            doc["sources"] = [s for s in doc.get("sources", []) if s.get("id") != sid] + [src]
            merge_note["from_gh"].append(sid)
            okp = sum(1 for p in src.get("pages", []) if p.get("ok"))
            log(f"用 GitHub 结果覆盖 {sid}（{okp}/{len(src.get('pages', []))} 页）")
        order = {s.get("id"): i for i, s in enumerate(json.load(open(local_path, encoding="utf-8")).get("sources", []))}
        doc["sources"].sort(key=lambda s: order.get(s.get("id"), 99))

    doc = recompute(doc)
    doc["merged_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc["merge"] = merge_note
    write_atomic(out_file, doc)

    line = (f"[merge] {doc['summary']['sources_ok']}/{doc['summary']['sources_total']} 源 "
            f"{doc['summary']['pages_ok']}/{doc['summary']['pages_total']} 页 "
            f"补自GitHub={','.join(merge_note['from_gh']) or '-'} "
            f"仍失败={','.join(doc['summary']['failed_sources']) or '-'}")
    log(line)
    if os.path.isdir(os.path.join(args.dir, "out")):
        with open(os.path.join(args.dir, "out", "last-run.txt"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return rc


if __name__ == "__main__":
    sys.exit(main())
