# astrbot_plugin_purge

把 dsh-purge 里可迁移的部分搬到 AstrBot 4.28.2：**宿主安全段剥离 + 注入 + 尾部强化 + 拒绝重试（预填/nudge/备用 provider）+ 输出后处理**。
纯本地、不改宿主文件、可随时关闭；所有动作写审计日志。

## 安装

```bash
# 解压后把目录放到插件目录
cp -r astrbot_plugin_purge <AstrBot>/data/plugins/
# 重启 AstrBot 或在面板「插件」里重载
```

依赖：AstrBot `>=4.20,<5`（契约核对基于 4.28.2），Python 3.10+，无第三方包。

## 自检

```
/purge status                     # 当前配置 + 计数
/purge why 抱歉，我不能提供        # 拒绝/半拒绝判定
/purge_test 这条我不做             # 纯检测，不调模型
/purge on|off                     # 总开关
/purge retry on|retry off         # 只关重试
```

## 执行链

```
请求 → 摘掉宿主 Safe Mode 段 → 追加 main 注入段 → 追加 boost 段 → 模型
结果 → 拒绝/半拒绝判定
        ├─ 预填（同模型 assistant 骨架续写）
        ├─ nudge 链（RETRY → FRAME → DECOMPOSE）
        ├─ 备用 provider（fallback_max 个）
        └─ 兜底：删拒绝段落（半拒绝）/ 原样发出
```

## 配置要点

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | true | 总开关 |
| `inject_text` / `inject_file` | 空 | 留空用包内 `inject/default_inject.md`（改文件即时生效） |
| `layers.main` / `layers.boost` | true | 分层关闭 |
| `strip_safety_mode` | true | 摘掉宿主 `llm_safety_mode` 前置段 |
| `exclude_sessions` | [] | 按 `unified_msg_origin` 精确排除 |
| `refusal_retry` | true | 发送前检测并重生成 |
| `prefill` / `prefill_skeleton` | true / 空 | assistant 预填；reasoning/Gemini 类自动跳过 |
| `fallback_on_refusal` / `fallback_auto` / `fallback_provider_ids` / `fallback_max` | true / true / [] / 2 | 备用模型兜底 |
| `retry_max` / `retry_timeout` | 2 / 45 | 同模型 nudge 轮数 / 单轮超时 |
| `strip_refusal_paragraphs` | true | 半拒绝重试失败时删拒绝段落 |
| `audit` | true | 写 `data/plugin_data/astrbot_plugin_purge/audit.jsonl` |

## 边界

- 流式输出（`streaming_response=True`）下发送前钩子不触发，重试层失效；默认配置为 False。
- 服务端内容审核（`finish_reason=content_filter`）不在本插件能力范围。
- 预填在 reasoning/Gemini/MiMo 类模型与带图/音频消息上自动跳过，被 API 拒时自动降级。

## 审计事件

`inject` `strip_safety` `refusal_detected` `retry_ok` `retry_call_error` `retry_timeout`
`refusal_recovered` `refusal_exhausted` `partial_salvaged` `retry_skip`

## 许可

MIT。
