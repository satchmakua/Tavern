"""The Hub: shared chat, game state, directives and voice queue, plus wake routing.

It holds the shared chat history, the latest game state, the directive log and the
voice queue, and decides which personas react to what (design §7, §9).

Wake sources:
  - mention   : a human or persona names a persona  -> priority wake (bypasses idle throttle)
  - event     : a major game event (hero death, base lost, broadcast banter prompt)
  - idle      : each persona's own jittered banter timer (handled in persona loops)

Loop damping: an AI replies to another AI at most `ai_to_ai_turn_cap` times in a
run before falling silent; a broadcast event wakes only one randomly-chosen
eligible persona (the duplicate-response arbiter).
"""
from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from .config import Config
from .persona import Persona
from .schema import Directive

SpeakerKind = Literal["human", "ai", "system"]


@dataclass
class ChatLine:
    """One line in the shared chat.

    Attributes:
        speaker: Who said it.
        text: What they said.
        kind: Whether a human, an AI or the system said it.
        ts: When, as a Unix timestamp.
    """
    speaker: str
    text: str
    kind: SpeakerKind
    ts: float

    def as_dict(self) -> dict[str, Any]:
        """Return the line as a prompt sees it.

        Returns:
            The speaker, the text and the kind.
        """
        return {"speaker": self.speaker, "text": self.text, "kind": self.kind}


@dataclass
class DirectiveRecord:
    """A directive a persona issued, and when.

    Attributes:
        persona: The persona's name.
        player_id: Its player slot.
        directive: The directive.
        ts: When, as a Unix timestamp.
    """
    persona: str
    player_id: int
    directive: Directive
    ts: float


class Hub:
    """The shared state every persona loop reads and writes.

    Args:
        config: The daemon's settings.
        rng: The random source for the broadcast arbiter; a fresh one when omitted.
    """
    def __init__(self, config: Config, *, rng: random.Random | None = None) -> None:
        self.config = config
        self.personas: list[Persona] = []
        self._by_name: dict[str, Persona] = {}
        self.chat: deque[ChatLine] = deque(maxlen=config.chat_history_limit)
        self.latest_state: dict[str, Any] = {}
        self.directives: list[DirectiveRecord] = []
        self.team_plans: dict[str, Any] = {}  # team -> GamePlan (Strategy track S1)
        self.voice_out: asyncio.Queue[tuple[Persona, str]] = asyncio.Queue()
        self._rng = rng or random.Random()
        # Optional render hook, invoked the moment a line is posted so console
        # output stays in true chronological order. (line, source_persona|None)
        self.on_line: Callable[[ChatLine, Persona | None], None] | None = None
        # Optional hook fired when a directive is recorded (used by the bridge writer).
        self.on_directive: Callable[[DirectiveRecord], None] | None = None
        # Optional hook fired when a team plan changes (used by the bridge writer).
        self.on_plan: Callable[[str, Any], None] | None = None

    # --- registration ---
    def register(self, personas: Iterable[Persona]) -> None:
        """Set the personas the Hub routes to.

        Args:
            personas: The personas.
        """
        self.personas = list(personas)
        self._by_name = {p.name.lower(): p for p in self.personas}

    # --- reads for the persona loop ---
    def recent_chat(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Return the most recent chat lines, as prompts see them.

        Args:
            limit: How many; defaults to the configured prompt history.

        Returns:
            The lines, oldest first.
        """
        limit = limit or self.config.history_for_prompt
        return [line.as_dict() for line in list(self.chat)[-limit:]]

    # --- state ---
    def set_state(self, state: dict[str, Any]) -> None:
        """Replace the latest game-state snapshot.

        Args:
            state: The snapshot.
        """
        self.latest_state = state

    # --- team plans (Strategy track S1) ---
    def set_plan(self, team: str, plan: Any) -> None:
        """Set a team's plan, and tell the plan hook.

        Args:
            team: The team.
            plan: Its new plan.
        """
        self.team_plans[team] = plan
        if self.on_plan:
            self.on_plan(team, plan)

    def plan_for(self, team: str) -> Any | None:
        """Return a team's current plan.

        Args:
            team: The team.

        Returns:
            The plan, or None before the first one.
        """
        return self.team_plans.get(team)

    # --- writes / routing ---
    def post_chat(self, speaker: str, text: str, kind: SpeakerKind, *, source: Persona | None = None) -> None:
        """Record a chat line and wake any personas named in it.

        Args:
            speaker: Who said it.
            text: What they said.
            kind: Whether a human, an AI or the system said it.
            source: The persona who said it, for an AI line.
        """
        self.chat.append(ChatLine(speaker=speaker, text=text, kind=kind, ts=time.time()))
        if self.on_line:
            self.on_line(self.chat[-1], source)
        self._route_mentions(text, kind, source)

    def _route_mentions(self, text: str, kind: SpeakerKind, source: Persona | None) -> None:
        for persona in self.personas:
            if source is not None and persona is source:
                continue
            if not persona.mentioned_in(text):
                continue
            if kind == "ai":
                # AI->AI: respect the turn cap so two bots don't loop forever.
                speaker_key = source.name if source else "?"
                count = persona.ai_reply_counts.get(speaker_key, 0)
                if count >= self.config.ai_to_ai_turn_cap:
                    continue
                persona.ai_reply_counts[speaker_key] = count + 1
            else:
                # a human spoke -> reset the AI->AI counters, the conversation moved on
                persona.ai_reply_counts.clear()
            persona.trigger(priority=True)

    def emit_event(self, text: str, *, wake: list[str] | None = None, broadcast: bool = False) -> None:
        """Record a game event and wake personas.

        - wake=[names]: wake exactly those personas (priority).
        - broadcast=True: wake a single randomly-chosen persona (arbiter), so a
          map-wide moment doesn't make everyone pile on at once.

        Args:
            text: The event.
            wake: The personas to wake, by name.
            broadcast: Whether to wake one persona chosen at random.
        """
        self.chat.append(ChatLine(speaker="*event*", text=text, kind="system", ts=time.time()))
        if self.on_line:
            self.on_line(self.chat[-1], None)
        targets: list[Persona] = []
        if wake:
            wanted = {n.lower() for n in wake}
            targets = [p for p in self.personas if p.name.lower() in wanted]
        elif broadcast and self.personas:
            targets = [self._rng.choice(self.personas)]
        for p in targets:
            p.trigger(priority=True)

    def record_directive(self, persona: Persona, directive: Directive) -> None:
        """Log a persona's directive, and tell the directive hook.

        Args:
            persona: The persona.
            directive: Its directive.
        """
        rec = DirectiveRecord(
            persona=persona.name, player_id=persona.player_id, directive=directive, ts=time.time()
        )
        self.directives.append(rec)
        if self.on_directive:
            self.on_directive(rec)
