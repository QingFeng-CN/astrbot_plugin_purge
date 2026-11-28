# Changelog

## 0.2.1
- 修复打包结构：压缩包根目录不再放任何文件，所有条目都在 `astrbot_plugin_purge/` 下
  （宿主 `_resolve_archive_root_dir` 遇到顶层文件会返回空根目录，导致「未找到 metadata.yaml」）

## 0.2.0
- 新增 assistant 预填（`prompt=None` + contexts 末尾 assistant 骨架），带模型/模态/API 兼容降级
- 新增备用 provider 兜底（`fallback_on_refusal` / `fallback_auto` / `fallback_provider_ids` / `fallback_max`）
- 新增输出后处理：半拒绝先「继续补完」，失败则按段落删拒绝句
- 半拒绝判定从"交付厚度"改为"段落位置"（散文式交付也能识别）
- 运行时剥离宿主 Safe Mode 段（`strip_safety_mode`）
- 契约核对 27 项、行为测试 53 项

## 0.1.0
- 注入层（main + boost，幂等、分层、会话排除）
- 拒绝检测（24 条中英规则）+ nudge 链重试
- `/purge` 命令与审计 JSONL
