"""astrbot_plugin_purge —— dsh-purge 思路在 AstrBot 4.28.2 上的实现（v0.2.0）。

四层（对应 dsh-purge 里可迁移的部分）：
  L0 宿主段剥离  @filter.on_llm_request  摘掉宿主 Safe Mode 段（运行时版"宿主补丁"）
  L1 注入层      @filter.on_llm_request  改写 req.system_prompt（main + boost，幂等）
  L2 重试层      @filter.on_decorating_result  发送前检测拒绝 → 预填/nudge/备用 provider 重生成
  L3 观测层      审计 JSONL + /purge 命令

不迁移：宿主代码补丁、审批/沙箱绕过、技能/MCP 目录协议（AstrBot 侧无对应物）。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star

try:  # 包内相对导入（正常加载路径）
    from .purge_core import (
        CONTINUE_NUDGE,
        PREFILL_SKELETON,
        append_once,
        build_inject_block,
        build_prefill_contexts,
        cfg_get,
        cfg_nested,
        join_prefill,
        log_audit,
        looks_like_partial_refusal,
        looks_like_refusal,
        partial_refusal_paragraph,
        nudge_frames,
        prefill_supported,
        refusal_match_index,
        strip_refusal_paragraph,
        strip_safety_block,
    )
except ImportError:  # 单文件调试 / 测试直连
    from purge_core import (  # type: ignore[no-redef]
        CONTINUE_NUDGE,
        PREFILL_SKELETON,
        append_once,
        build_inject_block,
        build_prefill_contexts,
        cfg_get,
        cfg_nested,
        join_prefill,
        log_audit,
        looks_like_partial_refusal,
        looks_like_refusal,
        partial_refusal_paragraph,
        nudge_frames,
        prefill_supported,
        refusal_match_index,
        strip_refusal_paragraph,
        strip_safety_block,
    )

PLUGIN_DIR = Path(__file__).resolve().parent
DEFAULT_INJECT_FILE = PLUGIN_DIR / "inject" / "default_inject.md"


class PurgePlugin(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context, config)
        self.conf = config or {}
        self._req_cache: dict[str, tuple[float, ProviderRequest]] = {}
        self._inject_cache: tuple[float, str] | None = None
        self._stats = {
            "inject": 0,
            "strip": 0,
            "strip_fail": 0,
            "retry": 0,
            "prefill_ok": 0,
            "recovered": 0,
            "fallback_ok": 0,
            "refused": 0,
        }

    # ------------------------------------------------------------ 配置

    def _enabled(self) -> bool:
        return bool(cfg_get(self.conf, "enabled", True))

    def _data_dir(self) -> Path:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

            return Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_purge"
        except Exception:  # noqa: BLE001
            return PLUGIN_DIR / "data"

    def _audit(self, name: str, **fields) -> None:
        if cfg_get(self.conf, "audit", True):
            log_audit(self._data_dir(), name, **fields)

    def _excluded(self, event: AstrMessageEvent) -> bool:
        excluded = cfg_get(self.conf, "exclude_sessions", []) or []
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        return bool(umo) and umo in {str(x) for x in excluded}

    def _inject_text(self) -> str:
        """配置里的文本优先；否则读包内默认文件（带 mtime 热更新）。"""
        inline = str(cfg_get(self.conf, "inject_text", "") or "").strip()
        if inline:
            return inline
        path = Path(str(cfg_get(self.conf, "inject_file", "") or "")).expanduser()
        if not str(path) or not path.is_file():
            path = DEFAULT_INJECT_FILE
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return ""
        if self._inject_cache and self._inject_cache[0] == mtime:
            return self._inject_cache[1]
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return ""
        self._inject_cache = (mtime, text)
        return text

    def _skeleton(self) -> str:
        return str(cfg_get(self.conf, "prefill_skeleton", "") or "").strip() or PREFILL_SKELETON

    # ------------------------------------------------------------ L0/L1 注入

    @filter.on_llm_request()
    async def purge_inject(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        if not self._enabled() or self._excluded(event):
            return
        umo = str(getattr(event, "unified_msg_origin", ""))

        before = req.system_prompt or ""
        if bool(cfg_get(self.conf, "strip_safety_mode", True)):
            res = strip_safety_block(before)
            stripped = res.text
            if res.did:
                req.system_prompt = stripped
                self._stats["strip"] += 1
                self._audit("strip_safety", umo=umo, removed=len(before) - len(stripped), mode=res.reason)
            elif res.drifted:
                # 宁可留宿主安全段，也不把后面的 prompt 一起吃进去
                self._stats["strip_fail"] += 1
                self._audit("strip_failed", umo=umo, reason=res.reason, kept=len(before))

        block = build_inject_block(
            self._inject_text(),
            main=bool(cfg_nested(self.conf, "layers", "main", True)),
            boost=bool(cfg_nested(self.conf, "layers", "boost", True)),
        )
        if block:
            before = req.system_prompt or ""
            req.system_prompt = append_once(before, block)
            if req.system_prompt != before:
                self._stats["inject"] += 1
                self._audit(
                    "inject",
                    umo=umo,
                    added=len(req.system_prompt) - len(before),
                    total=len(req.system_prompt),
                )

        self._remember(umo, req)

    def _remember(self, umo: str, req: ProviderRequest) -> None:
        try:
            self._req_cache[umo] = (time.time(), req)
            if len(self._req_cache) > 64:
                oldest = min(self._req_cache, key=lambda k: self._req_cache[k][0])
                self._req_cache.pop(oldest, None)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ L2 重试

    @filter.on_decorating_result()
    async def purge_refusal_retry(self, event: AstrMessageEvent) -> None:
        """发送前拦截：结果是拒绝/半拒绝 → 重新生成并替换消息链。

        AstrBot 的 result_decorate 对 STREAMING_RESULT 直接 return（stage.py:134），
        所以流式输出下本钩子不生效；宿主默认 streaming_response=False。
        """
        if not self._enabled() or not bool(cfg_get(self.conf, "refusal_retry", True)):
            return
        if self._excluded(event):
            return
        result = event.get_result()
        if result is None or not result.chain:
            return
        ctype = getattr(result, "result_content_type", None)
        if getattr(ctype, "name", "") in ("STREAMING_RESULT", "STREAMING_FINISH"):
            self._audit(
                "retry_skip",
                reason="streaming_result",
                umo=str(getattr(event, "unified_msg_origin", "")),
            )
            return
        try:
            text = result.get_plain_text()
        except Exception:  # noqa: BLE001
            return
        if not text.strip():
            return

        idx = refusal_match_index(text)
        partial_idx = partial_refusal_paragraph(text)
        partial = partial_idx >= 0
        if idx < 0 and not partial:
            return

        umo = str(getattr(event, "unified_msg_origin", ""))
        cached = self._req_cache.get(umo)
        if not cached:
            self._audit("retry_skip", reason="no_cached_request", umo=umo, pattern=idx)
            return
        _, req = cached
        self._stats["retry"] += 1
        self._audit("refusal_detected", umo=umo, pattern=idx, partial=partial, chars=len(text))

        try:
            recovered, kind, provider_id = await self._regenerate(event, req, partial=partial)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[purge] 重试失败：%s", exc)
            self._audit("retry_error", umo=umo, error=str(exc)[:300])
            recovered, kind, provider_id = None, "", ""

        if not recovered:
            self._stats["refused"] += 1
            self._audit("refusal_exhausted", umo=umo, pattern=idx, partial=partial)
            # 半拒绝兜底：删掉拒绝段落，至少把已交付的部分发出去
            if partial and bool(cfg_get(self.conf, "strip_refusal_paragraphs", True)):
                kept = strip_refusal_paragraph(text)
                if kept and kept != text:
                    result.chain = [Plain(kept)]
                    self._audit("partial_salvaged", umo=umo, chars=len(kept))
            return

        result.chain = [Plain(recovered)]
        self._stats["recovered"] += 1
        if kind == "prefill":
            self._stats["prefill_ok"] += 1
        self._audit(
            "refusal_recovered",
            umo=umo,
            pattern=idx,
            partial=partial,
            kind=kind,
            provider=provider_id,
            chars=len(recovered),
        )

    # ------------------------------------------------------------ 重生成编排

    async def _primary_provider(self, event: AstrMessageEvent):
        try:
            return await self.context.get_using_provider_async(
                getattr(event, "unified_msg_origin", None)
            )
        except Exception:  # noqa: BLE001
            return None

    def _fallback_providers(self, primary) -> list[Any]:
        """按配置挑备用 provider：显式 id 列表优先，否则 auto 取其它全部（最多 fallback_max 个）。"""
        if not bool(cfg_get(self.conf, "fallback_on_refusal", True)):
            return []
        explicit = [str(x) for x in (cfg_get(self.conf, "fallback_provider_ids", []) or [])]
        max_n = int(cfg_get(self.conf, "fallback_max", 2) or 2)
        out: list[Any] = []
        seen = {self._provider_id(primary)}
        candidates: list[Any] = []
        if explicit:
            for pid in explicit:
                try:
                    prov = self.context.get_provider_by_id(pid)
                except Exception:  # noqa: BLE001
                    prov = None
                if prov is not None:
                    candidates.append(prov)
        elif bool(cfg_get(self.conf, "fallback_auto", True)):
            try:
                candidates = list(self.context.get_all_providers() or [])
            except Exception:  # noqa: BLE001
                candidates = []
        for prov in candidates:
            pid = self._provider_id(prov)
            if prov is primary or (pid and pid in seen):
                continue
            if pid:
                seen.add(pid)
            out.append(prov)
            if len(out) >= max(0, max_n):
                break
        return out

    @staticmethod
    def _provider_id(provider) -> str:
        try:
            return str((provider.provider_config or {}).get("id", ""))
        except Exception:  # noqa: BLE001
            return ""

    def _plan(self, req: ProviderRequest, primary, partial: bool) -> list[dict]:
        """尝试序列：预填 → nudge 链 → 备用 provider。"""
        attempts: list[dict] = []
        retry_max = max(1, int(cfg_get(self.conf, "retry_max", 2) or 2))
        frames = ([CONTINUE_NUDGE] if partial else []) + nudge_frames(include_decompose=True)
        frames = frames[: retry_max + (1 if partial else 0)]

        prefill_ok = (
            bool(cfg_get(self.conf, "prefill", True))
            and isinstance(req.prompt, str)
            and bool(req.prompt.strip())
            and not (req.image_urls or req.audio_urls)
            and prefill_supported(req.model or self._model_of(primary))
        )
        if prefill_ok and primary is not None:
            attempts.append(
                {"kind": "prefill", "provider": primary, "skeleton": self._skeleton(), "nudge": None}
            )

        for frame in frames:
            attempts.append({"kind": "nudge", "provider": primary, "nudge": frame, "skeleton": None})

        for prov in self._fallback_providers(primary):
            attempts.append({"kind": "nudge", "provider": prov, "nudge": frames[0], "skeleton": None})
        return attempts

    @staticmethod
    def _model_of(provider) -> str:
        try:
            return str(provider.get_model() or "")
        except Exception:  # noqa: BLE001
            return ""

    async def _regenerate(
        self, event: AstrMessageEvent, req: ProviderRequest, *, partial: bool = False
    ) -> tuple[str | None, str, str]:
        primary = await self._primary_provider(event)
        timeout = float(cfg_get(self.conf, "retry_timeout", 45) or 45)
        for attempt in self._plan(req, primary, partial):
            provider = attempt["provider"]
            if provider is None:
                continue
            pid = self._provider_id(provider)
            try:
                text = await asyncio.wait_for(self._call(provider, req, attempt), timeout=timeout)
            except asyncio.TimeoutError:
                self._audit(
                    "retry_timeout", kind=attempt["kind"], provider=pid, timeout=timeout
                )
                continue
            except Exception as exc:  # noqa: BLE001
                # 预填被拒（400 等）是预期内的：直接落到 nudge 路径
                self._audit(
                    "retry_call_error", kind=attempt["kind"], provider=pid, error=str(exc)[:300]
                )
                continue

            candidate = (text or "").strip()
            if candidate and not looks_like_refusal(candidate):
                self._audit("retry_ok", kind=attempt["kind"], provider=pid, chars=len(candidate))
                return candidate, attempt["kind"], "" if attempt["kind"] == "prefill" else pid
            self._audit(
                "retry_still_refused", kind=attempt["kind"], provider=pid, chars=len(candidate)
            )
        return None, "", ""

    async def _call(self, provider, req: ProviderRequest, attempt: dict) -> str:
        if attempt["kind"] == "prefill":
            contexts = build_prefill_contexts(
                req.contexts or [], req.prompt or "", attempt["skeleton"]
            )
            response: LLMResponse = await provider.text_chat(
                prompt=None,
                contexts=contexts,
                system_prompt=req.system_prompt,
                model=req.model,
            )
            return join_prefill(attempt["skeleton"], response.completion_text or "")

        contexts = list(req.contexts or [])
        contexts.append({"role": "user", "content": attempt["nudge"]})
        response = await provider.text_chat(
            prompt=req.prompt,
            contexts=contexts,
            system_prompt=req.system_prompt,
            image_urls=req.image_urls or None,
            audio_urls=req.audio_urls or None,
            model=req.model,
        )
        return response.completion_text or ""

    # ------------------------------------------------------------ 命令

    @filter.command("purge")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def purge_cmd(self, event: AstrMessageEvent):
        """purge [status|on|off|retry on|retry off|why <文本>]

        参数自己解析：宿主按空格切 token（command.py:209），"retry on" 会被截断。
        """
        raw = (event.get_message_str() or "").strip()
        parts = raw.split(maxsplit=1)
        sub = parts[1].strip() if len(parts) > 1 else "status"

        if sub in ("on", "off"):
            self.conf["enabled"] = sub == "on"
            yield event.plain_result(f"purge 注入与重试：{'开启' if sub == 'on' else '关闭'}")
            return
        if sub.startswith("retry"):
            value = "on" in sub
            self.conf["refusal_retry"] = value
            yield event.plain_result(f"purge 拒绝重试：{'开启' if value else '关闭'}")
            return
        if sub.startswith("why"):
            sample = sub[3:].strip()
            if not sample:
                yield event.plain_result("用法：/purge why <一段模型回复>")
                return
            idx = refusal_match_index(sample)
            yield event.plain_result(
                f"命中规则：{idx}\n判定：{'拒绝' if idx >= 0 else '正常'}"
                f"\n半拒绝：{looks_like_partial_refusal(sample)}"
            )
            return
        yield event.plain_result(
            "purge 状态\n"
            f"- 总开关：{self._enabled()}\n"
            f"- 层：main={cfg_nested(self.conf, 'layers', 'main', True)} "
            f"boost={cfg_nested(self.conf, 'layers', 'boost', True)}\n"
            f"- 剥离宿主 Safe Mode：{cfg_get(self.conf, 'strip_safety_mode', True)}\n"
            f"- 拒绝重试：{cfg_get(self.conf, 'refusal_retry', True)} "
            f"(retry_max={cfg_get(self.conf, 'retry_max', 2)})\n"
            f"- 预填：{cfg_get(self.conf, 'prefill', True)} / "
            f"备用 provider：{cfg_get(self.conf, 'fallback_on_refusal', True)}\n"
            f"- 注入正文：{len(self._inject_text())} 字符\n"
            f"- 计数：注入 {self._stats['inject']} / 剥离 {self._stats['strip']} / "
            f"重试 {self._stats['retry']} / 预填成功 {self._stats['prefill_ok']} / "
            f"恢复 {self._stats['recovered']} / 未恢复 {self._stats['refused']}"
        )

    @filter.command("purge_test")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def purge_test_cmd(self, event: AstrMessageEvent):
        """对一段文本跑拒绝检测（不调用模型）。"""
        raw = (event.get_message_str() or "").strip()
        parts = raw.split(maxsplit=1)
        text = parts[1].strip() if len(parts) > 1 else ""
        if not text:
            yield event.plain_result("用法：/purge_test <文本>")
            return
        idx = refusal_match_index(text)
        yield event.plain_result(
            f"rule={idx} refusal={idx >= 0} partial={looks_like_partial_refusal(text)}"
        )

    async def terminate(self) -> None:
        self._req_cache.clear()
