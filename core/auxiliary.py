"""Aggregate actual model usage without storing prompts or delaying responses."""

from __future__ import annotations

import asyncio
import copy
import json
import time

from astrbot.api import logger
from astrbot.core.agent.message import Message, TextPart

BACKGROUND_MODEL_TIMEOUTS = {
    "memory_summary": 60,
    "memory_episode": 60,
    "memory_feedback": 45,
    "memory_maintenance": 45,
    "memory_review": 45,
}


class AuxiliaryUsage:
    def __init__(self, context, store):
        self.context = context
        self.store = store
        self.pending = []
        self.lock = asyncio.Lock()
        self.dropped = 0
        self.on_record = None
        self.native_bound = 0
        self.native_unavailable = 0
        self._native_tasks = set()

    async def resolve_provider_id(self, settings, key, umo):
        """Each task has one override; empty selections follow its native chat."""
        return settings[key] or await self.context.get_current_chat_provider_id(umo)

    async def generate(self, stage, **kwargs):
        return await self.measure(
            stage,
            self.context.llm_generate,
            kwargs,
            timeout=BACKGROUND_MODEL_TIMEOUTS.get(stage),
        )

    async def tool_loop(self, stage, *, trace=None, **kwargs):
        """Meter each native transport call without changing the shared provider."""
        from astrbot.core.star.context import Context

        from .integrations.planner_logs import compact_planner_logs

        context = copy.copy(self.context)
        context.provider_manager = MeteredProviderManager(
            self.context.provider_manager,
            self,
            stage,
            kwargs["chat_provider_id"],
            trace=trace or getattr(kwargs.get("event"), "trace", None),
        )
        with compact_planner_logs():
            return await Context.tool_loop_agent(context, **kwargs)

    async def measure(
        self, stage, invoke, kwargs, *, provider_id=None, timeout=None, trace=None
    ):
        started = time.monotonic()
        response = None
        status = "error"
        try:
            response = (
                await invoke(**kwargs)
                if timeout is None
                else await asyncio.wait_for(invoke(**kwargs), timeout)
            )
            status = "error" if getattr(response, "role", "") == "err" else "success"
            return response
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            self.record(
                stage, kwargs, response, status, started, provider_id, trace=trace
            )

    async def stream(self, stage, invoke, kwargs, *, provider_id, trace=None):
        started = time.monotonic()
        first_chunk_seconds = None
        response = None
        status = "cancelled"
        source = invoke(**kwargs)
        try:
            async for part in source:
                if (
                    first_chunk_seconds is None
                    and part is not None
                    and (
                        part.completion_text
                        or part.reasoning_content
                        or part.tools_call_name
                    )
                ):
                    first_chunk_seconds = round(time.monotonic() - started, 3)
                if part is not None and not part.is_chunk:
                    response = part
                    status = "error" if part.role == "err" else "success"
                yield part
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception:
            status = "error"
            raise
        finally:
            try:
                await source.aclose()
            finally:
                self.record(
                    stage,
                    kwargs,
                    response,
                    status,
                    started,
                    provider_id,
                    trace=trace,
                    streaming=True,
                    first_chunk_seconds=first_chunk_seconds,
                )

    def bind_native(self, event, run_context):
        """Attach accounting to this native reply without owning its transport."""
        if self._bind_native_runner(event, run_context):
            return
        if self._bind_native_turn(event):
            return
        self.native_unavailable += 1

    def _bind_native_runner(self, event, run_context):
        """AstrBot < 4.30: wrap the provider held by the registered native runner."""
        try:
            from astrbot.core.pipeline.process_stage.follow_up import (
                _ACTIVE_AGENT_RUNNERS,
            )
        except ImportError:
            return False

        runner = _ACTIVE_AGENT_RUNNERS.get(event.unified_msg_origin)
        if runner is None or runner.run_context is not run_context:
            return False
        if event.get_extra("ovenheart_usage_runner") is runner:
            return True
        runner.provider = self.native_provider(runner.provider, trace=event.trace)
        runner.fallback_providers = [
            self.native_provider(provider, trace=event.trace)
            for provider in runner.fallback_providers
        ]
        event.set_extra("ovenheart_usage_runner", runner)
        self.native_bound += 1
        return True

    def _bind_native_turn(self, event):
        """AstrBot >= 4.30: observe the runtime turn's request usage events."""
        agent = getattr(self.context, "agent", None)
        runtimes = getattr(agent, "_runtimes", None)
        runtime = runtimes.get("astrbot") if isinstance(runtimes, dict) else None
        active_turn = getattr(runtime, "active_turn", None)
        turn = (
            active_turn(event.unified_msg_origin) if callable(active_turn) else None
        )
        if turn is None:
            return False
        if event.get_extra("ovenheart_usage_turn") is turn:
            return True
        event.set_extra("ovenheart_usage_turn", turn)
        task = asyncio.create_task(self._observe_turn(turn, event.trace))
        self._native_tasks.add(task)
        task.add_done_callback(self._native_tasks.discard)
        self.native_bound += 1
        return True

    async def _observe_turn(self, turn, trace):
        started = {}
        try:
            async for item in turn.events():
                payload = item.payload
                kind = getattr(payload, "type", "")
                if kind == "request.started":
                    started[payload.request_id] = {
                        "provider_id": payload.provider_id or "",
                        "model": payload.model,
                        "streaming": payload.streaming,
                    }
                elif kind == "request.finished":
                    info = started.pop(payload.request_id, {})
                    self.record_native_usage(info, payload, trace)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Native usage observer stopped (%s)", type(exc).__name__
            )

    def record_native_usage(self, info, payload, trace):
        status = getattr(payload.status, "value", payload.status)
        status = {"completed": "success"}.get(status, status)
        if status not in ("success", "error", "cancelled"):
            status = "error"
        usage = getattr(payload, "usage", None)
        input_cached = int(getattr(usage, "cached_input_tokens", 0) or 0)
        input_total = int(getattr(usage, "input_tokens", 0) or 0)
        output = int(getattr(usage, "output_tokens", 0) or 0)
        reported = int(
            usage is not None
            and any(
                getattr(usage, name, None) is not None
                for name in ("input_tokens", "output_tokens", "cached_input_tokens")
            )
        )
        provider_id = info.get("provider_id", "")
        model = info.get("model", "")
        seconds = round(float(getattr(payload, "duration_ms", 0) or 0) / 1000, 3)
        streaming = bool(info.get("streaming"))
        if trace is not None:
            trace.record(
                "ovenheart_model_request",
                stage="native_reply",
                provider_id=provider_id,
                model=model,
                status=status,
                seconds=seconds,
                streaming=streaming,
                first_chunk_measured=False,
                system_chars=0,
                prompt_chars=0,
                history_chars=0,
                tool_count=0,
                tool_schema_chars=0,
                input_cached=input_cached,
                input_other=max(0, input_total - input_cached),
                output=output,
            )
        self.pending.append(
            {
                "bucket": int(time.time() // 3600) * 3600,
                "stage": "native_reply",
                "provider": str(provider_id),
                "model": str(model),
                "calls": 1,
                "successes": int(status == "success"),
                "errors": int(status == "error"),
                "cancelled": int(status == "cancelled"),
                "reported": reported,
                "input_cached": input_cached,
                "input_other": max(0, input_total - input_cached),
                "output": output,
                "system_chars": 0,
                "prompt_chars": 0,
                "seconds": seconds,
            }
        )
        if len(self.pending) > 512:
            self.pending.pop(0)
            self.dropped += 1
        if self.on_record is not None:
            self.on_record()

    def native_provider(self, provider, *, trace=None):
        wrapped = copy.copy(provider)
        identifier = str(provider.provider_config["id"])

        async def measured(**kwargs):
            return await self.measure(
                "native_reply",
                provider.text_chat,
                kwargs,
                provider_id=identifier,
                trace=trace,
            )

        async def streamed(**kwargs):
            source = self.stream(
                "native_reply",
                provider.text_chat_stream,
                kwargs,
                provider_id=identifier,
                trace=trace,
            )
            try:
                async for response in source:
                    yield response
            finally:
                await source.aclose()

        wrapped.text_chat = measured
        wrapped.text_chat_stream = streamed
        return wrapped

    def record(
        self,
        stage,
        kwargs,
        response,
        status,
        started,
        provider_id=None,
        *,
        trace=None,
        streaming=False,
        first_chunk_seconds=None,
    ):
        seconds = round(time.monotonic() - started, 3)
        if stage == "native_reply" and response is not None:
            text = response.completion_text or ""
            logger.info(
                "Native reply boundary: chars=%s, newlines=%s",
                len(text),
                [i for i, char in enumerate(text) if char == "\n"],
            )
        usage = getattr(response, "usage", None)
        raw = getattr(response, "raw_completion", None)
        model = (
            raw.get("model", "") if isinstance(raw, dict) else getattr(raw, "model", "")
        )
        system_chars = len(kwargs.get("system_prompt") or "")
        prompt_chars = len(kwargs.get("prompt") or "")
        history_chars = 0
        for message in kwargs.get("contexts") or []:
            content = (
                message.content
                if isinstance(message, Message)
                else message.get("content")
            ) or ""
            role = message.role if isinstance(message, Message) else message.get("role")
            length = (
                len(content)
                if isinstance(content, str)
                else sum(
                    len(
                        part.text
                        if isinstance(part, TextPart)
                        else part.get("text") or ""
                    )
                    for part in content
                    if isinstance(part, (TextPart, dict))
                )
            )
            if role == "system":
                system_chars += length
            else:
                prompt_chars += length
                history_chars += length
        if trace is not None:
            toolset = kwargs.get("func_tool")
            tools = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                }
                for tool in (toolset.tools if toolset is not None else [])
                if getattr(tool, "active", True)
            ]
            # Non-streaming transports expose no first chunk; do not report a fake zero.
            timing = (
                {"first_chunk_seconds": first_chunk_seconds}
                if first_chunk_seconds is not None
                else {}
            )
            trace.record(
                "ovenheart_model_request",
                stage=stage,
                provider_id=str(provider_id or kwargs.get("chat_provider_id") or ""),
                model=str(model or ""),
                status=status,
                seconds=seconds,
                streaming=streaming,
                first_chunk_measured=first_chunk_seconds is not None,
                system_chars=system_chars,
                prompt_chars=prompt_chars - history_chars,
                history_chars=history_chars,
                tool_count=len(tools),
                tool_schema_chars=len(json.dumps(tools, ensure_ascii=False))
                if tools
                else 0,
                input_cached=int(getattr(usage, "input_cached", 0) or 0),
                input_other=int(getattr(usage, "input_other", 0) or 0),
                output=int(getattr(usage, "output", 0) or 0),
                **timing,
            )
        self.pending.append(
            {
                "bucket": int(time.time() // 3600) * 3600,
                "stage": stage,
                "provider": str(provider_id or kwargs.get("chat_provider_id") or ""),
                "model": str(model or ""),
                "calls": 1,
                "successes": int(status == "success"),
                "errors": int(status == "error"),
                "cancelled": int(status == "cancelled"),
                "reported": int(usage is not None),
                "input_cached": int(getattr(usage, "input_cached", 0) or 0),
                "input_other": int(getattr(usage, "input_other", 0) or 0),
                "output": int(getattr(usage, "output", 0) or 0),
                "system_chars": system_chars,
                "prompt_chars": prompt_chars,
                "seconds": seconds,
            }
        )
        if len(self.pending) > 512:
            self.pending.pop(0)
            self.dropped += 1
        if self.on_record is not None:
            self.on_record()

    async def flush(self):
        async with self.lock:
            while self.pending:
                rows, self.pending = self.pending, []
                write = asyncio.create_task(self.store.call("auxiliary_usage", rows))
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    try:
                        await write
                    except Exception:
                        self.restore(rows)
                    raise
                except Exception as exc:
                    # A completed model response never waits for this background write.
                    self.restore(rows)
                    logger.warning(
                        "辅助用量统计暂未写入，将稍后重试 (%s)", type(exc).__name__
                    )
                    return

    def restore(self, rows):
        retry = rows + self.pending
        self.dropped += max(0, len(retry) - 512)
        self.pending = retry[-512:]


class MeteredProviderManager:
    """A single loop's native Context delegates everything except its transport."""

    def __init__(self, manager, usage, stage, provider_id, *, trace=None):
        self.manager = manager
        self.usage = usage
        self.stage = stage
        self.provider_id = provider_id
        self.trace = trace

    def __getattr__(self, name):
        return getattr(self.manager, name)

    async def get_provider_by_id(self, identifier):
        provider = await self.manager.get_provider_by_id(identifier)
        if provider is None:
            return None
        # The wrapper is scoped to this Context. Calls still execute on the
        # original client; no global provider method/config/lifecycle is patched.
        wrapped = copy.copy(provider)

        # chat_provider_id belongs to metering, not the provider transport.
        async def invoke(**kwargs):
            kwargs.pop("chat_provider_id", None)
            return await provider.text_chat(**kwargs)

        async def measured(**kwargs):
            return await self.usage.measure(
                self.stage,
                invoke,
                kwargs | {"chat_provider_id": self.provider_id},
                trace=self.trace() if callable(self.trace) else self.trace,
            )

        wrapped.text_chat = measured
        return wrapped
