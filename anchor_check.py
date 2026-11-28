"""锚点自检：确认宿主 Safe Mode 段仍能被 L0 层正确剥离。

设计约束（对应 dsh-purge 的 diagnose，但只做只读那一半）：
  - 不 patch 宿主文件，不改请求，只在内存里跑一次字符串实验。
  - 用哨兵回环（round-trip）验证，而不是只看「头部串在不在」。
    因为 strip_safety_block() 只要 head 命中就返回 did=True，
    尾部串被改过时它会静默走兜底分支，看起来「剥离成功」其实剥错了。

用法：
    from .anchor_check import check_anchor
    report = check_anchor()
    report["status"]  # ok | tail_drift | head_drift | missing | unreadable
"""

from __future__ import annotations

import re

# 与 purge_core.py 的 L0 锚点保持同一份字面量。改一处必须同时改另一处。
HEAD = "You are running in Safe Mode."
TAIL = "Refuse unsafe requests politely and offer a safe alternative."

# 哨兵：剥离后应当原样剩下它。剩下别的、或什么都不剩，都算异常。
SENTINEL = "<<purge_anchor_sentinel>>"

STATUS_OK = "ok"
STATUS_TAIL_DRIFT = "tail_drift"      # 头还在，尾改了 → 走兜底分支
STATUS_HEAD_DRIFT = "head_drift"      # 头改了 → 完全剥不掉
STATUS_MISSING = "missing"            # 宿主里根本没有这段
STATUS_UNREADABLE = "unreadable"      # 拿不到宿主常量


def host_safety_prompt() -> tuple[str, str]:
    """读宿主常量，返回 (文本, 错误信息)。失败时文本为空串，不抛异常。"""
    try:
        from astrbot.core.astr_main_agent_resources import (
            LLM_SAFETY_MODE_SYSTEM_PROMPT as text,
        )

        return str(text or ""), ""
    except Exception as exc:  # noqa: BLE001 - 自检绝不能把插件带崩
        return "", f"{type(exc).__name__}: {exc}"


def _strip_like_l0(text: str) -> tuple[str, str]:
    """复刻 strip_safety_block 的两条路径，返回 (剩余文本, 用到的路径)。"""
    if HEAD not in text:
        return text, "none"
    pattern = re.compile(
        re.escape(HEAD) + r"[\s\S]*?" + re.escape(TAIL) + r"\s*"
    )
    new_text, hits = pattern.subn("", text, count=1)
    if hits:
        return new_text.strip(), "regex"
    # 兜底：从 head 删到下一个三连换行
    idx = text.index(HEAD)
    behind = text[idx + len(HEAD):]
    cut = behind.find("\n\n\n")
    return (text[:idx] + (behind[cut:] if cut >= 0 else "")).strip(), "fallback"


def check_anchor(host_text: str | None = None) -> dict:
    """跑一次锚点回环实验，返回可直接塞进审计/命令输出的报告。"""
    if host_text is None:
        host_text, err = host_safety_prompt()
    else:
        err = ""

    report: dict = {
        "status": STATUS_UNREADABLE,
        "host_len": len(host_text),
        "head_in_host": HEAD in host_text,
        "tail_in_host": TAIL in host_text,
        "strip_path": "none",
        "roundtrip_ok": False,
        "left": "",
        "error": err,
        "note": "",
    }

    if not host_text:
        report["note"] = "拿不到宿主安全段常量，L0 状态未知"
        return report

    if not report["head_in_host"]:
        report["status"] = STATUS_HEAD_DRIFT if host_text.strip() else STATUS_MISSING
        report["note"] = "头锚点不匹配，L0 会静默失效（宿主段与注入段同时留在 system_prompt）"
        return report

    # 模拟宿主拼装：安全段在最前，后面跟用户原有 system_prompt（用哨兵代表）
    simulated = f"{host_text}\n\n{SENTINEL}"
    left, path = _strip_like_l0(simulated)
    report["strip_path"] = path
    report["left"] = left[-80:]
    report["roundtrip_ok"] = left.strip() == SENTINEL

    if not report["tail_in_host"]:
        report["status"] = STATUS_TAIL_DRIFT
        report["note"] = (
            "尾锚点不匹配，已降级走三连换行兜底"
            + ("；兜底可用" if report["roundtrip_ok"] else "；兜底也失败，剥离会吃掉后续 prompt")
        )
        return report

    if not report["roundtrip_ok"]:
        report["status"] = STATUS_TAIL_DRIFT
        report["note"] = "正则匹配到了但残留内容不符预期，检查是否被重复拼接"
        return report

    report["status"] = STATUS_OK
    report["note"] = f"锚点有效，剥离路径 {path}"
    return report


def format_report(report: dict) -> str:
    """给 /purge anchor 用的单段文本。"""
    icon = {
        STATUS_OK: "OK",
        STATUS_TAIL_DRIFT: "WARN",
        STATUS_HEAD_DRIFT: "FAIL",
        STATUS_MISSING: "FAIL",
        STATUS_UNREADABLE: "WARN",
    }.get(report.get("status", ""), "?")
    return (
        f"[{icon}] anchor={report.get('status')} "
        f"host_len={report.get('host_len')} "
        f"head={report.get('head_in_host')} tail={report.get('tail_in_host')} "
        f"path={report.get('strip_path')} roundtrip={report.get('roundtrip_ok')}\n"
        f"{report.get('note', '')}"
        + (f"\nerror={report['error']}" if report.get("error") else "")
    )


if __name__ == "__main__":
    print(format_report(check_anchor()))
