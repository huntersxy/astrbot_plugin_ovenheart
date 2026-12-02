"""Compatibility helpers for AstrBot 4.29 and 4.30 session state.

AstrBot 4.30 removed ``SessionServiceManager`` and ``SessionPluginManager``;
their per-session switches now live in explicit configuration overrides. The
legacy managers are still preferred when present so older hosts keep their
existing storage semantics.
"""

from __future__ import annotations

import inspect
from typing import Any

try:
    from astrbot.core.star.session_llm_manager import (
        SessionServiceManager as _LegacySessionService,
    )
except ImportError:  # AstrBot >= 4.30
    _LegacySessionService = None

try:
    from astrbot.core.star.session_plugin_manager import (
        SessionPluginManager as _LegacySessionPlugin,
    )
except ImportError:  # AstrBot >= 4.30
    _LegacySessionPlugin = None


def _config(context: Any, umo: str) -> dict:
    return context.get_config(umo)


async def session_enabled(context: Any, umo: str) -> bool:
    """Whether the session itself is enabled on the host."""
    if _LegacySessionService is not None:
        return await _LegacySessionService.is_session_enabled(umo)
    config = _config(context, umo)
    blacklist = (config.get("platform_settings") or {}).get("id_blacklist") or []
    return umo not in {str(item) for item in blacklist}


async def llm_enabled(context: Any, umo: str) -> bool:
    """Whether the host permits LLM replies in this session."""
    if _LegacySessionService is not None:
        return await _LegacySessionService.is_llm_enabled_for_session(umo)
    config = _config(context, umo)
    return bool((config.get("provider_settings") or {}).get("enable", True))


async def should_process_llm(context: Any, event: Any) -> bool:
    """Whether an incoming event may start an LLM request."""
    if _LegacySessionService is not None:
        return await _LegacySessionService.should_process_llm_request(event)
    return await llm_enabled(context, event.unified_msg_origin)


async def plugin_enabled(context: Any, umo: str, plugin_name: str) -> bool:
    """Whether the host enables this plugin for the session."""
    if _LegacySessionPlugin is not None:
        return await _LegacySessionPlugin.is_plugin_enabled_for_session(
            umo, plugin_name
        )
    config = _config(context, umo)
    if plugin_name in (config.get("disabled_plugins") or []):
        return False
    plugin_set = config.get("plugin_set", ["*"])
    if isinstance(plugin_set, list) and "*" not in plugin_set:
        return plugin_name in plugin_set
    return True


async def permitted(context: Any, umo: str, plugin_name: str) -> bool:
    """Combine the session switch and this plugin's per-session switch."""
    return await session_enabled(context, umo) and await plugin_enabled(
        context, umo, plugin_name
    )


async def resolve_persona(
    context: Any,
    umo: str,
    platform_name: str,
    conversation_persona_id: str | None = None,
) -> str | None:
    """Return the persona id selected by the host for this session."""
    method = context.persona_manager.resolve_selected_persona
    if "conversation_persona_id" in inspect.signature(method).parameters:
        persona, _persona, _forced, _webchat = await method(
            umo=umo,
            conversation_persona_id=conversation_persona_id,
            platform_name=platform_name,
        )
        return persona
    persona, _persona, _webchat = await method(umo=umo, platform_name=platform_name)
    return persona


def native_runtime(config: Any) -> str:
    """Return the selected agent runtime for 4.30 or the legacy runner type."""
    if isinstance(config, dict):
        agent = config.get("agent")
        if isinstance(agent, dict) and agent.get("runtime"):
            return str(agent["runtime"])
        legacy = config.get("agent_runner")
        if isinstance(legacy, dict):
            return str(legacy.get("runner_type", "local"))
        if isinstance(legacy, str):
            return legacy
        if isinstance(agent, dict):
            return "astrbot"
    return "local"
