"""Project displayed dialogue onto the host's per-request copy of chat history."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from core.messaging.dialog_tokens import match_cot_name
except ImportError:
    def match_cot_name(name: str) -> bool:
        return name.strip().casefold() in {"cot", "思维链"}


logger = logging.getLogger(__name__)
_SYSTEM_NAMES = frozenset(
    {"narr", "旁白", "choice", "选项", "stat", "数值", "scene", "场景", "cot", "思维链", "cg", "bgm"}
)
_JSON_FENCE = re.compile(
    r"\A\s*```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```\s*\Z", re.IGNORECASE | re.DOTALL,
)
_HAN = re.compile(r"[\u4e00-\u9fff]")
_KANA_OR_HANGUL = re.compile(r"[\u3040-\u30ff\uac00-\ud7af]")


def normalize_name(name: str) -> str:
    return "".join(name.split()).lower()


def is_system_name(name: str) -> bool:
    return normalize_name(name) in _SYSTEM_NAMES or match_cot_name(name)


def sync_speech_translation(
    translation: str, original: str, final: str, *, voice_language: str = "",
) -> str:
    """Keep copied speech and Chinese-to-Chinese translations aligned with a rewrite."""
    if not translation.strip():
        return translation
    if translation.strip() == original.strip():
        return final
    if voice_language in ("zh", "zh_cn", "zh-cn", "yue", ""):
        if all(_HAN.search(text) and not _KANA_OR_HANGUL.search(text) for text in (original, translation)):
            return final
    return translation


class _OverlaidContent(str):
    """Mark edited content in the request copy without sending an extra message key.

    A rewrite's result can be another recorded original. The marker survives a
    deep copy and serializes as ordinary text, so retries won't apply edits twice.
    """


@dataclass(frozen=True)
class _Edit:
    order: int
    final_speech: str | None
    turn_id: int | None


class HistoryOverlayStore:
    """Keep the latest guard decision per character and original line, per chat.

    Pass a state root to opt into debounced, atomic persistence. I/O errors leave
    the in-memory overlay usable. The host's journal and raw history are untouched.
    """

    def __init__(self, state_root: Path | None = None, *, max_per_chat: int = 120) -> None:
        self._path = state_root / "state" / "history_overlay.json" if state_root is not None else None
        self._max_per_chat = max(1, max_per_chat)
        self._lock = threading.Lock()
        self._edits: dict[str, dict[tuple[str, str], _Edit]] = {}
        self._order = 0
        self._dirty = False
        self._timer: threading.Timer | None = None
        self._load()

    def record_rewrite(
        self, chat_key: str, character_name: str, original_speech: str, final_speech: str,
        *, turn_id: int | None = None,
    ) -> None:
        if original_speech != final_speech:
            self._record(chat_key, character_name, original_speech, final_speech, turn_id)

    def record_drop(
        self, chat_key: str, character_name: str, original_speech: str, *, turn_id: int | None = None,
    ) -> None:
        self._record(chat_key, character_name, original_speech, None, turn_id)

    def _record(
        self, chat_key: str, character_name: str, speech: str, final: str | None, turn_id: int | None,
    ) -> None:
        if not chat_key or not character_name.strip() or is_system_name(character_name) or not speech.strip():
            return
        with self._lock:
            self._remember(chat_key, character_name, speech, final, turn_id)
            self._dirty = True
            if self._path is not None and self._timer is None:
                self._timer = threading.Timer(0.5, self._flush_debounced)
                self._timer.daemon = True
                self._timer.start()

    def _remember(
        self, chat_key: str, character_name: str, speech: str, final: str | None, turn_id: int | None,
    ) -> None:
        key = (normalize_name(character_name), speech.strip())
        bucket = self._edits.setdefault(chat_key, {})
        bucket.pop(key, None)
        self._order += 1
        bucket[key] = _Edit(self._order, final, turn_id)
        if len(bucket) > self._max_per_chat:
            del bucket[next(iter(bucket))]

    def clear(self, chat_key: str) -> None:
        with self._lock:
            if self._edits.pop(chat_key, None) is not None:
                self._dirty = True
                self._save_locked()

    def entry_count(self) -> int:
        with self._lock:
            return sum(map(len, self._edits.values()))

    def flush(self) -> None:
        with self._lock:
            self._save_locked()

    def _flush_debounced(self) -> None:
        with self._lock:
            self._timer = None
            self._save_locked()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            records = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            logger.debug("Failed to load persona history overlay", exc_info=True)
            return
        if not isinstance(records, list):
            return
        for record in records:
            if not isinstance(record, dict):
                continue
            chat_key = record.get("chat_key")
            name = record.get("character_name")
            original = record.get("original_speech")
            final = record.get("final_speech")
            turn_id = record.get("turn_id")
            if not all(isinstance(value, str) and value.strip() for value in (chat_key, name, original)):
                continue
            if "final_speech" not in record or (final is not None and not isinstance(final, str)):
                continue
            self._remember(chat_key, name, original, final, turn_id if type(turn_id) is int else None)

    def _save_locked(self) -> None:
        if not self._dirty or self._path is None:
            return
        ordered = sorted(
            (edit.order, chat_key, name, speech, edit)
            for chat_key, bucket in self._edits.items()
            for (name, speech), edit in bucket.items()
        )
        records = [
            {"chat_key": chat_key, "character_name": name, "original_speech": speech,
             "final_speech": edit.final_speech, "turn_id": edit.turn_id}
            for _, chat_key, name, speech, edit in ordered
        ]
        temporary = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent, prefix=".history_overlay-", delete=False,
            ) as file:
                temporary = Path(file.name)
                json.dump(records, file, ensure_ascii=False)
            os.replace(temporary, self._path)
            self._dirty = False
        except (OSError, UnicodeError):
            logger.debug("Failed to save persona history overlay", exc_info=True)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logger.debug("Failed to remove temporary persona history overlay", exc_info=True)

    def apply_to_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        chat_keys: Sequence[str],
        strip_old_cot: bool = True,
        keep_latest_cot: bool = False,
        sync_translate_fn: Callable[[str, str, str], str] | None = None,
    ) -> int:
        """Apply the latest matching edits in place, leaving non-dialogue messages intact."""
        with self._lock:
            edits: dict[tuple[str, str], _Edit] = {}
            for chat_key in chat_keys:
                for key, edit in self._edits.get(chat_key, {}).items():
                    previous = edits.get(key)
                    if previous is None or edit.order > previous.order:
                        edits[key] = edit
        latest = next((message for message in reversed(messages) if message.get("role") == "assistant"), None)
        sync_translate = sync_translate_fn or sync_speech_translation
        updated = 0
        for message in messages:
            content = message.get("content")
            if message.get("role") != "assistant" or message.get("tool_calls"):
                continue
            if not isinstance(content, str) or not content.strip():
                continue
            fence = _JSON_FENCE.fullmatch(content)
            try:
                data = json.loads(fence[1] if fence else content)
            except (ValueError, RecursionError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("dialog"), list):
                continue

            dialog = data["dialog"]
            remaining = dialog
            if strip_old_cot and not (keep_latest_cot and message is latest):
                remaining = [item for item in dialog if not match_cot_name(_name(item))] or dialog
            edited = False
            if edits and not isinstance(content, _OverlaidContent):
                remaining, edited = _apply_edits(remaining, edits, sync_translate)
            if edited or len(remaining) != len(dialog):
                data["dialog"] = remaining
                serialized = json.dumps(data, ensure_ascii=False)
                if edited or isinstance(content, _OverlaidContent):
                    serialized = _OverlaidContent(serialized)
                message["content"] = serialized
                updated += 1
        return updated


def _name(item: Any) -> str:
    name = item.get("character_name") if isinstance(item, dict) else None
    return name if isinstance(name, str) else ""


def _apply_edits(
    dialog: list[Any], edits: dict[tuple[str, str], _Edit], sync_translate: Callable[[str, str, str], str],
) -> tuple[list[Any], bool]:
    spoken: set[int] = set()
    dropped: set[int] = set()
    changed = False
    for index, item in enumerate(dialog):
        name = _name(item)
        if not name.strip() or is_system_name(name):
            continue
        speech = item.get("speech")
        if not isinstance(speech, str) or not speech.strip():
            continue
        spoken.add(index)
        edit = edits.get((normalize_name(name), speech.strip()))
        if edit is None:
            continue
        if edit.final_speech is None:
            dropped.add(index)
        elif edit.final_speech != speech:
            item["speech"] = edit.final_speech
            translation = item.get("translate")
            if isinstance(translation, str) and translation.strip():
                item["translate"] = (
                    edit.final_speech if translation.strip() == speech.strip()
                    else sync_translate(translation, speech, edit.final_speech)
                )
            changed = True

    if dropped and dropped == spoken:
        # Narration and control tokens alone can't stand in for all the spoken bubbles.
        dropped.remove(max(dropped))
    return [item for index, item in enumerate(dialog) if index not in dropped], changed or bool(dropped)
