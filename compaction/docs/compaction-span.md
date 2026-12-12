# 压缩摘要带来源标注：四处改动

目标是让摘要末尾多一行「这段覆盖了哪些消息」，其余行为不变。

改的是 `agent/context_compressor.py`。下面按执行顺序写，四处都必要——少一处链条就断。

参照版本：hermes-agent 0.22.2。行号会随版本变，用函数名定位。

## ① compress() 入口：给每条消息打标记

```python
# 两个标记各管一件事：
#   _mid = 可回查的身份，优先 Hermes 自带的 message_uid（跨重启、跨压缩都稳定）
#   _mts = 时间戳，只用于把覆盖范围显示成人能读的时间段
for _i, _m in enumerate(messages):
    if not isinstance(_m, dict):
        continue
    if "_mid" not in _m:
        _m["_mid"] = (_m.get("message_uid") or _m.get("id")
                      or _m.get("message_id") or _m.get("timestamp") or _i)
    if "_mts" not in _m:
        _t = _m.get("timestamp")
        try:
            _m["_mts"] = int(float(_t)) if _t is not None else None
        except Exception:
            _m["_mts"] = None
```

`message_uid` 定义在 `agent/message_metadata.py:31`，是「第一次插入时铸一次、之后每份拷贝都保留」的稳定标识。

## ② 序列化进摘要输入：每条带上前缀

```python
parts.append(f"[msg {str(msg.get('_mid', '?'))[:8]}] [{role.upper()}]: {content}")
# tool 分支同样加前缀
parts.append(f"[msg {str(msg.get('_mid', '?'))[:8]}] [TOOL RESULT {msg.get('tool_call_id', '')}]: {content}")
```

取前 8 位是为了不把 32 位 UUID 灌进摘要 prompt。

## ③ 算覆盖范围

在 `_generate_summary` 返回摘要之前：

```python
_ts = [m.get("_mts") for m in turns_to_summarize if isinstance(m, dict)]
_ts = [x for x in _ts if isinstance(x, (int, float)) and not isinstance(x, bool)]
if _ts:
    import math as _math
    _span = (int(_math.floor(min(_ts))), int(_math.ceil(max(_ts))))
else:
    _uids = [m.get("_mid") for m in turns_to_summarize
             if isinstance(m, dict) and m.get("_mid") is not None]
    _span = (_uids[0], _uids[-1]) if _uids else None
return self._with_summary_prefix(summary, span=_span)
```

min 向下取整、max 向上取整：时间戳带小数，直接用 int() 截断会让回查时漏掉边界那几条。

## ④ 写进摘要前缀

```python
@staticmethod
def _fmt_span(span) -> str:
    a, b = span[0], span[1]
    if isinstance(a, str) or isinstance(b, str):
        return f"msg {str(a)[:8]} … {str(b)[:8]}"
    try:
        lo, hi = int(a), int(b)
    except Exception:
        return f"msg {a}–{b}"
    if lo >= 10**9:
        import time as _time
        try:
            ta = _time.strftime("%m-%d %H:%M:%S", _time.localtime(lo))
            tb = _time.strftime("%m-%d %H:%M:%S", _time.localtime(hi))
            return f"{ta} → {tb}（msg_t {lo}–{hi}）"
        except Exception:
            pass
    return f"msg {lo}–{hi}"

@classmethod
def _with_summary_prefix(cls, summary: str, span=None) -> str:
    text = cls._strip_summary_prefix(summary)
    if not text:
        return SUMMARY_PREFIX
    out = f"{SUMMARY_PREFIX}\n{text}"
    if span:
        out += (f"\n\n[本段覆盖 {cls._fmt_span(span)}；原文仍在 state.db，"
                f"可用 scripts/recall_compacted.py 回查]")
    return out
```

放在正文末尾而不是前缀后面，是为了不破坏 `_starts_with_summary_prefix` 的识别。

## 三个坑（第一版都踩了）

### 1. 键名错，整条链退化成时间戳

第一版写的是 `_m.get("id") or _m.get("message_id")`。这两个键在消息 dict 里**都不存在**，于是一路退到 `timestamp`。

现象：摘要里出现 `[本段覆盖 msg 1797052628–1797073808]`——一串 17 亿的数字，人读不出是几点，而且是秒级精度。

修法：优先取 `message_uid`（`agent/message_metadata.py` 里定义的那个），时间戳单独存 `_mts` 供显示。

### 2. 类型混用会把整次压缩打回 fallback

`_mid` 可能是 int，也可能是 str（id 是字符串时转换失败、原值保留）。
`min([1, "abc", 17.9])` 直接 `TypeError`，异常被 `except` 捕获后走 `_on_summary_failure`——**整次压缩降级**。

修法：过滤成只留 `int`/`float`，且排除 `bool`（`True` 会被当 1）。

### 3. 默认值把查询模式判反

回查脚本第一版 `--to` 默认 `10**18`，判据是 `hi >= 10**9` 就当时间戳查询。
于是 `--from 47008`（只给下限）被当成时间戳查询，返回整个会话 9849 条。

修法：默认 `None`，判据只看「用户显式给的上限」。

## 改完怎么验

```bash
python -c "import py_compile; py_compile.compile('agent/context_compressor.py', doraise=True)"

# 直接调，不进 LLM
python -c "
import sys; sys.path.insert(0,'.')
from agent.context_compressor import ContextCompressor as C
print(C._with_summary_prefix('x', span=(1797052628,1797073808))[-110:])
"
```

然后等一次真实压缩，看摘要末尾有没有那行，数字能不能用 `recall_compacted.py` 查回来。
