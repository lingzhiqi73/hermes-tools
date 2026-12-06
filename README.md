# hermes-tools

Hermes 插件与工具的源码集合。

## constraints（约束层）

每轮把「已否定的方案」索引注入上下文，要求 agent 动手前写草稿，按草稿结算调整条目权重。目的是不再重走已经否掉的路线。

- 安装与使用：`projects/constraints/README.md`
- 设计依据与取舍：`projects/constraints/DESIGN.md`
- 内容填在哪里：`projects/constraints/store/README.md`

```
plugins/constraints/          插件本体
projects/constraints/         文档与 store 模板
```

安装：把 `plugins/constraints` 复制到 Hermes 的 `plugins/` 目录，重启后查看日志是否出现 `registered (约束层)`。
