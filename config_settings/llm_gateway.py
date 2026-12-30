"""Single entry point for every model call in TARZ.

Callers pass a priority list from config (e.g. TOOL_CALLING_LLMS). For each model the gateway
picks the API key that is LEAST LOADED right now (not "always key #1 until it dies"), skips keys
and models that are cooling down, waits briefly when everything is busy, then falls back to the
next model. Unexpected errors (bugs) are raised, not swallowed.

  * Load spreading: keys are ordered by tokens used in the last 60s (then least-recently-used).
  * Proactive limits: optional per-MODEL tpm/rpm (see MODEL_LIMITS in config). A key that would go
    over its budget is skipped BEFORE the call, so you do not eat a 429 + cooldown at all.
  * Right cooldown scope: a 429 blocks (key, model), not the whole key. A 401/402/403 blocks the key.
  * Real cooldowns: the 429's Retry-After header / "try again in 7.2s" message is used, not a flat 60s.
  * Short waits: if every key is busy but one frees up within max_wait seconds, wait for it instead
    of dropping to a weaker fallback model.
  * Token accounting uses the model's real usage_metadata when available.
"""

import asyncio
import logging
import re
import threading
import time
from collections import deque
from typing import Callable, Optional, Sequence

from langchain_core.messages import AIMessage

log = logging.getLogger("tarz.llm")

RATE_LIMIT_COOLDOWN = 60.0     # used only when the 429 gives no retry hint
SERVER_COOLDOWN = 30.0
DEAD_COOLDOWN = 3600.0
USAGE_WINDOW = 60.0            # providers count tokens per minute
DEFAULT_EST_TOKENS = 1500      # guess for one call when the caller gives none
# Longest we will sleep for a key to free up before falling back.
# Kept short: this is a voice assistant, silence feels broken.
MAX_WAIT = 4.0


class LLMError(Exception):
    pass


class EmptyResponse(LLMError):
    pass


class AllModelsFailed(LLMError):
    def __init__(self, failures: list[str]):
        self.failures = failures
        super().__init__("All models failed: " + " | ".join(failures))


# --------------------------------------------------------------------------
# error classification
# --------------------------------------------------------------------------
_DUR = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")
_HINT = re.compile(r"(?:try again in|retry in|retrydelay\W+)\s*([0-9hms.\s]+)")
_UNIT = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def _status_code(exc: Exception) -> Optional[int]:
    for source in (exc, getattr(exc, "response", None)):
        for attr in ("status_code", "code"):
            value = getattr(source, attr, None)
            if isinstance(value, int):
                return value
    return None


def _parse_duration(text: str) -> Optional[float]:
    parts = _DUR.findall(text.replace(" ", ""))
    if not parts:
        return None
    return sum(float(n) * _UNIT[u] for n, u in parts)


def retry_after_seconds(exc: Exception, text: str = "") -> Optional[float]:
    """Prefer the provider's retry interval or reset time over a text estimate."""
    # The OpenRouter SDK exposes headers directly, other SDKs use response.headers.
    headers = getattr(exc, "headers", None) or getattr(getattr(exc, "response", None), "headers", None)
    if headers:
        try:
            value = headers.get("retry-after")
        except Exception:
            value = None
        if value:
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
        # OpenRouter's free-model 429 can supply only a Unix timestamp in ms.
        if getattr(exc, "raw_response", None) is not None:
            try:
                reset = float(headers.get("x-ratelimit-reset")) / 1000 - time.time()
                if reset > 0:
                    return reset
            except (TypeError, ValueError):
                pass
    match = _HINT.search(text or f"{exc}".lower())
    return _parse_duration(match.group(1)) if match else None


def classify_error(exc: Exception) -> Optional[tuple[str, float]]:
    """Return (scope, cooldown_seconds), or None if the error must be raised.

    scope "auth"  -> this API key is dead/unpaid: block it for every model
    scope "rate"  -> this key is over its limit for THIS model: block (key, model) only
    scope "model" -> skip to the next model in the list
    """
    if isinstance(exc, EmptyResponse):
        return "model", 0.0

    status = _status_code(exc)
    text = f"{type(exc).__name__} {exc}".lower()

    if status in (401, 402, 403) or any(
        k in text for k in ("payment", "invalid api key", "api key not valid", "permission denied")
    ):
        return "auth", DEAD_COOLDOWN
    if status == 429 or any(
        k in text for k in ("rate limit", "rate_limit", "ratelimit", "quota", "resource_exhausted")
    ):
        hint = retry_after_seconds(exc, text)
        cooldown = RATE_LIMIT_COOLDOWN if hint is None else max(hint + 0.5, 1.0)
        return "rate", cooldown
    if status == 404 or any(k in text for k in ("decommission", "model_not_found")):
        return "model", DEAD_COOLDOWN
    if (status is not None and status >= 500) or any(
        k in text for k in ("timeout", "timed out", "connection", "overloaded", "unavailable")
    ):
        return "model", SERVER_COOLDOWN
    if status == 400 and any(
        k in text for k in ("tool_use_failed", "failed to call a function", "failed_generation")
    ):
        return "model", 0.0
    return None


def visible_text(content, *, separator="\n") -> str:
    """Read text content without including provider reasoning or signatures."""
    if isinstance(content, str):
        return content.strip()
    parts = []
    for block in content if isinstance(content, (list, tuple)) else ():
        if isinstance(block, str):
            parts.append(block)
            continue
        kind = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
        if kind in ("text", "output_text") or (isinstance(block, dict) and block.keys() == {"text"}):
            text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            if isinstance(text, str):
                parts.append(text)
    return separator.join(parts).strip()


def _estimate_tokens(messages) -> int:
    chars = 0
    for m in messages or []:
        chars += len(str(getattr(m, "content", m)))
    return chars // 4 + 300          # + room for the answer


# --------------------------------------------------------------------------
# the gateway
# --------------------------------------------------------------------------
class LLMGateway:
    def __init__(
        self,
        model_configs: dict[str, dict],
        api_keys: dict[str, Sequence[str]],
        client_factory: Callable[[str, str], object],
        cancel_check: Optional[Callable[[], None]] = None,
        clock: Callable[[], float] = time.monotonic,
        limits: Optional[dict[str, dict]] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """limits: {"<provider model id>": {"tpm": 8000, "rpm": 30, "shared": False}}. Optional.
        tpm/rpm count PER API KEY, unless "shared": True - then all keys of that provider share ONE bucket
        (Groq applies limits per organization, so keys from the same account do NOT add up)."""
        self._configs = model_configs
        self._api_keys = api_keys
        self._cancel_check = cancel_check
        self._client_factory = client_factory
        self._clock = clock
        self._sleep = sleep
        self._limits = limits or {}
        self._lock = threading.Lock()
        self._blocked: dict[tuple, float] = {}
        # Each distinct priority list gets its own round-robin cursor.
        self._model_cursors: dict[tuple[str, ...], int] = {}
        # (provider, key, model_id) -> deque([t, tokens])
        self._usage: dict[tuple, deque] = {}
        self._last_used: dict[tuple, float] = {}    # (provider, key) -> time
        self._clients: dict[tuple, object] = {}

    # ---- bookkeeping (call with self._lock held unless noted) ----
    @staticmethod
    def _model_id(name: str, settings: dict) -> str:
        # Limits live on the PROVIDER's model, so tool_groq / classify_groq / plain_groq share one bucket.
        return settings.get("model", name)

    def _bucket(self, provider: str, key: str, model_id: str) -> tuple:
        shared = self._limits.get(model_id, {}).get("shared")
        return (provider, "*" if shared else key, model_id)

    def _window(self, ukey: tuple, now: float) -> deque:
        q = self._usage.setdefault(ukey, deque())
        while q and q[0][0] <= now - USAGE_WINDOW:
            q.popleft()
        return q

    def _cooldown_wait(self, provider: str, key: str, model_id: str, now: float) -> float:
        """Seconds left on explicit auth/rate cooldowns for this provider key."""
        wait = max(self._blocked.get(("auth", provider, key), 0.0),
                   self._blocked.get(("rate", provider, key, model_id), 0.0),
                   self._blocked.get(("rate", provider, "*", model_id), 0.0)) - now
        return max(0.0, wait)

    def _key_wait(self, provider: str, key: str, model_id: str, est: int, now: float) -> float:
        """Seconds until usable, including provider cooldowns and local estimates."""
        wait = self._cooldown_wait(provider, key, model_id, now)
        lim = self._limits.get(model_id)
        if lim:
            q = self._window(self._bucket(provider, key, model_id), now)
            rpm, tpm = lim.get("rpm"), lim.get("tpm")
            if rpm and len(q) >= rpm:
                wait = max(wait, q[0][0] + USAGE_WINDOW - now)
            if tpm:
                need = sum(tok for _, tok in q) + est - tpm
                if need > 0:
                    acc, free_at = 0, now + USAGE_WINDOW
                    for t, tok in q:
                        acc += tok
                        if acc >= need:
                            free_at = t + USAGE_WINDOW
                            break
                    wait = max(wait, free_at - now)
        return max(0.0, wait)

    def _candidates(self, provider, model_id, keys, est, now):
        """-> ([(index, key) least-loaded first], seconds until the soonest busy key frees up)"""
        rows = []
        for index, key in enumerate(keys, start=1):
            wait = self._key_wait(provider, key, model_id, est, now)
            used = sum(tok for _, tok in self._window(
                self._bucket(provider, key, model_id), now))
            rows.append((wait, used, self._last_used.get(
                (provider, key), 0.0), index, key))
        ready = [r for r in rows if r[0] <= 0]
        busy = [r[0] for r in rows if r[0] > 0]
        soonest = min(busy) if busy else None
        # least tokens used, then least recently used
        ready.sort(key=lambda r: (r[1], r[2]))
        return [(r[3], r[4]) for r in ready], soonest

    def _rotated_models(self, models: Sequence[str]) -> tuple[str, ...]:
        """Keep NVIDIA primary when configured; rotate fallback models after it.

        Other routes rotate their whole model pool. NVIDIA-enabled routes always
        try NVIDIA first, then rotate the fallback order if it is unavailable.
        """
        names = tuple(models)
        if len(names) < 2:
            return names
        has_nvidia_primary = names[0].endswith("_nvidia")
        rotating = names[1:] if has_nvidia_primary else names
        with self._lock:
            start = self._model_cursors.get(names, 0) % len(names)
        if has_nvidia_primary:
            start %= len(rotating)
            return (names[0], *rotating[start:], *rotating[:start])
        with self._lock:
            self._model_cursors[names] = (start + 1) % len(names)
        return names[start:] + names[:start]

    def _advance_after_model(self, models: tuple[str, ...], name: str) -> None:
        if len(models) < 2:
            return
        if models[0].endswith("_nvidia"):
            fallbacks = models[1:]
            if name == models[0] or not fallbacks:
                return
            with self._lock:
                self._model_cursors[models] = (fallbacks.index(name) + 1) % len(fallbacks)
            return
        with self._lock:
            self._model_cursors[models] = (models.index(name) + 1) % len(models)

    def _reserve(self, provider, key, model_id, est, now) -> list | None:
        entry = [now, est]
        with self._lock:
            # Another thread may have reserved the remaining quota since selection.
            if self._key_wait(provider, key, model_id, est, now) > 0:
                return None
            self._window(self._bucket(provider, key, model_id),
                         now).append(entry)
            self._last_used[(provider, key)] = now
        return entry

    def _release(self, provider, key, model_id, entry) -> None:
        with self._lock:
            try:
                self._usage[self._bucket(
                    provider, key, model_id)].remove(entry)
            except (KeyError, ValueError):
                pass

    def _block(self, scope_key: tuple, seconds: float) -> None:
        if seconds > 0:
            with self._lock:
                self._blocked[scope_key] = self._clock() + seconds

    def _pause(self, seconds: float) -> None:
        end = self._clock() + seconds
        while True:
            if self._cancel_check:
                self._cancel_check()
            left = end - self._clock()
            if left <= 0:
                return
            self._sleep(min(left, 1.0))

    # ---- one pass over the priority list ----
    def _pass(self, models, call, est, failures, retry_until=None):
        """-> (done, result, attempted, soonest_wait)"""
        attempted, soonest = False, None
        # Keep the variable-latency free router available only as a fallback.
        fallback = tuple(n for n in models if self._configs.get(n, {}).get("model") == "openrouter/free")
        route_models = tuple(n for n in models if n not in fallback)
        for name in (*self._rotated_models(route_models), *fallback):
            settings = self._configs.get(name)
            if settings is None:
                raise LLMError(f"Unknown model config '{name}'")
            provider = settings["provider"]
            keys = self._api_keys.get(provider, ())
            model_id = self._model_id(name, settings)

            if not keys:
                failures.append(f"{name}: no API keys for '{provider}'")
                continue
            now = self._clock()
            with self._lock:
                model_wait = self._blocked.get(("model", name), 0.0) - now
            if model_wait > 0:
                failures.append(
                    f"{name}: model cooldown active for {model_wait:.1f}s")
                soonest = model_wait if soonest is None else min(
                    soonest, model_wait)
                continue

            with self._lock:
                order, key_soonest = self._candidates(
                    provider, model_id, keys, est, now)
            if key_soonest is not None:
                soonest = key_soonest if soonest is None else min(
                    soonest, key_soonest)
                if not order:
                    failures.append(
                        f"{name}: quota or cooldown active for {key_soonest:.1f}s")

            for index, key in order:
                if self._cancel_check:
                    self._cancel_check()
                started = self._clock()
                if retry_until is not None and started >= retry_until:
                    raise AllModelsFailed([*failures, "Model fallback time budget exhausted"])
                entry = self._reserve(provider, key, model_id, est, started)
                if entry is None:
                    continue
                attempted = True
                try:
                    result = call(name, settings, key)
                except Exception as exc:
                    self._release(provider, key, model_id, entry)
                    verdict = classify_error(exc)
                    if verdict is None:
                        raise
                    scope, cooldown = verdict
                    failures.append(
                        f"{name}#key{index}: {type(exc).__name__}: {str(exc)[:200]}")
                    log.warning("model=%s key=#%d failed after %.2fs scope=%s cooldown=%.1fs err=%s",
                                name, index, self._clock() - started, scope, cooldown, type(exc).__name__)
                    if scope == "auth":
                        self._block(("auth", provider, key), cooldown)
                        continue
                    if scope == "rate":
                        shared = self._limits.get(model_id, {}).get("shared")
                        self._block(
                            ("rate", provider, "*" if shared else key, model_id), cooldown)
                        if shared:           # same bucket: no point trying the other keys of this model right now
                            break
                        continue
                    self._block(("model", name), cooldown)
                    break

                usage = getattr(result, "usage_metadata", None)
                if not isinstance(usage, dict):
                    usage = {}
                if usage.get("total_tokens"):
                    with self._lock:
                        entry[1] = int(usage["total_tokens"])
                if name in route_models:
                    self._advance_after_model(route_models, name)
                if any(model.endswith("_nvidia") for model in route_models):
                    print(f"[llm] selected model={name} provider={provider} key=#{index} "
                          f"latency={self._clock() - started:.2f}s")
                elapsed = self._clock() - started
                log.log(logging.WARNING if elapsed >= 5 else logging.INFO,
                        "model=%s key=#%d tokens=%s input=%s output=%s latency=%.2fs",
                        name, index, entry[1], usage.get("input_tokens", "?"),
                        usage.get("output_tokens", "?"), elapsed)
                return True, result, True, None
        return False, None, attempted, soonest

    def run(self, models: Sequence[str], call: Callable[[str, dict, str], object], *,
            est_tokens: int = DEFAULT_EST_TOKENS, max_wait: float = MAX_WAIT,
            retry_budget_s: float | None = None):
        """Run call(model_name, settings, api_key) with load-spread key rotation and model fallback.

        Works for any provider (Moondream, Cartesia, raw Groq vision, ...).
        est_tokens: rough size of this call, used to pick a key with enough headroom.
        retry_budget_s: stop starting fallback requests after this interval.
        An in-flight request still follows its provider timeout.
        """
        retry_until = None if retry_budget_s is None else self._clock() + retry_budget_s
        failures: list[str] = []
        waited = 0.0
        while True:
            done, result, attempted, soonest = self._pass(
                models, call, est_tokens, failures, retry_until)
            if done:
                return result
            if attempted:                    # real calls were made and every one failed
                raise AllModelsFailed(failures)
            if (soonest is not None and waited + soonest <= max_wait
                    and (retry_until is None or self._clock() + soonest + 0.05 < retry_until)):
                log.info(
                    "all keys busy, waiting %.1fs for one to free up", soonest)
                self._pause(soonest + 0.05)
                waited += max(soonest, 0.05)
                continue
            break
        raise AllModelsFailed(failures or [
            "All configured models are cooling down; retry after their cooldowns expire."])

    # ---- LangChain helpers ----
    @staticmethod
    def _bind(client, tools, schema):
        if tools:
            client = client.bind_tools(list(tools))
        if schema:
            client = client.with_structured_output(schema)
        return client

    def client(self, name: str, key: str, tools: Optional[Sequence] = None, schema: Optional[type] = None):
        """The cached LangChain model for (config name, key), optionally with tools / structured output."""
        tool_key = tuple(getattr(t, "name", repr(t))
                         for t in tools) if tools else None
        cache_key = (name, key, tool_key, schema)
        with self._lock:
            client = self._clients.get(cache_key)
        if client is None:
            client = self._bind(self._client_factory(name, key), tools, schema)
            with self._lock:
                self._clients[cache_key] = client
        return client

    async def _free_router(self, name, key, tools, schema, history, options, deadline):
        # A read timeout restarts on each chunk. Cancel the whole inference at
        # the deadline, including responses that keep sending small chunks.
        # The SDK's async connection pool belongs to this invocation's event loop.
        model = self._client_factory(name, key)
        with model.client:
            async with model.client:
                client = self._bind(model, tools, schema)
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise TimeoutError("OpenRouter time budget exhausted")
                return await asyncio.wait_for(client.ainvoke(history, **options), remaining)

    def invoke(self, models: Sequence[str], messages: list, *,
               tools: Optional[Sequence] = None, schema: Optional[type] = None,
               groq_options: Optional[dict] = None,
               est_tokens: Optional[int] = None, retry_budget_s: float | None = None):
        if tools and schema:
            raise ValueError("Use either tools or schema, not both.")
        deadline = None if retry_budget_s is None else self._clock() + retry_budget_s

        # Gemini requires its original signature on function calls in this turn.
        # A call issued by another provider cannot be continued through Gemini.
        calls = [m for m in messages if isinstance(m, AIMessage) and m.tool_calls] if tools else []
        if any(not m.additional_kwargs.get("__gemini_function_call_thought_signatures__") for m in calls):
            models = [name for name in models if self._configs[name]["provider"] != "google"]

        def call(name, settings, key):
            # TARZ runs tool calls itself, after confirmation and argument checks.
            options = {}
            history = messages
            if settings["provider"] == "google":
                options["automatic_function_calling"] = {"disable": True}
            elif settings["provider"] == "groq" and groq_options:
                options.update(groq_options)
                if "gpt-oss" not in settings.get("model", ""):
                    options.pop("reasoning_effort", None)
            if calls and settings["provider"] != "google":
                history = [
                    AIMessage(content=visible_text(m.content), tool_calls=m.tool_calls, id=m.id)
                    if isinstance(m, AIMessage) and m.tool_calls else m for m in messages
                ]
            if settings.get("model") == "openrouter/free":
                stop = self._clock() + settings["timeout"] / 1000
                if deadline is not None:
                    stop = min(stop, deadline)
                if groq_options and "max_tokens" in groq_options:
                    options["max_tokens"] = groq_options["max_tokens"]
                result = asyncio.run(self._free_router(name, key, tools, schema, history, options, stop))
            else:
                result = self.client(name, key, tools, schema).invoke(history, **options)
            if schema and result is None:
                raise EmptyResponse(f"{name} returned no structured output")
            return result

        return self.run(models, call, est_tokens=est_tokens or _estimate_tokens(messages),
                        retry_budget_s=retry_budget_s)

    # ---- debugging ----
    def _label(self, scope_key: tuple) -> str:
        """Readable name for a cooldown entry. Shows key NUMBER (#1, #2), never any part of the key itself."""
        parts = []
        for i, p in enumerate(scope_key):
            if i == 2 and scope_key[0] in ("auth", "rate") and p != "*":
                keys = list(self._api_keys.get(scope_key[1], ()))
                p = f"#{keys.index(p) + 1}" if p in keys else "?"
            parts.append(str(p))
        return " ".join(parts)

    def stats(self) -> dict:
        """Tokens used in the last 60s per (provider, key #, model) and active cooldowns."""
        now = self._clock()
        with self._lock:
            usage = {}
            for (provider, key, model_id), q in self._usage.items():
                total = sum(tok for t, tok in q if t > now - USAGE_WINDOW)
                if total:
                    keys = list(self._api_keys.get(provider, ()))
                    idx = keys.index(key) + 1 if key in keys else "*"
                    usage[f"{provider}#{idx}:{model_id}"] = total
            blocked = {self._label(k): round(v - now, 1)
                       for k, v in self._blocked.items() if v > now}
        return {"tokens_last_60s": usage, "cooling_down": blocked}


_gateway: Optional[LLMGateway] = None
_gateway_lock = threading.Lock()


def get_gateway() -> LLMGateway:
    global _gateway
    with _gateway_lock:
        if _gateway is None:
            from config_settings import config as cfg
            from Tools.cancel_state import check_cancel
            _gateway = LLMGateway(cfg.MODEL_CONFIGS, cfg.API_KEYS, cfg.make_llm,
                                  cancel_check=check_cancel,
                                  limits=getattr(cfg, "MODEL_LIMITS", None))
        return _gateway
