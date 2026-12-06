"""nanami_persona 与 Shinsekai 适配修复及多角色去七海化自测套件。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugins.nanami_persona import (  # noqa: E402
    judge,
    mind_autofill,
    mind_bridge,
    persona_fs_tools,
    persona_state,
    plugin as plugin_mod,
    profiles,
    props as props_mod,
    relations,
    settings as settings_mod,
)
from sdk.hooks import BeforeChatContext, PluginHookDispatcher  # noqa: E402
from sdk.messages import LLMDialogMessage  # noqa: E402


class _DummyRegister:
    def __init__(self) -> None:
        self.hook_dispatcher = PluginHookDispatcher()
        self.init_hooks = []
        self.before_chat_hooks = []
        self.llm_tools = []
        self.dialog_handlers = []
        self.contract_patches = []

    def register_init_chat_hook(self, hook, **_kwargs):
        self.init_hooks.append(hook)
        self.hook_dispatcher.register_init_chat(hook, **_kwargs)

    def register_before_chat_hook(self, hook):
        self.before_chat_hooks.append(hook)
        self.hook_dispatcher.register_before_chat(hook)

    def register_llm_tool(self, registrar):
        self.llm_tools.append(registrar)

    def register_message_handler(self, *, dialog_media_handler=None, **_kwargs):
        if dialog_media_handler is not None:
            self.dialog_handlers.append(dialog_media_handler)

    def register_output_contract_patch(self, patch_obj):
        self.contract_patches.append(patch_obj)

    def register_frontend_config_page(self, *_args, **_kwargs):
        pass

    def register_frontend_page(self, *_args, **_kwargs):
        pass


class _FakeToolkit:
    def __init__(self, *, action: str = "direct_reply", want_id: str = "stay", disengaged: bool = False):
        self.calls: list[tuple[str, str]] = []
        self.her_calls: list[tuple[str, str]] = []
        self.guard_calls: list[tuple[list[str], tuple[str, ...]]] = []
        self._action = action
        self._want_id = want_id
        self._disengaged = disengaged

    def preflight(self):
        return True, "ok"

    def card(self, his_text: str, chat_key: str, **_kwargs):
        self.calls.append((his_text, chat_key))
        return plugin_mod.MindCard(
            card="【此刻】\n- 身上：精神还行\n- 我想要：自然接话",
            appraisal="中性",
            action=self._action,
            energy=0.72,
            mood_v=0.1,
            raw={
                "state": {
                    "energy": 0.72,
                    "moodV": 0.1,
                    "need": 0.2,
                    "wound": 0.0,
                    "trust": 0.65,
                    "rounds": len(self.calls),
                    "agenda": "want_company",
                    "wantProfile": {"primary": {"id": self._want_id, "label": "自然待着", "score": 0.6}},
                    "attitude": {
                        "attitudeStance": "polite_neutral",
                        "disengaged": self._disengaged,
                    },
                    "socialState": {"stance": "neutral", "transgressionIndex": 0.1},
                }
            },
        )

    def her(self, said: str, chat_key: str) -> bool:
        self.her_calls.append((said, chat_key))
        return True

    def guard(self, texts, *, skip_tics=()):
        self.guard_calls.append((list(texts), tuple(skip_tics or ())))
        return mind_bridge.GuardResult(texts=list(texts), fixes=[])


class TestNanamiPersonaAdapter(unittest.TestCase):
    def test_last_user_turn_strips_local_time_prefers_input_text_and_ignores_perception(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "[本地时间 2026-12-04 13:00:00]\n旧消息", "input_text": "旧消息"},
            {"role": "assistant", "content": "嗯"},
            {
                "role": "user",
                "content": "[本地时间 2026-12-04 13:01:02]\n[背景] 屋里\n好可爱\n\n[视觉感知]\n屏幕上有游戏",
                "input_text": "好可爱",
            },
            {
                "role": "user",
                "source": "perception",
                "content": "[本地时间 2026-12-04 13:02:00]\n画面里出现了一个弹窗",
                "input_text": "画面里出现了一个弹窗",
            },
        ]
        text, sig = plugin_mod._last_user_turn(msgs)
        self.assertEqual(text, "好可爱")
        self.assertEqual(sig.count, 2)
        self.assertTrue(plugin_mod._is_perception_turn(msgs))

        # 没有 input_text 时也能剥离 [本地时间 ...]
        msgs2 = [{"role": "user", "content": "[本地时间 2026-12-04 13:09:59]\n嗯"}]
        text2, sig2 = plugin_mod._last_user_turn(msgs2)
        self.assertEqual(text2, "嗯")
        self.assertEqual(sig2.count, 1)

    def test_soul_present_not_blocked_by_host_title_and_multi_char_isolated(self):
        p = plugin_mod.NanamiPersonaPlugin()
        rt_nanami = plugin_mod.CharacterRuntime(
            plugin=p,
            pointer=profiles.PointerSpec(id="nanami_chiaki", character_name="七海千秋"),
            profile=profiles.CharacterProfile(id="nanami_chiaki", character_name="七海千秋", soul_marker="【她是谁】", soul_present_needle="超高校级的游戏玩家"),
        )
        rt_nanami._soul_text = "# 七海千秋\n超高校级的游戏玩家，喜欢游戏。"
        rt_nanami._multi_character = True

        rt_arc = plugin_mod.CharacterRuntime(
            plugin=p,
            pointer=profiles.PointerSpec(id="persona_1", character_name="爱尔奎特"),
            profile=profiles.CharacterProfile(id="persona_1", character_name="爱尔奎特", soul_marker="【角色人格】", soul_present_needle="顽皮公主"),
        )
        rt_arc._soul_text = "# 爱尔奎特\n我是顽皮公主，真祖的公主。"
        rt_arc._multi_character = True

        # 宿主 messages[0] 含“超高校级的游戏玩家”和“顽皮公主”不应阻止注入
        ctx = BeforeChatContext(
            messages=[
                {"role": "system", "content": "七海千秋是超高校级的游戏玩家；爱尔奎特自称顽皮公主。"},
                {"role": "user", "content": "你们好"},
            ],
            tools=None,
            generation_kwargs={},
            stream=True,
        )
        rt_nanami._inject_soul(ctx)
        rt_arc._inject_soul(ctx)

        sys_texts = [m["content"] for m in ctx.messages if m["role"] == "system"]
        self.assertTrue(any("这份是【七海千秋】插件人格壳提供的正本" in s for s in sys_texts))
        self.assertTrue(any("这份是【爱尔奎特】插件人格壳提供的正本" in s for s in sys_texts))

        # 再次调用幂等不重复注入
        before_len = len(ctx.messages)
        rt_nanami._inject_soul(ctx)
        rt_arc._inject_soul(ctx)
        self.assertEqual(len(ctx.messages), before_len)

        # 多角色 few_shot 各自独立去重
        plugin_mod._inject_few_shot(ctx.messages, (("hi", "嗯"),), "七海千秋")
        plugin_mod._inject_few_shot(ctx.messages, (("hi", "呀吼——"),), "爱尔奎特")
        joined = "\n".join(m["content"] for m in ctx.messages if m["role"] == "system")
        self.assertIn("【七海千秋·原典语感参考", joined)
        self.assertIn("【爱尔奎特·原典语感参考", joined)

    def test_restored_session_and_zero_turn_opening_and_perception_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "state"
            state_root.mkdir(parents=True)
            p = plugin_mod.NanamiPersonaPlugin()
            p._settings_store = settings_mod.SettingsStore(Path(tmp) / "settings.yaml")
            rt = plugin_mod.CharacterRuntime(
                plugin=p,
                pointer=profiles.PointerSpec(id="nanami_chiaki", character_name="七海千秋"),
                profile=profiles.CharacterProfile(id="nanami_chiaki", character_name="七海千秋", soul_marker="【她是谁】"),
                state_root=state_root,
            )
            rt._soul_text = "# 七海\n### 9.3 第一次见面\n<!-- route: first_turn -->\n问你是谁\n"
            fake_tk = _FakeToolkit()
            rt._toolkit = fake_tk
            rt._active = True
            rt._present = True

            # 1) 第 0 轮开场白（无 user 消息）也应注入 soul.md
            ctx_open = BeforeChatContext(messages=[{"role": "system", "content": "sys"}], tools=None, generation_kwargs={}, stream=True)
            rt.before_chat(ctx_open, "", plugin_mod._TurnSignature(0, ""))
            self.assertTrue(any("插件人格壳提供的正本" in m["content"] for m in ctx_open.messages if m["role"] == "system"))
            self.assertEqual(len(fake_tk.calls), 0)

            # 2) 恢复老会话（已有 assistant 历史）不应把第一轮当陌生人 first_turn
            ctx_restored = BeforeChatContext(
                messages=[
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "早"},
                    {"role": "assistant", "content": "……早啊。"},
                    {"role": "user", "content": "[本地时间 2026-12-04 13:10:00]\n在干嘛", "input_text": "在干嘛"},
                ],
                tools=None,
                generation_kwargs={},
                stream=True,
            )
            his_text, sig = plugin_mod._last_user_turn(ctx_restored.messages)
            rt.before_chat(ctx_restored, his_text, sig)
            self.assertTrue(rt._spoke)
            joined_sys = "\n".join(m["content"] for m in ctx_restored.messages if m["role"] == "system")
            self.assertNotIn("这是这一场第一次开口", joined_sys)

            # 3) perception 回合不推进 --his
            calls_before = len(fake_tk.calls)
            ctx_perc = BeforeChatContext(
                messages=[
                    {"role": "system", "content": "sys"},
                    {"role": "user", "source": "perception", "content": "屏幕变暗了"},
                ],
                tools=None,
                generation_kwargs={},
                stream=True,
            )
            his_p, sig_p = plugin_mod._last_user_turn(ctx_perc.messages)
            rt.before_chat(ctx_perc, his_p, sig_p)
            self.assertEqual(len(fake_tk.calls), calls_before)

    def test_init_chat_metadata_history_path_and_judge_prefers_live_adapter(self):
        p = plugin_mod.NanamiPersonaPlugin()
        rt = plugin_mod.CharacterRuntime(
            plugin=p,
            pointer=profiles.PointerSpec(id="persona_1", character_name="爱尔奎特"),
            profile=profiles.CharacterProfile(id="persona_1", character_name="爱尔奎特", judge_system_prompt="直率轻快"),
        )
        rt._toolkit = _FakeToolkit()
        p._settings_store = settings_mod.SettingsStore(Path(tempfile.gettempdir()) / "nonexistent_settings_nanami.yaml")
        ctx = SimpleNamespace(session_id="", metadata={"historyPath": "data/chat_history/abc.json"})
        present, ready, _note = rt.init_chat(ctx, ("爱尔奎特",), 1)
        self.assertTrue(present and ready)
        self.assertEqual(rt._session_hint, "data/chat_history/abc.json")

        # LlmJudge 默认使用通用去七海化基线，且能动态切换拿到后来就绪的 live runtime adapter
        with tempfile.TemporaryDirectory() as tmp:
            j = judge.LlmJudge(state_root=Path(tmp), system_prompt="直率轻快", profile_id="persona_1")
            self.assertNotIn("普通女高中生", j._ai_system)
            self.assertIn("直率轻快", j._ai_system)

            fallback_adapter = object()
            live_adapter = object()
            with patch("plugins.nanami_persona.judge._live_runtime_adapter", return_value=None):
                with patch.object(j, "_adapter_provider", return_value=fallback_adapter):
                    self.assertIs(j._get_adapter(), fallback_adapter)
            with patch("plugins.nanami_persona.judge._live_runtime_adapter", return_value=live_adapter):
                self.assertIs(j._get_adapter(), live_adapter)

    def test_dialog_handler_replay_translate_ledger_and_downstream(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            p = plugin_mod.NanamiPersonaPlugin()
            p._settings_store = settings_mod.SettingsStore(Path(tmp) / "settings.yaml")
            rt = p._primary
            rt._state_root = state_root
            rt._character_name = "七海千秋"
            rt._toolkit = _FakeToolkit()
            rt._active = True
            rt._present = True

            handler = plugin_mod.NanamiDialogHandler(plugin=p)
            forwarded: list[LLMDialogMessage] = []

            class _FakeBuiltIn:
                def can_handle(self, _msg):
                    return True

                def pre_process(self, _msg):
                    pass

                def handle(self, msg):
                    forwarded.append(msg)

                def post_process(self, _msg):
                    pass

            handler._downstream = [_FakeBuiltIn()]

            # 1) _presentation_replay=True 直接跳过不拦截也不记账
            replay_msg = LLMDialogMessage(character_name="七海千秋", speech="那个我懂，卡关了吧")
            setattr(replay_msg, "_presentation_replay", True)
            self.assertFalse(handler.can_handle(replay_msg))

            # 2) 被丢弃的气泡不进 ledger，不被 note_reply
            rt._turn_count = 1
            dropped_msg = LLMDialogMessage(character_name="七海千秋", speech="卡关了打不过", turn_id=10)
            self.assertTrue(handler.can_handle(dropped_msg))
            handler.pre_process(dropped_msg)
            handler.handle(dropped_msg)
            self.assertEqual(len(forwarded), 0)
            self.assertEqual(rt._ledger.peek_size(), 0)

            # 3) 被改写的气泡应以 final 记账，且中文同语种 translate 同步更新
            fake_runtime = SimpleNamespace(
                config=SimpleNamespace(config=SimpleNamespace(system_config=SimpleNamespace(voice_language="zh")))
            )
            with patch("plugins.nanami_persona.plugin._app_runtime", return_value=fake_runtime):
                edit_msg = LLMDialogMessage(
                    character_name="七海千秋",
                    speech="我也有过，这关不难。",
                    translate="我也有过，这关不难。",
                    turn_id=11,
                )
                handler.pre_process(edit_msg)
                handler.handle(edit_msg)
            self.assertEqual(len(forwarded), 1)
            self.assertEqual(forwarded[0].text, "这关不难。")
            self.assertEqual(forwarded[0].translate, "这关不难。")
            said, _ = rt._ledger.take()
            self.assertEqual(said, "这关不难。")

            # 4) _build_downstream 只取排在 self 之后的其它插件处理器，且多线程 _tls.dropped 互不干扰
            handler._downstream = None
            earlier_plugin = object()
            later_plugin = object()
            with patch(
                "plugin_system.host.get_plugin_dialog_media_handlers",
                return_value=[earlier_plugin, handler, later_plugin],
            ), patch(
                "application.chat.presentation.handlers.dialog_media.get_dialog_media_handlers",
                return_value=[_FakeBuiltIn()],
            ):
                built = handler._build_downstream()
            self.assertIn(later_plugin, built)
            self.assertNotIn(earlier_plugin, built)
            self.assertNotIn(handler, built)

            import threading

            barrier = threading.Barrier(2)
            results: dict[str, int] = {}

            def worker_drop():
                m = LLMDialogMessage(character_name="七海千秋", speech="卡关了打不过", turn_id=20)
                handler.pre_process(m)
                barrier.wait(timeout=2.0)
                before_len = len(forwarded)
                handler.handle(m)
                results["drop_delta"] = len(forwarded) - before_len

            def worker_keep():
                m = LLMDialogMessage(character_name="七海千秋", speech="今天天气不错", turn_id=21)
                handler.pre_process(m)
                barrier.wait(timeout=2.0)
                before_len = len(forwarded)
                handler.handle(m)
                results["keep_delta"] = len(forwarded) - before_len

            handler._downstream = [_FakeBuiltIn()]
            t1 = threading.Thread(target=worker_drop)
            t2 = threading.Thread(target=worker_keep)
            t1.start()
            t2.start()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
            self.assertEqual(results["drop_delta"], 0)
            self.assertEqual(results["keep_delta"], 1)

    def test_reroll_and_clear_history_state_handling(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "state"
            state_root.mkdir(parents=True)
            p = plugin_mod.NanamiPersonaPlugin()
            p._settings_store = settings_mod.SettingsStore(Path(tmp) / "settings.yaml")
            rt = plugin_mod.CharacterRuntime(
                plugin=p,
                pointer=profiles.PointerSpec(id="nanami_chiaki", character_name="七海千秋"),
                profile=profiles.CharacterProfile(id="nanami_chiaki", character_name="七海千秋"),
                state_root=state_root,
            )
            rt._soul_text = "# 七海\n正文"
            fake_tk = _FakeToolkit()
            rt._toolkit = fake_tk
            rt._active = True
            rt._present = True

            ctx1 = BeforeChatContext(
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "你好", "input_text": "你好"}],
                tools=None,
                generation_kwargs={},
                stream=True,
            )
            his1, sig1 = plugin_mod._last_user_turn(ctx1.messages)
            rt.before_chat(ctx1, his1, sig1)
            rt.note_reply(1, "被否决的草稿")
            self.assertEqual(rt._ledger.peek_size(), 1)

            # reroll：同一 signature 且末尾是 user -> 应丢弃旧草稿，绝不回写进 --her
            ctx_reroll = BeforeChatContext(
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "[本地时间 2026-12-04 13:11:00]\n你好", "input_text": "你好"}],
                tools=None,
                generation_kwargs={},
                stream=True,
            )
            his_r, sig_r = plugin_mod._last_user_turn(ctx_reroll.messages)
            rt.before_chat(ctx_reroll, his_r, sig_r)
            self.assertEqual(len(fake_tk.her_calls), 0)
            self.assertEqual(rt._ledger.peek_size(), 0)

            # clear-history：用户消息数倒退 -> 状态重置为初次见面
            rt.note_reply(2, "正常回复")
            ctx_clear = BeforeChatContext(
                messages=[{"role": "system", "content": "sys"}],
                tools=None,
                generation_kwargs={},
                stream=True,
            )
            his_c, sig_c = plugin_mod._last_user_turn(ctx_clear.messages)
            rt.before_chat(ctx_clear, his_c, sig_c)
            self.assertFalse(rt._spoke)
            self.assertEqual(rt._turn_count, 0)

    def test_contract_patch_neutral_and_file_access_and_relations_and_props(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = plugin_mod.NanamiPersonaPlugin()
            cfg = settings_mod.Settings()
            patch_obj = p._contract_patch(cfg)
            self.assertIsNotNone(patch_obj)
            # 不全局注入 34 字上限
            self.assertEqual(patch_obj.add_requirements, ())
            self.assertIn("至少包含 1 个元素", patch_obj.requirement_patches["r_array"].text)

            # relations.json + props.py + file_access 多角色互不覆盖
            sr_a = root / "sr_a"
            sr_b = root / "sr_b"
            (sr_a / "state").mkdir(parents=True)
            (sr_b / "state").mkdir(parents=True)
            relations.save_relation(
                sr_a,
                "user",
                {"known": True, "rel_stage": "friend", "call_name": "小黑", "relation_tag": "老朋友"},
                subject_name="爱尔奎特",
                manual=True,
            )
            rt_a = plugin_mod.CharacterRuntime(
                plugin=p,
                pointer=profiles.PointerSpec(id="persona_1", character_name="爱尔奎特"),
                profile=profiles.CharacterProfile(
                    id="persona_1",
                    character_name="爱尔奎特",
                    corpus_archetype="genki_warm",
                    file_access_enabled=True,
                    file_access_allow_write=False,
                    file_access_min_transgression=0.0,
                ),
                state_root=sr_a,
                project_root=root,
            )
            rt_b = plugin_mod.CharacterRuntime(
                plugin=p,
                pointer=profiles.PointerSpec(id="persona_2", character_name="希耶尔"),
                profile=profiles.CharacterProfile(id="persona_2", character_name="希耶尔", file_access_enabled=False),
                state_root=sr_b,
                project_root=root,
            )
            for rt in (rt_a, rt_b):
                rt._soul_text = "# 角色\n正文"
                rt._toolkit = _FakeToolkit()
                rt._props = props_mod.ActivityMaker(rt._state_root, enabled=True, mode="rules")
                rt._active = True
                rt._present = True
                rt._multi_character = True
                rt._present_names = ("爱尔奎特", "希耶尔")

            p._runtimes = {"persona_1": rt_a, "persona_2": rt_b}
            p._primary = rt_a
            p._settings_store = settings_mod.SettingsStore(root / "settings.yaml")

            ctx = BeforeChatContext(
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "嗨", "input_text": "嗨"}],
                tools=[],
                generation_kwargs={},
                stream=True,
            )
            p._on_before_chat(ctx)

            # rt_b 未开启 file_access 不应把 rt_a 的 scope 清掉
            self.assertTrue(persona_fs_tools.get_scope().enabled)
            tool_names = {t["function"]["name"] for t in (ctx.tools or [])}
            self.assertIn("persona_fs_read", tool_names)

            joined = "\n".join(m["content"] for m in ctx.messages if m["role"] == "system")
            # relations.json 已注入，且 known=True 不再出现 first_turn 陌生人提示
            self.assertIn("老朋友", joined)
            self.assertNotIn("半句／睡着", joined)
            self.assertIn("单句 speech 不超过", joined)

            # tools=None 时不强行注入工具
            ctx_no_tools = BeforeChatContext(
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "嗨2", "input_text": "嗨2"}],
                tools=None,
                generation_kwargs={},
                stream=True,
            )
            p._on_before_chat(ctx_no_tools)
            self.assertIsNone(ctx_no_tools.tools)

    def test_de_nanamized_tic_guard_and_wound_sanitization(self):
        # 1) 验证非七海默认 skip_tics 保留破折号和“唔”
        non_nanami_prof = profiles.CharacterProfile(id="persona_1", character_name="爱尔奎特", corpus_archetype="genki_warm")
        eff = profiles.apply_profile_overrides(settings_mod.Settings(), non_nanami_prof)
        self.assertIn("dash", eff.guard.skip_tics)
        self.assertIn("wu_to_pause", eff.guard.skip_tics)

        nanami_prof = profiles.CharacterProfile(id="nanami_chiaki", character_name="七海千秋", corpus_archetype="kuudere_sleepy")
        eff_n = profiles.apply_profile_overrides(settings_mod.Settings(), nanami_prof)
        self.assertEqual(eff_n.guard.skip_tics, ())

        # 2) 实跑 Node guard_bridge.mjs
        bridge = REPO_ROOT / "plugins" / "nanami_persona" / "guard_bridge.mjs"
        toolkit_dir = REPO_ROOT / "plugins" / "nanami_persona" / "toolkit"

        out_arc = subprocess.run(
            ["node", str(bridge), str(toolkit_dir)],
            input=json.dumps({"texts": ["呀吼——是这边吗？唔，真有意思。"], "skip_tics": list(eff.guard.skip_tics)}, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        res_arc = json.loads(out_arc.stdout.strip())
        self.assertEqual(res_arc["texts"][0], "呀吼——是这边吗？唔，真有意思。")

        out_n = subprocess.run(
            ["node", str(bridge), str(toolkit_dir)],
            input=json.dumps({"texts": ["呀吼——是这边吗？"]}, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        res_n = json.loads(out_n.stdout.strip())
        self.assertEqual(res_n["texts"][0], "呀吼，是这边吗？")

        # 3) 敏感点正向称号过滤
        cleaned = mind_autofill.sanitize_wound_patterns(
            "兵器|怪物|公主|真祖|爱尔奎特|只是工具",
            character_name="爱尔奎特·布伦史塔德",
        )
        self.assertEqual(cleaned, "兵器|怪物|只是工具")

        # 4) props 产出进入 persona_state
        act = props_mod.Activity(what="custom", text="想去屋顶吹风", why="天气不错")
        st = persona_state.compose(energy=0.8, activity_override=act)
        self.assertIn("想去屋顶吹风", st.line)


if __name__ == "__main__":
    unittest.main()
