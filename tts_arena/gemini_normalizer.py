from __future__ import annotations

import asyncio
import json
import re
from typing import Literal

from pydantic import BaseModel, Field

from .dialogue import DialogueScript, DialogueTurn


class NormalizedTurn(BaseModel):
    speaker: Literal["A", "B"] = Field(description="Speaker label, alternating A and B.")
    text: str = Field(description="Natural Japanese utterance to synthesize.")


class NormalizedDialogue(BaseModel):
    topic_slug: str = Field(
        description=(
            "2-3 word English snake_case topic label, max 30 chars. "
            "Summarises what the dialogue is about. "
            "Examples: 'train_schedule_inquiry', 'restaurant_order', 'job_interview'."
        )
    )
    turns: list[NormalizedTurn] = Field(description="Two-person dialogue turns.")


class LineTranslations(BaseModel):
    lines: list[str] = Field(
        description="One Simplified Chinese translation per input line, in the same order."
    )


class GeminiDialogueNormalizer:
    def __init__(self, api_key: str, model: str = "gemini-2.5-flash") -> None:
        self.api_key = api_key
        self.model = model

    async def normalize(
        self,
        user_text: str,
        language: str = "ja",
        mode: str = "dialogue",
    ) -> DialogueScript:
        return await asyncio.to_thread(self._sync_normalize, user_text, language, mode)

    def _sync_normalize(
        self,
        user_text: str,
        language: str = "ja",
        mode: str = "dialogue",
    ) -> DialogueScript:
        from google import genai

        client = genai.Client(api_key=self.api_key)
        language_name = language_label(language)
        task = (
            "自然な二人会話に整形してください。出力はA/Bのturnsにしてください。"
            if mode == "dialogue"
            else "自然な一人の独白・読み上げ教材に整形してください。出力はspeaker Aのみのturnsにしてください。"
        )
        form = "会話" if mode == "dialogue" else "読み上げ"
        prompt = (
            f"あなたは{language_name}シャドーイング教材の編集者です。\n"
            f"ユーザー入力を{language_name}の自然な{form}教材に変換してください。\n\n"
            "【厳守ルール】\n"
            f"1. 出力の text フィールドは{language_name}のみ。中国語・日本語解説・注釈・括弧書きは一切含めない。\n"
            "2. ユーザーが話題やシナリオを中国語等で提示した場合、そのテーマで新しい自然な文を生成する。\n"
            "3. 既に A:/B: 形式の場合は意味を変えずに整える。\n"
            "4. 一文が長い場合は音声練習しやすい短めの発話に分ける。\n"
            "5. 学習者向けなので自然な表現にする（不自然な直訳禁止）。\n\n"
            f"形式: {task}\n\n"
            f"ユーザー入力:\n{user_text}"
        )
        response = client.models.generate_content(
            model=self.model,
            contents=prompt,
            config={
                "response_mime_type": "application/json",
                "response_schema": NormalizedDialogue,
            },
        )
        parsed = response.parsed
        if parsed is None:
            parsed = NormalizedDialogue.model_validate_json(response.text)
        return DialogueScript(
            turns=[DialogueTurn(speaker=item.speaker, text=item.text) for item in parsed.turns],
            voices={},
            topic_slug=_sanitize_slug(parsed.topic_slug),
        )

    async def translate_to_chinese(self, lines: list[str], language: str = "ja") -> list[str]:
        """Line-for-line Chinese for the second subtitle line of the verbatim modes."""
        return await asyncio.to_thread(self._sync_translate, lines, language)

    def _sync_translate(self, lines: list[str], language: str) -> list[str]:
        from google import genai

        client = genai.Client(api_key=self.api_key)
        numbered = "\n".join(f"{index}. {line}" for index, line in enumerate(lines, start=1))
        prompt = (
            f"次の{language_label(language)}の各行を、自然な簡体字中国語に翻訳してください。\n"
            f"入力は{len(lines)}行です。同じ順序で、ちょうど{len(lines)}個の訳を返してください。"
            "行の結合・分割、番号、注釈は付けないこと。\n\n"
            f"{numbered}"
        )
        response = client.models.generate_content(
            model=self.model,
            contents=prompt,
            config={
                "response_mime_type": "application/json",
                "response_schema": LineTranslations,
            },
        )
        parsed = response.parsed
        if parsed is None:
            parsed = LineTranslations.model_validate_json(response.text)
        if len(parsed.lines) != len(lines):
            raise ValueError(f"{len(parsed.lines)} translations for {len(lines)} lines")
        return [re.sub(r"^\d+[.．、]\s*", "", line).strip() for line in parsed.lines]


def language_label(language: str) -> str:
    labels = {
        "ja": "日本語",
        "en": "英語",
        "zh": "中国語",
        "ko": "韓国語",
    }
    return labels.get(language, language)


def _sanitize_slug(raw: str) -> str:
    """Keep only ASCII alphanumeric and underscores, collapse runs, strip ends."""
    slug = re.sub(r"[^a-z0-9]+", "_", raw.lower().strip())
    return slug.strip("_")[:30] or "dialogue"


# Half-width A/B in either case, a half- or full-width colon, no space before it.
# Full-width Ａ, "A :" and names such as "田中:" are deliberately not prefixes.
SPEAKER_PREFIX = re.compile(r"^([ABab])[:：]\s*(.*)$")


def has_speaker_prefixes(text: str) -> bool:
    """True when every non-blank line starts with an A:/B: prefix."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(lines) and all(SPEAKER_PREFIX.match(line) for line in lines)


def normalize_without_llm(user_text: str, mode: str = "dialogue") -> DialogueScript:
    """Small fallback parser for A:/B: scripts and plain text.

    Also the whole parser for the two verbatim modes: `verbatim_dialogue` takes
    the speaker from the prefix and lets an unprefixed line continue the previous
    speaker; `verbatim` has one voice, so a prefix is dropped but switches nothing.
    """
    turns: list[DialogueTurn] = []
    for raw_line in user_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = SPEAKER_PREFIX.match(line)
        if match:
            text = match.group(2).strip()
            if not text:
                continue  # a bare "A:" has nothing to voice
            speaker = "A" if mode == "verbatim" else match.group(1).upper()
            turns.append(DialogueTurn(speaker=speaker, text=text))
        else:
            if mode == "verbatim_dialogue":
                speaker = turns[-1].speaker if turns else "A"
            elif mode in ("monologue", "verbatim"):
                speaker = "A"
            else:
                speaker = "A" if len(turns) % 2 == 0 else "B"
            turns.append(DialogueTurn(speaker=speaker, text=line))

    if not turns:
        turns = [DialogueTurn(speaker="A", text=user_text.strip())]
    return DialogueScript(turns=turns, voices={}, topic_slug=mode)


def dialogue_to_json(script: DialogueScript) -> str:
    payload = {
        "pause_ms": script.pause_ms,
        "turns": [
            {"speaker": turn.speaker, "text": turn.text}
            for turn in script.turns
        ],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)
