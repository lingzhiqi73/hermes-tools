"""权重与状态。

单位：千分比整数（733 = 0.733），避免浮点漂移。

W = base - decayed + violations*UP
  decayed = (global_out - born_at) // DECAY_TOKEN_STEP * DOWN[kind]
  born_at 在「真再犯」时重置（衰减清零）

差点犯不进权重，只记事件（near_audit）：草稿与回答同出一个模型，
该声明没有独立来源；上限、递减、半额三种折扣都可被反推补齐，期望收益无法归零。

出池：W 降到 0 即自然出池，不设地板。

衰减的语义（DESIGN §2.2）
  条目有时效性是公理，不是待验证假设：条目只增不减时，任一条目的可达注入率必然趋近于零，
  权重、频率、容量三项同时失去意义。
  因此衰减承担容量管理，不承担相关性判定——「权重降低」不等于「已判定无关」。
  线性时间只是一种实现；触发频率或权重下限可以替代，更换时不需重新论证公理。
"""
from __future__ import annotations

import json
import logging
import re
import time
import contextlib
import os
import threading
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

CAP = 990
DECAY_TOKEN_STEP = 1000                        # 约一轮的输出量
BASE = {"L1-cons": 733, "L1-skill": 733, "L2": 467, "L3": 200}
UP   = {"cons": 150, "skill": 300}             # 真再犯（用户指出）
# NEAR 已停用（0.3.1）：差点犯不进权重，只写 events.jsonl 的 near_audit
DOWN = {"cons": 5,   "skill": 25}              # 每 DECAY_TOKEN_STEP 让位一档（容量管理，非相关性判定）

KINDS = ("cons", "skill")
_SELF = Path(__file__).resolve().parent          # .../plugins/<name>
STORE = _SELF.parents[1] / "projects" / _SELF.name / "store"
STATE = STORE / ".state.json"
INDEX = STORE / "index.md"
EVENTS = STORE / "events.jsonl"
EPOCH = STORE / ".epoch"          # 首次初始化标记：用来区分「首次运行」与「state 被删」
GLOBAL_KEY = "_global"
_missing_warned = False     # 首次缺 state 的告警只打一次


def _norm_kind(kind) -> str:
    return kind if kind in KINDS else "cons"



# ---------------- 并发 ----------------

_lk_guard = threading.RLock()      # 同线程可重入、跨线程串行
_lk_state = threading.local()      # 每线程自己的嵌套深度
_lk_handle = None


@contextlib.contextmanager
def _locked():
    """文件锁（Windows: msvcrt，其他: fcntl）+ 线程互斥。可重入。

    两个层次各管一件事：RLock 管同进程内的多线程，文件锁管多进程。
    深度必须按线程记：用全局计数会让第二个线程误以为自己在嵌套里，跳过加锁。
    """
    global _lk_handle
    with _lk_guard:                       # 整个临界区都在锁内
        depth = getattr(_lk_state, "d", 0)
        if depth == 0:
            STORE.mkdir(parents=True, exist_ok=True)
            _lk_handle = open(STORE / ".state.lock", "a+b")
            try:
                if os.name == "nt":
                    import msvcrt
                    _lk_handle.seek(0)
                    msvcrt.locking(_lk_handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(_lk_handle.fileno(), fcntl.LOCK_EX)
            except Exception as exc:
                logger.warning("weights: 取文件锁失败，继续执行（可能存在并发写）: %s", exc)
        _lk_state.d = depth + 1
        try:
            yield
        finally:
            _lk_state.d = depth
            if depth == 0 and _lk_handle is not None:
                try:
                    if os.name == "nt":
                        import msvcrt
                        _lk_handle.seek(0)
                        msvcrt.locking(_lk_handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(_lk_handle.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    _lk_handle.close()
                except Exception:
                    pass
                _lk_handle = None


# ---------------- 状态 ----------------

def load() -> dict:
    try:
        if STATE.exists():
            try:
                return json.loads(STATE.read_text(encoding="utf-8"))
            except Exception as exc:
                # 损坏时绝不覆盖：先移开，再从上一版恢复，避免把整个池子写成空
                bad = STATE.with_suffix(".corrupt")
                try:
                    STATE.replace(bad)
                except Exception:
                    pass
                logger.error("weights: state 损坏，已移到 %s: %s", bad.name, exc)
                prev = STATE.with_suffix(".prev")
                if prev.exists():
                    d = json.loads(prev.read_text(encoding="utf-8"))
                    save(d)
                    logger.warning("weights: 已从 .prev 恢复")
                    return d
                return {}
        if EPOCH.exists():
            logger.error("weights: state 丢失，但 .epoch 存在 —— 这不是首次运行，"
                         "历史衰减与计数已不可恢复（删 state 等于重置）")
        prev = STATE.with_suffix(".prev")
        if prev.exists() and INDEX.exists():
            # state 被删/写坏：宁可回退一版，也不要让所有条目重新出生
            logger.warning("weights: state 缺失，从 .state.prev 恢复（时间戳可能略有回退）")
            d = json.loads(prev.read_text(encoding="utf-8"))
            save(d)
            return d
        global _missing_warned
        if INDEX.exists() and not _missing_warned:
            _missing_warned = True
            logger.warning("weights: state 尚未建立（首次运行属正常），按空状态继续；已有条目的衰减从本轮起算")
        return {}
    except Exception as exc:
        # state 读失败会让所有条目退回默认值，权重全错且无声——必须留痕
        logger.warning("weights: state 读取失败，按空状态继续（权重将退回默认值）: %s", exc)
        return {}


def save(d: dict) -> None:
    with _locked():
        STATE.parent.mkdir(parents=True, exist_ok=True)
        if not EPOCH.exists():
            EPOCH.write_text(uuid.uuid4().hex, encoding="utf-8")
        try:                    # 留一版上一状态，供 load() 在文件丢失时恢复
            if STATE.exists():
                STATE.with_suffix(".prev").write_text(
                    STATE.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE)      # 原子替换，避免写一半被读到


def global_output_tokens() -> int:
    try:
        return int(load().get(GLOBAL_KEY, {}).get("out_tokens", 0))
    except Exception as exc:
        logger.warning("weights: 全局时钟读取失败，按 0 继续（衰减将失真）: %s", exc)
        return 0


def add_output_tokens(n: int) -> int:
    with _locked():
        d = load()
        g = d.setdefault(GLOBAL_KEY, {"out_tokens": 0})
        g["out_tokens"] = int(g.get("out_tokens", 0)) + max(0, int(n))
        save(d)
        return g["out_tokens"]


def _default(kind: str = "cons", g: int = None) -> dict:
    """g = 全局时钟快照；批量调用时传进来，避免每条各读一次文件。"""
    k = _norm_kind(kind)
    # acc 起步 1.0：新条目第一轮必露一次
    return {"base": BASE["L1-" + k], "kind": k,
            "born_at": global_output_tokens() if g is None else int(g),
            "violations": 0, "near": 0, "hits": 0, "acc": 1.0}


# ---------------- 计算 ----------------

def weight_permille(rec: dict, g: int = None) -> int:
    """g = 全局输出 token 数；不传就自己读一次（批量算时务必传，省 N 次文件读）"""
    base = int(rec.get("base", BASE["L1-cons"]))
    kind = _norm_kind(rec.get("kind", "cons"))
    born = int(rec.get("born_at", 0))
    if g is None:
        g = global_output_tokens()
    elapsed = max(0, g - born)
    decayed = (elapsed // DECAY_TOKEN_STEP) * DOWN[kind]
    up = int(rec.get("violations", 0)) * UP[kind]
    # near 不进权重：见 near_miss() 的说明
    return max(0, min(CAP, base - decayed + up))


def weight(rec: dict) -> float:
    return weight_permille(rec) / 1000.0


def all_weights() -> dict:
    """一次读 state、一次取时钟：weight() 逐条调会每条各读一次盘。"""
    d = load()
    g = int(d.get(GLOBAL_KEY, {}).get("out_tokens", 0))
    return {k: weight_permille(v, g) / 1000.0 for k, v in d.items() if k != GLOBAL_KEY}


# ---------------- 索引同步 ----------------

_SEP = re.compile(r"\s*·\s*")


# 权重写法：0.733 / .733 / 733（千分比整数）
_W_RE = re.compile(r"(?:\d+\.\d+|\.\d+|\d{1,3})\Z")


def _norm_w(s: str) -> str:
    """把各种权重写法统一成 "0.733"。无小数点按千分比整数处理。"""
    s = s.strip()
    if re.fullmatch(r"\d{1,3}", s):
        return "%.3f" % (int(s) / 1000.0)
    if s.startswith("."):
        return "0" + s
    return s


def parse_row(line: str):
    """解析 `id · summary · w · scene`。

    容忍人工编辑的常见写法：编号 1~4 位、权重 0.733/.733/733、scene 可缺省。
    summary 与 scene 都允许含 ·：从右往左找第一个权重段。
    返回 (eid, summary, w_str, scene) 或 None。
    """
    parts = [x.strip() for x in _SEP.split(line.strip())]
    if len(parts) < 3:
        return None
    if not re.fullmatch(r"\d{1,4}", parts[0]):
        return None
    w_idx = None
    for i in range(len(parts) - 1, 1, -1):      # 从右往左，跳过第一段(id)
        if _W_RE.match(parts[i]):
            w_idx = i
            break
    if w_idx is None:
        return None
    summary = " · ".join(parts[1:w_idx])
    scene = " · ".join(parts[w_idx + 1:]) if w_idx < len(parts) - 1 else ""
    return ("%04d" % int(parts[0]), summary, _norm_w(parts[w_idx]), scene)


def refresh_index(weights: dict = None) -> int:
    """按 state 重算所有条目的权重并写回 index.md。

    index.md 里有、state 里没有的条目，先用行内权重补一条 state 记录
    （否则它会「能注入但不衰减、不刷新、不计分」——静默的不一致）。
    """
    try:
        if not INDEX.exists():
            return 0
        try:
            raw = INDEX.read_text(encoding="utf-8").split("\n")
        except Exception:
            return 0

        # 先补齐 state，再统一算权重
        d = load()
        g0 = int(d.get(GLOBAL_KEY, {}).get("out_tokens", 0))   # 一次取好，别在循环里重复读盘
        added = 0
        for line in raw:
            pr = parse_row(line)
            if not pr:
                continue
            eid, _, w_str, _ = pr
            if eid in d or eid == GLOBAL_KEY:
                continue
            try:
                base = int(round(float(_norm_w(w_str)) * 1000))
            except Exception:
                base = BASE["L1-cons"]
            d[eid] = {"base": base, "kind": "cons", "born_at": g0,
                      "violations": 0, "near": 0, "hits": 0, "acc": 1.0}
            added += 1
        if added:
            save(d)

        ws = weights if weights is not None else all_weights()
        lines, n = [], 0
        for line in raw:
            pr = parse_row(line)
            if pr and pr[0] in ws:
                lines.append("%s · %s · %.3f · %s" % (pr[0], pr[1], ws[pr[0]], pr[3]))
                n += 1
            else:
                lines.append(line)
        tmp = INDEX.with_suffix(".tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        tmp.replace(INDEX)
        return n
    except Exception as exc:
        logger.warning("weights: refresh_index 失败，索引未更新: %s", exc)
        return 0


# ---------------- 事件 ----------------

def log_event(eid: str, kind: str, w: float = None, detail: dict = None) -> None:
    try:
        if w is None:                    # 只读一次 state：权重与时钟都从这份快照里取
            d = load()
            g = int(d.get(GLOBAL_KEY, {}).get("out_tokens", 0))
            rec_ = d.get(eid)
            w = weight_permille(rec_, g) / 1000.0 if rec_ else 0.0
        else:
            g = global_output_tokens()
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "id": eid, "event": kind,
               "w": w, "g": g}
        if detail:
            rec.update(detail)
        EVENTS.parent.mkdir(parents=True, exist_ok=True)
        with open(EVENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.debug("weights: 事件写入失败（不影响主流程）: %s", exc)


# ---------------- 变动入口 ----------------

def _bump(eid: str, field: str, reset_born: bool = False, refresh: bool = True) -> float:
    """记一次事件并返回新权重。

    refresh=False 时不刷新 index.md —— 批量结算（一次草稿命中 N 条）时
    每条都刷全表会做 N 次读写，调用方在最后统一 refresh_index 一次即可。
    """
    with _locked():
        d = load()
        g = global_output_tokens()                 # 全函数只读这一次
        r = d.get(eid)
        if r is None:
            r = d[eid] = _default(g=g)             # setdefault 会无条件求值 _default()
        r[field] = int(r.get(field, 0)) + 1
        if reset_born:
            r["born_at"] = g
        save(d)
        ws_milli = {k: weight_permille(v, g) for k, v in d.items() if k != GLOBAL_KEY}
        if refresh:
            refresh_index({k: v / 1000.0 for k, v in ws_milli.items()})
        w = ws_milli.get(eid, weight_permille(r, g)) / 1000.0
        log_event(eid, field, w, {field: r[field]})
        return w


def _append_event(eid: str, kind: str, w: float, g: int, detail: dict = None) -> None:
    """写一行事件，不读盘——时钟与权重由调用方算好传进来。"""
    try:
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "id": eid, "event": kind, "w": w, "g": g}
        if detail:
            rec.update(detail)
        EVENTS.parent.mkdir(parents=True, exist_ok=True)
        with open(EVENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.debug("weights: 事件写入失败（不影响主流程）: %s", exc)


def settle_batch(near_ids=(), obeyed_ids=(), refresh: bool = True) -> None:
    """一份草稿的多条判定：一次 load、一次 save、一次刷新。

    逐条调 hit()/near_miss() 会做 N 次读写；这里合并成一次。
    """
    with _locked():
        d = load()
        g = int(d.get(GLOBAL_KEY, {}).get("out_tokens", 0))
        changed = False
        for eid in dict.fromkeys(obeyed_ids):
            r = d.get(eid)
            if r is None:
                r = d[eid] = _default(g=g)
            r["hits"] = int(r.get("hits", 0)) + 1
            changed = True
            _append_event(eid, "hits", weight_permille(r, g) / 1000.0, g, {"hits": r["hits"]})
        for eid in dict.fromkeys(near_ids):
            r = d.get(eid)
            _append_event(eid, "near_audit", weight_permille(r, g) / 1000.0 if r else 0.0, g)
        if changed:
            save(d)
            if refresh:
                refresh_index({k: weight_permille(v, g) / 1000.0 for k, v in d.items() if k != GLOBAL_KEY})


def hit(eid: str, refresh: bool = True) -> float:
    """被读一次。不重置 born_at——否则越常读越不衰减。"""
    return _bump(eid, "hits", refresh=refresh)


def miss(eid: str, refresh: bool = True) -> float:
    """真再犯：用户指出。满额加成，并重置衰减计时。"""
    return _bump(eid, "violations", reset_born=True, refresh=refresh)


def near_miss(eid: str, refresh: bool = True) -> float:
    """差点犯：只记审计事件，不进权重。

    草稿与回答同出一个模型，这条声明没有独立来源；上限、递减、半额
    三种折扣都可被反推补齐，期望收益无法归零。因此不参与加权。
    refresh 保留只为调用方签名不变。
    """
    rec = load().get(eid)
    w = weight(rec) if rec else 0.0
    log_event(eid, "near_audit", w)
    return w


def tick(eid: str, tokens: int) -> float:
    """手动推进全局时钟（调试用）。推进后刷新整个 index 的显示权重。"""
    with _locked():
        add_output_tokens(tokens)
        g = global_output_tokens()
        ws = {k: weight_permille(v, g) / 1000.0 for k, v in load().items() if k != GLOBAL_KEY}
        refresh_index(ws)
        w = ws.get(eid, weight(load().get(eid, _default())))
        log_event(eid, "tick", w, {"tokens": int(tokens)})
        return w


_zero_warned: set = set()


def should_inject(eid: str, rec: dict) -> bool:
    """按权重决定本轮注不注入：累加器，确定性，长期频率收敛到 W。"""
    with _locked():
        d = load()
        created = False
        r = d.get(eid)
        if r is None:
            r = dict(rec)
            r.setdefault("acc", 1.0)
            d[eid] = r
            created = True
        g = int(d.get(GLOBAL_KEY, {}).get("out_tokens", 0))   # 用已读到的时钟，不再二次读盘
        wv = weight_permille(r, g) / 1000.0
        if wv > 0.0:
            _zero_warned.discard(eid)          # 复活后再归零要能重新告警
        elif eid not in _zero_warned:
            _zero_warned.add(eid)
            logger.warning("weights: 条目 %s 权重已归零，不再注入；要复活用 cli miss/add（%s）",
                           eid, INDEX)
        acc = float(r.get("acc", 1.0)) + wv
        take = acc >= 1.0
        if take:
            acc -= 1.0
        changed = created or abs(acc - float(r.get("acc", 1.0))) > 1e-9
        r["acc"] = round(acc, 6)
        if changed:                                 # 权重 0 且无变化：不写盘
            save(d)
        return take
