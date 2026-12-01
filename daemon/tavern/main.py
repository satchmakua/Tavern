"""Entry point: wire personas + Hub + LLM + FakeState into a running daemon.

M1 scope: chat-only, no game. The FakeState emitter feeds scripted state and
chat; persona loops decide what to say; everything renders to the console. Run
with --fake-llm to exercise the whole pipeline with no Ollama installed.
"""
from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from .bridge import DirectiveWriter, StateFileWatcher
from .config import Config
from .directives import normalize_intent
from .fakestate import FakeStateEmitter
from .hub import ChatLine, Hub
from .knowledge import ground
from .llm import LLM, FakeLLM, LLMError, OllamaClient
from .persona import Persona, load_personas
from .schema import Directive, OutputParseError, parse_output
from .strategy import GamePlan, Strategist
from .summarizer import build_user_prompt, summarize, summarize_outcome, summarize_team
from .voice import PiperTTS, VoiceInput, WhisperSTT

HERE = Path(__file__).resolve().parent
DEFAULT_SCENARIO = HERE.parent / "scenarios" / "skirmish.json"


# --------------------------------------------------------------------------- #
# console rendering
# --------------------------------------------------------------------------- #
class _Color:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _w(self, code: str, s: str) -> str:
        return f"\033[{code}m{s}\033[0m" if self.enabled else s

    def ally(self, s: str) -> str:   return self._w("32", s)
    def enemy(self, s: str) -> str:  return self._w("31", s)
    def human(self, s: str) -> str:  return self._w("36;1", s)
    def dim(self, s: str) -> str:    return self._w("2", s)
    def warn(self, s: str) -> str:   return self._w("33", s)


def _enable_windows_vt() -> bool:
    """Best-effort enable ANSI escapes on Windows.

    Returns:
        True if color is usable.
    """
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return True
    except Exception:
        return False


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


class Renderer:
    """Prints the game's chat, events, directives, voice lines and plans to the console.

    Args:
        color: The console's color codes.
    """
    def __init__(self, color: _Color) -> None:
        self.c = color

    def chat(self, persona: Persona, text: str) -> None:
        """Print a persona's chat line, its name colored by side.

        Args:
            persona: The persona.
            text: The line.
        """
        tag = self.c.ally(persona.name) if persona.is_ally else self.c.enemy(persona.name)
        print(f"{self.c.dim(_ts())} {tag}: {text}")

    def human(self, speaker: str, text: str) -> None:
        """Print a human's chat line.

        Args:
            speaker: Who said it.
            text: The line.
        """
        print(f"{self.c.dim(_ts())} {self.c.human(speaker)}: {text}")

    def event(self, text: str) -> None:
        """Print a game event.

        Args:
            text: The event.
        """
        print(f"{self.c.dim(_ts())} {self.c.dim('* ' + text)}")

    def directive(self, persona: Persona, d: Directive) -> None:
        """Print the directive a persona issued.

        Args:
            persona: The persona.
            d: The directive.
        """
        bits = []
        if d.strategy:
            bits.append(f"strategy={d.strategy}")
        if d.aggression is not None:
            bits.append(f"aggression={d.aggression}")
        if d.target_player:
            bits.append(f"target={d.target_player}")
        print(self.c.dim(f"           » {persona.name} directive: {', '.join(bits)}"))

    def voice(self, persona: Persona, text: str) -> None:
        """Print a line a persona says aloud.

        Args:
            persona: The persona.
            text: The line.
        """
        print(f"{self.c.dim(_ts())} 🔊 {persona.name} (voice): {text}")

    def plan(self, team: str, is_ally: bool, gp: GamePlan) -> None:
        """Print a team's new plan and its rationale.

        Args:
            team: The team.
            is_ally: Whether it is the allied team, for its color.
            gp: The plan.
        """
        tag = self.c.ally(team) if is_ally else self.c.enemy(team)
        print(f"{self.c.dim(_ts())} ◆ [{tag} plan] {gp.headline()}")
        if gp.rationale:
            print(self.c.dim(f"             ↳ {gp.rationale}"))

    def warn(self, text: str) -> None:
        """Print a warning.

        Args:
            text: The warning.
        """
        print(self.c.warn(f"           ! {text}"))


# --------------------------------------------------------------------------- #
# coroutines
# --------------------------------------------------------------------------- #
async def persona_loop(persona: Persona, hub: Hub, llm: LLM, config: Config, render: Renderer) -> None:
    """Run one persona: on each wake, ask the LLM for a turn and act on what it says.

    Idle wakes are throttled; mention and event wakes are not. A turn can post chat,
    queue a line to speak aloud, and issue a directive, its intent normalized first.

    Args:
        persona: The persona.
        hub: The shared Hub.
        llm: The LLM client.
        config: The daemon's settings.
        render: The console renderer.
    """
    while True:
        await persona.wake.wait()
        priority = persona.consume_wake()
        now = time.monotonic()
        if not priority and (now - persona.last_chat_ts) < config.chat_min_interval:
            continue  # idle throttle: stay quiet, we spoke recently

        model = persona.model or config.default_model
        summary = summarize(hub.latest_state, persona.player_id)
        plan = hub.plan_for(persona.team)
        plan_block = plan.as_prompt_block() if plan else None
        user = build_user_prompt(summary, hub.recent_chat(), team_plan=plan_block)
        try:
            raw = await llm.complete(model=model, system=persona.system_prompt, user=user)
            out = parse_output(raw)
        except (LLMError, OutputParseError) as e:
            render.warn(f"{persona.name}: {e}")
            continue

        if out.say_in_chat:
            persona.last_chat_ts = time.monotonic()
            # rendering happens via hub.on_line so order matches other lines
            hub.post_chat(persona.name, out.say_in_chat, kind="ai", source=persona)
        if out.say_aloud:
            await hub.voice_out.put((persona, out.say_aloud))
        if out.directive:
            # S2: normalize the persona's free-form intent to the controlled vocabulary.
            players = [p.get("name") for p in hub.latest_state.get("players", {}).values() if p.get("name")]
            canon, tgt = normalize_intent(out.directive.strategy, players)
            if canon:
                out.directive.strategy = canon
                # a target only makes sense for attack intents
                if tgt and canon.startswith("attack") and not out.directive.target_player:
                    out.directive.target_player = tgt
            hub.record_directive(persona, out.directive)
            render.directive(persona, out.directive)


async def strategist_loop(
    strategist: Strategist, hub: Hub, config: Config, render: Renderer, is_ally: bool
) -> None:
    """Deliberate per-team planner (Strategy track S1): slow cadence, fuller state.

    Args:
        strategist: The team's strategist.
        hub: The shared Hub.
        config: The daemon's settings, with the cadence.
        render: The console renderer.
        is_ally: Whether it plans for the allied team.
    """
    # First plan shortly after start (once some state exists), then on cadence.
    await asyncio.sleep(2.0)
    prev_state: dict[str, Any] | None = None
    while True:
        state = hub.latest_state
        summary = summarize_team(state, strategist.team)
        grounding = ground(state, strategist.team)                       # S2: RTS knowledge
        outcome = summarize_outcome(prev_state, state, strategist.team)  # S2: feedback
        try:
            plan = await strategist.propose(summary, hub.recent_chat(limit=12), outcome, grounding)
        except (LLMError, OutputParseError) as e:
            render.warn(f"strategist[{strategist.team}]: {e}")
        else:
            hub.set_plan(strategist.team, plan)
            render.plan(strategist.team, is_ally, plan)
            prev_state = state  # snapshot to diff against next round
        wait = config.strategist_interval + random.uniform(
            -config.strategist_jitter, config.strategist_jitter
        )
        await asyncio.sleep(max(5.0, wait))


async def idle_timer(persona: Persona, config: Config) -> None:
    """Wake a persona for idle banter on its own jittered timer.

    Args:
        persona: The persona.
        config: The daemon's settings, with the default interval and jitter.
    """
    base = persona.idle_banter_seconds or config.idle_banter_seconds
    while True:
        wait = base + random.uniform(-config.idle_banter_jitter, config.idle_banter_jitter)
        await asyncio.sleep(max(2.0, wait))
        persona.trigger(priority=False)


async def voice_consumer(hub: Hub, render: Renderer, tts: PiperTTS | None) -> None:
    """One persona speaks aloud at a time (design §3).

    Args:
        hub: The Hub, whose voice queue it drains.
        render: The console renderer.
        tts: The TTS engine; None prints the lines without speaking them.
    """
    while True:
        persona, text = await hub.voice_out.get()
        render.voice(persona, text)
        if tts is not None:
            # blocking synth+play off the event loop; the single consumer keeps it serial
            await asyncio.to_thread(tts.speak, text, persona.voice)
        else:
            await asyncio.sleep(min(4.0, 1.0 + len(text) * 0.04))  # simulate speaking time
        hub.voice_out.task_done()


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #
async def run(config: Config, args: argparse.Namespace) -> int:
    """Run the daemon: load the personas, start their loops, and feed them state.

    The state comes from the live bridge or a FakeState scenario, for the given duration
    or until interrupted.

    Args:
        config: The daemon's settings.
        args: The parsed command line.

    Returns:
        The exit status: 0, or 1 when no persona is found or the scenario file is missing.
    """
    color = _Color(enabled=(not args.no_color) and _enable_windows_vt())
    render = Renderer(color)

    personas = load_personas(config.personas_dir)
    if args.persona:
        wanted = {n.lower() for n in args.persona}
        personas = [p for p in personas if p.name.lower() in wanted]
    if not personas:
        print(color.warn(f"No personas found in {config.personas_dir}"), file=sys.stderr)
        return 1

    hub = Hub(config, rng=random.Random(args.seed))
    hub.register(personas)

    def on_line(line: ChatLine, source: Persona | None) -> None:
        if source is not None:
            render.chat(source, line.text)
        elif line.kind == "human":
            render.human(line.speaker, line.text)
        else:
            render.event(line.text)

    hub.on_line = on_line

    # Bridge mode (Phase D): wire the file channel to/from the WC3 map. The
    # DirectiveWriter tees off the same hub hooks the console renderer uses.
    writer: DirectiveWriter | None = None
    if args.bridge:
        bridge_dir = Path(args.bridge)
        bridge_dir.mkdir(parents=True, exist_ok=True)
        writer = DirectiveWriter(bridge_dir, hub, config, wc3=args.wc3)
        _console_on_line = on_line

        def on_line_bridge(line: ChatLine, source: Persona | None) -> None:
            _console_on_line(line, source)  # tee to console for debugging
            writer.note_chat(line, source)

        hub.on_line = on_line_bridge
        hub.on_directive = writer.note_directive
        hub.on_plan = writer.note_plan

    llm: LLM = FakeLLM(seed=args.seed) if args.fake_llm else OllamaClient(
        config.ollama_host, config.request_timeout, config.temperature, config.keep_alive
    )

    print(color.dim(
        f"Tavern daemon — {len(personas)} persona(s): "
        + ", ".join(p.name for p in personas)
        + ("  [fake-llm]" if args.fake_llm else f"  [ollama {config.ollama_host}]")
    ))

    # One Strategist per distinct team (Strategy track S1).
    strat_model = config.strategist_model or config.default_model
    teams = sorted({p.team for p in personas})
    strategists = {team: Strategist(team, llm, strat_model) for team in teams}
    ally_teams = {p.team for p in personas if p.is_ally}

    # Warm each distinct model into VRAM before anyone is asked to think,
    # so the first real turn isn't a multi-second cold load (design §7 latency).
    if not args.fake_llm:
        models = {p.model or config.default_model for p in personas} | {strat_model}
        for model in sorted(models):
            print(color.dim(f"  warming {model} …"))
            try:
                await llm.warmup(model=model)
            except LLMError as e:
                render.warn(f"warmup {model}: {e}")

    # Voice out (M3): synthesize say_aloud lines with Piper, one at a time.
    tts: PiperTTS | None = None
    if config.audio_output and not args.no_audio:
        tts = PiperTTS(config)
        if not tts.available:
            render.warn("Piper voices not found — falling back to printed voice lines")
            tts = None

    # Voice in (M3): push-to-talk mic → whisper → human chat, tagged by speaker.
    voice_in: VoiceInput | None = None
    if args.voice:
        stt = WhisperSTT(config)
        if not stt.available:
            render.warn("whisper.cpp not found — --voice disabled")
        else:
            loop = asyncio.get_running_loop()

            def on_utterance(speaker: str, text: str) -> None:  # called from a worker thread
                loop.call_soon_threadsafe(hub.post_chat, speaker, text, "human")

            voice_in = VoiceInput(config, stt, on_utterance)
            try:
                voice_in.start()
                print(color.dim(f"  voice-in: push-to-talk on [{config.ptt_key}] as '{config.speaker_name}'"))
            except Exception as e:  # missing deps / no audio device
                render.warn(f"--voice could not start: {e}")
                voice_in = None

    tasks: list[asyncio.Task[Any]] = []
    tasks.append(asyncio.create_task(voice_consumer(hub, render, tts)))
    for team, strategist in strategists.items():
        tasks.append(asyncio.create_task(
            strategist_loop(strategist, hub, config, render, is_ally=(team in ally_teams))
        ))
    for p in personas:
        tasks.append(asyncio.create_task(persona_loop(p, hub, llm, config, render)))
        tasks.append(asyncio.create_task(idle_timer(p, config)))

    # Input source: live bridge files, or a scripted FakeState scenario.
    duration = float(args.duration) if args.duration else None
    if args.bridge:
        watcher = StateFileWatcher(Path(args.bridge), hub, config, wc3=args.wc3)
        tasks.append(asyncio.create_task(watcher.run()))
        tasks.append(asyncio.create_task(cast(DirectiveWriter, writer).run()))  # set above
        print(color.dim(f"  bridge: {Path(args.bridge).resolve()}  "
                        f"(reads {config.state_file_name}, writes {config.directive_file_name})"))
    elif args.scenario:
        scenario_path = Path(args.scenario)
        if not scenario_path.exists():
            print(color.warn(f"Scenario not found: {scenario_path}"), file=sys.stderr)
            return 1
        emitter = FakeStateEmitter(hub, scenario_path, speed=args.speed)
        if duration is None:
            duration = emitter.duration + 8.0  # tail so late reactions render
        tasks.append(asyncio.create_task(emitter.run()))
    if duration is None and not args.bridge:
        duration = 60.0  # plain run with no scenario: bounded default

    try:
        if duration is None:
            await asyncio.Event().wait()  # bridge mode: run until Ctrl-C
        else:
            await asyncio.sleep(duration)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        if voice_in is not None:
            voice_in.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await llm.aclose()

    print(color.dim(f"\n--- session over: {len(hub.directives)} directive(s) issued ---"))
    return 0


def cli(argv: list[str] | None = None) -> int:
    """Parse the command line, apply its overrides, and run the daemon.

    Args:
        argv: The arguments; None for `sys.argv`.

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(prog="tavern", description="Tavern Companion Daemon (M1: chat-only)")
    parser.add_argument("--fake-llm", action="store_true", help="run offline with a canned LLM (no Ollama)")
    parser.add_argument("--scenario", default=str(DEFAULT_SCENARIO), help="FakeState scenario JSON (or 'none')")
    parser.add_argument("--bridge", default=None, metavar="DIR",
                        help="run against the live WC3 file bridge in DIR (reads TavernState.txt, writes TavernDirective.txt); runs until Ctrl-C")
    parser.add_argument("--wc3", action="store_true",
                        help="with --bridge: encode/decode the w3ts File (Preload) format for a real Reforged map")
    parser.add_argument("--persona", action="append", help="limit to persona by name (repeatable)")
    parser.add_argument("--duration", type=float, default=None, help="run for N seconds (default: scenario length + tail)")
    parser.add_argument("--speed", type=float, default=1.0, help="scenario playback speed multiplier")
    parser.add_argument("--model", default=None, help="override default Ollama model")
    parser.add_argument("--host", default=None, help="override Ollama host URL")
    parser.add_argument("--seed", type=int, default=None, help="RNG seed (deterministic banter/arbiter)")
    parser.add_argument("--voice", action="store_true", help="enable push-to-talk speech input (whisper.cpp)")
    parser.add_argument("--no-audio", action="store_true", help="don't play TTS audio (print voice lines instead)")
    parser.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    args = parser.parse_args(argv)

    try:  # so em dashes / emoji don't choke a cp1252 console
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except Exception:
        pass

    if args.scenario and args.scenario.lower() == "none":
        args.scenario = None

    config = Config()
    if args.model:
        config.default_model = args.model
    if args.host:
        config.ollama_host = args.host

    try:
        return asyncio.run(run(config, args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(cli())
