"""Unit tests for Tribbie thin Telegram-to-CLI bridge."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from tribbie.config import TribbieConfig
from tribbie.router import TribbieRouter, split_bubbles
from tribbie.runners import (
    RunResult,
    build_claude_argv,
    build_codex_argv,
    build_dsh_argv,
    parse_claude_json,
    parse_codex_jsonl,
    parse_dsh_jsonl,
    parse_gemini_response,
    run_gemini,
)
from tribbie.telegram_api import split_telegram_chunks
from tribbie.tg_html import md_to_tg_html


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.actions: list[tuple[int, str]] = []
        self.commands_history: list[list[dict[str, str]]] = []

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        self.actions.append((chat_id, action))

    async def set_my_commands(self, commands: list[dict[str, str]]) -> None:
        self.commands_history.append(commands)

    async def send_text(self, chat_id: int, text: str) -> list[int]:
        self.sent.append((chat_id, text))
        return [len(self.sent)]


class TribbieTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = TribbieConfig(
            bot_token="fake-token",
            allowed_user_ids=(12345,),
            default_runner="claude",
            lang="zh",
            workdir=self.base,
            debounce_sec=0.05,
            short_msg_extra_sec=0.0,
            state_dir=self.base / "state",
            config_dir=self.base / "config",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_chunking_and_bubble_splitting(self) -> None:
        # Explicit [[SPLIT]] always wins
        self.assertEqual(split_bubbles("First line\n[[SPLIT]]\nSecond line"), ["First line", "Second line"])
        self.assertEqual(split_bubbles("先看结果：\n- a\n- b\n[[SPLIT]]\n你看行吗"), ["先看结果：\n- a\n- b", "你看行吗"])
        # Casual multi-paragraph & multi-line chat splits naturally into separate bubbles
        self.assertEqual(
            split_bubbles("Good evening!\n\nHow did the deployment go today?"),
            ["Good evening!", "How did the deployment go today?"],
        )
        self.assertEqual(
            split_bubbles("去冲个热水澡吧\n洗完要是还精神随时喊我～"),
            ["去冲个热水澡吧", "洗完要是还精神随时喊我～"],
        )
        # Structured / technical replies stay intact
        tech = "查到了两点：\n- 防抖默认 0s\n- 自动分条"
        self.assertEqual(split_bubbles(tech), [tech])
        code_reply = "Check this config\n\n```bash\nsystemctl status tribbie\n```"
        self.assertEqual(split_bubbles(code_reply), [code_reply])
        colon_reply = "Two ideas:\nDrop debounce first, then refine bubble splitting"
        self.assertEqual(split_bubbles(colon_reply), [colon_reply])

        long_text = ("hello world\n" * 400).strip()
        chunks = split_telegram_chunks(long_text, limit=1000)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 1000 for c in chunks))

    def test_runner_argv_and_parsers(self) -> None:
        argv = build_claude_argv("/bin/claude", "hello", "sid-1", "bypassPermissions", lang="en")
        self.assertIn("--resume", argv)
        self.assertIn("--append-system-prompt", argv)
        self.assertEqual(argv[argv.index("--resume") + 1], "sid-1")
        self.assertEqual(argv[argv.index("--") + 1], "hello")

        argv_sys = build_claude_argv(
            "/bin/claude",
            "hello",
            None,
            "bypassPermissions",
            system_prompt="Custom system prompt",
            lang="en",
        )
        self.assertIn("--system-prompt", argv_sys)
        self.assertEqual(argv_sys[argv_sys.index("--system-prompt") + 1], "Custom system prompt")
        self.assertNotIn("--append-system-prompt", argv_sys)

        text, sid, is_err = parse_claude_json('{"result":"Morning!","session_id":"sid-2","is_error":false}', None)
        self.assertEqual((text, sid, is_err), ("Morning!", "sid-2", False))

        cargv = build_codex_argv("/bin/codex", "check status", "tid-1", self.base, lang="en")
        self.assertEqual(cargv[:4], ["/bin/codex", "exec", "resume", "--json"])
        jsonl = (
            '{"type":"thread.started","thread_id":"tid-9"}\n'
            '{"type":"item.completed","item":{"type":"agent_message","text":"All healthy"}}\n'
        )
        self.assertEqual(parse_codex_jsonl(jsonl, None), ("All healthy", "tid-9"))

        dargv = build_dsh_argv("/bin/dsh", self.base / "patch.yml", "session-42")
        self.assertIn("--session-id", dargv)
        self.assertEqual(dargv[dargv.index("--session-id") + 1], "session-42")
        self.assertEqual(dargv[-1], "-")
        dsh_out = (
            '{"type":"session","sessionId":"session-99"}\n'
            '{"type":"final","sessionId":"session-99","reason":null,"text":"DSH ready!"}\n'
        )
        self.assertEqual(parse_dsh_jsonl(dsh_out, None), ("DSH ready!", "session-99", ""))

    async def test_allowlist_and_sliding_debounce(self) -> None:
        tg = FakeTelegram()
        calls: list[tuple[str, str | None]] = []

        async def fake_runner(_cfg, prompt, sid):
            calls.append((prompt, sid))
            return RunResult(ok=True, text="收到啦\n[[SPLIT]]\n马上看", session_id="s-1")

        router = TribbieRouter(self.cfg, tg, runners={"claude": fake_runner}, bubble_delay_sec=0.0)

        # Unauthorized user must be silently ignored
        await router.handle_update({"message": {"from": {"id": 99999}, "chat": {"id": 99999}, "text": "hi"}})
        await asyncio.sleep(0.08)
        self.assertEqual(calls, [])

        # Authorized user sends 2 rapid messages -> merged into 1 single turn + 2 reply bubbles
        await router.handle_update({"message": {"from": {"id": 12345}, "chat": {"id": 12345}, "text": "第一句"}})
        await asyncio.sleep(0.02)
        await router.handle_update({"message": {"from": {"id": 12345}, "chat": {"id": 12345}, "text": "第二句"}})
        await asyncio.sleep(0.12)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "第一句\n第二句")
        self.assertEqual(tg.sent, [(12345, "收到啦"), (12345, "马上看")])

    async def test_interrupt_and_merge_while_thinking(self) -> None:
        tg = FakeTelegram()
        started_first = asyncio.Event()
        calls: list[str] = []

        async def slow_then_fast(_cfg, prompt, _sid):
            calls.append(prompt)
            if len(calls) == 1:
                started_first.set()
                await asyncio.sleep(5.0)
            return RunResult(ok=True, text=f"合并收到: {prompt}", session_id="s-merge")

        router = TribbieRouter(self.cfg, tg, runners={"claude": slow_then_fast}, bubble_delay_sec=0.0)

        await router.handle_message(12345, "我先说前半句")
        await asyncio.wait_for(started_first.wait(), timeout=1.0)
        await router.handle_message(12345, "这是后半句")
        await asyncio.sleep(0.15)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], "我先说前半句\n这是后半句")
        self.assertEqual(tg.sent, [(12345, "合并收到: 我先说前半句"), (12345, "这是后半句")])

    async def test_zero_debounce_instant_and_interrupt_merge(self) -> None:
        cfg_zero = TribbieConfig(
            bot_token="fake-token",
            allowed_user_ids=(12345,),
            default_runner="claude",
            lang="zh",
            workdir=self.base,
            debounce_sec=0.0,
            short_msg_extra_sec=1.5,
            state_dir=self.base / "state-zero",
            config_dir=self.base / "config-zero",
        )
        tg = FakeTelegram()
        started_first = asyncio.Event()
        calls: list[str] = []

        async def slow_then_fast(_cfg, prompt, _sid):
            calls.append(prompt)
            if len(calls) == 1:
                started_first.set()
                await asyncio.sleep(5.0)
            return RunResult(ok=True, text="第一条气泡\n\n第二条气泡", session_id="s-zero")

        router = TribbieRouter(cfg_zero, tg, runners={"claude": slow_then_fast}, bubble_delay_sec=0.0)

        await router.handle_message(12345, "在吗")
        await asyncio.wait_for(started_first.wait(), timeout=0.3)

        await router.handle_message(12345, "帮我看下状态")
        await asyncio.sleep(0.05)
        if router.chats[12345].run_task:
            await router.chats[12345].run_task

        self.assertEqual(calls, ["在吗", "在吗\n帮我看下状态"])
        self.assertEqual(tg.sent, [(12345, "第一条气泡"), (12345, "第二条气泡")])

    async def test_commands_debounce_runner_and_bilingual_switch(self) -> None:
        tg = FakeTelegram()
        dummy = lambda _c, _p, _s: asyncio.sleep(0)  # noqa: E731
        router = TribbieRouter(self.cfg, tg, runners={"claude": dummy, "codex": dummy}, bubble_delay_sec=0.0)

        await router.handle_message(12345, "/debounce 6")
        await router.handle_message(12345, "/use codex")
        await router.handle_message(12345, "/status")

        self.assertIn("6.0s", tg.sent[0][1])
        self.assertIn("codex", tg.sent[1][1])
        self.assertIn("后端：codex", tg.sent[2][1])
        self.assertIn("语言：zh", tg.sent[2][1])
        self.assertIn("防抖：6.0s", tg.sent[2][1])

        # Switch live to English, refresh Telegram command menu, and verify persistence across restart
        await router.handle_message(12345, "/lang en")
        self.assertIn("English", tg.sent[-1][1])
        self.assertEqual(len(tg.commands_history), 1)
        self.assertTrue(any(c["command"] == "lang" and "Switch interface language" in c["description"] for c in tg.commands_history[0]))

        await router.handle_message(12345, "/debounce 0")
        router_reloaded = TribbieRouter(self.cfg, tg, runners={"claude": dummy, "codex": dummy}, bubble_delay_sec=0.0)
        self.assertEqual(router_reloaded.chats[12345].debounce_sec, 0.0)
        self.assertEqual(router_reloaded.chats[12345].lang, "en")
        await router_reloaded.handle_message(12345, "/status")
        self.assertIn("Runner: codex", tg.sent[-1][1])
        self.assertIn("Language: en", tg.sent[-1][1])
        self.assertIn("0s (instant + interrupt-and-merge)", tg.sent[-1][1])

    async def test_env_file_fallback_and_silent_split_send(self) -> None:
        from unittest.mock import patch
        from tribbie.cli import _send_proactive
        from tribbie.config import load_config

        cdir = self.base / "env-cfg"
        cdir.mkdir()
        (cdir / "env").write_text(
            '# comment\nTRIBBIE_TG_BOT_TOKEN="tok-from-file"\nTRIBBIE_TG_ALLOWED_USERS=4242,9999\n'
            'TRIBBIE_DEBOUNCE_SEC=0.05\nTRIBBIE_LANG=en\n',
            encoding="utf-8",
        )
        (cdir / "config.json").write_text('{"short_msg_extra_sec": 0.0}\n', encoding="utf-8")
        with patch.dict("os.environ", {}, clear=True):
            cfg = load_config(config_dir=cdir, state_dir=self.base / "st")
        self.assertEqual(cfg.bot_token, "tok-from-file")
        self.assertEqual(cfg.allowed_user_ids, (4242, 9999))
        self.assertEqual(cfg.lang, "en")

        sent_calls: list[tuple[int, str, bool]] = []

        class StubTG:
            def __init__(self, _token: str) -> None:
                pass

            async def send_chat_action(self, _chat_id: int, _action: str = "typing") -> None:
                pass

            async def send_text(self, chat_id: int, text: str, *, disable_notification: bool = False) -> list[int]:
                sent_calls.append((chat_id, text, disable_notification))
                return [len(sent_calls)]

        with (
            patch("tribbie.cli.load_config", return_value=cfg),
            patch("tribbie.cli.TelegramClient", StubTG),
            patch("tribbie.cli.asyncio.sleep", return_value=None),
        ):
            rc = await _send_proactive(
                "First alert\n[[SPLIT]]\nSecond detail",
                None,
                silent=True,
                source="heartbeat/antigravity",
                note_path="/tmp/note.md",
            )
        self.assertEqual(rc, 0)
        self.assertEqual(sent_calls, [(4242, "First alert", True), (4242, "Second detail", True)])

        received_prompts: list[str] = []

        async def fake_runner(_cfg: TribbieConfig, prompt: str, _sid: str | None) -> RunResult:
            received_prompts.append(prompt)
            return RunResult(ok=True, text="On it", session_id="agy-1")

        tg = FakeTelegram()
        router = TribbieRouter(cfg, tg, runners={"agy": fake_runner, "claude": fake_runner}, bubble_delay_sec=0.0)
        await router.handle_update({
            "message": {
                "from": {"id": 4242},
                "chat": {"id": 4242},
                "text": "Tell me more?",
                "reply_to_message": {"text": "First alert"},
            }
        })
        await asyncio.sleep(0.15)
        if router.chats[4242].run_task:
            await router.chats[4242].run_task

        self.assertEqual(len(received_prompts), 1)
        self.assertIn("heartbeat/antigravity", received_prompts[0])
        self.assertIn("/tmp/note.md", received_prompts[0])
        self.assertIn("[User quoted an earlier message]", received_prompts[0])
        self.assertIn("Tell me more?", received_prompts[0])
        self.assertEqual(router.pending_ctx.peek_for_chat(4242), [])

        tfiles = list(cfg.transcripts_dir.glob("*.md"))
        self.assertEqual(len(tfiles), 1)
        ttext = tfiles[0].read_text(encoding="utf-8")
        self.assertIn("proactive (heartbeat/antigravity)", ttext)
        self.assertIn("Tell me more?", ttext)
        self.assertIn("On it", ttext)

    async def test_agy_acp_thin_client_new_resume_and_unauth(self) -> None:
        from tribbie.acp_client import AcpError, AgyAcpClient

        fake_agy = self.base / "fake-agy"
        fake_agy.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "assert sys.argv[1] == 'acp'\n"
            "unauth = os.environ.get('FAKE_UNAUTH') == '1'\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    mid = msg.get('id')\n"
            "    method = msg.get('method')\n"
            "    params = msg.get('params') or {}\n"
            "    if method == 'initialize':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1}}), flush=True)\n"
            "    elif method == 'authenticate':\n"
            "        if unauth:\n"
            "            print(json.dumps({'jsonrpc':'2.0','id':mid,'error':{'code':-32603,'message':'Run agy acp --login'}}), flush=True)\n"
            "        else:\n"
            "            print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{}}), flush=True)\n"
            "    elif method == 'session/new':\n"
            "        if unauth:\n"
            "            print(json.dumps({'jsonrpc':'2.0','id':mid,'error':{'code':-32000,'message':'Authentication required'}}), flush=True)\n"
            "        else:\n"
            "            print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'acp-sess-1'}}), flush=True)\n"
            "    elif method == 'session/resume':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{}}), flush=True)\n"
            "    elif method == 'session/prompt':\n"
            "        txt = params['prompt'][0]['text']\n"
            "        sid = params['sessionId']\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'agent_thought_chunk','content':{'type':'text','text':'hidden'}}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'ack: '}}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':txt}}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'usage_update','used':8888}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}), flush=True)\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)

        client = AgyAcpClient(str(fake_agy), self.base, dict(**__import__("os").environ))
        try:
            await client.warmup()
            assert client._proc is not None
            warmed_pid = client._proc.pid
            reply1, sid1, toks1 = await client.prompt("hello", None)
            self.assertEqual(client._proc.pid, warmed_pid)
            self.assertEqual((reply1, sid1, toks1), ("ack: hello", "acp-sess-1", 8888))
            reply2, sid2, _ = await client.prompt("continue", sid1)
            self.assertEqual((reply2, sid2), ("ack: continue", "acp-sess-1"))
        finally:
            await client.close()

        client2 = AgyAcpClient(str(fake_agy), self.base, dict(**__import__("os").environ))
        try:
            reply3, sid3, _ = await client2.prompt("after restart", "acp-sess-1")
            self.assertEqual((reply3, sid3), ("ack: after restart", "acp-sess-1"))
        finally:
            await client2.close()

        env_unauth = dict(**__import__("os").environ)
        env_unauth["FAKE_UNAUTH"] = "1"
        client3 = AgyAcpClient(str(fake_agy), self.base, env_unauth)
        try:
            with self.assertRaises(AcpError) as ctx:
                await client3.prompt("hi", None)
            self.assertEqual(ctx.exception.code, -32000)
        finally:
            await client3.close()

    async def test_gemini_direct_api_turns_and_compact(self) -> None:
        from unittest.mock import patch

        text, toks = parse_gemini_response(
            {
                "candidates": [{"content": {"parts": [{"thought": True, "text": "internal"}, {"text": "Hello!"}]}}],
                "usageMetadata": {"promptTokenCount": 3210},
            }
        )
        self.assertEqual((text, toks), ("Hello!", 3210))

        cfg_no_key = TribbieConfig(
            bot_token="fake-token",
            allowed_user_ids=(12345,),
            default_runner="gemini",
            lang="en",
            workdir=self.base,
            state_dir=self.base / "st-nokey",
            config_dir=self.base / "cfg-nokey",
        )
        res_err = await run_gemini(cfg_no_key, "hi", None)
        self.assertFalse(res_err.ok)
        self.assertIn("GEMINI_API_KEY", res_err.error)

        cfg_gem = TribbieConfig(
            bot_token="fake-token",
            allowed_user_ids=(12345,),
            default_runner="gemini",
            lang="en",
            gemini_api_key="AIza-fake",
            gemini_model="gemini-3.8-flash",
            workdir=self.base,
            state_dir=self.base / "st-gem",
            config_dir=self.base / "cfg-gem",
        )
        posted: list[dict] = []

        def fake_post(_url: str, _model: str, _key: str, payload: dict, _timeout: float = 90.0) -> dict:
            posted.append(payload)
            idx = len(posted)
            return {
                "candidates": [{"content": {"parts": [{"text": f"reply-{idx}"}]}}],
                "usageMetadata": {"promptTokenCount": 2000 + idx * 500},
            }

        with (
            patch("tribbie.runners._gemini_post_sync", side_effect=fake_post),
            patch("tribbie.runners.shutil.which", return_value=None),
        ):
            r1 = await run_gemini(cfg_gem, "turn 1", None)
            self.assertTrue(r1.ok)
            self.assertIsNotNone(r1.session_id)
            r2 = await run_gemini(cfg_gem, "turn 2", r1.session_id)
            r3 = await run_gemini(cfg_gem, "turn 3", r2.session_id)
            r4 = await run_gemini(cfg_gem, "turn 4 compact", r3.session_id, compact=True)
            self.assertTrue(r4.ok)
            self.assertEqual(r4.session_id, r1.session_id)
            self.assertEqual(len(posted), 5)
            self.assertIn("[Compacted Conversation Summary]", posted[-1]["contents"][0]["parts"][0]["text"])

    async def test_idle_rollover_with_handoff_and_turn_compact_keeps_session(self) -> None:
        cfg = TribbieConfig(
            bot_token="fake-token",
            allowed_user_ids=(12345,),
            default_runner="gemini",
            lang="zh",
            workdir=self.base,
            debounce_sec=0.02,
            short_msg_extra_sec=0.0,
            idle_reset_sec=3600,
            compact_turns=2,
            compact_input_tokens=100_000,
            handoff_turns=2,
            state_dir=self.base / "state-life",
            config_dir=self.base / "config-life",
        )
        calls: list[tuple[str, str | None, bool]] = []

        async def fake_gemini(_c: TribbieConfig, prompt: str, sid: str | None, *, compact: bool = False) -> RunResult:
            calls.append((prompt, sid, compact))
            new_sid = sid or f"gem-sess-{len(calls)}"
            return RunResult(ok=True, text=f"回复{len(calls)}", session_id=new_sid, input_tokens=5000)

        tg = FakeTelegram()
        router = TribbieRouter(cfg, tg, runners={"gemini": fake_gemini}, bubble_delay_sec=0.0)

        async def send_and_wait(msg: str) -> None:
            await router.handle_message(12345, msg)
            await asyncio.sleep(0.06)
            if router.chats[12345].run_task:
                await router.chats[12345].run_task

        await send_and_wait("第一句")
        await send_and_wait("第二句")
        self.assertEqual(calls[0][1:], (None, False))
        self.assertEqual(calls[1][1:], ("gem-sess-1", False))

        await send_and_wait("第三句")
        self.assertEqual(calls[2][1:], ("gem-sess-1", True))

        router.chats[12345].last_activity_at -= 7200
        await send_and_wait("隔天再来聊")
        self.assertEqual(calls[3][1:], (None, False))
        self.assertIn("[上次聊到这里的轻交接", calls[3][0])
        self.assertIn("第三句", calls[3][0])
        self.assertIn("隔天再来聊", calls[3][0])

    async def test_two_tier_cache_rollover_proactive_bridge_and_handoff_dedup(self) -> None:
        from datetime import datetime, timezone

        cfg = TribbieConfig(
            bot_token="fake-token",
            allowed_user_ids=(12345,),
            default_runner="agy",
            lang="zh",
            workdir=self.base,
            debounce_sec=0.0,
            short_msg_extra_sec=0.0,
            idle_reset_sec=10 * 3600,
            heavy_session_tokens=35_000,
            heavy_session_turns=12,
            heavy_short_cache_sec=3600,
            heavy_long_cache_sec=8 * 3600,
            handoff_turns=1,
            state_dir=self.base / "state-tier",
            config_dir=self.base / "config-tier",
        )
        calls: list[tuple[str, str, str | None]] = []
        next_tokens = 20_000

        def make_runner(name: str):
            async def _runner(_c: TribbieConfig, prompt: str, sid: str | None, *, compact: bool = False) -> RunResult:
                _ = compact
                calls.append((name, prompt, sid))
                return RunResult(ok=True, text=f"{name}-reply-{len(calls)}", session_id=sid or f"{name}-s{len(calls)}", input_tokens=next_tokens)

            return _runner

        tg = FakeTelegram()
        router = TribbieRouter(
            cfg,
            tg,
            runners={"agy": make_runner("agy"), "dsh": make_runner("dsh")},
            bubble_delay_sec=0.0,
        )

        async def send_and_wait(msg: str) -> None:
            await router.handle_message(12345, msg)
            await asyncio.sleep(0.05)
            if router.chats[12345].run_task:
                await router.chats[12345].run_task

        def record_proactive(text: str, ts_epoch: float, source: str = "heartbeat/dsh") -> None:
            iso = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            data = router.pending_ctx._load()
            items = list(data.get("12345", []))
            items.append({"sent_at": iso, "text": text, "source": source, "note_path": "/tmp/hb.md"})
            data["12345"] = items
            router.pending_ctx._save(data)
            router.transcripts.append(12345, "proactive", text, meta=source)

        await send_and_wait("昨晚洗完澡了")
        self.assertEqual(calls[-1][2], None)
        orig_sid = router.chats[12345].sessions["agy"]

        now_ts = router.chats[12345].last_activity_at
        router.chats[12345].last_activity_at = now_ts - 13 * 3600
        record_proactive("半夜算了一笔账", now_ts - 8 * 3600)
        await send_and_wait("早起抓你现行")
        self.assertEqual(calls[-1][2], orig_sid)
        self.assertNotIn("[上次聊到这里的轻交接", calls[-1][1])
        self.assertIn("半夜算了一笔账", calls[-1][1])
        self.assertIn("早起抓你现行", calls[-1][1])

        next_tokens = 42_000
        await send_and_wait("查了一堆长文档")
        self.assertEqual(router.chats[12345].last_input_tokens["agy"], 42_000)
        now_ts = router.chats[12345].last_activity_at
        router.chats[12345].last_activity_at = now_ts - 5400
        record_proactive("重会话过期前后的主动消息", now_ts - 1800)
        await send_and_wait("换个新话题")
        self.assertIsNone(calls[-1][2])
        rollover_prompt = calls[-1][1]
        self.assertIn("[上次聊到这里的轻交接", rollover_prompt)
        self.assertIn("查了一堆长文档", rollover_prompt)
        self.assertEqual(rollover_prompt.count("重会话过期前后的主动消息"), 1)
        self.assertLess(rollover_prompt.index("查了一堆长文档"), rollover_prompt.index("重会话过期前后的主动消息"))
        self.assertLess(rollover_prompt.index("重会话过期前后的主动消息"), rollover_prompt.index("换个新话题"))

        await router.handle_message(12345, "/use dsh")
        await send_and_wait("DSH 重度会话第一轮")
        dsh_sid = router.chats[12345].sessions["dsh"]
        router.chats[12345].last_activity_at -= 5 * 3600
        await send_and_wait("五小时后磁盘缓存还在")
        self.assertEqual(calls[-1][2], dsh_sid)

        router.chats[12345].last_activity_at -= int(8.5 * 3600)
        await send_and_wait("八个半小时后重开")
        self.assertIsNone(calls[-1][2])

    async def test_telegram_ipv4_keepalive_and_backoff(self) -> None:
        import http.server
        import json
        import socket
        import threading
        from tribbie.cli import _poll_error_delay
        from tribbie.telegram_api import TelegramClient

        self.assertEqual(_poll_error_delay(1), 0.2)
        self.assertEqual(_poll_error_delay(2), 0.5)
        self.assertEqual(_poll_error_delay(3), 1.0)
        self.assertEqual(_poll_error_delay(10), 10.0)

        calls: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                calls.append(self.path)
                if self.path.endswith("/getUpdates") and len(calls) == 2:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                if self.path.endswith("/getUpdates"):
                    body = json.dumps({"ok": True, "result": [{"update_id": len(calls)}]}).encode("utf-8")
                else:
                    body = json.dumps({"ok": True, "result": {"message_id": 77}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            tg = TelegramClient("tok", base_url=f"http://127.0.0.1:{port}")
            u1 = await tg.get_updates(offset=1, timeout=5)
            self.assertEqual(u1, [{"update_id": 1}])
            assert tg._poll_conn is not None and tg._poll_conn.sock is not None
            self.assertEqual(tg._poll_conn.sock.family, socket.AF_INET)
            self.assertNotEqual(tg._poll_conn.sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 0)

            u2 = await tg.get_updates(offset=2, timeout=5)
            self.assertEqual(u2, [{"update_id": 3}])

            mids = await tg.send_text(12345, "hello")
            self.assertEqual(mids, [77])
            tg._close_poll_conn()
        finally:
            srv.shutdown()
            srv.server_close()

    async def test_offset_atomic_write_and_background_task_exception_isolation(self) -> None:
        import io
        from unittest.mock import patch
        from tribbie.acp_client import AcpError, AgyAcpClient
        from tribbie.cli import _load_offset, _save_offset

        off_path = self.base / "state-off" / "tg_offset.txt"
        _save_offset(off_path, 987654)
        self.assertEqual(_load_offset(off_path), 987654)
        self.assertFalse(off_path.with_suffix(".txt.tmp").exists())

        calls: list[str] = []

        async def flaky_runner(_cfg: TribbieConfig, prompt: str, _sid: str | None) -> RunResult:
            calls.append(prompt)
            if len(calls) == 1:
                raise FileNotFoundError("CLI binary vanished mid-upgrade")
            return RunResult(ok=True, text=f"recovered: {prompt}", session_id="s-ok")

        tg = FakeTelegram()
        router = TribbieRouter(self.cfg, tg, runners={"claude": flaky_runner}, bubble_delay_sec=0.0)
        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            await router.handle_message(12345, "first fails")
            await asyncio.sleep(0.08)
            if router.chats[12345].run_task:
                await router.chats[12345].run_task
            await router.handle_message(12345, "second succeeds")
            await asyncio.sleep(0.08)
            if router.chats[12345].run_task:
                await router.chats[12345].run_task

        self.assertIn("FileNotFoundError: CLI binary vanished mid-upgrade", stderr_buf.getvalue())
        self.assertEqual(router.chats[12345].inflight_texts, [])
        self.assertEqual(len(tg.sent), 2)
        self.assertIn("[claude 异常] FileNotFoundError", tg.sent[0][1])
        self.assertEqual(tg.sent[1], (12345, "recovered: second succeeds"))
        self.assertEqual(calls, ["first fails", "second succeeds"])

        send_attempt = 0

        class FlakySendTG(FakeTelegram):
            async def send_text(self, chat_id: int, text: str) -> list[int]:
                nonlocal send_attempt
                send_attempt += 1
                if send_attempt == 1:
                    router2.chats[chat_id].pending_texts.append("queued follow-up")
                    raise OSError("temporary network reset")
                return await super().send_text(chat_id, text)

        tg2 = FlakySendTG()
        router2 = TribbieRouter(
            self.cfg,
            tg2,
            runners={"claude": lambda _c, p, _s: asyncio.sleep(0, result=RunResult(ok=True, text=f"reply:{p}", session_id="s2"))},
            bubble_delay_sec=0.0,
        )
        with patch("sys.stderr", io.StringIO()):
            await router2.handle_message(12345, "initial")
            await asyncio.sleep(0.18)
            if router2.chats[12345].run_task:
                await router2.chats[12345].run_task

        self.assertEqual(tg2.sent, [(12345, "reply:queued follow-up")])

        crash_once_flag = self.base / "crashed.once"
        fake_agy = self.base / "fake-agy-crash"
        fake_agy.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"flag = pathlib.Path({str(crash_once_flag)!r})\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    mid = msg.get('id')\n"
            "    method = msg.get('method')\n"
            "    if method == 'initialize':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1}}), flush=True)\n"
            "    elif method in ('session/new', 'session/resume'):\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s-crash'}}), flush=True)\n"
            "    elif method == 'session/prompt':\n"
            "        if not flag.exists():\n"
            "            flag.write_text('1')\n"
            "            sys.exit(1)\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'s-crash','update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'revived'}}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}), flush=True)\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        acp = AgyAcpClient(str(fake_agy), self.base, dict(**__import__("os").environ))
        try:
            with self.assertRaises(AcpError):
                await acp.prompt("crash once", None)
            self.assertIsNone(acp._proc)
            reply, sid, _ = await acp.prompt("auto restart", "s-crash")
            self.assertEqual((reply, sid), ("revived", "s-crash"))
        finally:
            await acp.close()


class TgHtmlTests(unittest.TestCase):
    def test_inline_constructs(self) -> None:
        self.assertEqual(
            md_to_tg_html("**bold** and *italic* and ~~strike~~ and `a<b>`"),
            "<b>bold</b> and <i>italic</i> and <s>strike</s> and <code>a&lt;b&gt;</code>",
        )
        self.assertEqual(
            md_to_tg_html("Check [Docs](https://example.com/a?b=1&c=2) now"),
            'Check <a href="https://example.com/a?b=1&amp;c=2">Docs</a> now',
        )

    def test_escaping_and_untouched_text(self) -> None:
        self.assertEqual(md_to_tg_html("1 < 2 & snake_case_name * 3"), "1 &lt; 2 &amp; snake_case_name * 3")
        self.assertEqual(md_to_tg_html("`**not bold**`"), "<code>**not bold**</code>")

    def test_blocks(self) -> None:
        self.assertEqual(
            md_to_tg_html("## Heading\n- one\n* two\n> quote 1\n> quote 2\nend"),
            "<b>Heading</b>\n• one\n• two\n<blockquote>quote 1\nquote 2</blockquote>\nend",
        )
        self.assertEqual(
            md_to_tg_html("```python\nif a < b and **x**:\n    pass\n```"),
            '<pre><code class="language-python">if a &lt; b and **x**:\n    pass</code></pre>',
        )
        self.assertEqual(md_to_tg_html("```\nraw\n```"), "<pre>raw</pre>")


if __name__ == "__main__":
    unittest.main()
