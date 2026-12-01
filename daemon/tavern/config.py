"""Daemon configuration. Env vars override defaults; CLI overrides env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# repo_root/daemon/tavern/config.py  ->  parents[2] == repo root
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PERSONAS_DIR = REPO_ROOT / "personas"
# Voice tooling installed per-machine by scripts/setup.ps1 (gitignored).
TOOLS_DIR = REPO_ROOT / "tools"


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass
class Config:
    # --- LLM / Ollama ---
    """The daemon's settings; environment variables override the defaults.

    Attributes:
        ollama_host: Ollama's URL (`TAVERN_OLLAMA_HOST`).
        default_model: The personas' default model (`TAVERN_MODEL`).
        temperature: The sampling temperature (`TAVERN_TEMPERATURE`).
        request_timeout: Seconds to wait on Ollama (`TAVERN_TIMEOUT`).
        keep_alive: How long Ollama keeps a model loaded between turns (`TAVERN_KEEP_ALIVE`).
        personas_dir: Where the persona YAMLs live (`TAVERN_PERSONAS_DIR`).
        piper_exe: The Piper TTS binary.
        piper_voices_dir: The installed Piper voices.
        whisper_exe: The whisper.cpp binary.
        whisper_model: The whisper model file.
        default_voice: The Piper voice to fall back on.
        audio_output: Whether to play TTS aloud; False prints it only.
        ptt_key: The push-to-talk key: a pynput key name or a character.
        mic_device: The input device index; None for the system default.
        mic_samplerate: The capture rate; whisper.cpp expects 16 kHz mono.
        speaker_name: The tag on this mic's utterances.
        strategist_model: The strategist's model (`TAVERN_STRATEGIST_MODEL`); empty for the
            default model.
        strategist_interval: Seconds between re-plans.
        strategist_jitter: Random spread on that interval, in seconds.
        state_file_name: The state file the map writes.
        directive_file_name: The directive file the daemon writes in raw mode.
        directive_seq_prefix: The rotating directive files' prefix in wc3 mode.
        directive_cursor_name: The cursor file the map reads once at start.
        directive_seq_keep: How many recent rotating files to keep.
        state_poll_interval: Seconds between checks of the state file.
        directive_flush_interval: Seconds between directive flushes.
        directive_chat_limit: The most chat lines kept in the directive file.
        idle_banter_seconds: Each persona's base idle-banter interval, in seconds.
        idle_banter_jitter: Random spread on that interval, in seconds.
        chat_min_interval: The fewest seconds between one persona's idle lines.
        ai_to_ai_turn_cap: The most consecutive AI-to-AI replies before both fall silent.
        chat_history_limit: The most lines kept in the shared chat history.
        history_for_prompt: How many recent lines the LLM sees.
    """
    ollama_host: str = field(default_factory=lambda: _env("TAVERN_OLLAMA_HOST", "http://localhost:11434"))
    default_model: str = field(default_factory=lambda: _env("TAVERN_MODEL", "llama3.1:8b"))
    temperature: float = field(default_factory=lambda: float(_env("TAVERN_TEMPERATURE", "0.8")))
    request_timeout: float = field(default_factory=lambda: float(_env("TAVERN_TIMEOUT", "60")))
    # keep models resident in VRAM between turns so there's no per-turn reload
    keep_alive: str = field(default_factory=lambda: _env("TAVERN_KEEP_ALIVE", "30m"))

    # --- paths ---
    personas_dir: Path = field(
        default_factory=lambda: Path(_env("TAVERN_PERSONAS_DIR", str(DEFAULT_PERSONAS_DIR)))
    )

    # --- voice tooling (used by the M3 Voice Frontend; installed under <repo>/tools) ---
    piper_exe: Path = field(default_factory=lambda: TOOLS_DIR / "piper" / "piper.exe")
    piper_voices_dir: Path = field(default_factory=lambda: TOOLS_DIR / "piper" / "voices")
    whisper_exe: Path = field(default_factory=lambda: TOOLS_DIR / "whisper" / "Release" / "whisper-cli.exe")
    whisper_model: Path = field(default_factory=lambda: TOOLS_DIR / "whisper" / "models" / "ggml-base.en.bin")

    # --- voice frontend behavior (M3, design §3) ---
    default_voice: str = "en_US-lessac-medium"  # fallback Piper voice (file stem)
    audio_output: bool = True                   # actually play TTS (False = print only)
    ptt_key: str = "ctrl_r"                     # push-to-talk key (pynput Key name or char)
    mic_device: int | None = None            # input device index (None = system default)
    mic_samplerate: int = 16000                 # whisper.cpp expects 16 kHz mono
    speaker_name: str = "you"                   # tag applied to this mic's utterances

    # --- strategist (Strategy track S1): the deliberate per-team planner ---
    strategist_model: str = field(default_factory=lambda: _env("TAVERN_STRATEGIST_MODEL", ""))  # "" -> default_model
    strategist_interval: float = 25.0   # base cadence for re-planning
    strategist_jitter: float = 5.0

    # --- bridge (Phase D): file channel to/from the WC3 map (w3ts FileIO, §5) ---
    # Map writes <bridge_dir>/TavernState.txt; daemon writes TavernDirective.txt.
    # (w3ts File requires .txt/.pld; bridge_dir is the map's CustomMapData folder.)
    state_file_name: str = "TavernState.txt"
    directive_file_name: str = "TavernDirective.txt"  # raw mode (offline testing)
    # wc3 mode: rotating seq files defeat the Reforged Preload cache bug (map's
    # Preloader caches a filename for the whole session, so each update needs a new name).
    directive_seq_prefix: str = "TavernDir"           # -> TavernDir0.txt, TavernDir1.txt, …
    directive_cursor_name: str = "TavernDirCursor.txt"  # "<seq>|<maxChatId>"; map reads once at start
    directive_seq_keep: int = 30                       # keep this many recent seq files
    state_poll_interval: float = 0.5     # how often to check the state file for changes
    directive_flush_interval: float = 0.5  # how often to flush pending directives to disk
    directive_chat_limit: int = 50       # bounded chat log kept in the directive file

    # --- gating / cadence (design §7, §9) ---
    idle_banter_seconds: float = 30.0   # base idle-banter interval per persona
    idle_banter_jitter: float = 12.0    # +/- jitter so personas don't sync up
    chat_min_interval: float = 6.0      # throttle: at most one idle chat line per persona per N s
    ai_to_ai_turn_cap: int = 3          # max consecutive AI->AI replies before both fall silent
    chat_history_limit: int = 50        # bounded shared chat history
    history_for_prompt: int = 10        # how many recent lines the LLM sees
