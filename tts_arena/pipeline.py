from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .base import AudioFormat, TTSResult
from .cli import build_adapters, env_bool
from .config import env, env_path, output_format_from_env, required_env
from .dialogue import DialogueScript, run_dialogue
from .gemini_normalizer import (
    GeminiDialogueNormalizer,
    dialogue_to_json,
    normalize_without_llm,
)


_FORMAL_TOPICS = {
    "interview", "business", "formal", "meeting", "presentation",
    "negotiat", "professional", "office", "work", "client", "proposal",
    "contract", "report", "conference", "seminar",
}
_CASUAL_TOPICS = {
    "casual", "chat", "friend", "daily", "restaurant", "shopping",
    "travel", "hobby", "weekend", "family", "date", "party",
}


def voice_settings_for_register(register: str) -> dict:
    """ElevenLabs voice_settings per speaking register.

    Callers that know the register (the daily lesson pipeline) pass it directly;
    the Telegram path infers it from the topic slug below.
    """
    # Style above ~0.3 combined with low stability measurably degraded Japanese
    # articulation in A/B tests (part numbers and counters came out slurred), so
    # these presets stay on the calm side — shadowing needs clarity over drama.
    if register == "formal":
        # Business / interview: composed, clearly articulated
        return {"stability": 0.45, "similarity_boost": 0.75, "style": 0.30, "use_speaker_boost": True}
    if register == "casual":
        # Casual conversation: a bit more movement, still steady
        return {"stability": 0.40, "similarity_boost": 0.75, "style": 0.35, "use_speaker_boost": True}
    # General default
    return {"stability": 0.45, "similarity_boost": 0.75, "style": 0.30, "use_speaker_boost": True}


def _voice_settings_for_topic(topic_slug: str) -> dict:
    slug = topic_slug.lower()
    if any(k in slug for k in _FORMAL_TOPICS):
        return voice_settings_for_register("formal")
    if any(k in slug for k in _CASUAL_TOPICS):
        return voice_settings_for_register("casual")
    return voice_settings_for_register("general")


# (A, B) defaults for Edge and Azure, which share Microsoft's voice catalogue.
# Japanese reads EDGE_TTS_VOICE_A / _B (AZURE_… likewise); every other language
# reads EDGE_TTS_VOICE_{LANG}_A / _B. The non-Japanese pairs are A male / B female
# to match the Japanese casting in .env.example. A language missing here gets the
# English pair, whose Multilingual voices can read most scripts.
MICROSOFT_VOICE_DEFAULTS = {
    "ja": ("ja-JP-NanamiNeural", "ja-JP-KeitaNeural"),
    "en": ("en-US-AndrewMultilingualNeural", "en-US-AvaMultilingualNeural"),
    "zh": ("zh-CN-YunxiNeural", "zh-CN-XiaoxiaoNeural"),
    "ko": ("ko-KR-InJoonNeural", "ko-KR-SunHiNeural"),
}


def _microsoft_voices(prefix: str, language: str) -> tuple[str, str]:
    default_a, default_b = MICROSOFT_VOICE_DEFAULTS.get(language, MICROSOFT_VOICE_DEFAULTS["en"])
    infix = "" if language == "ja" else f"_{language.upper()}"
    voice_a = env(f"{prefix}_TTS_VOICE{infix}_A", default_a) or default_a
    voice_b = env(f"{prefix}_TTS_VOICE{infix}_B", default_b) or default_b
    return voice_a, voice_b


def default_dialogue_voices(provider: str, language: str = "ja") -> dict[str, dict[str, str]]:
    voices: dict[str, dict[str, str]] = {
        "A": {},
        "B": {},
    }
    if provider == "elevenlabs":
        voice_a = env("ELEVENLABS_VOICE_ID")
        voice_b = env("ELEVENLABS_VOICE_ID2") or voice_a
        lang_voice_a = env(f"ELEVENLABS_VOICE_ID_{language.upper()}") if language != "ja" else None
        if lang_voice_a:
            # Turbo/flash v2.5 are multilingual, so the Japanese voices work for
            # other languages too unless a dedicated pair is configured.
            voice_a = lang_voice_a
            voice_b = env(f"ELEVENLABS_VOICE_ID_{language.upper()}2") or voice_a
        if voice_a:
            voices["A"]["elevenlabs"] = voice_a
        if voice_b:
            voices["B"]["elevenlabs"] = voice_b
    elif provider == "edge":
        voices["A"]["edge_tts"], voices["B"]["edge_tts"] = _microsoft_voices("EDGE", language)
    elif provider == "azure":
        voices["A"]["azure_tts"], voices["B"]["azure_tts"] = _microsoft_voices("AZURE", language)
    elif provider == "openai":
        voices["A"]["openai_tts"] = env("OPENAI_TTS_VOICE_A", "alloy") or "alloy"
        voices["B"]["openai_tts"] = env("OPENAI_TTS_VOICE_B", "onyx") or "onyx"
    return voices


# 独白直读 (one voice) and 对话直读 (A/B voices). Neither reaches Gemini: the text
# is voiced as typed, one turn per line, with nothing rewritten, translated or
# re-split.
VERBATIM_MODES = ("verbatim", "verbatim_dialogue")


async def normalize_user_dialogue(
    user_text: str,
    language: str = "ja",
    mode: str = "dialogue",
) -> DialogueScript:
    if mode not in VERBATIM_MODES and env_bool("ENABLE_GEMINI_DIALOGUE_PARSER", True):
        api_key = required_env("GEMINI_API_KEY")
        normalizer = GeminiDialogueNormalizer(
            api_key=api_key,
            model=env("GEMINI_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash",
        )
        return await normalizer.normalize(user_text, language=language, mode=mode)
    return normalize_without_llm(user_text, mode=mode)


# Readings and asides in brackets, e.g. 進捗（しんちょく）. The inner class stops at
# any bracket, so nested pairs come off innermost first; the leading whitespace
# goes too so English "word (aside)." does not keep a stray space.
_PARENTHETICAL = re.compile(r"\s*[（(][^（）()]*[）)]")


def strip_parentheticals(text: str) -> str:
    previous = None
    while previous != text:
        previous, text = text, _PARENTHETICAL.sub("", text)
    return text.strip()


async def synthesize_user_dialogue(
    user_text: str,
    output_root: Path | None = None,
    provider: str | None = None,
    output_format: AudioFormat | None = None,
    language: str = "ja",
    mode: str = "dialogue",
) -> tuple[DialogueScript, TTSResult]:
    provider = provider or env("DEFAULT_TTS_PROVIDER", "edge") or "edge"
    output_format = output_format or output_format_from_env()
    output_root = output_root or env_path("SERVICE_OUTPUT_DIR", "outputs/service") or Path("outputs/service")

    script = await normalize_user_dialogue(user_text, language=language, mode=mode)
    # The Gemini prompt already forbids brackets, but that is only a request, and
    # the non-LLM fallback passes input through verbatim. Strip them here so a
    # reading aid is never voiced. A turn with nothing left is dropped from both
    # scripts, so the returned one (brackets kept, also written to dialogue.json)
    # lines up one-to-one with the synthesized segments; the verbatim subtitles
    # rely on that.
    script = replace(
        script,
        voices=default_dialogue_voices(provider, language),
        turns=[turn for turn in script.turns if strip_parentheticals(turn.text)],
    )
    tts_script = replace(
        script,
        turns=[replace(turn, text=strip_parentheticals(turn.text)) for turn in script.turns],
    )

    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    output_stem = f"{script.topic_slug}_{ts}"
    output_dir = output_root / ts
    results = await run_dialogue(
        adapters=build_adapters({provider}),
        script=tts_script,
        output_dir=output_dir,
        output_format=output_format,
        reference_video=env_path("TTS_REFERENCE_VIDEO", "ref_japanese.mp4"),
        output_stem=output_stem,
        voice_settings_override=_voice_settings_for_topic(script.topic_slug),
        language=language,
    )
    result = results[0]
    (output_dir / "dialogue.json").write_text(dialogue_to_json(script), encoding="utf-8")
    return script, result
