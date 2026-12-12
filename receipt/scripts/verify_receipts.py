"""verify_receipts.py —— 只比字段，不读自然语言。

判定（按优先级）：
  unverified     evidence 为空
  contradicted   expect.exit_code 与证据不符；或文件 md5 与记账时不一致
  unresolvable   文件不存在 / 路径不可解析
  partial        有证据但部分对象无法核对（如只给了路径没给 md5）
  verified       全部对象与 expect 都对上，且至少一条证据

用法：
  python scripts/verify_receipts.py            # 校验全部未判定的 claim
  python scripts/verify_receipts.py --all      # 全部重判
  python scripts/verify_receipts.py --stats    # 只看统计
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from write_receipt import data_dir  # noqa: E402

DATA = data_dir()
LEDGER = DATA / "receipts.jsonl"
VERDICTS = DATA / "verdicts.jsonl"


def _md5(p: Path) -> str:
    h = hashlib.md5()
    with p.open("rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def judge(rec: dict) -> tuple[str, list]:
    ev = rec.get("evidence") or []
    objs = rec.get("objects") or []
    reasons = []
    # 先看对象里有没有明确标记缺失的：这比"无证据"更准确
    for o in objs:
        if o.get("type") == "file" and o.get("missing"):
            return "unresolvable", [f"记账时文件就不存在 {o.get('path')}"]

    if not ev:
        return "unverified", ["无证据"]

    cmds = [e for e in ev if e.get("kind") == "cmd"]
    files = [e for e in ev if e.get("kind") == "file"]

    # 1 expect 优先：声称的退出码必须有一条命令证据能对上
    exp = (rec.get("expect") or {}).get("exit_code")
    if exp is not None:
        if not cmds:
            return "unverified", [f"声称 exit={exp} 但无 cmd 证据"]
        if all(c.get("exit_code") != exp for c in cmds):
            return "contradicted", [f"声称 exit={exp}，实测 {[c.get('exit_code') for c in cmds]}"]

    # 2 对象逐个核
    unresolvable, mismatch, uncheckable = [], [], []
    for o in objs:
        if o.get("type") == "file":
            p = Path(o.get("path", ""))
            if not p.is_absolute():
                unresolvable.append(f"相对路径 {p}")
                continue
            if not p.exists():
                unresolvable.append(f"文件不存在 {p}")
                continue
            if o.get("missing"):
                mismatch.append(f"记账时文件缺失，现在存在 {p.name}")
                continue
            if o.get("md5") and _md5(p) != o["md5"]:
                mismatch.append(f"md5 已变 {p.name}")
            elif not o.get("md5"):
                uncheckable.append(f"{p.name} 未记账 md5")
        elif o.get("type") == "metric" and o.get("name") == "exit_code":
            if cmds and all(c.get("exit_code") != o.get("value") for c in cmds):
                mismatch.append(f"exit_code 不符（对象）")

    if mismatch:
        return "contradicted", mismatch
    if unresolvable:
        return "unresolvable", unresolvable
    if uncheckable:
        return "partial", uncheckable
    return "verified", [f"{len(ev)} 条证据全部对上"]


def load_claims() -> list:
    if not LEDGER.exists():
        return []
    out = []
    for line in LEDGER.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("kind") == "claim":
            out.append(r)
    return out


def done_ids() -> set:
    if not VERDICTS.exists():
        return set()
    s = set()
    for line in VERDICTS.read_text(encoding="utf-8").splitlines():
        try:
            s.add(json.loads(line)["id"])
        except Exception:
            pass
    return s


def check_chain(path: Path) -> tuple[bool, str]:
    """校验哈希链：每条记录的 prev 必须等于上一条原文的 sha256。"""
    if not path.exists():
        return True, "无账本"
    prev = "0" * 64
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            return False, f"第 {n} 行不是合法 JSON（被改动或写入中断）"
        if rec.get("prev") != prev:
            return False, f"第 {n} 行断链：prev={str(rec.get('prev'))[:12]}… 期望 {prev[:12]}…"
        prev = hashlib.sha256(line.encode("utf-8")).hexdigest()
    return True, f"{n} 行链完整"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--chain", action="store_true", help="只校验哈希链")
    a = ap.parse_args()

    if a.chain:
        ok, msg = check_chain(LEDGER)
        print(("链完整: " if ok else "断链: ") + msg)
        return 0 if ok else 1

    claims = load_claims()
    if a.stats:
        if not VERDICTS.exists():
            print("还没有判定记录")
            return 0
        cnt, by_sess = {}, {}
        for line in VERDICTS.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            cnt[r["verdict"]] = cnt.get(r["verdict"], 0) + 1
            by_sess.setdefault(r.get("session", "-"), {}).setdefault(r["verdict"], 0)
            by_sess[r.get("session", "-")][r["verdict"]] += 1
        print("总计:", cnt)
        for s, c in by_sess.items():
            print(f"  {s}  {c}")
        return 0

    seen = set() if a.all else done_ids()
    todo = [c for c in claims if c["id"] not in seen]
    if not todo:
        print("没有待判定的 claim")
        return 0

    lines = []
    tally = {}
    for c in todo:
        verdict, reasons = judge(c)
        tally[verdict] = tally.get(verdict, 0) + 1
        rec = {
            "id": c["id"], "ts_utc": int(time.time() * 1000),
            "session": c.get("session", "-"), "verdict": verdict,
            "reasons": reasons, "claim": c.get("claim", "")[:80],
        }
        lines.append(json.dumps(rec, ensure_ascii=False))
        print(f"{verdict:13} {c['id']}  {c.get('claim','')[:50]}  | {'; '.join(reasons)[:60]}")
    with VERDICTS.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n本次:", tally, "→", VERDICTS.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
