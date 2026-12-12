# hermes-tools

Hermes 插件与工具的源码集合。每个工具一个目录，互不依赖。

## constraints（约束层）

把「已经否掉的方案」放进上下文，让 agent 在重犯之前看见它。

### 解决什么

上下文压缩与注意力分散会吃掉「这条走过、不行」的记忆。模型于是把否掉的方案再提一遍，把改错过的地方再改一遍。

本插件不修压缩，也不修注意力。它只做一件事：每轮把一小段索引放进上下文——几行摘要，权重决定哪几条这一轮露脸；命中场景时，模型自己去读条目正文。

### 机制

```
每轮      注入 L0 硬约束全文 + 按权重抽出的条目索引
动手前    要求先写草稿，逐条标注「不相关 / 已遵守 / 差点犯」
回答前    读草稿、结算、删草稿
```

权重只由三样东西决定：创建时的基准值、时间衰减、真再犯。草稿里的自报判定不进权重——那是同一个模型对自己的评价，没有独立来源。

### 安装

```bash
git clone https://github.com/lingzhiqi73/hermes-tools.git
cp -r hermes-tools/plugins/constraints <你的 Hermes>/plugins/
cp -r hermes-tools/projects/constraints <你的 Hermes>/projects/
```

重启后看日志是否出现 `constraints: registered (约束层)`。

然后在三处填内容，模板在 `projects/constraints/store/`：

| 文件 | 写什么 |
|---|---|
| `l0.md` | 不可逆约束，一行一条 |
| `index.md` | 条目索引：`编号 · 摘要 · 权重 · 触发场景` |
| `<编号>.md` | 条目正文：当时的方案、为什么不行、现在的做法 |

### 三条限制

**一、不防新错。** 只防「这条走过、被否了，又在走」。新出现的错误不在职责内。

**二、权重不学习。** 自报判定不进权重，因为声明与回答同出一个模型。权重只由基准值、时间衰减、人工确认的再犯驱动。要让某条重新活跃，用 CLI 手动加。

**三、纯文字轮次拦不住。** 拦截发生在工具调用之前；没有工具调用的轮次只能事后标注，无法阻止。这是 hook 的结构限制，不是实现问题。

### 文档

- `projects/constraints/README.md` — 使用者文档
- `projects/constraints/DESIGN.md` — 设计依据与被排除的方案
- `projects/constraints/store/README.md` — 内容填在哪里

## receipt（回执）

让没有证据的结论显形：脚本自己执行命令、自己算哈希、自己记账，agent 只提供 claim 和参数。
判定只比结构化字段，输出五态。见 `receipt/README.md`。

## compaction（压缩回查）

压缩不删原文，只丢「摘要 → 消息」这条指针。这里把它补回去：
摘要末尾标出覆盖范围（时间 + 时间戳），脚本按 id / message_uid / 时间区间 / 关键词逐层回查。见 `compaction/README.md`。

## 许可

MIT
