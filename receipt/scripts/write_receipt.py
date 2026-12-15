"""write_receipt.py —— 落一条回执：真跑命令、真算哈希、真记账。

为什么由脚本跑命令：如果让 agent 自己贴输出，"输出"仍然是生成物。
这里由脚本执行 subprocess，exit_code / 输出哈希 / 文件 md5 都是脚本算的，
agent 只能提供 claim 与参数，不能提供证据本身。

用法：
  python scripts/write_receipt.py --claim "baseline import 不再执行 argparse" \
      --run "python -c \"import sys;sys.path.insert(0,'scripts');import baseline\"" \
      --file scripts/baseline.py
  python scripts/write_receipt.py --claim "仅声明无证据" 
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

def data_dir() -> Path:
    """账本目录，按优先级解析。

    RECEIPT_HOME        显式指定（打包/独立部署用）
    HERMES_HOME         在 Hermes 里跑时沿用 projects/refs/
    ~/.receipt          其他情况
    """
    env = os.environ.get("RECEIPT_HOME")
    if env:
        return Path(env).expanduser()
    hh = os.environ.get("HERMES_HOME")
    if hh:
        return Path(hh) / "projects" / "refs"
    return Path.home() / ".receipt"


HOME = Path(os.environ.get("HERMES_HOME") or Path(__file__).resolve().parents[1])
DATA = data_dir()
DATA.mkdir(parents=True, exist_ok=True)
LEDGER = DATA / "receipts.jsonl"
# 脱敏：不枚举密钥格式（永远漏），改成「高熵串默认掩码」+ 白名单保护路径/哈希/版本号。
_KEEP = re.compile(r"(\S*[\\/]\S*|[0-9a-f]{32,64}|\b\d+(\.\d+){2,}\b)")
_SECRET = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{12,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{10,}|AIza[0-9A-Za-z_\-]{30,}|hf_[A-Za-z0-9]{20,}"
    r"|nvapi-[A-Za-z0-9_\-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_HIGH_ENTROPY = re.compile(r"[A-Za-z0-9+/=_\-]{32,}")


def _redact(s: str) -> str:
    s = _SECRET.sub("[REDACTED]", s)
    return _HIGH_ENTROPY.sub(lambda m: m.group(0) if _KEEP.match(m.group(0)) else "[REDACTED]", s)


def _md5(p: Path) -> str:
    h = hashlib.md5()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _locked(path: Path, mode: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = path.open(mode, encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)      # 锁在 offset 0：_unlocked 也是 seek(0) 解锁；不 seek 的话锁在 EOF，两次打开 EOF 不同就锁不到同一字节
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    except Exception:
        pass
    return f


def _unlocked(f):
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    f.close()


def run_cmd(cmd: str, timeout: int = 300) -> dict:
    t0 = time.time()
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, timeout=timeout)
        out = _redact((p.stdout + p.stderr).decode("utf-8", "ignore"))
        rc = p.returncode
    except subprocess.TimeoutExpired:
        out = f"[TIMEOUT after {timeout}s]"
        rc = 124
    return {
        "kind": "cmd",
        "cmd": _redact(cmd),
        "exit_code": rc,
        "out_sha256": hashlib.sha256(out.encode()).hexdigest(),
        "out_tail": out[-2000:],
        "seconds": round(time.time() - t0, 2),
    }



def _detect_session() -> str:
    """从 state.db 取最近活动的会话号；取不到退回环境变量。"""
    import sqlite3, os
    env = os.environ.get("HERMES_SESSION_ID", "")
    try:
        home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/AppData/Local/hermes")
        db = os.path.join(home, "state.db")
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = con.execute("SELECT id FROM sessions ORDER BY last_activity_at DESC LIMIT 1").fetchone()
        con.close()
        if row and row[0]:
            return row[0]
    except Exception:
        pass
    return env or "-"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--claim", required=True, help="一句话结论（仅展示，核对不比它）")
    ap.add_argument("--run", action="append", default=[], help="要执行并把结果作为证据的命令，可多次")
    ap.add_argument("--file", action="append", default=[], help="要记账的文件路径（相对 HERMES_HOME 或绝对），可多次")
    ap.add_argument("--expect-exit", type=int, default=None, help="声称的退出码；给了才会判 contradicted")
    ap.add_argument("--session", default="", help="真实会话号（不给则取环境变量，可能不准）")
    ap.add_argument("--timeout", type=int, default=300)
    a = ap.parse_args()

    objs, ev = [], []
    for fp in a.file:
        p = Path(fp) if Path(fp).is_absolute() else HOME / fp
        if p.exists():
            m = _md5(p)
            path = str(p).replace("\\", "/")
            lines = sum(1 for _ in p.open("rb"))
            objs.append({"type": "file", "path": path, "md5": m, "lines": lines})
            # 文件本身就是一条证据：存在 + 内容哈希可复核
            ev.append({"kind": "file", "path": path, "md5": m, "lines": lines})
        else:
            objs.append({"type": "file", "path": str(p).replace("\\", "/"), "missing": True})
    for cmd in a.run:
        ev.append(run_cmd(cmd, a.timeout))
    if a.expect_exit is not None:
        objs.append({"type": "metric", "name": "exit_code", "value": a.expect_exit})

    # 轮转 + 哈希链：超过 10MB 滚动，最多留 5 份；首条 prev 指向上一个文件末条
    MAX_BYTES, KEEP = 10 * 1024 * 1024, 5
    rotate_from = None
    if LEDGER.exists() and LEDGER.stat().st_size > MAX_BYTES:
        for i in range(KEEP - 1, 0, -1):
            src = LEDGER.with_suffix(f".jsonl.{i}")
            if src.exists():
                src.replace(LEDGER.with_suffix(f".jsonl.{i+1}"))
        rotated = LEDGER.with_suffix(".jsonl.1")
        LEDGER.replace(rotated)
        rotate_from = rotated   # 轮转后新账本尚不存在：首条 prev 要接这一份的末条（旧实现接成了 64 个 0）

    # 锁内算 prev + 写：锁外算的话两个并发写会读到同一条 tail → 同一个 prev → 链分叉
    f = _locked(LEDGER, "a+")
    try:
        size = f.seek(0, os.SEEK_END)
        if size:
            f.seek(max(0, size - 65536))
            tail = f.read().strip().splitlines()
            prev_hash = hashlib.sha256(tail[-1].encode("utf-8")).hexdigest() if tail else "0" * 64
        elif rotate_from is not None and rotate_from.exists() and rotate_from.stat().st_size:
            with rotate_from.open("rb") as fh:
                fh.seek(max(0, rotate_from.stat().st_size - 65536))
                tail = fh.read().decode("utf-8", "ignore").strip().splitlines()
            prev_hash = hashlib.sha256(tail[-1].encode("utf-8")).hexdigest() if tail else "0" * 64
        else:
            prev_hash = "0" * 64
        rec = {
            "id": uuid.uuid4().hex[:16],
            "prev": prev_hash,
            "kind": "claim",
            "protocol": "1.1",
            "ts_utc": int(time.time() * 1000),
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "session": a.session or _detect_session(),
            "claim": _redact(a.claim),
            "objects": objs,
            "expect": {} if a.expect_exit is None else {"exit_code": a.expect_exit},
            "evidence": ev,
            "status": "unverified",
        }
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
    finally:
        _unlocked(f)
    print(f"OK {rec['id']}  objects={len(objs)} evidence={len(ev)} → {LEDGER.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
