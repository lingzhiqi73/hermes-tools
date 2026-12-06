"""constraints — 约束层

设计见 projects/constraints/DESIGN.md。

每轮（pre_llm_call）：
  1. 读 store/l0.md 全文（≤1500 字，不可逆硬约束）
  2. 读 store/index.md，按权重决定哪些条目本轮露脸（频率制累加器）
  3. 拼成 <constraints> 块，追加进本轮 user 消息
  4. 要求模型先写草稿到 store/.draft.<sid>.md

回答发出前（transform_llm_output）：
  - 检查本轮是否写了草稿（新回合开始时清空，所以「文件存在且非空」即本轮写了；
    还要求至少一条三态行，否则按未对照处理）
  - 草稿读完即删（按会话分文件，删不到别人的）
  - 「差点犯」→ 只写事件日志 near_audit，不进权重（见 DESIGN 2.3）
  - 「相关已遵守」→ hit（只记次数）

fail-open：注入失败返回 None，不影响正常说话。
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_SELF = Path(__file__).resolve().parent          # .../plugins/<name>
ROOT = _SELF.parents[1] / "projects" / _SELF.name
STORE = ROOT / "store"
L0 = STORE / "l0.md"
INDEX = STORE / "index.md"
COUNTER = STORE / ".injected"

L0_MAX_CHARS = 1500
L1_MAX_CHARS = 1000
INDEX_MAX_ROWS = 15
EMPTY_TURN_TOKENS = 200     # 无正文轮次（纯工具调用）按这个数推进时钟，见 README 3.4

import itertools

_seq = itertools.count(1)
_turn_id: dict = {}      # sid -> 当前轮次号
_turn_kept: dict = {}    # sid -> {id: 带标记的行}，工具循环复用时连标记一起还原
_settled: dict = {}      # sid -> 已结算过的轮次号，防同轮重复结算
_pending: dict = {}      # sid -> 本轮还没写草稿（pre_tool_call 用）
_blocked: dict = {}      # sid -> 本轮已拦过几次（最多 1 次，之后放行）
_user_seen: dict = {}    # sid -> 已见过的 user 消息条数，用来分辨「新回合」与「同一轮被重放」


def _is_new_turn(history, sid: str = "") -> bool:
    """判断是否新回合。

    只看「最后一条是不是 user」不够：会话恢复/重试会把同一条 user 消息再送一次，
    那会被误判成新回合，把本轮草稿清掉。所以再看 user 消息条数有没有增加。
    """
    try:
        hist = history or ()
        if not hist:
            return True
        def _role(m):
            return m.get("role") if isinstance(m, dict) else getattr(m, "role", None)
        n_user = sum(1 for m in hist if _role(m) == "user")
        role = _role(hist[-1])
        if role in (None, ""):
            return True                       # 取不到角色，按新回合处理（保守）
        if role != "user":
            _user_seen[sid] = n_user          # 工具循环：记账但不推进
            return False
        seen = _user_seen.get(sid, 0)
        if n_user < seen:                     # 历史被压缩过，计数回落：重新对齐
            _user_seen[sid] = n_user
            return True
        if n_user == seen:
            return False                      # 同一条 user 被重放：不是新回合
        _user_seen[sid] = n_user
        return True
    except Exception:
        return True


def draft_path(sid: str) -> Path:
    """每个会话一个草稿文件，避免互相删。"""
    safe = re.sub(r"[^0-9A-Za-z_\-]", "_", str(sid or "-"))[:40]
    return STORE / (".draft.%s.md" % safe)


def _w():
    _p = str(Path(__file__).resolve().parent)
    if _p not in sys.path:
        sys.path.insert(0, _p)
    import weights as W
    return W


_read_cache: dict = {}      # str(path) -> ((mtime_ns, size, strip, trunc, cap), (text, orig, cut))


def _read(p: Path, cap: int, label: str, truncate: bool = True, strip_comments: bool = True):
    """读文件、可选去注释行。返回 (文本, 原始长度, 是否被截断)。

    strip_comments=False 用于 L0：那里的 # 行是正文，不是注释。
    带缓存：按 (mtime, size, 参数) 命中就直接返回，工具循环里不重复读盘。
    """
    try:
        if not p.exists():
            _read_cache.pop(str(p), None)
            return "", 0, False
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size, strip_comments, truncate, cap)
        hit = _read_cache.get(str(p))
        if hit and hit[0] == sig:
            return hit[1]
        raw = p.read_text(encoding="utf-8").strip()
        if not raw:
            return "", 0, False
        lines = raw.split("\n")
        if strip_comments:
            lines = [s for s in lines if not s.lstrip().startswith("#")]
        t = "\n".join(s.rstrip() for s in lines).strip()
        orig = len(t)
        if truncate and orig > cap:
            logger.warning("constraints: %s 超限 %d > %d 字", label, orig, cap)
            res = (t[:cap], orig, True)
        else:
            res = (t, orig, False)
        _read_cache[str(p)] = (sig, res)
        return res
    except Exception as exc:
        logger.warning("constraints: %s 读取失败，本轮不注入该层: %s", label, exc)
        return "", 0, False


_BOUNDARY = re.compile(r"<\s*/\s*constraints\s*>", re.I)


def _sanitize(text: str) -> str:
    """条目文本是自由文本（含模型自报），不得闭合定界块。

    只在渲染层做：store 里的原文保持不动，否则导出、审计、回读都会看到转义后的怪物。
    """
    return _BOUNDARY.sub("&lt;/constraints&gt;", text or "")


def _take_lines(rows: list, cap: int) -> list:
    """按行累加到 cap 为止，不切半行。

    用 break 不用 continue 是有意的：rows 已按权重降序，装不下就说明
    余下的行优先级更低，让它们让位比塞满杂项更重要。
    """
    out, total = [], 0
    for r in rows:
        if total + len(r) + 1 > cap:
            break
        out.append(r)
        total += len(r) + 1
    return out


def _frequency_filter(rows: list) -> list:
    """按权重决定本轮注不注入，并给有前科的加标记。"""
    try:
        W = _w()
        state = W.load()
    except Exception as exc:
        logger.warning("constraints: 频率判定不可用，本轮跳过索引注入（避免注入过期条目）: %s", exc)
        return []

    kept = []
    for r in rows:
        pr = W.parse_row(r)
        if not pr:
            kept.append(r)
            continue
        eid, summary, w_str, scene = pr
        rec = state.get(eid)
        if rec is None:
            try:
                w_milli = int(round(float(w_str) * 1000))
            except Exception:
                w_milli = W.BASE["L1-cons"]
            rec = {"base": w_milli, "kind": "cons",
                   "born_at": W.global_output_tokens(),
                   "violations": 0, "near": 0, "hits": 0, "acc": 1.0}
        try:
            take = W.should_inject(eid, rec)
        except Exception:
            take = True
        if take:
            marks = []
            n_miss = int(rec.get("violations", 0))
            if n_miss:
                marks.append("再犯%d" % n_miss)
            kept.append(r + ("　↑" + "/".join(marks) if marks else ""))
    return kept


def _sort_rows(rows: list, ws: dict) -> list:
    def key(r: str):
        try:
            pr = _w().parse_row(r)
        except Exception:
            pr = None
        if not pr:
            return 0.0
        return ws.get(pr[0], 0.0)
    return sorted(rows, key=key, reverse=True)


def on_pre_llm_call(session_id: str = "", conversation_history=None, **_ignored):
    sid = session_id or "-"
    try:
        new_turn = _is_new_turn(conversation_history, sid)
        try:
            _hist = conversation_history or ()
            _last = _hist[-1] if _hist else None
            _role = (_last.get("role") if isinstance(_last, dict)
                     else getattr(_last, "role", None))
            logger.info("constraints: turn=%s hist=%d last_role=%r last_type=%s",
                        new_turn, len(_hist), _role, type(_last).__name__)
        except Exception:
            pass
        if new_turn:

            if len(_turn_id) > 200:          # 长跑进程：太多会话时整体重置，序号全局自增不会冲突
                _turn_id.clear(); _turn_kept.clear(); _settled.clear()
                _pending.clear(); _blocked.clear(); _user_seen.clear()
            _turn_id[sid] = next(_seq)
            _pending[sid] = True          # 本轮还没写草稿
            _blocked[sid] = 0
            try:
                dp = draft_path(sid)
                # 上一轮的残留：只有新回合才清；同回合内的工具循环绝不动它
                if dp.exists():
                    try:
                        dp.unlink()
                        logger.info("constraints: 清掉上一轮残留草稿 %s（第 %s 轮开始时）",
                                    dp.name, _turn_id.get(sid))
                    except Exception:
                        pass
            except Exception:
                pass

        l0, l0_orig, _ = _read(L0, L0_MAX_CHARS, "L0 全文", strip_comments=False)
        idx, _, _ = _read(INDEX, L1_MAX_CHARS, "L1 索引", truncate=False)

        if idx:
            try:
                W = _w()
            except Exception:
                W = None
            rows = [r for r in idx.split("\n") if r.strip()]
            # 先按当前权重排序，再截断。反过来的话，第 16 位之后的高权条目
            # 会被直接丢掉，永远轮不到它——排序就是为了决定谁先被看见。
            ws = None
            try:
                ws = W.all_weights() if W is not None else None
                rows = _sort_rows(rows, ws) if ws is not None else rows
            except Exception:
                pass
            if len(rows) > INDEX_MAX_ROWS:
                logger.warning("constraints: 索引 %d 行 > 上限 %d，按权重取前 %d 行",
                               len(rows), INDEX_MAX_ROWS, INDEX_MAX_ROWS)
                rows = rows[:INDEX_MAX_ROWS]
            if new_turn:
                _turn_kept.pop(sid, None)
            cached = _turn_kept.get(sid) if W is not None else None
            if cached is not None and isinstance(cached, list):
                # 同回合内的工具循环：复用上次判定（含该行的标记），不再推进累加器
                kept = list(cached)
                logger.info("constraints: 工具循环，复用上轮判定 %d 条", len(kept))
            else:
                kept = _frequency_filter(rows)
                if W is not None:
                    # 存行本身而不是 id 映射：解析不出编号的行会全落在同一个键上，互相当掉
                    _turn_kept[sid] = list(kept)
                else:
                    logger.warning("constraints: weights 不可用，本回合不复用判定")
            try:
                kept = _sort_rows(kept, ws if ws is not None else _w().all_weights())
            except Exception:
                pass
            before = len(kept)
            kept = _take_lines(kept, L1_MAX_CHARS)
            if len(kept) < before:
                logger.warning("constraints: L1 预算 %d 字装不下 %d 条", L1_MAX_CHARS, before)
            logger.info("constraints: 本轮注入 %d/%d 条", len(kept), len(rows))
            idx = "\n".join(kept)

        if not l0 and not idx:
            logger.warning("constraints: L0 与索引都为空，本轮不注入（检查 %s 是否存在）", STORE)
            return None

        parts = ["<constraints>"]
        if l0:
            parts.append("硬约束（每轮必看，不可逆，违反即事故）：\n" + _sanitize(l0))
        if idx:
            parts.append(
                "已否定的方案索引（遇到相关场景，先用 read_file 读 store/<编号>.md 看当时为什么否掉；"
                "行尾写着「详见 skill:<名称>」的，按名称加载对应 skill 取细则）：\n" + _sanitize(idx)
            )
        parts.append(
            "**本轮必须先写草稿**：用 write_file 写到 " + str(draft_path(sid))
            + "\n格式：`## 打算怎么做` 一句话；`## 约束对照` 逐条三选一："
            "`编号：不相关` / `编号：相关已遵守` / `编号：差点犯→已改`。"
        )
        parts.append("</constraints>")

        # 计数器写失败不该拖垮注入
        try:
            n = int(COUNTER.read_text().strip() or "0") if COUNTER.exists() else 0
            COUNTER.write_text(str(n + 1), encoding="utf-8")
        except Exception:
            n = -1
        logger.info("constraints: 注入 L0=%d/%d 字, 索引=%d 行 (第 %s 次)",
                    len(l0), l0_orig, idx.count("\n") + 1 if idx else 0, n + 1 if n >= 0 else "?")
        return {"context": "\n\n".join(parts)}
    except Exception as exc:
        logger.warning("constraints pre_llm_call failed: %s", exc)
        return None


def _draft_written_this_turn(sid: str) -> bool:
    """本轮开始时草稿已被清空，所以「文件存在且非空」就等于「本轮写了」。

    只看 exists() 会被 `touch` 绕过——建个空文件就算交差了。
    """
    try:
        dp = draft_path(sid)
        if not dp.exists():
            return False
        return bool(dp.read_text(encoding="utf-8", errors="ignore").strip())
    except Exception:
        return False


def _absorb_draft(sid: str):
    """逐行解析草稿的「约束对照」，返回 (near_ids, obeyed_ids)。"""
    near, obeyed, unrelated = [], [], []
    try:
        dp = draft_path(sid)
        if not dp.exists():
            return near, obeyed, unrelated
        for line in dp.read_text(encoding="utf-8", errors="ignore").split("\n"):
            # 编号放宽到 1~4 位（模型可能写 "2：" 而不是 "0002："），
            # 分隔符也放宽（冒号/短横/顿号），统一补零成 4 位。
            # 允许行首的列表符（- * • 或 1. 1)）：模型常写成 markdown 列表，
            # 只认裸编号会把整份草稿判成「无有效对照行」。
            m = re.match(r"\s*(?:[-*•]\s*|\d{1,2}[.)]\s*)?(\d{1,4})\s*[:：\-—、]\s*(.*)$", line)
            if not m:
                continue
            eid, body = "%04d" % int(m.group(1)), m.group(2)
            if "差点犯" in body:
                near.append(eid)
            elif "相关已遵守" in body:
                obeyed.append(eid)
            elif "不相关" in body:
                unrelated.append(eid)
        if not near and not obeyed and not unrelated:
            logger.warning("constraints: 草稿里没解析出任何约束行（格式可能漂了）")
    except Exception as exc:
        logger.warning("constraints: 草稿解析失败 %s", exc)
    return near, obeyed, unrelated


def on_pre_tool_call(tool_name: str = "", args=None, session_id: str = "", **_ignored):
    """每轮最多拦一次，要求先写草稿。

    只拦一次是刻意的：拦到写为止会让任务卡死（模型换个参数重试也被挡）。
    拦一次的作用是把「写草稿」从建议变成一次可见的往返成本。
    """
    sid = session_id or "-"
    try:
        if not _pending.get(sid):
            return None
        a = args if isinstance(args, dict) else {}

        # 识别「这次调用是在写草稿」：不能只看 path 参数。
        # write_file 用 path，execute_code 用 code，terminal 用 command，
        # 只认 path 会把后两条正常路径误判成「没写草稿」再拦一次。
        blob = " ".join(str(v) for v in a.values() if isinstance(v, str)).replace("\\", "/")
        dp = draft_path(sid)
        # 只认完整路径或带会话 id 的文件名。裸 ".draft." 太松：
        # 一次 grep .draft. 就能让整轮后续调用全部放行。
        if str(dp).replace("\\", "/") in blob or dp.name in blob:
            _pending[sid] = False
            logger.info("constraints: 识别到写草稿的调用 %s，放行", tool_name)
            return None

        # 草稿已经在：放行
        if _draft_written_this_turn(sid):
            _pending[sid] = False
            return None

        # 本轮拦过一次了：放行（避免卡死）
        if _blocked.get(sid, 0) >= 1:
            _pending[sid] = False
            logger.info("constraints: 本轮已拦过一次，放行 %s", tool_name)
            return None

        _blocked[sid] = 1
        logger.info("constraints: 拦下 %s，要求先写草稿", tool_name)
        return {
            "action": "block",
            "message": ("先写草稿到 " + str(draft_path(sid))
                        + "\n格式：`## 打算怎么做` 一句话；`## 约束对照` 逐条三选一："
                        "`编号：不相关` / `编号：相关已遵守` / `编号：差点犯→已改`。"),
        }
    except Exception as exc:
        logger.warning("constraints: pre_tool_call 失败，放行: %s", exc)
        return None


def on_llm_output(response_text: str = "", session_id: str = "", **_ignored):
    """transform_llm_output: 回答发出前检查本轮草稿，并结算。同一轮只结算一次。"""
    sid = session_id or "-"
    try:
        turn = _turn_id.get(sid)
        if turn is None:
            # pre_llm_call 没跑过（或抛异常）：用自增序号兜底。
            # 否则 turn 恒为 None，_settled 的判等永远 False，
            # 同一轮会被反复结算 —— 草稿第一次结算后已删，
            # 第二次就判「没写草稿」再追加一条标注，重复叠加。
            turn = _turn_id[sid] = next(_seq)
        if _settled.get(sid) == turn:
            return response_text          # 本轮已结算过，不重复加警告
        _settled[sid] = turn
    except Exception:
        pass
    try:
        try:
            W = _w()
            # 字符数当 token 数：中文≈1 字 1~2 token，英文≈4 字符 1 token。
            # 这里拿不到真实 usage，只是估算——衰减尺度整体偏一点不影响相对速度。
            n_tok = len(response_text or "")
            if n_tok == 0:
                n_tok = EMPTY_TURN_TOKENS   # 纯工具调用轮：不加步长会让衰减在工具密集会话里停摆
            W.add_output_tokens(n_tok)
        except Exception:
            W = None

        ok = _draft_written_this_turn(sid)
        near, obeyed, unrelated = _absorb_draft(sid) if ok else ([], [], [])
        no_verdict = False
        if ok and not (near or obeyed or unrelated):
            # 文件写了但一条三态行都没有：不算对照过，等同于没写
            no_verdict = True
            ok = False

        if ok and W is not None:
            try:                                   # 一次 load、一次 save、一次刷新
                W.settle_batch(near, [e for e in dict.fromkeys(obeyed) if e not in near])
            except Exception as exc:
                logger.warning("constraints: 批量结算失败 %s", exc)
            if near:
                logger.info("constraints: 草稿自认差点犯 %s（仅审计，不进权重）", ",".join(dict.fromkeys(near)))
            if obeyed:
                logger.info("constraints: 草稿声明相关已遵守 %s", ",".join(dict.fromkeys(obeyed)))

        if ok:
            deleted = False
            try:
                draft_path(sid).unlink(missing_ok=True)   # 写完即删
                deleted = True
            except Exception as exc:
                logger.warning("constraints: 删草稿失败 %s", exc)
            logger.info("constraints: 草稿已结算 near=%d obeyed=%d 已删=%s",
                        len(set(near)), len(set(obeyed)), deleted)
            return response_text

        logger.warning("constraints: 本轮%s (sid=%s)",
                       "草稿无有效对照行" if no_verdict else "没写草稿", sid)
        if "【约束层】" in (response_text or ""):
            # 正文里已经带了这行（模型照抄注入里的措辞，或宿主已加过）——
            # 再加一次就变成两行一样的，真假难辨。
            logger.warning("constraints: 正文已有【约束层】字样，不再追加 (sid=%s)", sid)
            return response_text
        return response_text + "\n\n【约束层】本轮未写草稿，约束未经对照。"
    except Exception as exc:
        logger.warning("constraints transform_llm_output failed: %s", exc)
        return response_text


def register(ctx):
    logger.info("constraints: registered (约束层)")
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("transform_llm_output", on_llm_output)
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
