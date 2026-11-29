---
name: context-window
description: 查看 Antigravity 当前对话与最近会话的精确上下文窗口占用、前缀缓存命中率与 Token 明细，或调整上下文状态条与桌面悬浮窗设置。当用户问"现在上下文多少"、"还剩多少窗口"、"查看各会话 Token 占用"时使用。
---

# Context Window Meter 技能

使用本技能快速汇报当前或最近会话的精确上下文窗口统计（数据直接读取本地 `transcript.jsonl` 官方账单字段，零推测）。

## 1. 快速查询当前与最近会话统计

执行以下命令获取结构化 JSON：

```bash
python "%USERPROFILE%\.gemini\config\plugins\context-window\hud\context_hud.pyw" --self-test
```

输出字段说明：
- `usedTokens`：`input_tokens + cache_read_tokens + output_tokens`，即当前真实上下文窗口占用。
- `limitTokens`：对应模型的上下文窗口参考上限。
- `usageRatio`：当前占用比例。
- `cacheHitRate`：前缀缓存命中率（`cache_read_tokens / (input_tokens + cache_read_tokens)`）。
- `uncachedInputTokens`：最新一步新增的未缓存输入 Token。
- `outputTokens`：最新一步输出（含思考）Token。
- `isPostCheckpoint`：为 `true` 时表示最后一条记录是 `/compact` 压缩检查点，下一轮发消息后将刷新为压缩后体积。

## 2. 配置与控制

- 内联状态条模式配置：`%USERPROFILE%\.gemini\config\plugins\context-window\config.json`（`inline_mode` 支持 `"every_turn"` / `"warn_only"` / `"off"`）。
- 桌面迷你悬浮窗启动脚本：`%USERPROFILE%\.gemini\config\plugins\context-window\hud\启动上下文悬浮窗.vbs`
- 桌面迷你悬浮窗关闭脚本：`%USERPROFILE%\.gemini\config\plugins\context-window\hud\关闭上下文悬浮窗.bat`
