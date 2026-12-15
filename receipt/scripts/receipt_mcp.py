"""receipt_mcp.py —— 回执协议的最小 MCP server（stdio JSON-RPC）。

三个工具：
  write_receipt  跑命令/算哈希/落账，返回 id
  verify         对未判定的 claim 出判定
  stats          按 verdict 汇总

设计约束（对应 receipt-protocol.md 十三节）：
  · 会话句柄由 server 生成，不接受调用方自报
  · session_start / session_end 由 server 写，agent 无权调用
  · 追加写加文件锁（跨进程）
  · 拒绝在 evidence 里出现密钥：写入前脱敏
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import write_receipt as wr          # noqa: E402
import verify_receipts as vr       # noqa: E402

SERVER = {"name": "receipt-mcp", "version": "0.1.0"}
PROTOCOL = "2025-06-18"
SESSION = f"mcp-{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

TOOLS = [
    {
        "name": "write_receipt",
        "description": "落一条回执：由 server 执行命令并记录 exit_code/输出哈希/文件 md5，agent 只提供 claim 与参数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "claim": {"type": "string", "description": "一句话结论（仅展示，核对不看它）"},
                "run": {"type": "array", "items": {"type": "string"}, "description": "要执行并作为证据的命令"},
                "file": {"type": "array", "items": {"type": "string"}, "description": "要记账的文件路径（绝对或相对 HERMES_HOME）"},
                "expect_exit": {"type": "integer", "description": "声称的退出码；给了才会判 contradicted"},
                "timeout": {"type": "integer", "description": "单条命令超时秒数，默认 300"},
            },
            "required": ["claim"],
        },
    },
    {
        "name": "verify",
        "description": "对账本里未判定的 claim 出判定，返回各状态计数。",
        "inputSchema": {"type": "object", "properties": {"all": {"type": "boolean", "description": "全部重判"}}},
    },
    {
        "name": "stats",
        "description": "按 verdict / 会话汇总账本。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _append(kind: str, extra: dict) -> dict:
    # prev 必须接上一条原文的 sha256 —— MCP 这条路以前直接 append，没有 prev 字段，
    # 走一次 MCP 账本就断链（verify --chain 报 prev=None）。2026-12-15 补。
    rec = {"id": uuid.uuid4().hex[:16], "kind": kind, "protocol": "1.1",
           "ts_utc": int(time.time() * 1000), "session": SESSION, **extra}
    # 用 "a+" 同一句柄读末行：Windows 下再开一个 rb 句柄会被锁住的句柄拒掉（PermissionError）
    f = wr._locked(wr.LEDGER, "a+")
    try:
        try:
            import hashlib as _hl
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            tail = f.read().strip().splitlines()
            rec["prev"] = _hl.sha256(tail[-1].encode("utf-8")).hexdigest() if tail else "0" * 64
        except Exception:
            rec["prev"] = "0" * 64
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
    finally:
        wr._unlocked(f)
    return rec


def tool_write(a: dict) -> str:
    claim = (a.get("claim") or "").strip()
    if not claim:
        raise ValueError("claim 不能为空")
    objs, ev = [], []
    for fp in a.get("file") or []:
        p = Path(fp) if Path(fp).is_absolute() else wr.HOME / fp
        path = str(p).replace("\\", "/")
        if p.exists():
            m = wr._md5(p)
            n = sum(1 for _ in p.open("rb"))
            objs.append({"type": "file", "path": path, "md5": m, "lines": n})
            ev.append({"kind": "file", "path": path, "md5": m, "lines": n})
        else:
            objs.append({"type": "file", "path": path, "missing": True})
    for cmd in a.get("run") or []:
        ev.append(wr.run_cmd(cmd, int(a.get("timeout") or 300)))
    exp = a.get("expect_exit")
    if exp is not None:
        objs.append({"type": "metric", "name": "exit_code", "value": exp})
    rec = _append("claim", {
        "claim": wr._redact(claim), "objects": objs,
        "expect": {} if exp is None else {"exit_code": exp},
        "evidence": ev, "status": "unverified",
    })
    return json.dumps({"id": rec["id"], "session": SESSION,
                       "objects": len(objs), "evidence": len(ev)}, ensure_ascii=False)


def tool_verify(a: dict) -> str:
    claims = vr.load_claims()
    seen = set() if a.get("all") else vr.done_ids()
    todo = [c for c in claims if c["id"] not in seen]
    tally, lines = {}, []
    for c in todo:
        v, reasons = vr.judge(c)
        tally[v] = tally.get(v, 0) + 1
        lines.append(json.dumps({"id": c["id"], "ts_utc": int(time.time() * 1000),
                                 "session": c.get("session", "-"), "verdict": v,
                                 "reasons": reasons, "claim": c.get("claim", "")[:80]},
                                ensure_ascii=False))
    if lines:
        with vr.VERDICTS.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return json.dumps({"judged": len(todo), "tally": tally}, ensure_ascii=False)


def tool_stats(_a: dict) -> str:
    if not vr.VERDICTS.exists():
        return json.dumps({"total": 0})
    cnt, sess = {}, {}
    for line in vr.VERDICTS.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        cnt[r["verdict"]] = cnt.get(r["verdict"], 0) + 1
        sess.setdefault(r.get("session", "-"), {}).setdefault(r["verdict"], 0)
        sess[r.get("session", "-")][r["verdict"]] += 1
    return json.dumps({"total": sum(cnt.values()), "by_verdict": cnt, "by_session": sess},
                      ensure_ascii=False)


HANDLERS = {"write_receipt": tool_write, "verify": tool_verify, "stats": tool_stats}


def reply(mid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": mid}
    if error:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    # 根因修复：MCP 协议规定 UTF-8，但 Python 在管道下默认用 locale 编码
    # （Windows 上是 cp936）。宿主按 UTF-8 解码时，中文描述就变成 U+FFFD。
    # 这里强制两端 UTF-8，与宿主环境无关。
    for stream, kwargs in ((sys.stdout, {"errors": "replace"}), (sys.stdin, {"errors": "replace"})):
        try:
            stream.reconfigure(encoding="utf-8", **kwargs)
        except Exception:
            pass
    _append("session_start", {"agent": os.environ.get("RECEIPT_AGENT", "unknown"), "cwd": os.getcwd()})
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            method, mid = msg.get("method"), msg.get("id")
            if method == "initialize":
                reply(mid, {"protocolVersion": msg.get("params", {}).get("protocolVersion", PROTOCOL),
                            "capabilities": {"tools": {}}, "serverInfo": SERVER})
            elif method == "tools/list":
                reply(mid, {"tools": TOOLS})
            elif method == "ping":
                reply(mid, {})
            elif method == "tools/call":
                p = msg.get("params", {})
                name, args = p.get("name"), p.get("arguments") or {}
                fn = HANDLERS.get(name)
                if not fn:
                    reply(mid, error={"code": -32602, "message": f"unknown tool {name}"})
                    continue
                try:
                    text = fn(args)
                    reply(mid, {"content": [{"type": "text", "text": text}], "isError": False})
                except Exception as exc:
                    reply(mid, {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True})
            elif mid is not None:
                reply(mid, error={"code": -32601, "message": f"method not found: {method}"})
    finally:
        try:
            _append("session_end", {})
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
