"""Regression coverage for host COT, guard history, and history lifecycle hooks."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ai.llm.template.dialog.context import DialogTemplateContext
from ai.llm.template.dialog.patches import apply_requirement_patches
from ai.llm.template.dialog.sections.requirements import build_requirements
from application.chat.presentation.handlers.presentation import ChainOfThoughtUiHandler
from core.chat_history.models import build_compact_summary_message
from sdk.hooks import BeforeChatContext, BeforeCompactContext, MessageAddedContext, PluginHookEvent
from sdk.messages import LLMDialogMessage, PresentationMessage
from sdk.register import PluginCapabilityRegistry
from sdk.types import RequirementSpec

from plugins.nanami_persona import plugin as persona
from plugins.nanami_persona.history_overlay import HistoryOverlayStore
from plugins.nanami_persona.profiles import PointerSpec
from plugins.nanami_persona.settings import ContractSettings, Settings, SettingsStore


COT_RULE = (
    "思维链：在输出实际对话/旁白之前，先插入 character_name 为 COT 的条目。"
    "speech 使用 <摘要>...</摘要><动机>...</动机><剧情走向>...</剧情走向>。"
)
SPEAKER = "星野"
BRAIN = "<心境>秘密</心境><意图>试探</意图><口吻>避开客服腔</口吻>"


def bubble(speech, name=SPEAKER, **fields):
    return {"character_name": name, "speech": speech, **fields}


def assistant(*items, fenced=False, **fields):
    content = json.dumps({"dialog": list(items), **fields}, ensure_ascii=False)
    if fenced:
        content = f"```json\n{content}\n```"
    return {"role": "assistant", "content": content}


def user(text):
    return {"role": "user", "content": text}


def context(*messages):
    return BeforeChatContext(messages=list(messages), tools=None, generation_kwargs={}, stream=True)


def dialog(message):
    return json.loads(message["content"])["dialog"]


def runtime_config(*, cot=False, mode="indexed"):
    return SimpleNamespace(
        config=SimpleNamespace(config=SimpleNamespace(system_config=SimpleNamespace(use_cot=cot))),
        llm_manager=SimpleNamespace(media_selection_mode=mode),
        tts_manager=object(),
    )


def persona_plugin(mode="auto", *, active=True, **contract_fields):
    plugin = persona.NanamiPersonaPlugin()
    settings = Settings(character_name=SPEAKER, contract=ContractSettings(cot_brain_mouth=mode, **contract_fields))
    plugin._settings_store = SimpleNamespace(get=lambda: settings, path="mock settings")
    rt = plugin._primary
    rt._active = active
    rt._present = True
    rt._toolkit = Mock(spec=persona.PersonaToolkit)
    rt._toolkit.card.return_value = persona.MindCard(card="【此刻】\n- 克制", action="direct_reply", energy=0.7)
    return plugin, rt


class TestCotHostReuse(unittest.TestCase):
    def test_legacy_settings_and_invalid_mode_use_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.yaml"
            path.write_text("contract:\n  relax_array_min: false\n", encoding="utf-8")
            contract = SettingsStore(path).get().contract
            self.assertEqual(contract.cot_brain_mouth, "auto")
            self.assertTrue(contract.cot_mask_busy_bar)
            self.assertTrue(contract.strip_old_cot_in_history)
            self.assertFalse(contract.relax_array_min)
            path.write_text("contract:\n  cot_brain_mouth: off\n", encoding="utf-8")
            self.assertEqual(SettingsStore(path).get().contract.cot_brain_mouth, "off")
        self.assertEqual(ContractSettings.from_dict({"cot_brain_mouth": "invalid"}).cot_brain_mouth, "auto")
        self.assertEqual(ContractSettings.from_dict({"cot_brain_mouth": " OFF "}).cot_brain_mouth, "off")

    def test_contract_modes_follow_real_host_requirement_enablement(self):
        for mode in ("auto", "always", "off"):
            with self.subTest(mode=mode):
                plugin, _ = persona_plugin(mode, relax_array_min=False)
                patch_obj = plugin._contract_patch(plugin._settings_store.get())
                patches = (patch_obj,) if patch_obj is not None else ()
                if mode == "off":
                    self.assertIsNone(patch_obj)
                else:
                    self.assertEqual(set(patch_obj.requirement_patches), {"r_cot"})
                    self.assertEqual(patch_obj.requirement_patches["r_cot"].mode, "replace")
                for use_cot in (False, True):
                    with self.subTest(use_cot=use_cot):
                        result = apply_requirement_patches(
                            [RequirementSpec("r_cot", COT_RULE, 5, enabled=use_cot)], patches,
                        )
                        template = DialogTemplateContext(
                            characters=(), translate=lambda key, **kwargs: COT_RULE if key == "r_cot" else key,
                            target_voice_name="", json_reminder="", use_cot=use_cot,
                            output_contract_patches=patches,
                        )
                        rendered = [item for item in build_requirements(template) if item.id == "r_cot"]
                        self.assertEqual(rendered, result)
                        self.assertEqual(bool(result), use_cot)
                        if use_cot:
                            self.assertEqual(result[0].order, 5)
                            if mode == "off":
                                self.assertEqual(result[0].text, COT_RULE)
                            else:
                                self.assertIn(persona._COT_TAG_TEMPLATE, result[0].text)
                                self.assertIn("绝不复述或解释 COT 分析", result[0].text)

        off, _ = persona_plugin("off")
        self.assertEqual(set(off._contract_patch(off._settings_store.get()).requirement_patches), {"r_array"})
        disabled, _ = persona_plugin("always", enabled=False)
        self.assertIsNone(disabled._contract_patch(disabled._settings_store.get()))

    def test_alignment_modes_with_live_host_config(self):
        cases = [
            ("auto", True, "indexed", True, None),
            ("auto", False, "indexed", False, None),
            ("always", False, "indexed", True, {"sprite": "-1"}),
            ("always", False, "semantic", True, {"vibe": ""}),
            ("always", True, "semantic", True, None),
            ("off", True, "indexed", False, None),
        ]
        for mode, cot, media, should_align, forced_field in cases:
            with self.subTest(mode=mode, cot=cot, media=media):
                plugin, _ = persona_plugin(mode)
                # Live false must override a stale prompt from an earlier request.
                ctx = context({"role": "system", "content": COT_RULE}, user("在吗？"))
                with patch.object(persona, "_app_runtime", return_value=runtime_config(cot=cot, mode=media)):
                    plugin._on_before_chat(ctx)
                    plugin._on_before_chat(ctx)
                notes = [m["content"] for m in ctx.messages if m["content"].startswith(persona._COT_ALIGNMENT_MARKER)]
                self.assertEqual(len(notes), int(should_align))
                if not notes:
                    continue
                note = notes[0]
                self.assertIn(f"{SPEAKER}的【此刻】", note)
                self.assertIn("<心境>/<意图>/<口吻>", note)
                self.assertTrue(any(m["content"].startswith("【此刻】") for m in ctx.messages))
                if forced_field is None:
                    self.assertNotIn('"character_name":"COT"', note)
                else:
                    instruction = note.splitlines()[1]
                    sample = json.loads(instruction[instruction.index("{"):instruction.rindex("}") + 1])
                    self.assertEqual(sample, {"character_name": "COT", "speech": persona._COT_TAG_TEMPLATE, **forced_field})

    def test_fallback_prompt_detection_once_across_multiple_characters(self):
        plugin, _ = persona_plugin()
        another = persona.CharacterRuntime(plugin=plugin, pointer=PointerSpec(id="another", character_name="澪"))
        another._present = True
        plugin._runtimes["another"] = another
        with patch.object(persona, "_app_runtime", side_effect=RuntimeError("headless")):
            self.assertFalse(persona._host_cot_enabled([{"role": "system", "content": "角色列表 COT、NARR"}]))
            self.assertFalse(persona._host_cot_enabled([user(COT_RULE)]))
            self.assertFalse(persona._host_cot_enabled([{"role": "system", "content": "思维链：关闭"}]))
            self.assertTrue(persona._host_cot_enabled([{"content": COT_RULE}]))
            self.assertTrue(persona._host_cot_enabled([{"role": "system", "content": persona._COT_BRAIN_MOUTH_REQUIREMENT}]))
            ctx = context({"role": "system", "content": [{"type": "text", "text": COT_RULE}]})
            plugin._on_before_chat(ctx)
        notes = [m["content"] for m in ctx.messages if isinstance(m["content"], str)
                 and m["content"].startswith(persona._COT_ALIGNMENT_MARKER)]
        self.assertEqual(len(notes), 1)
        self.assertIn("各角色各自的【此刻】", notes[0])

    def test_ui_masks_only_eligible_cot_and_uses_a_generic_label(self):
        plugin, rt = persona_plugin()
        handler = persona.NanamiCotUiHandler(plugin=plugin)
        legacy = ChainOfThoughtUiHandler()
        out = PresentationMessage(audio_path="", name=" 思维链 ", text=BRAIN, is_system_message=True)
        ui = Mock()
        with patch.object(persona, "_app_runtime", return_value=SimpleNamespace(ui_update_manager=ui)):
            self.assertTrue(handler.can_handle(out))
            handler.handle(out)
        ui.post_busy_bar.assert_called_once_with("正在组织回应…", 0.0)
        self.assertFalse(handler.can_handle(out.model_copy(update={"name": SPEAKER})))
        self.assertFalse(handler.can_handle(out.model_copy(update={"is_system_message": False})))
        raw = out.model_copy(update={"name": "cot", "text": "<摘要>旧格式</摘要>"})
        self.assertFalse(handler.can_handle(raw))
        self.assertTrue(legacy.can_handle(raw))
        self.assertTrue(handler.can_handle(out.model_copy(update={"text": "<避坑>内部规则</避坑>"})))
        rt._active = False
        self.assertFalse(handler.can_handle(out))
        with patch.object(persona, "_app_runtime", return_value=None):
            handler.handle(out)
        with patch.object(persona, "_app_runtime", side_effect=RuntimeError("headless")):
            handler.handle(out)

        for mode, fields, expected in (
            ("auto", {"cot_mask_busy_bar": False}, False),
            ("always", {"enabled": False}, False),
            ("off", {}, False),
            ("always", {}, True),
        ):
            with self.subTest(mode=mode, fields=fields):
                configured, _ = persona_plugin(mode, **fields)
                candidate = persona.NanamiCotUiHandler(plugin=configured)
                self.assertEqual(candidate.can_handle(raw), expected)
                self.assertEqual(candidate.can_handle(out), expected)


class TestHistoryOverlay(unittest.TestCase):
    def setUp(self):
        self.overlay = HistoryOverlayStore()
        self.chat = "scene:one"

    def test_rewrites_raw_and_fenced_dialog_with_translation_and_metadata(self):
        self.overlay.record_rewrite(self.chat, SPEAKER, "我也懂，你先走。", "你先走。", turn_id=17)
        for fenced, translation, expected_translation in (
            (False, "我也懂，你先走。", "你先走。"),
            (True, "我懂，你先走吧。", "你先走。"),
            (False, "先に行ってください。", "先に行ってください。"),
        ):
            with self.subTest(fenced=fenced, translation=translation):
                item = bubble("  我也懂，你先走。 ", " 星 野 ", translate=translation, sprite=2, vibe="冷静", effect="spark")
                messages = [assistant(item, fenced=fenced, other={"keep": True})]
                self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[self.chat]), 1)
                expected = dict(item, speech="你先走。", translate=expected_translation)
                self.assertEqual(json.loads(messages[0]["content"]), {"dialog": [expected], "other": {"keep": True}})
                self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[self.chat]), 0)

        messages = [assistant(bubble("我也懂，你先走。", translate="separate translation"))]
        sync = Mock(return_value="You go ahead.")
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[self.chat], sync_translate_fn=sync), 1)
        sync.assert_called_once_with("separate translation", "我也懂，你先走。", "你先走。")
        self.assertEqual(dialog(messages[0])[0]["translate"], "You go ahead.")

    def test_drops_only_when_another_spoken_bubble_survives(self):
        original = bubble("该丢")
        sibling = bubble("该留", name="澪")
        narration = bubble("风停了", name="NARR")
        cot = bubble(BRAIN, name="COT")
        self.overlay.record_drop(self.chat, SPEAKER, "该丢", turn_id=3)
        messages = [assistant(original, cot, sibling), assistant(original), assistant(cot, original, narration)]
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[self.chat]), 2)
        self.assertEqual([dialog(m) for m in messages], [[sibling], [original], [original, narration]])
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[self.chat]), 0)
        self.overlay.record_drop(self.chat, "澪", "该留")
        all_dropped = [assistant(original, sibling)]
        self.assertEqual(self.overlay.apply_to_messages(all_dropped, chat_keys=[self.chat]), 1)
        self.assertEqual(dialog(all_dropped[0]), [sibling])

    def test_cot_stripping_respects_flags_and_never_empties_a_turn(self):
        line = bubble("你好")
        old = [bubble(BRAIN, name=" cot "), line]
        new = [bubble("旧格式", name="思维链"), line]
        only_cot = [bubble(BRAIN, name="COT")]
        source = [assistant(*only_cot), assistant(*old), assistant(*new)]
        messages = copy.deepcopy(source)
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[], strip_old_cot=False), 0)
        self.assertEqual(messages, source)
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[], keep_latest_cot=True), 1)
        self.assertEqual([dialog(m) for m in messages], [only_cot, [line], new])
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[]), 1)
        self.assertEqual([dialog(m) for m in messages], [only_cot, [line], [line]])

    def test_unsupported_messages_are_untouched(self):
        edit = assistant(bubble("旧"))
        tool = dict(edit, tool_calls=[{"id": "call1"}])
        messages = [dict(edit, role="user"), tool] + [
            {"role": "assistant", "content": content}
            for content in ("纯文本", "{}", '{"dialog":{}}', '["dialog"]', "{invalid}", None, "", ["x"])
        ]
        original = copy.deepcopy(messages)
        self.overlay.record_rewrite(self.chat, SPEAKER, "旧", "新")
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[self.chat]), 0)
        self.assertEqual(messages, original)

    def test_latest_record_wins_and_never_chains_edits_on_retry(self):
        self.overlay.record_rewrite("other", SPEAKER, "旧", "过时")
        self.overlay.record_rewrite(self.chat, SPEAKER, "旧", "新")
        self.overlay.record_drop(self.chat, SPEAKER, "新")
        messages = [assistant(bubble("旧"), bubble("正常"))]
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=[self.chat, "other"]), 1)
        self.assertEqual(self.overlay.apply_to_messages(messages, chat_keys=["other", self.chat]), 0)
        self.assertEqual(self.overlay.apply_to_messages(copy.deepcopy(messages), chat_keys=[self.chat]), 0)
        self.assertEqual([item["speech"] for item in dialog(messages[0])], ["新", "正常"])

    def test_persistence_round_trip_capacity_clear_and_character_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = HistoryOverlayStore(root, max_per_chat=2)
            store.record_drop(self.chat, SPEAKER, "淘汰")
            store.record_rewrite(self.chat, SPEAKER, "旧", "新的甲", turn_id=14)
            store.record_drop(self.chat, SPEAKER, "丢弃")
            store.record_rewrite("other", "澪", "旧", "新的乙")
            store.flush()
            path = root / "state" / "history_overlay.json"
            self.assertIn(14, [row["turn_id"] for row in json.loads(path.read_text(encoding="utf-8"))])

            loaded = HistoryOverlayStore(root)
            self.assertEqual(loaded.entry_count(), 3)
            lines = [bubble("旧"), bubble("旧", "澪"), bubble("淘汰"), bubble("丢弃")]
            messages = [assistant(*lines)]
            loaded.apply_to_messages(messages, chat_keys=[self.chat, "other"])
            self.assertEqual([item["speech"] for item in dialog(messages[0])], ["新的甲", "新的乙", "淘汰"])
            loaded.clear(self.chat)
            again = HistoryOverlayStore(root)
            unaffected = [assistant(*lines)]
            self.assertEqual(again.entry_count(), 1)
            self.assertEqual(again.apply_to_messages(unaffected, chat_keys=[self.chat]), 0)
            self.assertEqual(again.apply_to_messages(unaffected, chat_keys=["other"]), 1)
            self.assertEqual([item["speech"] for item in dialog(unaffected[0])], ["旧", "新的乙", "淘汰", "丢弃"])

            path.write_text("{damaged", encoding="utf-8")
            self.assertEqual(HistoryOverlayStore(root).entry_count(), 0)
            broken = HistoryOverlayStore(root)
            with patch("plugins.nanami_persona.history_overlay.os.replace", side_effect=PermissionError):
                broken.record_drop(self.chat, SPEAKER, "本地")
                broken.flush()
            self.assertEqual(broken.entry_count(), 1)
            broken.flush()
            self.assertEqual(HistoryOverlayStore(root).entry_count(), 1)

    def test_dialog_handler_and_before_chat_keep_raw_history_and_retry_idempotency(self):
        plugin, rt = persona_plugin("off")
        handler = persona.NanamiDialogHandler(plugin=plugin)
        rewrite = LLMDialogMessage(name=SPEAKER, text="我也懂，你先走。", translate="我懂，你先走吧。", turn_id=7)
        drop = LLMDialogMessage(name=SPEAKER, text="原始丢弃", turn_id=7)
        raw_history = [assistant(bubble(BRAIN, "COT"), bubble(rewrite.text, translate=rewrite.translate), bubble(drop.text))]
        with patch.object(plugin, "guard_text", side_effect=["你先走。", "清理后仍需丢弃"]), \
                patch.object(plugin, "should_drop_bubble", side_effect=[False, True]):
            handler.pre_process(rewrite)
            handler.pre_process(drop)
        self.assertEqual(rewrite.text, "你先走。")
        self.assertEqual(rewrite.translate, rewrite.text)
        self.assertTrue(handler._tls.dropped)
        self.assertEqual(plugin.diagnostics["overlay_entries"], 2)

        # A colliding record for the already-displayed speech must not fire on a retry.
        plugin._history_overlay.record_rewrite(rt._chat_key, SPEAKER, rewrite.text, "另一次改写")
        ctx = context(*copy.deepcopy(raw_history), dict(user("感知"), source="perception"))
        plugin._on_before_chat(ctx)
        first = copy.deepcopy(ctx.messages)
        plugin._on_before_chat(ctx)
        self.assertEqual(ctx.messages, first)
        self.assertEqual(dialog(next(m for m in ctx.messages if m["role"] == "assistant")),
                         [bubble("你先走。", translate="你先走。")])
        self.assertEqual([line["speech"] for line in dialog(raw_history[0])],
                         [BRAIN, "我也懂，你先走。", "原始丢弃"])
        rt._toolkit.card.assert_not_called()

    def test_before_chat_applies_only_present_character_keys(self):
        plugin, rt = persona_plugin("off", active=False)
        rt._chat_key = "in-scene"
        another = persona.CharacterRuntime(plugin=plugin, pointer=PointerSpec(id="another", character_name="澪"))
        another._chat_key = "other-scene"
        plugin._runtimes["another"] = another
        plugin._history_overlay.record_rewrite(rt._chat_key, SPEAKER, "旧", "当前角色的新台词")
        plugin._history_overlay.record_rewrite(another._chat_key, "澪", "旧", "另一角色的新台词")
        ctx = context(assistant(bubble("旧"), bubble("旧", "澪")))
        plugin._on_before_chat(ctx)
        self.assertEqual([item["speech"] for item in dialog(ctx.messages[-1])], ["当前角色的新台词", "旧"])


class TestHistoryLifecycle(unittest.TestCase):
    def seed(self):
        plugin, rt = persona_plugin("off")
        rt._chat_key = "scene"
        rt._spoke = True
        rt._turn_count = 5
        rt._last_user_count = 4
        rt._custom_wound_scores = {"trust": 0.8}
        rt._turn_signature = persona._TurnSignature(4, "留下的提问")
        rt._turn_card = rt._toolkit.card.return_value
        plugin._history_overlay.record_rewrite(rt._chat_key, SPEAKER, "原台词", "已发台词")
        return plugin, rt

    def test_auto_compact_flushes_pending_ledger_and_keeps_mind_and_overlay(self):
        plugin, rt = self.seed()
        rt.note_reply(38, "已发台词")
        link = rt._turn_card
        raw = assistant(bubble("原台词"))
        recent = [user("留下的提问"), raw]
        plugin._on_before_compact(BeforeCompactContext([], [], recent, session_id="story", up_to_seq=35))
        self.assertTrue(rt._compacted_pending)
        self.assertEqual(rt._compacted_expected_user_count, 1)
        self.assertEqual(rt._ledger.peek_size(), 0)
        rt._toolkit.her.assert_called_once_with("已发台词", "scene")

        summary = build_compact_summary_message("前情", up_to_seq=35)
        ctx = context({"role": "system", "content": "对话"}, summary, *copy.deepcopy(recent))
        plugin._on_before_chat(ctx)
        self.assertFalse(rt._compacted_pending)
        self.assertIsNone(rt._compacted_expected_user_count)
        self.assertEqual(rt._last_user_count, 1)
        self.assertTrue(rt._spoke)
        self.assertEqual(rt._turn_count, 5)
        self.assertEqual(rt._custom_wound_scores, {"trust": 0.8})
        self.assertIs(rt._turn_card, link)
        rt._toolkit.card.assert_not_called()
        self.assertEqual(dialog(ctx.messages[-1]), [bubble("已发台词")])
        self.assertEqual(plugin.diagnostics["compacted_count"], 1)
        self.assertEqual(plugin.diagnostics["overlay_entries"], 1)

    def test_real_clear_history_resets_state_and_clears_overlay(self):
        plugin, rt = self.seed()
        rt.note_reply(39, "未提交")
        plugin._on_before_chat(context({"role": "system", "content": "新对话"}))
        self.assertFalse(rt._spoke)
        self.assertEqual(rt._turn_count, 0)
        self.assertEqual(rt._custom_wound_scores, {})
        self.assertIsNone(rt._turn_card)
        self.assertEqual(rt._ledger.peek_size(), 0)
        self.assertEqual(plugin.diagnostics["overlay_entries"], 0)
        rt._toolkit.her.assert_not_called()

    def test_real_revert_resets_mind_and_keeps_overlay(self):
        plugin, rt = self.seed()
        plugin._on_before_chat(context(user("较早的提问"), assistant(bubble("原台词"))))
        self.assertEqual(rt._last_user_count, 1)
        self.assertEqual(rt._custom_wound_scores, {})
        self.assertEqual(rt._turn_signature.text, "较早的提问")
        rt._toolkit.card.assert_called_once()
        self.assertEqual(plugin.diagnostics["compacted_count"], 0)
        self.assertEqual(plugin.diagnostics["overlay_entries"], 1)

    def test_failed_compact_is_forgotten_on_normal_turn_and_clear_wins_with_empty_window(self):
        plugin, rt = self.seed()
        plugin._on_before_compact(BeforeCompactContext([], [], [user("预计保留")]))
        ctx = context(*(user(str(i)) for i in range(5)))
        plugin._on_before_chat(ctx)
        self.assertFalse(rt._compacted_pending)
        self.assertEqual(rt._last_user_count, 5)
        self.assertEqual(plugin.diagnostics["compacted_count"], 0)
        plugin._on_before_compact(BeforeCompactContext([], [], []))
        plugin._on_before_chat(context())
        self.assertFalse(rt._spoke)
        self.assertEqual(rt._custom_wound_scores, {})
        self.assertEqual(plugin.diagnostics["overlay_entries"], 0)

    def test_compact_preserves_state_in_assistant_only_window_and_ignores_other_sessions(self):
        plugin, rt = self.seed()
        rt._durable_session_id = "story"
        recent = [assistant(bubble("原台词"))]
        plugin._on_before_compact(BeforeCompactContext([], [], recent, session_id="old-session"))
        self.assertFalse(rt._compacted_pending)
        plugin._on_before_compact(BeforeCompactContext([], [], recent, session_id="story"))
        plugin._on_before_chat(context(*recent))
        self.assertEqual(rt._last_user_count, 0)
        self.assertEqual(rt._turn_count, 5)
        self.assertEqual(rt._custom_wound_scores, {"trust": 0.8})
        self.assertEqual(plugin.diagnostics["compacted_count"], 1)

    def test_message_added_adopts_session_and_tracks_sequences_without_rebinding_keys(self):
        plugin, rt = persona_plugin("off")
        other = persona.CharacterRuntime(plugin=plugin, pointer=PointerSpec(id="another", character_name="澪"))
        other._present = True
        other._chat_key = "already-bound"
        inactive = persona.CharacterRuntime(plugin=plugin)
        plugin._runtimes.update(another=other, inactive=inactive)
        plugin._on_message_added(MessageAddedContext("user", user("你好"), [], session_id="durable", turn_seq=10))
        self.assertEqual(rt._session_hint, "durable")
        self.assertEqual(rt._chat_key, "")
        settings = rt.effective_settings()
        key = rt._ensure_chat_key(settings)
        self.assertEqual(key, persona.chat_key_of(settings.chat_key_prefix, "durable"))
        self.assertEqual(other._chat_key, "already-bound")
        self.assertEqual(other._session_hint, "durable")
        self.assertEqual(inactive._session_hint, "")

        plugin._on_message_added(MessageAddedContext("assistant", assistant(bubble("你好")), [], session_id="durable", turn_seq=11))
        plugin._on_message_added(MessageAddedContext("tool", {"role": "tool"}, [], session_id="other", turn_seq=35))
        self.assertEqual(rt._chat_key, key)
        self.assertEqual(rt._last_committed_role, "assistant")
        self.assertEqual(other._last_committed_seq, 11)
        self.assertIsNone(inactive._last_committed_seq)
        self.assertEqual(plugin.diagnostics["last_turn_seq"], 11)

    def test_initialize_registers_real_sdk_handlers_patch_and_hooks(self):
        class LegacyRegistry(PluginCapabilityRegistry):
            @property
            def hook_dispatcher(self):
                # Exercise the public register fallbacks while retaining the real SDK dispatcher.
                return None

        for registry_type in (PluginCapabilityRegistry, LegacyRegistry):
            with self.subTest(registry_type=registry_type), tempfile.TemporaryDirectory() as directory:
                plugin = persona.NanamiPersonaPlugin()
                register = registry_type()
                host = SimpleNamespace(project_data_dir=Path(directory))
                with (
                    patch("plugins.nanami_persona.env_check.log_startup_summary"),
                    patch.object(persona.PointerRegistry, "list_host_characters", return_value=[]),
                ):
                    plugin.initialize(register, Path(persona.__file__).parent, host)
                dispatcher = register.hook_dispatcher or register._hook_dispatcher
                for event in (PluginHookEvent.BEFORE_CHAT, PluginHookEvent.BEFORE_COMPACT, PluginHookEvent.MESSAGE_ADDED):
                    self.assertTrue(dispatcher.has_hooks(event))
                media, ui = register.message_handlers
                self.assertEqual(len(media), 1)
                self.assertIsInstance(media[0], persona.NanamiDialogHandler)
                self.assertEqual(len(ui), 1)
                self.assertIsInstance(ui[0], persona.NanamiCotUiHandler)
                patch_obj, = register.output_contract_patches
                self.assertEqual(patch_obj.target_contract, "default.dialog.v1")
                self.assertIn("r_cot", patch_obj.requirement_patches)
                self.assertTrue(plugin._settings_page_ok)
                plugin.shutdown()


if __name__ == "__main__":
    unittest.main()
