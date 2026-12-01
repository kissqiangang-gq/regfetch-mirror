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
import re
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
    """兼容 python 3.6（无 datetime.fromisoformat）：只读 YYYY-MM-DDTHH:MM:SS 前缀，按 UTC 处理。"""
    s = str(iso or "").strip()
    m = re.match(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})", s)
    if not m:
        return 9999.0
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                      int(m.group(4)), int(m.group(5)), int(m.group(6)))
    except ValueError:
        return 9999.0
    return (datetime.utcnow() - dt).total_seconds() / 3600.0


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
    ap.add_argument("--from-gh", default="ich", help="无条件用 GitHub runner 结果覆盖的源 id，逗号分隔")
    ap.add_argument("--fallback-gh", default="ema,who", help="本地失败时才用 GitHub 结果兜底的源 id")
    ap.add_argument("--extra-cn", default="", help="家宽补抓片段路径（TGA/HC 只能从住宅 IP 抓）")
    ap.add_argument("--extra-stale-hours", type=float, default=72.0)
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
    fb_ids = [x.strip().lower() for x in args.fallback_gh.split(",") if x.strip()]
    rc = 0
    merge_note = {"from_gh": [], "from_cn": [], "gh_sha": "", "gh_generated_at": "",
                  "cn_generated_at": ""}
    local_by_id = {s.get("id"): s for s in doc.get("sources", [])}

    def take(src, via, note_key):
        src = dict(src)
        src["skipped"] = False
        src["ok"] = True
        src["via"] = via
        sid = src.get("id")
        doc["sources"] = [s for s in doc.get("sources", []) if s.get("id") != sid] + [src]
        merge_note[note_key].append(sid)
        okp = sum(1 for p in src.get("pages", []) if p.get("ok"))
        log(f"用 {via} 结果覆盖 {sid}（{okp}/{len(src.get('pages', []))} 页）")

    try:
        gh, sha = fetch_gh(args.repo, args.ref)
    except urllib.error.HTTPError as e:
        log(f"GitHub 取数失败 HTTP {e.code}，回退为本地结果（无法从 GitHub 补源）")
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
            take(src, "github-runner", "from_gh")
        for sid in fb_ids:
            src = by_id.get(sid)
            if not src or not src.get("ok"):
                continue
            loc = local_by_id.get(sid) or {}
            if loc.get("ok") and not loc.get("skipped"):
                continue
            take(src, "github-runner", "from_gh")

    # 家宽补抓片段：只有阿里云/Azure/OVH 都抓不到的源（TGA、Health Canada）才走这条
    if args.extra_cn:
        try:
            with open(args.extra_cn, "r", encoding="utf-8") as f:
                cn = json.load(f)
        except Exception as e:
            log(f"家宽片段读取失败（{args.extra_cn}）：{e}")
            rc = 3 if rc == 0 else rc
            cn = None
        if cn:
            cna = age_hours(cn.get("generated_at", ""))
            log(f"家宽片段 {cn.get('generated_at','')}（{cna:.1f} 小时前）")
            merge_note["cn_generated_at"] = cn.get("generated_at", "")
            if cna > args.extra_stale_hours:
                log(f"家宽片段已过期 {cna:.1f}h > {args.extra_stale_hours}h，不采用（请在补抓电脑上重跑）")
                rc = 3 if rc == 0 else rc
            else:
                for src in cn.get("sources", []):
                    if src.get("ok"):
                        take(src, "home-broadband", "from_cn")

    order = {s.get("id"): i for i, s in enumerate(json.load(open(local_path, encoding="utf-8")).get("sources", []))}
    doc["sources"].sort(key=lambda s: order.get(s.get("id"), 99))

    doc = recompute(doc)
    doc["merged_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc["merge"] = merge_note
    write_atomic(out_file, doc)

    line = (f"[merge] {doc['summary']['sources_ok']}/{doc['summary']['sources_total']} 源 "
            f"{doc['summary']['pages_ok']}/{doc['summary']['pages_total']} 页 "
            f"补自GitHub={','.join(merge_note['from_gh']) or '-'} "
            f"补自家宽={','.join(merge_note['from_cn']) or '-'} "
            f"仍失败={','.join(doc['summary']['failed_sources']) or '-'}")
    log(line)
    if os.path.isdir(os.path.join(args.dir, "out")):
        with open(os.path.join(args.dir, "out", "last-run.txt"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return rc


if __name__ == "__main__":
    sys.exit(main())
