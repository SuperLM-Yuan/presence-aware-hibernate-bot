# -*- coding: utf-8 -*-
"""
Lumo 统一「关闭大模型深度思考」策略：
控电脑 / 读屏 / 语音聊天都要求秒回，深度思考链（如 qwen3.x 偷偷思考 90 秒）会让首行响应从 2s 拖到 20~90s。
本模块按服务商自动注入对应的关闭参数，并提供全局开关（控制软件「AI 语音与识物」页可一键切换）。
"""
from __future__ import annotations

from typing import Any, Dict

_DISABLE_THINKING = True


def set_disable_thinking(enabled: bool) -> None:
    global _DISABLE_THINKING
    _DISABLE_THINKING = bool(enabled)


def is_disable_thinking() -> bool:
    return _DISABLE_THINKING


def apply_no_thinking(body: Dict[str, Any], base_url: str = "", model: str = "") -> Dict[str, Any]:
    """按服务商向 OpenAI 兼容请求体注入「关闭深度思考」参数（就地修改并返回 body）。"""
    if not _DISABLE_THINKING:
        return body
    url = (base_url or "").lower()
    mdl = (model or "").lower()

    # DeepSeek（V3.1+/V4 混合思考模型）
    if "deepseek" in url or mdl.startswith("deepseek"):
        body["thinking"] = {"type": "disabled"}
        return body

    # 阿里云百炼 / 通义千问（qwen3.x 混合思考模型默认可能开启思考；纯思考型 qwq / *-thinking 不可关闭，跳过）
    if "dashscope" in url or mdl.startswith(("qwen", "qwq")):
        if "qwq" in mdl or "thinking" in mdl:
            return body
        body["enable_thinking"] = False
        return body

    # 智谱 GLM-4.5/4.6/5 系列
    if "bigmodel.cn" in url or mdl.startswith("glm"):
        body["thinking"] = {"type": "disabled"}
        return body

    # 火山方舟 / 豆包 Seed 系列
    if "volces.com" in url or "volcengine" in url or mdl.startswith(("doubao", "ep-")):
        body["thinking"] = {"type": "disabled"}
        return body

    return body
