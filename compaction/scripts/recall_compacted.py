#!/usr/bin/env python3
"""按 msg id / message_uid / 时间戳 / 分层关键词回查 Hermes state.db 里的原文。

压缩摘要末尾的 [本段覆盖 13:17:08 → 19:10:08（msg_t A–B）] 指向时间区间；
摘要正文里的 [msg 7f6937bd] 是 message_uid 前 8 位，用 --uid 精确取。

依赖的 schema（Hermes state.db）：
    messages(id, session_id, role, timestamp, message_uid, content)

只读打开（mode=ro），不会写库。
"""
import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

COLS = "id, role, timestamp, message_uid, content"
TIERS = ((3, "3 天"), (7, "7 天"), (30, "30 天"), (None, "全量"))


def default_db() -> Path:
    home = os.environ.get("HERMES_HOME")
    if home:
        return Path(home) / "state.db"
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "hermes" / "state.db"
    return Path.home() / ".hermes" / "state.db"


def fmt_ts(v):
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(float(v)))
    except Exception:
        return str(v)


def like_escape(s: str) -> str:
    """LIKE 里的 % 和 _ 是通配符，用户搜的字面量必须先转义。"""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def dedupe(rows):
    """同一条逻辑消息在 state.db 里可能有多行物理副本（message_uid 相同）。
    按 (uid, content) 合并，只留第一份。"""
    seen, out = set(), []
    for r in rows:
        key = (r[3], r[4])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def show(rows, limit, chars):
    if len(rows) > limit:
        print(f"（只显示前 {limit} 条）")
    for mid, role, ts, uid, content in rows[:limit]:
        body = (content or "").replace("\n", " ")
        if chars and len(body) > chars:
            body = body[:chars] + "…"
        print(f"[msg {mid}/{str(uid)[:8]}] {role:9} {fmt_ts(ts)}  {body}")


def tier_search(con, sid, kw, limit, chars):
    """从近到远逐层查，哪层先命中就停。每层都报数，全空就明说没命中。"""
    now = time.time()
    pattern = f"%{like_escape(kw)}%"
    for days, label in TIERS:
        if days is None:
            rows = con.execute(
                f"SELECT {COLS} FROM messages WHERE session_id=? AND content LIKE ? ESCAPE '\\' "
                f"ORDER BY timestamp DESC",
                (sid, pattern)).fetchall()
        else:
            rows = con.execute(
                f"SELECT {COLS} FROM messages WHERE session_id=? AND timestamp >= ? "
                f"AND content LIKE ? ESCAPE '\\' ORDER BY timestamp DESC",
                (sid, now - days * 86400, pattern)).fetchall()
        if rows:
            raw = len(rows)
            rows = dedupe(rows)
            extra = f"，另有 {raw - len(rows)} 行副本" if raw > len(rows) else ""
            print(f"命中于 {label}（{len(rows)} 条{extra}，关键词={kw}）")
            show(rows, limit, chars)
            return True
        print(f"  {label}: 0 条")
    print(f"四层都没命中：{kw}")
    return False


def main():
    ap = argparse.ArgumentParser(description="回查 Hermes state.db 里的原文")
    ap.add_argument("--session", required=True)
    ap.add_argument("--db", default="", help="state.db 路径（默认 $HERMES_HOME/state.db）")
    ap.add_argument("--from", dest="lo", type=int, default=None,
                    help="起点：<1e9 按 id，>=1e9 按 unix 时间戳")
    ap.add_argument("--to", dest="hi", type=int, default=None)
    ap.add_argument("--uid", default="", help="message_uid 前缀，如 7f6937bd")
    ap.add_argument("--tier", default="", help="分层检索关键词（3天→7天→30天→全量）")
    ap.add_argument("--grep", default="", help="在结果里再做一次子串过滤")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--chars", type=int, default=400, help="每条截断字符数，0=全文")
    a = ap.parse_args()

    if a.tier and (a.uid or a.lo is not None or a.hi is not None):
        sys.exit("--tier 不能和 --uid/--from/--to 同时用（分层检索自己决定时间范围）")
    if a.tier and a.grep:
        sys.exit("--tier 本身就是按关键词检索，--grep 会重复过滤；去掉一个")

    db = Path(a.db) if a.db else default_db()
    if not db.exists():
        sys.exit(f"找不到 {db}，用 --db 指定 state.db 路径")

    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)

    if a.tier:
        tier_search(con, a.session, a.tier, a.limit, a.chars)
        con.close()
        return

    keep_all = False
    if a.uid:
        rows = con.execute(
            f"SELECT {COLS} FROM messages WHERE session_id=? AND message_uid LIKE ? ESCAPE '\\' "
            f"ORDER BY timestamp",
            (a.session, like_escape(a.uid) + "%")).fetchall()
        label = f"uid={a.uid}*"
    else:
        lo = 0 if a.lo is None else a.lo
        hi = a.hi  # None = 不设上限
        # 判据只看显式给的上限：默认值若设成 1e18 会把 id 查询误判成时间戳查询
        by_ts = lo >= 10**9 or (hi is not None and hi >= 10**9)
        hi_v = 10**18 if hi is None else hi
        if by_ts:
            rows = con.execute(
                f"SELECT {COLS} FROM messages WHERE session_id=? AND timestamp BETWEEN ? AND ? "
                f"ORDER BY timestamp",
                (a.session, lo, hi_v)).fetchall()
            label = f"时间 {fmt_ts(lo)} → {fmt_ts(hi_v) if hi_v < 10**18 else '现在'}"
        else:
            rows = con.execute(
                f"SELECT {COLS} FROM messages WHERE session_id=? AND id BETWEEN ? AND ? ORDER BY id",
                (a.session, lo, hi_v)).fetchall()
            label = f"id {lo}-{hi_v if hi is not None else '末尾'}"
            keep_all = (a.lo is not None or a.hi is not None)  # 按 id 区间查：保留全部副本（README 的说法）
    if a.grep:
        rows = [r for r in rows if a.grep in (r[4] or "")]
    con.close()

    raw = len(rows)
    rows = rows if keep_all else dedupe(rows)
    extra = f"，另有 {raw - len(rows)} 行副本" if raw > len(rows) else ""
    print(f"命中 {len(rows)} 条{extra}（session={a.session} {label}{' grep=' + a.grep if a.grep else ''}）")
    show(rows, a.limit, a.chars)


if __name__ == "__main__":
    main()
