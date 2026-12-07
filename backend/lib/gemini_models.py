"""
Gemini model choice that survives a retired / wrong / overloaded model (stdlib only).

Seen on the server:
  * GEMINI_MODEL=gemini-flash-lite-latest -> 404 "not found for API version v1"
  * configured Flash models can return 503/504 under load;
  * stale model IDs can return 404 and should be skipped immediately.

A call tries the configured model first, then PREFERRED_MODELS (newest first), and remembers the one that worked
(per purpose):
  * "model not found" (404)               -> next model at once
  * busy / overloaded / timeout (5xx)     -> ONE retry after a short pause, then the next model
  * anything else (bad key, quota, ...)   -> fails loudly, no model hopping
Every request has its own timeout (REQUEST_TIMEOUT_MS) and the whole call a time budget (an attempt is only
started if it can finish inside it), so a slow Gemini cannot hold the screen for minutes: ModelBusy is raised.

Fallback behavior:
  * 404 models are cached as unavailable for DEAD_TTL_S;
  * if configured/static candidates fail, discover Flash models enabled for this API key;
  * retry the first candidate once, then try discovered fallbacks once each;
  * bound each network call with GEMINI_REQUEST_TIMEOUT_S (default 20 s).

Server setting: keep GEMINI_API_KEY configured. GEMINI_MODEL and GEMINI_INVOICE_MODEL are optional overrides; other Flash models are discovered from the key.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Keep the static list small; discover other Flash models enabled for this API key.
PREFERRED_MODELS = ("gemini-3.8-flash",)
_working: dict[str, str] = {}


def _timeout_ms() -> int:
    try:
        return max(10, min(90, int(float(os.environ.get("GEMINI_REQUEST_TIMEOUT_S", "20"))))) * 1000
    except ValueError:
        return 30_000


REQUEST_TIMEOUT_MS = _timeout_ms()     # one request to Gemini (milliseconds)
RETRY_PAUSE_S = 1.0
RETRY_PAUSES_S = (1.0, 2.0)
DEFAULT_ATTEMPTS = 2
TRANSIENT_CODES = frozenset({500, 502, 503, 504})
DEAD_TTL_S = 3600.0                    # a 404 model is not called again for an hour
_dead: dict[str, float] = {}
_NOT_TEXT_MODELS = ("image", "tts", "audio", "live", "native", "embedding", "robotics", "computer-use", "veo", "imagen")


class ModelUnavailable(Exception):
    """The key works but no candidate model exists for it."""


class ModelBusy(Exception):
    """Models exist but are overloaded / too slow right now (503, timeouts). Trying again later usually works."""


def candidate_models(*configured: Optional[str], purpose: str = "default") -> list[str]:
    ordered = ([_working[purpose]] if purpose in _working else []) + list(configured) + list(PREFERRED_MODELS)
    out: list[str] = []
    for name in ordered:
        clean = re.sub(r"^models/", "", str(name or "").strip())
        if clean and clean not in out and not _is_dead(clean):
            out.append(clean)
    if not out:                          # everything is marked dead: forget it and try the list again
        _dead.clear()
        return candidate_models(*configured, purpose=purpose)
    return out


def _is_dead(model: str, now: Optional[float] = None) -> bool:
    since = _dead.get(model)
    if since is None:
        return False
    if (now if now is not None else time.monotonic()) - since > DEAD_TTL_S:
        _dead.pop(model, None)
        return False
    return True


def _version_key(name: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", name)) or (0,)


def pick_discovered(listing: Any, exclude: set) -> list[str]:
    """From client.models.list() choose flash models that can generate text, newest first, minus `exclude`."""
    names: list[str] = []
    try:
        for m in listing:
            raw = str(getattr(m, "name", "") or "")
            name = re.sub(r"^models/", "", raw)
            actions = getattr(m, "supported_actions", None)
            if actions is not None and "generateContent" not in list(actions):
                continue
            low = name.lower()
            if "flash" not in low or any(w in low for w in _NOT_TEXT_MODELS):
                continue
            if name and name not in exclude and name not in names:
                names.append(name)
    except Exception:  # noqa: BLE001 - discovery is a bonus, never an error
        logger.warning("Gemini model discovery failed", exc_info=True)
    names.sort(key=_version_key, reverse=True)
    return names


def is_model_not_found(exc: BaseException) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    text = str(exc)
    return code == 404 or ("NOT_FOUND" in text and "model" in text.lower())


def is_transient(exc: BaseException) -> bool:
    """Overloaded or slow (try again / another model), as opposed to a real error."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in TRANSIENT_CODES:
        return True
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timeout" in type(exc).__name__.lower():
        return True
    text = str(exc).lower()
    return any(word in text for word in ("unavailable", "high demand", "overloaded", "deadline_exceeded", "timed out"))


def build_client(genai: Any, types: Any, api_key: str, timeout_ms: int = REQUEST_TIMEOUT_MS) -> Any:
    """genai.Client with a per-request timeout; an older SDK that does not know http_options gets a plain client."""
    try:
        return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=timeout_ms))
    except (TypeError, AttributeError):
        return genai.Client(api_key=api_key)


def _remember(purpose: str, model: str, tried: list[str]) -> None:
    if tried:
        logger.warning("Gemini '%s' used '%s' because %s were not available. Set the model in the server settings to '%s'.",
                       purpose, model, ", ".join(tried), model)
    _working[purpose] = model


def _pause_for(attempt: int) -> float:
    """Pause before the next attempt (attempt is the 0-based number of the attempt that just failed)."""
    return RETRY_PAUSES_S[min(attempt, len(RETRY_PAUSES_S) - 1)]


async def generate_async(client: Any, *, purpose: str, configured: list, contents: Any, config: Any,
                         budget_s: float = 95.0, attempts: int = DEFAULT_ATTEMPTS, sleep: Callable = asyncio.sleep,
                         clock: Callable[[], float] = time.monotonic) -> Any:
    """await client.aio.models.generate_content(...) with model fallback, retries on overload and a time budget."""
    start = clock()
    tried: list[str] = []
    busy: list[str] = []
    models = candidate_models(*configured, purpose=purpose)
    for round_no in (0, 1):
        if round_no == 1:                                    # nothing worked: ask the key which models it really has
            try:
                listing = await asyncio.to_thread(lambda: list(client.models.list()))
            except Exception:  # noqa: BLE001
                logger.warning("Gemini model discovery failed", exc_info=True)
                break
            models = pick_discovered(listing, set(tried) | set(busy) | set(models) | set(_dead))
            if not models:
                break
            logger.warning("Gemini '%s': known models failed, also trying %s", purpose, ", ".join(models))
        for model_index, model in enumerate(models):
            # Retry the configured/first candidate once. Move quickly through
            # discovered fallbacks instead of spending 3 attempts on each model.
            model_attempts = attempts if model_index == 0 and round_no == 0 else 1
            for attempt in range(model_attempts):
                if clock() - start + REQUEST_TIMEOUT_MS / 1000 > budget_s:   # an attempt must be able to finish inside the budget
                    raise ModelBusy("The AI service is busy right now (no answer within %d seconds)" % budget_s)
                try:
                    response = await client.aio.models.generate_content(model=model, contents=contents, config=config)
                except Exception as exc:  # noqa: BLE001
                    if is_model_not_found(exc):
                        tried.append(model)
                        _dead[model] = time.monotonic()
                        logger.warning("Gemini model '%s' is not available (%s), trying the next one", model, purpose)
                        break
                    if is_transient(exc):
                        logger.warning("Gemini model '%s' is busy (%s), attempt %d/%d: %s", model, purpose, attempt + 1, model_attempts, exc)
                        if attempt + 1 < model_attempts:
                            await sleep(_pause_for(attempt))
                            continue
                        busy.append(model)
                        break
                    raise
                _remember(purpose, model, tried + busy)
                return response
    if busy:
        raise ModelBusy("The AI service is busy right now. Busy: " + ", ".join(busy))
    raise ModelUnavailable("No Gemini model was available. Tried: " + ", ".join(tried))


def generate_sync(client: Any, *, purpose: str, configured: list, contents: Any, config: Any,
                  budget_s: float = 95.0, attempts: int = DEFAULT_ATTEMPTS, sleep: Callable = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> Any:
    """client.models.generate_content(...) with the same rules (for code that runs in a worker thread)."""
    start = clock()
    tried: list[str] = []
    busy: list[str] = []
    models = candidate_models(*configured, purpose=purpose)
    for round_no in (0, 1):
        if round_no == 1:
            try:
                listing = list(client.models.list())
            except Exception:  # noqa: BLE001
                logger.warning("Gemini model discovery failed", exc_info=True)
                break
            models = pick_discovered(listing, set(tried) | set(busy) | set(models) | set(_dead))
            if not models:
                break
            logger.warning("Gemini '%s': known models failed, also trying %s", purpose, ", ".join(models))
        for model_index, model in enumerate(models):
            # Retry the configured/first candidate once. Move quickly through
            # discovered fallbacks instead of spending 3 attempts on each model.
            model_attempts = attempts if model_index == 0 and round_no == 0 else 1
            for attempt in range(model_attempts):
                if clock() - start + REQUEST_TIMEOUT_MS / 1000 > budget_s:
                    raise ModelBusy("The AI service is busy right now (no answer within %d seconds)" % budget_s)
                try:
                    response = client.models.generate_content(model=model, contents=contents, config=config)
                except Exception as exc:  # noqa: BLE001
                    if is_model_not_found(exc):
                        tried.append(model)
                        _dead[model] = time.monotonic()
                        logger.warning("Gemini model '%s' is not available (%s), trying the next one", model, purpose)
                        break
                    if is_transient(exc):
                        logger.warning("Gemini model '%s' is busy (%s), attempt %d/%d: %s", model, purpose, attempt + 1, model_attempts, exc)
                        if attempt + 1 < model_attempts:
                            sleep(_pause_for(attempt))
                            continue
                        busy.append(model)
                        break
                    raise
                _remember(purpose, model, tried + busy)
                return response
    if busy:
        raise ModelBusy("The AI service is busy right now. Busy: " + ", ".join(busy))
    raise ModelUnavailable("No Gemini model was available. Tried: " + ", ".join(tried))
