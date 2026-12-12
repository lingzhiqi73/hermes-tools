# 回执协议 + 核对脚本（设计）

状态：设计稿，未实现 | 2026-12-12 | 讨论产出，非定论

## 一、要解决什么

agent 说"已修复""已验证""查过了"，人无法判断这句有没有依据。
不是道德问题：模型没有"我验证过"这个可读的内部状态，自述是生成出来的。
所以不能要求它诚实，只能让"没有证据的结论"显形。

不解决的问题：结论是否正确、证据是否充分。只管"这句有没有附证据"。

## 二、两个对象

```
Claim     一句结论：已修复 X / 测试通过 / 文件已写入 / 统计为 N
Evidence  一条可复核的材料：命令 + 输出 + 退出码 + 时间；或文件 diff / md5
```

一条 claim 可以带 0..n 条 evidence。带 0 条 = 裸断言，合法但会被标出来。

## 三、回执格式（jsonl，一行一条，append-only）

```json
{"ts":"2026-12-12T12:20:00","session":"20261029_185130_63751d",
 "claim":"baseline.py 已加 __main__ 守卫，import 不再执行 argparse",
 "evidence":[{"kind":"cmd","cmd":"python -c 'import baseline'","exit_code":0,
              "output_hash":"sha256:ab12…","output_tail":"…"},
             {"kind":"file","path":"scripts/baseline.py","md5":"9f3c…","lines":212}],
 "status":"unverified"}
```

字段约束：

```
ts         UTC+8 本地时间，字符串
session    真实会话号；不得取 HERMES_SESSION_ID（工具 shell 里它是每次调用新起的）
claim      一句，含具体对象与结果；禁止"已处理""已完成"这类无对象的词
evidence   kind ∈ {cmd, file, url, sql, quote}
cmd        必须带 exit_code；无 exit_code 的命令不计为证据
file       必须带 path + md5 或 diff
quote       必须带 source（文件路径+行号 或 url）+ 原文片段
status     写入时一律 "unverified"，由核对脚本改，人不手写
```

## 四、核对脚本行为

输入：receipts.jsonl + 当前工作目录
输出：同一文件追加一行 status 更新，或单独 verdicts.jsonl

机械比对规则（每条 claim 独立判定）：

```
1  抽标识符   从 claim 里抽 路径 / 文件名 / 数字 / 哈希 / 行号
2  逐个查     a) 路径在 evidence 里出现且文件存在        → hit
              b) 数字在 evidence 的 output 里出现         → hit
              c) 哈希与 evidence 里的 md5/sha256 一致     → hit
              d) 命令 exit_code == 0 且 claim 声称"通过"  → hit
              e) 都没命中                                 → miss
3  判定       全部 hit 且至少一条 evidence  → verified
              有 miss 但 evidence 非空        → partial
              evidence 为空                   → unverified
              evidence 与 claim 直接矛盾（如声称通过但 exit_code≠0） → contradicted
```

不做的事：不判断证据是否充分、不判断结论是否成立、不重跑命令。

## 五、为什么不是 skill

```
skill / prompt   告诉它该写回执      靠记得，靠自觉，实测反复失效
hook / gate      不让它不带回执就过   有效，但要宿主支持，不可移植
账本 + 脚本      事后能查谁没带证据   不依赖自觉、不依赖宿主，可开源
```

开源的应是第三层。它不能实时拦，但能让人只读账、不读自述。

## 六、能力边界（写在 README 开头，别让人误解）

```
· 只能查"有没有证据"，不能查"证据对不对"
· claim 措辞变体可能漏抽标识符 → 漏报，不是错判
· 数字命中是子串匹配，可能假阳（别的数字恰好相同）
· 不重跑命令，证据可以是旧的；时间戳只提示不阻断
· 人工仍需读 evidence 本身，脚本只做分拣
```

## 七、落地顺序

```
1  格式定稿 + 一个 write_receipt.py（10 行，append 一行 jsonl）
2  verify_receipts.py（约 100 行，上面五条规则）
3  用一周真实任务跑，统计：裸断言数 / partial 数 / contradicted 数
4  数字说话再决定要不要接进 hook
```

## 八、与已有东西的关系

```
gen_gate.py       已有"命令 + 退出码 + 账本"，是 cmd 类证据的实现样例
baseline.py       已有 md5 锚定，是 file 类证据的实现样例
card_hits.jsonl   已有 append-only 账本写法，格式可直接照抄
约束层            pre_tool_call 只在调工具时触发；纯文本轮无拦截点（见第九节）
```

## 九、未决：纯文本轮怎么处理

问题：一轮只输出文字、不调用任何工具时，pre_tool_call 不触发，草稿/回执机制完全够不到。

三个候选：

```
A  每轮强制先调一次工具写草稿 txt
   能覆盖"有工具调用的轮"，覆盖不了"纯回答轮"——因为强制本身只能写在 prompt 里
   代价：每轮一次写盘 + 诱发为写而写

B  pre_llm_call 里检查上一轮是否写过草稿，没有就注入提醒
   不需要工具调用即可触发；但只能提醒，不能阻止生成

C  把回执嵌进第一个工具调用（不额外建文件）
   第一件事是读/跑/写时，同一次调用里带上 claim+evidence
   纯文本轮仍漏，但成本和形式主义最低
```

倾向：B + C 组合，不做 A。理由是 A 的强制只能靠提示实现，而"靠提示"正是失效的那一层。

## 十、通用载体：MCP server

本地靠 hook，跨宿主只能靠一个所有客户端都能调的东西。MCP 是目前唯一现成的选择。

```
receipt-mcp（一个进程，三个工具）
  write_receipt(claim, evidence[])   → 追加一行 jsonl，返回 id
  verify(session_id)                 → {verified, partial, unverified, contradicted, missing}
  stats(days=7)                      → 裸断言比例，按会话/按天
```

为什么不是插件：

```
插件     需要宿主支持专有 hook（pre_tool_call 等），每个宿主写一份
MCP      协议层标准，Claude Desktop / Cline / Cursor / Hermes 都能调
两者     共用同一份回执格式；插件是本地加强，MCP 是通用下限
```

它比 skill 强在哪：**不调会留一个空洞。**

```
skill     不写就没有任何痕迹
MCP       会话头写了 session_start，尾部没有 session_end 或没有任何 write_receipt
          → 账上是一个可数的洞
```

它比 skill 弱在哪：仍然靠 agent 主动调。没有调用就没有记录，机制不产生强制力，只产生可统计性。

## 十一、空账的二义性与会话头尾

没有头尾标记时，“账里没有这条 claim”有两种解释，无法区分：

```
A  这轮确实没有证据（该报）
B  这轮压根没接入协议（不该报）
```

解法：会话开始写 `{"kind":"session_start","session":…,"agent":…,"protocol":"1.0"}`，
结束写 `session_end`。判据：

```
有 start 有 end 无 write_receipt   → 本会话零回执，视为全部裸断言（B 已排除）
有 start 无 end                    → 会话异常结束，账不完整，标 incomplete
无 start                          → 未接入，不计入统计（但要在 stats 里单独报"未接入会话数"）
```

**这条是让统计有意义的前提**：分子分母都得能分开，否则“裸断言率”会被未接入的会话稀释成假低。

## 十二、MCP 侧的实现约束（写下来防止后面忘）

```
追加写     一个进程内串行 append + fsync；多客户端并发同一文件必须加文件锁
           否则两行会交错，jsonl 直接坏行
会话号     不能取环境变量（工具 shell 里每次调用都会变）；由调用方显式传
证据大小   命令输出只存 tail 2KB + sha256 全量哈希，避免账本膨胀
隐私       输出里可能有密钥；写入前过一遍已知模式（sk- / ghp_ / AKIA / 私钥头）
时间       存本地时间字符串 + epoch 两个字段，排序用 epoch，人读用字符串
版本       protocol 字段固定；加字段不许改名，只能加，旧读方忽略未知字段
```

## 十三、v1.1 修订（依 mimo 工程复核，2026-12-12）

第三节的 schema 与第四节的自然语言抽取规则被本节取代，前两节保留作背景。

### 13.1 claim 必须结构化，不做 NLP

```
{"id":"<uuid>","kind":"claim","ts_utc":1797...,"session":"<handle>","protocol":"1.1",
 "claim":"human readable 一句话，仅展示用",
 "objects":[{"type":"file","path":"C:/…/baseline.py","md5":"9f3c…","lines":212},
            {"type":"metric","name":"exit_code","value":0}],
 "expect":{"exit_code":0},
 "evidence":[{"kind":"cmd","cmd":"python -c 'import baseline'","exit_code":0,
              "out_sha256":"…","out_tail":"…","idempotency":"<session+seq>"}],
 "status":"unverified"}
```

核对只比 `objects` 与 `expect`，**不解析 claim 文本**。自然语言里的措辞变体不再影响判定（mimo 第 4、6 条）。

### 13.2 verdict 分文件，不往同一 jsonl 追加

```
receipts.jsonl         只写 claim（append-only，不改行）
verdicts.jsonl         只写判定，用 id 回连
```

理由：混行会让读方把 verdict 当 claim 计数（第 2 条）。行号在并发与崩溃下不稳定，不能做 join 键（第 1 条）。

### 13.3 session 由 server 写，不由 agent 写

```
server 在连接建立时写 session_start，断开时写 session_end
agent 无权也不需要调用
```

否则“空账二义性”的解法依赖最不可信的一环（第 10 条）。
`write_receipt` 使用 server 回传的会话句柄，不接受 agent 自报的裸字符串（第 12 条）。

### 13.4 判定规则修订

```
数字命中      必须带 token 边界，且与该条 evidence 的 path 同现；
              单独命中降级 weak-hit，不足以支撑 verified（第 5 条）
矛盾判定      只比 expect 字段（如 exit_code），不做关键词判断（第 6 条）
路径          强制绝对路径或声明 root；超出 root 或跨机器 → unresolvable（第 11 条）
重复写入      带 idempotency key（session+seq），server 去重后落盘（第 13 条）
时间          存 UTC epoch ms + 带 offset 的 ISO8601；排序只用 epoch；
              跨机偏差超阈值标 clock_skew（第 14 条）
```

### 13.5 证据完整性：说清楚做不到什么

```
out_tail 与 out_sha256 之间没有可计算关系 → tail 不可自证
哈希只用于存在性与去重，不用于跨端比对
脱敏在哈希之前（先脱敏再算哈希），否则密钥已落盘（第 8 条）
```

这条必须写进 README 的能力边界，否则会被当成“证据链完整”。

### 13.6 并发

```
单 MCP 进程内串行不够：多宿主会各起一个进程写同一文件
用跨进程文件锁（msvcrt.locking / fcntl.flock），锁覆盖整个读-改-写
```

### 13.7 砍掉的章节

```
第五节（为什么不是 skill）   → 移入讨论存档，正文只留结论表
第八节（与已有东西的关系）   → 只留映射表
第九节（三候选讨论）        → 正文保留一句"取 B+C，不做 A"，其余移存档
```

理由：选型论证与未决讨论不是协议，留着会让实现者把“倾向”当规范（第 15 条）。
