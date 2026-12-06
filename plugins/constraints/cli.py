"""constraints 条目管理

用法：
  python cli.py ls
  python cli.py add "一句话" --scenario "什么时候该看" [--kind skill|cons] [--body-file f.md]
  python cli.py rm 0004
  python cli.py hit 0001          # 读了一次
  python cli.py miss 0001         # 又犯了
  python cli.py tick 0001 50000   # 消耗了 5 万 token
  python cli.py sync              # 按权重重排 index.md
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import weights as W

STORE = W.STORE
INDEX = STORE / "index.md"
MAX_ROWS = 15
HEADER = """# L1 索引（每轮注入，≤1000 字 / ≤15 行）
# 格式：编号 · 一句话 · 权重 · 触发场景
# 命中场景时用 read_file 读 store/<编号>.md

"""


def _rows() -> list:
    if not INDEX.exists():
        return []
    out = []
    for line in INDEX.read_text(encoding="utf-8").split("\n"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        out.append(s)
    return out


def _write_rows(rows: list) -> None:
    INDEX.write_text(HEADER + "\n".join(rows) + "\n", encoding="utf-8")


def _next_id(rows: list) -> str:
    # 编号 1~4 位：人工写的 "5 · ..." 也要能算进最大编号，否则会生成重复 id
    ids = [int(m.group(1)) for r in rows if (m := re.match(r"^\s*(\d{1,4})\b", r))]
    return "%04d" % (max(ids, default=0) + 1)


def _clean(s: str, field: str) -> str:
    """把正文里的 · 换成 /：· 是字段分隔符，混进内容会让整行解析失败。"""
    if "·" in s:
        print("⚠ %s 里有「·」（字段分隔符），已换成「/」" % field, file=sys.stderr)
        s = s.replace("·", "/")
    if "\n" in s or "\r" in s:
        print("⚠ %s 里有换行，已换成空格" % field, file=sys.stderr)
        s = s.replace("\r", " ").replace("\n", " ")
    return s.strip()


def cmd_add(a) -> None:
    a.summary = _clean(a.summary, "summary")
    a.scenario = _clean(a.scenario, "scenario")
    rows = _rows()
    eid = _next_id(rows)
    rec = W._default(a.kind)          # 把 base/kind 落到 .state.json，index.md 只是显示
    w = W.weight(rec)
    st = W.load(); st[eid] = rec; W.save(st)
    rows.append("%s · %s · %.3f · %s" % (eid, a.summary, w, a.scenario))
    _write_rows(rows)
    body = Path(a.body_file).read_text(encoding="utf-8") if a.body_file else (
        "# %s · %s\n\n**日期** （填）\n**提出者** （填）\n**被谁否** （填，带原话）\n\n"
        "## 当时的方案\n\n\n## 为什么不行\n\n\n## 现在的做法\n\n" % (eid, a.summary)
    )
    (STORE / (eid + ".md")).write_text(body, encoding="utf-8")
    print("已加 %s（%d 行）" % (eid, len(rows)))
    if len(rows) > MAX_ROWS:
        print("⚠ 索引 %d 行超过 %d，注入时会截断" % (len(rows), MAX_ROWS))


def _norm_id(s) -> str:
    """编号归一化：1 / 01 / 0001 都当成 0001。与 parse_row 的返回值对齐。"""
    s = str(s or "").strip()
    return "%04d" % int(s) if s.isdigit() else s


def _has_id(row: str, eid: str) -> bool:
    pr = W.parse_row(row)
    return bool(pr) and pr[0] == _norm_id(eid)


def cmd_rm(a) -> None:
    eid = _norm_id(a.id)
    old = _rows()
    rows = [r for r in old if not _has_id(r, eid)]
    if len(rows) == len(old):
        print("没有 %s 这条" % a.id, file=sys.stderr)
        raise SystemExit(1)
    _write_rows(rows)
    f = STORE / (eid + ".md")
    if f.exists():
        f.unlink()
    st = W.load(); st.pop(eid, None); W.save(st)
    print("已删 %s（剩 %d 行）" % (eid, len(rows)))


def cmd_ls(a) -> None:
    for r in _rows():
        print(r)


def _upd(a, fn) -> None:
    eid = _norm_id(a.id)
    # 条目必须已经存在，否则就是打错编号——不要凭空建一条
    if not any(_has_id(r, eid) for r in _rows()):
        print("没有 %s 这条，先 ls 看看编号" % a.id, file=sys.stderr)
        raise SystemExit(1)
    w = fn(eid)                       # weights 里已经同步过 index 了
    W.refresh_index()                 # 顺手把其他条目的显示值也刷新（时钟推过）
    print("%s → W=%.3f（索引已同步）" % (eid, w))


def cmd_sync(a) -> None:
    """按权重降序重排 index.md，只影响落盘顺序，不影响注入（注入时现排）。
    作用是让 `ls` 和文件本身也反映当前优先级，便于人工检查。"""
    rows = _rows()
    ws = W.all_weights()

    def key(r):
        pr = W.parse_row(r)
        return ws.get(pr[0], 0.0) if pr else 0.0

    new = sorted(rows, key=key, reverse=True)
    if new == rows:
        print("顺序无变化（%d 行）" % len(rows)); return
    _write_rows(["%s" % r for r in new])
    print("已重排（%d 行）" % len(new))


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("add"); p.add_argument("summary")
    p.add_argument("--scenario", required=True)
    p.add_argument("--kind", choices=["cons", "skill"], default="cons")
    p.add_argument("--body-file", default=None)
    p.set_defaults(fn=cmd_add)

    p = sub.add_parser("rm"); p.add_argument("id"); p.set_defaults(fn=cmd_rm)
    p = sub.add_parser("ls"); p.set_defaults(fn=cmd_ls)
    p = sub.add_parser("hit"); p.add_argument("id"); p.set_defaults(fn=lambda a: _upd(a, W.hit))
    p = sub.add_parser("miss"); p.add_argument("id"); p.set_defaults(fn=lambda a: _upd(a, W.miss))
    p = sub.add_parser("tick"); p.add_argument("id"); p.add_argument("tokens", type=int)
    p.set_defaults(fn=lambda a: _upd(a, lambda i: W.tick(i, a.tokens)))
    p = sub.add_parser("sync"); p.set_defaults(fn=cmd_sync)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
