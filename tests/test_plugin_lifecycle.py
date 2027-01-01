"""插件请求生命周期离线测试；假 AstrBot 宿主，不连接 QQ 或设备。"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xtc_qq_bridge import version as bridge_version  # noqa: E402
from xtc_qq_bridge import command_defs  # noqa: E402


def load_plugin():
    """加载完整插件源码，仅替代未安装的 AstrBot 宿主 API。"""
    names = (
        "astrbot", "astrbot.api", "astrbot.api.event", "astrbot.core",
        "astrbot.core.message", "astrbot.core.message.message_event_result",
        "astrbot.core.star", "astrbot.core.star.filter", "astrbot.core.star.filter.command",
    )
    modules = {name: types.ModuleType(name) for name in names}

    class Star:
        def __init__(self, context):
            self.context = context

    class Chain:
        def message(self, text):
            return self

    modules["astrbot.api"].star = types.SimpleNamespace(Star=Star, Context=object)
    modules["astrbot.api.event"].AstrMessageEvent = object
    command_calls: list[tuple[tuple, dict]] = []

    def _record_command(*a, **k):
        command_calls.append((a, k))
        return lambda fn: fn

    modules["astrbot.api.event"].filter = types.SimpleNamespace(
        command=_record_command,
        event_message_type=lambda *a, **k: lambda fn: fn,
        EventMessageType=types.SimpleNamespace(ALL="all"),
    )
    modules["astrbot.core.message.message_event_result"].MessageChain = Chain
    modules["astrbot.core.star.filter.command"].GreedyStr = str
    spec = importlib.util.spec_from_file_location(
        "xtc_plugin_lifecycle_test", ROOT / "astrbot_plugin_xtc_bridge/main.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    module._TEST_FILTER_CALLS = command_calls
    return module


PLUGIN = load_plugin()


class PluginLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = PLUGIN.Main(types.SimpleNamespace())
        self.loop = asyncio.get_running_loop()
        self.plugin._loop = self.loop
        self.event = types.SimpleNamespace(
            get_sender_id=lambda: "10001", get_group_id=lambda: "")
        self.tasks = []
        self.loop_errors = []
        self.old_handler = self.loop.get_exception_handler()
        self.loop.set_exception_handler(lambda loop, context: self.loop_errors.append(context))

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for future in self.plugin._pending_replies.values():
            future.cancel()
        self.plugin._pending_replies.clear()
        # 清理旧实现未追踪的测试协程，避免一个用例污染后续用例。
        remaining = [task for task in asyncio.all_tasks()
                     if task is not asyncio.current_task()]
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)
        self.loop.set_exception_handler(self.old_handler)

    async def waiting_request(self):
        started = asyncio.Event()
        request = {}

        async def forward(payload):
            request.update(payload)
            started.set()
            return "OK"

        self.plugin._forward_to_python = forward
        task = self.spawn(self.plugin._post_and_wait(self.event, action="init"))
        await started.wait()
        await asyncio.sleep(0)
        return task, request["request_id"]

    async def test_result_before_post_returns_is_preserved(self):
        async def forward(payload):
            self.plugin._resolve_request(payload["request_id"], "completed")
            await asyncio.sleep(0)
            return "OK"

        self.plugin._forward_to_python = forward
        result = await self.plugin._post_and_wait(self.event, action="auto_login", timeout=0.01)
        self.assertEqual("completed", result)
        self.assertEqual({}, self.plugin._pending_replies)

    async def test_ordinary_result_from_http_thread(self):
        task, request_id = await self.waiting_request()
        await asyncio.to_thread(self.plugin._resolve_request, request_id, "completed")
        self.assertEqual("completed", await asyncio.wait_for(task, 0.2))
        self.assertEqual({}, self.plugin._pending_replies)
        self.assertEqual([], self.loop_errors)

    async def test_duplicate_results_complete_once_without_loop_error(self):
        task, request_id = await self.waiting_request()
        self.plugin._resolve_request(request_id, "first")
        self.plugin._resolve_request(request_id, "duplicate")
        self.assertEqual("first", await asyncio.wait_for(task, 0.2))
        await asyncio.sleep(0)
        self.assertEqual([], self.loop_errors)

    async def test_cancel_between_callback_schedule_and_execution(self):
        future = self.loop.create_future()
        self.plugin._pending_replies["late"] = future
        self.plugin._resolve_request("late", "completed")
        future.cancel()
        await asyncio.sleep(0)
        self.assertEqual([], self.loop_errors)

    async def test_rejections_and_transport_errors_cleanup(self):
        for response, expected in (("IGNORED", "未受理"), ("ERROR: offline", "未连接")):
            with self.subTest(response=response):
                self.plugin._forward_to_python = AsyncMock(return_value=response)
                result = await self.plugin._post_and_wait(self.event)
                self.assertIn(expected, result)
                self.assertEqual({}, self.plugin._pending_replies)

    async def test_empty_ack_is_rejected_without_waiting_for_result(self):
        self.plugin._forward_to_python = AsyncMock(return_value="")
        result = await self.plugin._post_and_wait(self.event, timeout=0.001)
        self.assertIsNotNone(result)
        self.assertIn("未受理", result)
        self.assertEqual({}, self.plugin._pending_replies)

    async def test_unexpected_post_exception_cleanup(self):
        self.plugin._forward_to_python = AsyncMock(side_effect=OSError("offline"))
        with self.assertRaises(OSError):
            await self.plugin._post_and_wait(self.event)
        self.assertEqual({}, self.plugin._pending_replies)

    async def test_timeout_and_late_result_cleanup(self):
        payloads = []

        async def forward(payload):
            payloads.append(payload)
            return "OK"

        self.plugin._forward_to_python = forward
        self.assertIsNone(await self.plugin._post_and_wait(self.event, timeout=0.001))
        self.plugin._resolve_request(payloads[0]["request_id"], "too late")
        await asyncio.sleep(0)
        self.assertEqual({}, self.plugin._pending_replies)
        self.assertEqual([], self.loop_errors)

    async def test_cancellation_while_waiting_cleanup(self):
        task, _ = await self.waiting_request()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual({}, self.plugin._pending_replies)

    async def test_cancellation_during_post_cleanup(self):
        started = asyncio.Event()

        async def forward(payload):
            started.set()
            await asyncio.Event().wait()

        self.plugin._forward_to_python = forward
        task = self.spawn(self.plugin._post_and_wait(self.event))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual({}, self.plugin._pending_replies)

    async def test_termination_releases_result_waiter(self):
        task, _ = await self.waiting_request()
        await self.plugin.terminate()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        self.assertEqual({}, self.plugin._pending_replies)

    async def test_termination_cancels_inflight_post(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def forward(payload):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.plugin._forward_to_python = forward
        task = self.spawn(self.plugin._post_and_wait(self.event))
        await started.wait()
        await self.plugin.terminate()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        self.assertTrue(cancelled.is_set())
        self.assertEqual({}, self.plugin._pending_replies)

    async def test_termination_keeps_event_loop_responsive(self):
        gate = threading.Event()
        server = types.SimpleNamespace(
            shutdown=lambda: gate.wait(0.2), server_close=lambda: None)
        self.plugin._httpd = server

        async def release():
            await asyncio.sleep(0.005)
            gate.set()

        release_task = self.spawn(release())
        await self.plugin.terminate()
        self.assertTrue(gate.is_set(), "shutdown blocked the AstrBot event loop")
        await release_task
        self.assertIsNone(self.plugin._httpd)

    async def test_query_timeout_cancels_underlying_work(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def query():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        result = await asyncio.to_thread(self.plugin._run_qq_query, query, 0.01)
        self.assertFalse(result["ok"])
        # 超时那一刻协程可能还没被事件循环调度（取决于循环忙闲）：
        # 既没开始执行、也就谈不上“继续运行”，同样满足要求。
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        if started.is_set():
            for _ in range(100):
                if cancelled.is_set():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(cancelled.is_set(), "timed-out QQ query kept running")

    async def test_termination_cancels_outbound_send(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def send(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.plugin._do_send = send
        future = self.plugin._on_forward_request("private", "10001", "hello")
        await started.wait()
        await self.plugin.terminate()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertTrue(future.cancelled())
        self.assertTrue(cancelled.is_set())

    async def test_stopped_plugin_rejects_forward_instead_of_queueing(self):
        await self.plugin.terminate()
        future = self.plugin._on_forward_request("private", "10001", "hello")
        self.assertIsNotNone(future)
        self.assertTrue(future.done())
        with self.assertRaises(RuntimeError):
            future.result()
        self.assertEqual([], self.plugin._pending)

    async def test_stopped_plugin_rejects_new_command(self):
        await self.plugin.terminate()
        self.plugin._forward_to_python = AsyncMock(return_value="OK")
        result = await self.plugin._post_and_wait(self.event, timeout=0.001)
        self.assertIn("停止", result)
        self.plugin._forward_to_python.assert_not_awaited()

    async def test_preinitialize_queue_keeps_payload_and_flushes(self):
        self.plugin._loop = None
        self.assertIsNone(self.plugin._on_forward_request("group", "20001", "caption", "image"))
        self.plugin._start_http = lambda: None
        self.plugin._do_send = AsyncMock(return_value=(True, ""))
        await self.plugin.initialize()
        for _ in range(4):
            await asyncio.sleep(0)
        self.plugin._do_send.assert_awaited_once_with("group", "20001", "caption", "image")
        self.assertEqual([], self.plugin._pending)

    async def test_unknown_request_is_ignored(self):
        self.plugin._resolve_request("unknown", "completed")
        await asyncio.sleep(0)
        self.assertEqual([], self.loop_errors)
        self.assertEqual({}, self.plugin._pending_replies)

    async def test_http_result_roundtrip_before_post_returns(self):
        self.plugin.config = {"http_port": 0, "token": "offline-test-token"}
        await self.plugin.initialize()
        port = self.plugin._httpd.server_address[1]

        async def forward(payload):
            response = await asyncio.to_thread(
                self.plugin._http_post, f"http://127.0.0.1:{port}/api/result",
                {"request_id": payload["request_id"], "message": "http-completed"},
                "offline-test-token")
            self.assertTrue(json.loads(response)["ok"])
            return "OK"

        self.plugin._forward_to_python = forward
        try:
            result = await self.plugin._post_and_wait(self.event, timeout=0.05)
            self.assertEqual("http-completed", result)
            self.assertEqual([], self.loop_errors)
        finally:
            await self.plugin.terminate()

    async def test_initialize_failure_leaves_plugin_stopped(self):
        def fail():
            raise OSError("address already in use")

        self.plugin._start_http = fail
        with self.assertRaises(OSError):
            await self.plugin.initialize()
        self.assertIsNone(self.plugin._loop)
        self.assertTrue(self.plugin._stopping)

    async def test_stop_clears_preinitialize_queue(self):
        self.plugin._loop = None
        self.plugin._on_forward_request("private", "10001", "pending")
        await self.plugin.terminate()
        self.assertEqual([], self.plugin._pending)

    async def test_completed_http_tasks_leave_tracking_set(self):
        self.plugin._do_send = AsyncMock(return_value=(True, ""))
        future = self.plugin._on_forward_request("private", "10001", "hello")
        self.assertEqual((True, ""), await asyncio.wrap_future(future))
        self.assertEqual(set(), self.plugin._http_futures)

    async def test_concurrent_early_duplicate_results_do_not_cross_requests(self):
        async def forward(payload):
            self.plugin._resolve_request(payload["request_id"], payload["message"])
            self.plugin._resolve_request(payload["request_id"], "duplicate")
            await asyncio.sleep(0)
            return "OK"

        self.plugin._forward_to_python = forward
        expected = [f"result-{i}" for i in range(100)]
        results = await asyncio.gather(*(
            self.plugin._post_and_wait(self.event, message=text, timeout=2)
            for text in expected))
        self.assertEqual(expected, results)
        self.assertEqual({}, self.plugin._pending_replies)
        self.assertEqual({}, self.plugin._pending_posts)
        self.assertEqual([], self.loop_errors)

    async def test_plugin_can_restart_listener_after_termination(self):
        self.plugin.config = {"http_port": 0}
        for _ in range(3):
            await self.plugin.initialize()
            self.assertFalse(self.plugin._stopping)
            self.assertIs(self.loop, self.plugin._loop)
            await self.plugin.terminate()
            self.assertIsNone(self.plugin._httpd)
            self.assertIsNone(self.plugin._loop)
            self.assertEqual(set(), self.plugin._http_futures)


    async def test_qq_query_timeout_reports_timeout_not_error(self) -> None:
        """查询超时要回“QQ 查询超时”，而不是被当成异常（3.10 上两类超时不同源）。"""
        res = await asyncio.to_thread(
            self.plugin._run_qq_query, lambda: asyncio.sleep(2), 0.05)
        self.assertFalse(res.get("ok"))
        self.assertIn("超时", str(res.get("error")), res)
        self.assertNotIn("异常", str(res.get("error")), res)

    async def test_about_command_replies_with_short_block(self):
        results = []
        self.event.session = types.SimpleNamespace(
            platform_id="napcat", session_id="10001", session_name="测试")
        self.event.plain_result = lambda text: text
        self.event.set_result = lambda result: results.append(result)
        self.plugin.config = {}
        await self.plugin.on_xtc_command(self.event, "关于")
        self.assertEqual([PLUGIN._about_text()], results)


class AboutTests(unittest.TestCase):
    """QQ 侧「关于」：文案与主程序一致（插件独立安装、无法 import 主程序包，内容靠本用例守卫）。"""

    def test_about_text_matches_bridge(self):
        self.assertEqual(bridge_version.about_text(), PLUGIN._about_text())

    def test_about_text_is_short_and_complete(self):
        text = PLUGIN._about_text()
        lines = [ln for ln in text.splitlines() if ln.strip()]
        self.assertLessEqual(len(lines), 6, text)
        self.assertLessEqual(len(text), 240, text)
        self.assertEqual(f"XTC-QQ-Bridge {bridge_version.__version__}", lines[0])
        self.assertNotIn("v" + bridge_version.__version__, text)
        self.assertIn(bridge_version.AUTHOR, text)
        self.assertIn("贡献者：", text)
        for name in bridge_version.CONTRIBUTORS:
            self.assertIn(name, text)
        self.assertIn(bridge_version.REPO_URL, text)
        self.assertIn(bridge_version.LICENSE_NAME, text)
        self.assertIn("版权：Copyright 2026 Dinganzhi", text)
        self.assertNotIn("©", text)
        self.assertNotIn("@", text)

    def test_about_contributors_match_contributors_md(self):
        """关于里的贡献者名单必须与 CONTRIBUTORS.md 的 All Contributors 同步。"""
        md = (ROOT / "CONTRIBUTORS.md").read_text(encoding="utf-8")
        section = md.split("## All Contributors", 1)[1].split("\n## ", 1)[0]
        handles = re.findall(r"\[@([A-Za-z0-9_.-]+)\]", section)
        self.assertEqual(list(bridge_version.CONTRIBUTORS), handles)

    def test_about_listed_in_usage_and_command_detection(self):
        self.assertIn("关于", PLUGIN._USAGE)
        # 命令模式关闭时，「关于」不能被当成普通消息转发到手表
        self.assertTrue(PLUGIN.Main._looks_like_cmd("/小天才 关于"))
        self.assertTrue(PLUGIN.Main._looks_like_cmd("小天才 版本"))
        self.assertTrue(PLUGIN.Main._looks_like_cmd("/小天才 about"))

    def test_xtc_prefix_and_bilingual_aliases(self):
        """`/xtc` 与 `/小天才` 等价，子命令中英文均可；命令表来自共享 JSON。"""
        self.assertEqual(PLUGIN._QQ_PREFIXES, command_defs.prefixes())
        self.assertIn("xtc", PLUGIN._QQ_ALIASES)
        # 同一份 commands.json：插件解析出的子命令别名与桥接侧完全一致
        for alias, canonical in PLUGIN._SUBCOMMAND_ALIASES.items():
            self.assertEqual(command_defs.canonical_subcommand(alias), canonical, alias)
        for text in ("/xtc 关于", "/xtc about", "xtc 发送 你好", "/小天才 send 你好",
                     "/xtc 帮助", "/小天才登录"):
            self.assertTrue(PLUGIN.Main._looks_like_cmd(text), text)
        self.assertFalse(PLUGIN.Main._looks_like_cmd("/xtc 不存在的命令"))
        self.assertIn("/xtc", PLUGIN._USAGE)
        self.assertIn("发送/send", PLUGIN._USAGE)
        self.assertIn("关于/about/版本/version", PLUGIN._USAGE)

    def test_command_registration_has_xtc_alias(self):
        """AstrBot 侧命令注册：主命令 `小天才` 带 `xtc` 别名，旧登录命令名来自共享表。"""
        calls = PLUGIN._TEST_FILTER_CALLS
        found = [k.get("alias") for a, k in calls
                 if a and a[0] == "小天才"]
        self.assertTrue(found, calls)
        self.assertEqual(set(found[0] or ()), {"xtc"})
        names = [a[0] for a, _k in calls if a]
        self.assertIn("小天才登录", names)


class _FakeEvent:
    """插件测试用事件：模拟 AstrBot 唤醒/命令参数与结果收集。"""

    def __init__(self, text: str, *, sender: str = "10001", group: str = "",
                 woken: bool = True, chain=None):
        self.message_str = text
        self.message_obj = types.SimpleNamespace(message=list(chain or []), message_str=text)
        self.is_at_or_wake_command = woken
        self.session = types.SimpleNamespace(platform_id="napcat", session_id=sender)
        self._sender = sender
        self._group = group
        self.results: list[str] = []
        self._has_send_oper = False

    def get_sender_id(self):
        return self._sender

    def get_sender_name(self):
        return "测试用户"

    def get_group_id(self):
        return self._group

    def get_self_id(self):
        return "99999"

    def plain_result(self, text):
        return text

    def set_result(self, result):
        self.results.append(result)


class CommandShortcutTests(unittest.IsolatedAsyncioTestCase):
    """AstrBot 端 `command_shortcuts`：把 QQ 命令映射到简写（如 xs -> send）。"""

    def _make_plugin(self, config):
        return PLUGIN.Main(types.SimpleNamespace(), config=config)

    async def test_english_aliases_dispatch_same_command(self):
        plugin = self._make_plugin({})
        for raw in ("关于", "about", "版本", "version"):
            with self.subTest(raw=raw):
                ev = _FakeEvent(f"/xtc {raw}")
                await plugin.on_xtc_command(ev, raw)
                self.assertEqual(ev.results, [PLUGIN._about_text()])
        ev = _FakeEvent("/xtc help")
        await plugin.on_xtc_command(ev, "help")
        self.assertEqual(ev.results, [PLUGIN._USAGE])
        ev = _FakeEvent("/xtc 帮助")
        await plugin.on_xtc_command(ev, "帮助")
        self.assertEqual(ev.results, [PLUGIN._USAGE])

    async def test_shortcut_targets_send_in_both_prefix_forms(self):
        for target in ("send", "发送", "xtc send", "小天才 发送"):
            with self.subTest(target=target):
                plugin = self._make_plugin({"command_shortcuts": [f"xs={target}"]})
                seen = []

                async def fake_send(event, content="", images=None, segments=None):
                    seen.append(segments[0]["text"] if segments else content)

                plugin._send_flow = fake_send
                ev = _FakeEvent("xs 你好")
                await plugin.on_all_message(ev)
                self.assertEqual(seen, ["你好"])
                self.assertTrue(ev._has_send_oper)

    async def test_shortcut_about_and_command_mode_off_not_forwarded(self):
        plugin = self._make_plugin({
            "command_shortcuts": ["xq=小天才 关于"],
            "command_mode": False,
        })
        forwarded = []

        async def fake_forward(payload):
            forwarded.append(payload)
            return "OK"

        plugin._forward_to_python = fake_forward
        ev = _FakeEvent("xq")
        await plugin.on_all_message(ev)
        self.assertEqual(ev.results, [PLUGIN._about_text()])
        self.assertEqual(forwarded, [])

    async def test_shortcut_respects_plugin_whitelist(self):
        plugin = self._make_plugin({
            "command_shortcuts": ["xs=send"],
            "allow_senders": ["20002"],
        })
        seen = []

        async def fake_send(event, content="", images=None, segments=None):
            seen.append(segments[0]["text"] if segments else content)

        plugin._send_flow = fake_send
        ev = _FakeEvent("xs 你好", sender="10001")
        await plugin.on_all_message(ev)
        self.assertEqual(seen, [])
        self.assertTrue(ev.results and "无权限" in ev.results[0])

    async def test_shortcut_requires_wake_in_group(self):
        plugin = self._make_plugin({
            "command_shortcuts": ["xs=send"],
            "command_mode": False,
        })
        forwarded = []

        async def fake_forward(payload):
            forwarded.append(payload)
            return "OK"

        plugin._forward_to_python = fake_forward
        ev = _FakeEvent("xs 你好", group="123456", woken=False)
        await plugin.on_all_message(ev)
        # 未唤醒的群消息不应被当作命令；按普通消息转发（不会被简写吞掉）
        self.assertEqual(len(forwarded), 1)
        self.assertIn("xs 你好", forwarded[0].get("message", ""))

    def test_plugin_metadata_version_matches_bridge(self):
        meta = (ROOT / "astrbot_plugin_xtc_bridge/metadata.yaml").read_text(encoding="utf-8")
        self.assertIn(f"version: {bridge_version.__version__}", meta)
        self.assertIn(f"author: {bridge_version.AUTHOR}", meta)


class ForwardHandlerTests(unittest.TestCase):
    def test_forward_timeout_cancels_queued_send(self):
        class Future:
            cancelled = False

            def result(self, timeout):
                raise TimeoutError

            def cancel(self):
                self.cancelled = True

        future = Future()
        handler = PLUGIN._HttpHandler.__new__(PLUGIN._HttpHandler)
        handler.path = "/api/forward"
        handler.plugin = types.SimpleNamespace(_on_forward_request=lambda *a: future)
        handler._auth = lambda: True
        handler._read_json = lambda: {"target_id": "10001", "message": "hello"}
        replies = []
        handler._json = lambda body, code=200: replies.append(body)
        handler.do_POST()
        self.assertFalse(replies[0]["ok"])
        self.assertTrue(future.cancelled, "send continued after its HTTP caller timed out")


class SendOrderPendingVideoTests(unittest.IsolatedAsyncioTestCase):
    """QQ→小天才：图文顺序、分组标记前置、无参数等待下一条、视频拦截。"""

    def _make_plugin(self, config=None):
        return PLUGIN.Main(types.SimpleNamespace(), config=config or {})

    @staticmethod
    def _image(url="", b64=None):
        d = {"type": "image", "url": url}
        if b64:
            d["image_b64"] = b64
        return d

    async def test_mixed_command_passes_segments_in_order(self):
        plugin = self._make_plugin()
        seen = []

        async def fake_send(event, content="", images=None, segments=None):
            seen.append(segments)

        plugin._send_flow = fake_send
        ev = _FakeEvent("/小天才 发送 看这个", chain=[
            {"type": "plain", "text": "/小天才 发送 看这个"},
            self._image("https://qq.com/a.jpg"),
            {"type": "plain", "text": "后面还有字"},
        ])
        await plugin.on_xtc_command(ev, "发送 看这个")
        self.assertEqual(seen, [[
            {"type": "text", "text": "看这个"},
            {"type": "image", "url": "https://qq.com/a.jpg"},
            {"type": "text", "text": "后面还有字"},
        ]])
        self.assertEqual(ev.results, [])

    async def test_no_args_prompts_then_captures_next_message(self):
        plugin = self._make_plugin()
        posted = []

        async def fake_post(event, message="", action="", timeout=90, extra=None):
            posted.append({"message": message, "extra": extra or {}})
            return "发送成功：测试"

        plugin._post_and_wait = fake_post
        ev = _FakeEvent("/小天才 发送", chain=[{"type": "plain", "text": "/小天才 发送"}])
        await plugin.on_xtc_command(ev, "发送")
        self.assertEqual(len(posted), 0)
        self.assertTrue(ev.results and "请" in ev.results[0] and "内容" in ev.results[0])
        # 同用户下一条消息：文字 + 图 + 文字，应按原顺序、带发送头
        ev2 = _FakeEvent("你好", chain=[
            {"type": "plain", "text": "你好"},
            self._image("https://qq.com/b.png"),
            {"type": "plain", "text": "图后"},
        ])
        await plugin.on_all_message(ev2)
        self.assertEqual(len(posted), 1)
        segs = posted[0]["extra"]["segments"]
        self.assertEqual([x["type"] for x in segs], ["text", "image", "text"])
        self.assertIn("你好", segs[0]["text"])
        self.assertTrue(segs[0]["text"].startswith("["))
        self.assertEqual(segs[1]["url"], "https://qq.com/b.png")
        self.assertEqual(segs[2]["text"], "图后")
        self.assertEqual(ev2.results, ["发送成功：测试"])
        self.assertTrue(ev2._has_send_oper)
        # 等待状态已消费：再发一条普通消息不会再次被当内容发送
        ev3 = _FakeEvent("下一条", chain=[{"type": "plain", "text": "下一条"}])
        await plugin.on_all_message(ev3)
        self.assertEqual(len(posted), 1)

    async def test_pending_expires(self):
        plugin = self._make_plugin()
        plugin._send_flow = AsyncMock()
        ev = _FakeEvent("/小天才 发送")
        await plugin.on_xtc_command(ev, "发送")
        plugin._pending_sends[plugin._send_pending_key(ev)] = time.time() - 9999
        ev2 = _FakeEvent("过期后的普通消息")
        await plugin.on_all_message(ev2)
        plugin._send_flow.assert_not_awaited()

    async def test_pending_message_is_not_captured_when_other_sender(self):
        plugin = self._make_plugin({"allow_senders": ["10001", "20002"]})
        plugin._send_flow = AsyncMock()
        ev = _FakeEvent("/小天才 发送", sender="10001")
        await plugin.on_xtc_command(ev, "发送")
        ev2 = _FakeEvent("别人的消息", sender="20002")
        await plugin.on_all_message(ev2)
        plugin._send_flow.assert_not_awaited()

    async def test_video_blocks_whole_message(self):
        plugin = self._make_plugin({"command_mode": False})
        plugin._send_flow = AsyncMock()
        forwarded = []

        async def fake_forward(payload):
            forwarded.append(payload)
            return "OK"

        plugin._forward_to_python = fake_forward
        # 命令带视频：整条不发送并提示
        ev = _FakeEvent("/小天才 发送 看视频", chain=[
            {"type": "plain", "text": "/小天才 发送 看视频"},
            {"type": "video", "url": "https://qq.com/v.mp4"},
        ])
        await plugin.on_xtc_command(ev, "发送 看视频")
        self.assertEqual(forwarded, [])
        plugin._send_flow.assert_not_awaited()
        self.assertTrue(ev.results and "视频" in ev.results[0])
        # 全量转发里带视频：也不发，并提示
        ev2 = _FakeEvent("看视频", chain=[
            {"type": "plain", "text": "看视频"},
            {"type": "video"},
        ])
        await plugin.on_all_message(ev2)
        self.assertEqual(forwarded, [])
        self.assertTrue(ev2.results and "视频" in ev2.results[0])

    async def test_gif_image_is_marked_as_gif(self):
        plugin = self._make_plugin({"command_mode": False})
        posted = []

        async def fake_forward(payload):
            posted.append(payload)
            return "OK"

        plugin._forward_to_python = fake_forward
        ev = _FakeEvent("", chain=[self._image("https://qq.com/x.gif")])
        await plugin.on_all_message(ev)
        self.assertEqual(len(posted), 1)
        segs = posted[0]["segments"]
        self.assertEqual(segs[0]["kind"], "gif")
        self.assertEqual(segs[0]["ext"], "gif")

    async def test_command_image_only_sends_without_pending(self):
        plugin = self._make_plugin()
        seen = []

        async def fake_send(event, content="", images=None, segments=None):
            seen.append(segments)

        plugin._send_flow = fake_send
        ev = _FakeEvent("/小天才 发送", chain=[
            {"type": "plain", "text": "/小天才 发送"},
            self._image("https://qq.com/only.jpg"),
        ])
        await plugin.on_xtc_command(ev, "发送")
        self.assertEqual(seen, [[{"type": "image", "url": "https://qq.com/only.jpg"}]])

    async def test_leading_at_bot_is_not_part_of_content(self):
        plugin = self._make_plugin()
        seen = []

        async def fake_send(event, content="", images=None, segments=None):
            seen.append(segments)

        plugin._send_flow = fake_send
        ev = _FakeEvent("/小天才 发送 你好", chain=[
            {"type": "at", "data": {"qq": "99999", "name": "机器人"}},
            {"type": "plain", "text": "/小天才 发送 你好"},
        ])
        await plugin.on_xtc_command(ev, "发送 你好")
        self.assertEqual(seen, [[{"type": "text", "text": "你好"}]])

    async def test_shortcut_without_args_enters_pending(self):
        plugin = self._make_plugin({"command_shortcuts": ["xs=send"]})
        ev = _FakeEvent("/xs")
        await plugin.on_all_message(ev)
        self.assertTrue(ev.results and "请" in ev.results[0] and "内容" in ev.results[0])
        self.assertTrue(plugin._pending_send_active(ev))


if __name__ == "__main__":
    unittest.main()

