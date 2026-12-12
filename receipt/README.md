# receipt — 给 AI 的结论配一张收据

AI 说「已修复」「已验证」「查过了」，你没法判断这句话有没有依据。

这不是道德问题：模型没有「我验证过」这个可读的内部状态，它的自述是**生成**出来的，不是从证据里读出来的。
所以「请诚实」这类要求只能改措辞，改不了证据。

这个工具做一件更小的事：**让没有证据的结论显形**。

## 它做什么

脚本自己执行命令、自己算哈希、自己记账；agent 只提供 claim 和参数，**不提供证据本身**。

```
write_receipt.py   跑命令 / 算 md5 / 追加一行 jsonl
verify_receipts.py 只比字段，不读自然语言，输出五态判定
receipt_mcp.py     stdio MCP server，把上面两个包成三个工具
```

## 快速开始（命令行）

```bash
python scripts/write_receipt.py \
  --claim "baseline.py 可 import，不执行 argparse" \
  --file scripts/baseline.py \
  --run "python -c 'import baseline'" \
  --expect-exit 0

python scripts/verify_receipts.py          # 判定未判定的 claim
python scripts/verify_receipts.py --all    # 全部重判
python scripts/verify_receipts.py --stats  # 按状态/会话汇总
```

账本默认写到 `~/.receipt/`；也可以用 `RECEIPT_HOME` 指定目录。

## 作为 MCP server 使用

任意支持 MCP 的客户端都能接：

```json
{
  "mcpServers": {
    "receipt": {
      "command": "python",
      "args": ["/absolute/path/to/receipt_mcp.py"]
    }
  }
}
```

三个工具：

```
write_receipt  claim, run[], file[], expect_exit  → 返回 id
verify         对未判定的 claim 出判定
stats          按 verdict / 会话汇总
```

## 回执长什么样

```json
{"id":"5f1cc04ab30c4727","kind":"claim","protocol":"1.1","ts_utc":1797000000000,
 "session":"mcp-20261212_122634_19a219",
 "claim":"receipt_mcp.py 能 import write_receipt",
 "objects":[{"type":"file","path":".../receipt_mcp.py","md5":"9f3c…","lines":235}],
 "expect":{"exit_code":0},
 "evidence":[{"kind":"cmd","cmd":"python -c …","exit_code":0,
              "out_sha256":"…","out_tail":"…","seconds":0.4}],
 "status":"unverified"}
```

`status` 写入时一律是 `unverified`，由 verify 改，人不手写。

## 判定规则（只比字段）

```
unverified    没有 evidence
contradicted  expect.exit_code 与证据不符，或文件 md5 已变
unresolvable  文件不存在 / 路径不可解析
partial       有证据但有对象无法核对（如只给了路径没给 md5）
verified      全部对象与 expect 对上，且至少一条证据
```

## 能力边界（重要）

```
· 只查「有没有证据」，不查「证据对不对」
· 不重跑命令，证据可以是旧的
· 数字/哈希命中是字符串比对，可能有假阳
· claim 的措辞不参与判定，只有 objects / expect 参与
· 人工仍需读 evidence 本身，脚本只做分拣
```

换句话说：它降低「裸断言冒充结论」的概率，不保证结论正确。

## 平台注意

**Windows 上写 MCP server 必须锁定 UTF-8**。Python 在管道下默认用 locale 编码（cp936），
而 MCP 协议规定 UTF-8；宿主按 UTF-8 解码时中文会变成 `U+FFFD`。
`receipt_mcp.py` 启动时已调用 `sys.stdout.reconfigure(encoding="utf-8")`。

第三方 server 改不了时，可以在客户端配置里给它加 `env: {"PYTHONUTF8": "1"}`。

## 设计文档

协议、字段约束、修订记录在 `docs/receipt-protocol.md`（v1.1，含 mimo 工程复核后的 15 条修订）。

## 许可

MIT
