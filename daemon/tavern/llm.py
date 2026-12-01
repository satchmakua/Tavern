"""LLM clients. OllamaClient talks to a local Ollama; FakeLLM runs the loop offline.

Ollama's native /api/chat with `"format": "json"` gives constrained JSON decoding,
which is what the directive channel needs. (The OpenAI-compatible /v1 endpoint at the
same host is also available, but native json-format is the most reliable here.)
"""
from __future__ import annotations

import json
import random
from typing import Any, Protocol, cast

import httpx


class LLMError(RuntimeError):
    """The LLM couldn't be reached, or answered with an error."""
    pass


class LLM(Protocol):
    """What the daemon needs from an LLM: one JSON completion per turn."""
    async def complete(self, *, model: str, system: str, user: str) -> str:
        """Complete one turn.

        Args:
            model: The model to run.
            system: The system prompt.
            user: The turn's user message.

        Returns:
            The model's reply, a JSON object as text.
        """
        ...
    async def warmup(self, *, model: str) -> None:
        """Load a model ahead of its first turn.

        Args:
            model: The model.
        """
        ...
    async def aclose(self) -> None:
        """Release the client's resources."""
        ...


class OllamaClient:
    """An LLM client for a local Ollama, asking for JSON output.

    Args:
        host: Ollama's URL.
        timeout: Seconds to wait on a request.
        temperature: The sampling temperature.
        keep_alive: How long Ollama keeps a model loaded between calls.
    """
    def __init__(self, host: str, timeout: float, temperature: float = 0.8, keep_alive: str = "30m") -> None:
        self._client = httpx.AsyncClient(base_url=host.rstrip("/"), timeout=timeout)
        self._temperature = temperature
        self._keep_alive = keep_alive

    async def complete(self, *, model: str, system: str, user: str) -> str:
        """Complete one turn through Ollama's chat endpoint, in JSON mode.

        Args:
            model: The model to run.
            system: The system prompt.
            user: The turn's user message.

        Returns:
            The model's reply.

        Raises:
            LLMError: If Ollama answers with an error or can't be reached.
        """
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "format": "json",
            "stream": False,
            "keep_alive": self._keep_alive,
            "options": {"temperature": self._temperature},
        }
        try:
            resp = await self._client.post("/api/chat", json=payload)
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise LLMError(f"Ollama returned {e.response.status_code}: {e.response.text[:200]}") from e
        except httpx.HTTPError as e:
            raise LLMError(f"could not reach Ollama at {self._client.base_url}: {e}") from e
        return cast(str, resp.json()["message"]["content"])

    async def warmup(self, *, model: str) -> None:
        """Load a model into VRAM ahead of time so the first real turn isn't cold.

        Args:
            model: The model.

        Raises:
            LLMError: If Ollama can't load it.
        """
        try:
            resp = await self._client.post(
                "/api/generate", json={"model": model, "keep_alive": self._keep_alive}
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise LLMError(f"Ollama returned {e.response.status_code}: {e.response.text[:200]}") from e
        except httpx.HTTPError as e:
            raise LLMError(f"could not reach Ollama at {self._client.base_url}: {e}") from e

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()


class FakeLLM:
    """Offline stand-in so the whole pipeline runs without Ollama installed.

    Returns deterministic-ish, schema-valid JSON. Good for exercising gating,
    routing, rate limits, and rendering before a model is available.

    Args:
        seed: The random seed; None for an unseeded run.
    """

    _LINES = [
        "rax done, going aggressive",
        "watch their expo, i'll feint north",
        "need 30s for my second hero",
        "creeping the green camp, back soon",
        "nice, that push folded",
        "teching now, hold them off",
    ]
    _STRATS = ["expand_now", "tech_up", "mass_grunt", "defend", "creep_more"]
    _PHASES = ["opening", "early", "mid", "late"]
    _OBJECTIVES = ["pressure their natural", "secure a fast expansion", "tech to tier 2 then push",
                   "defend and creep for XP", "mass air and contain"]

    def __init__(self, seed: int | None = None) -> None:
        self._rng = random.Random(seed)

    async def complete(self, *, model: str, system: str, user: str) -> str:
        """Return a canned reply: a game plan for a strategist call, a chat line otherwise.

        Args:
            model: Ignored.
            system: Ignored.
            user: The turn's message; a strategist call is told apart by its marker.

        Returns:
            The reply, as JSON text.
        """
        if "[STRATEGIST]" in user:  # a Strategist call expects a GamePlan
            return json.dumps({
                "phase": self._rng.choice(self._PHASES),
                "intent": self._rng.choice(self._STRATS),
                "objective": self._rng.choice(self._OBJECTIVES),
                "target_player": None,
                "posture": round(self._rng.random(), 2),
                "tech_goal": self._rng.choice(["tier2", "air", "casters", None]),
                "rationale": "(fake-llm plan)",
            })
        # Pull the persona's name out of the system prompt for a touch of flavor.
        say = self._rng.choice(self._LINES)
        out: dict[str, Any] = {"say_in_chat": say, "say_aloud": None, "thinking": "(fake-llm)"}
        if self._rng.random() < 0.4:
            out["directive"] = {
                "strategy": self._rng.choice(self._STRATS),
                "aggression": round(self._rng.random(), 2),
                "target_player": None,
            }
        if self._rng.random() < 0.1:
            out["say_aloud"] = "let's go!"
        return json.dumps(out)

    async def warmup(self, *, model: str) -> None:
        """Do nothing: there is no model to load.

        Args:
            model: Ignored.
        """
        return None

    async def aclose(self) -> None:
        """Do nothing: there is nothing to release."""
        return None
