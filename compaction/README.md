# compaction — 压缩之后还能找回来

上下文满了，Hermes 会把老消息移出窗口、换成一段摘要。摘要里写着结论，不写"这段结论是从哪几条消息来的"。

于是你看到一句「Kite 开关节流实测 32.6s」，想查原始输出，没有入口。

## 先纠正一个误解

压缩**不删原文**。`state.db` 的 `messages` 表里一条不少，几百万字符都在。

丢的只是「摘要 → 消息」这条指针。所以这里要做的不是"更好更长的摘要"，是**把指针补回去**。

## 两件事

```
① 压缩时写下来源范围
   改 agent/context_compressor.py 四处，摘要末尾多一行：
   [本段覆盖 12-12 13:17:08 → 19:10:08（msg_t 1797052628–1797073808）]

② 给一个按 id / uid / 时间 / 关键词回查的脚本
   scripts/recall_compacted.py
```

## 快速开始

```bash
# 摘要末尾给了时间区间，直接查
python scripts/recall_compacted.py --session <sid> \
  --from 1797052628 --to 1797073808 --chars 200

# 摘要正文里的 [msg 7f6937bd] 是 message_uid 前 8 位
python scripts/recall_compacted.py --session <sid> --uid 7f6937bd

# 不知道在哪一层，让它从近到远找
python scripts/recall_compacted.py --session <sid> --tier "Kite 断流"
```

`--tier` 的顺序是 3 天 → 7 天 → 30 天 → 全量，哪层先命中就停，每层都报数。
四层全空会明说「四层都没命中」，不会返回一片空白让人以为脚本坏了。

## 它依赖什么

```
Hermes 的 state.db，messages 表这几列：
  id, session_id, role, timestamp, message_uid, content

只读打开（mode=ro），不写库。
```

`--db` 可以指定路径，默认读 `$HERMES_HOME/state.db`。

## 同一条消息会查出两行

state.db 里一条逻辑消息可能有多份物理副本（`message_uid` 相同、行 id 不同）。
脚本默认按 `(uid, content)` 合并，只留第一份，并在标题里写明「另有 N 行副本」。
要全部看到就按行 id 区间查，别用 `--uid`。

## 为什么要用 message_uid

`messages.id` 是物理行号，重新写入会变；`message_uid` 是第一次插入时铸的，跨重启、跨压缩、跨会话复制都不变。
所以摘要里的 `[msg 7f6937bd]` 取的是 uid 前 8 位，不是行 id。

（这一条我第一版写错了：找 `id` 和 `message_id` 两个键，都不存在，一路退到时间戳，绕了一圈才回到 uid。）

## 限制

```
· 摘要范围是机器算的 min/max，不代表每条都被读进摘要了（摘要会丢一部分记录）
· 秒级精度：同一秒的多条消息共享同一个 timestamp，区间能覆盖，单条引用会含糊
· 关键词检索是 LIKE 全表扫，会话几十万条时会慢
```

## 源码改动（要自己动手）

`agent/context_compressor.py` 的四处改动写在 `docs/compaction-span.md`，参照 hermes-agent 0.22.2。

仓库**不提供一键补丁**：

- 不放整份 `context_compressor.py`——它会跟你本地版本冲突，覆盖即毁
- 不做自动 patch 脚本——版本不匹配时正则容易改到错位置，那种破坏发生在宿主的源码树上

照 `docs/compaction-span.md` 里的函数名手动改，四处都必要，少一处链条就断。

`recall_compacted.py` 本身不依赖这四处改动，可以先用；没有标注时你得自己知道要查哪段时间。
