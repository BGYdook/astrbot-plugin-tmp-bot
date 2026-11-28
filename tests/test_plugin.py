"""Regression checks for the split plugin, without external APIs or chat adapters."""

import asyncio
import importlib
import json
import sys
import tempfile
import time
import unittest
from enum import Enum
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "_tmp_bot_under_test"
package = ModuleType(PACKAGE_NAME)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE_NAME] = package
runtime_root = tempfile.TemporaryDirectory(prefix="tmp-bot-test-runtime-")
unittest.addModuleCleanup(runtime_root.cleanup)
with patch.dict("os.environ", {"ASTRBOT_ROOT": runtime_root.name}):
    plugin_module = importlib.import_module(f"{PACKAGE_NAME}.main")
    compat = importlib.import_module(f"{PACKAGE_NAME}.features.astrbot_compat")
    shared = importlib.import_module(f"{PACKAGE_NAME}.features.shared")

is_safe_http_url = shared.is_safe_http_url
read_json = shared.read_json


class FakeEvent:
    def __init__(self, text, segments=()):
        self.message_str = text
        self.message_obj = SimpleNamespace(message=segments)

    def get_self_id(self):
        return "bot"

    def get_sender_id(self):
        return "sender"

    def plain_result(self, text):
        return text


async def collect(results):
    return [result async for result in results]


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        data_dir = tempfile.TemporaryDirectory()
        self.addCleanup(data_dir.cleanup)
        data_path_patch = patch.object(compat.StarTools, "get_data_dir", return_value=data_dir.name)
        data_path_patch.start()
        self.addCleanup(data_path_patch.stop)
        self.plugin = plugin_module.TmpBotPlugin(
            SimpleNamespace(), {"tmp_update_check_enable": False}
        )

    async def test_decorated_and_general_routes_reply_once_in_either_order(self):
        for first, second in (
            (self.plugin.cmd_tmp_help, self.plugin._on_any_message_dispatch),
            (self.plugin._on_any_message_dispatch, self.plugin.cmd_tmp_help),
        ):
            event = FakeEvent("／ 菜单")
            self.assertIn("TMP查询姬指令菜单", (await collect(first(event)))[0])
            self.assertEqual(await collect(second(event)), [])

    async def test_routing_supports_mentions_without_matching_regular_chat(self):
        mention = {"type": "at", "data": {"qq": "recipient"}}
        event = FakeEvent("查询 @recipient", [mention])
        self.assertEqual(self.plugin._match_command(event.message_str, event), "tmpquery")
        event = FakeEvent("定位服务有没有问题 @recipient", [mention])
        self.assertEqual(await collect(self.plugin._on_any_message_dispatch(event)), [])

    async def test_enum_mentions_query_target_binding_with_adjacent_numeric_display(self):
        class ComponentType(Enum):
            At = 'at'
            Plain = 'plain'

        self.plugin._bind_tmp_id('123456', '42', 'Target')
        self.plugin._bind_tmp_id('sender', '99', 'Sender')
        for command in ('查询', '查', '定位', '查违规', '历史车队'):
            for segments in (
                [SimpleNamespace(type=ComponentType.Plain, text=command),
                 SimpleNamespace(type=ComponentType.At, qq=123456)],
                [{'type': 'at', 'data': {'qq': 'bot'}},
                 {'type': 'text', 'data': {'text': '/' + command}},
                 {'type': 'at', 'data': {'qq': '123456'}}],
            ):
                with self.subTest(command=command, segments=segments):
                    event = FakeEvent(command + '123456', segments)
                    self.assertEqual(shared.command_text(event), command)
                    self.assertEqual(self.plugin._mentioned_user_id(event), '123456')
                    self.assertIsNotNone(self.plugin._match_command(shared.command_text(event), event))
                    self.assertEqual(await self.plugin._resolve_tmp_id_for_user_command(event, command), ('42', None))

        event = FakeEvent('查询123456', [
            SimpleNamespace(type=ComponentType.Plain, text='查询'),
            SimpleNamespace(type=ComponentType.At, qq=123456),
        ])
        with patch.object(self.plugin, '_get_player_info', AsyncMock(side_effect=shared.PlayerNotFoundException('missing'))) as fetch:
            await collect(self.plugin._on_any_message_dispatch(event))
            fetch.assert_awaited_once_with('42')

    async def test_all_mention_commands_reach_api_with_target_binding(self):
        class ComponentType(Enum):
            At = 'at'
            Plain = 'plain'

        self.plugin._bind_tmp_id('123456', '42', 'Target')
        self.plugin._bind_tmp_id('sender', '99', 'Sender')
        for command in ('查询', '查', '定位', '查违规', '历史车队', '足迹', '足迹 s1', '足迹s2'):
            for target in ('123456', 'unbound'):
                with self.subTest(command=command, target=target):
                    event = FakeEvent(command + '123456', [
                        SimpleNamespace(type=ComponentType.At, qq='bot'),
                        SimpleNamespace(type=ComponentType.Plain, text=command),
                        # Some adapters expose display text on the At component.
                        SimpleNamespace(type=ComponentType.At, qq=target, text='123456'),
                    ])
                    with (
                        patch.object(self.plugin, '_get_player_info', AsyncMock(side_effect=shared.PlayerNotFoundException('missing'))) as fetch,
                        patch.object(self.plugin, '_get_player_bans', AsyncMock(return_value=[])),
                        patch.object(self.plugin, '_get_player_stats', AsyncMock(return_value={})),
                        patch.object(self.plugin, '_get_online_status', AsyncMock(return_value={})),
                    ):
                        replies = await collect(self.plugin._on_any_message_dispatch(event))
                        self.assertTrue(replies)
                        if target == '123456':
                            fetch.assert_awaited_once_with('42')
                        else:
                            fetch.assert_not_awaited()

    async def test_location_cache_waits_for_first_refresh(self):
        requested = asyncio.Event()
        ready = asyncio.Event()
        player = {"MpId": 42}

        async def read_snapshot():
            requested.set()
            await ready.wait()
            return {"players": [player]}

        response = SimpleNamespace(status=200, json=read_snapshot)
        session = MagicMock()
        session.get.return_value.__aenter__.return_value = response
        self.plugin.session = session

        first = asyncio.create_task(self.plugin._fetch_fullmap())
        await asyncio.wait_for(requested.wait(), timeout=1)
        second = asyncio.create_task(self.plugin._fetch_fullmap())
        await asyncio.sleep(0)
        try:
            self.assertFalse(second.done())
        finally:
            ready.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=1)

        session.get.assert_called_once()
        self.assertEqual(self.plugin._get_fullmap_player("42"), player)
        self.plugin._fullmap_cache_ts = time.monotonic() - 301
        self.assertIsNone(self.plugin._get_fullmap_player("42"))

    async def test_lifecycle_reuses_session_and_closes_it(self):
        await self.plugin.initialize()
        session = self.plugin.session
        try:
            await self.plugin.initialize()
            self.assertIs(self.plugin.session, session)
        finally:
            await self.plugin.terminate()
        self.assertTrue(session.closed)
        self.assertIsNone(self.plugin.session)

    def prepare_update_notifications(self, groups, send_message=None):
        self.plugin.config['tmp_update_send_delay_seconds'] = 0
        self.plugin.context.send_message = send_message or AsyncMock(return_value=True)
        self.plugin.context.platform_manager = SimpleNamespace(get_insts=lambda: [
            SimpleNamespace(meta=lambda: SimpleNamespace(id='qq', name='qq_official')),
            SimpleNamespace(meta=lambda: SimpleNamespace(id='other', name='qq_official')),
        ])
        self.plugin._tmp_update_groups = groups
        self.plugin._tmp_update_state['last_snapshot'] = {
            'name': 'old', 'ets2': '1.61', 'ats': '1.61',
        }
        version_patch = patch.object(self.plugin, '_fetch_tmp_plugin_version', AsyncMock(return_value={
            'name': '0.7.13.1', 'ets2': '1.62.3.3s', 'ats': '1.62.2.2s',
            'official': {'ets2': '1.62.3.3s'},
        }))
        version_patch.start()
        self.addCleanup(version_patch.stop)
        # Standalone compatibility stubs do not construct AstrBot message chains.
        message_patch = patch(f'{PACKAGE_NAME}.features.updates.MessageEventResult')
        message_patch.start()
        self.addCleanup(message_patch.stop)

    async def test_update_notifies_each_group_once_despite_member_sessions(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:user1_group': {'group_id': 'group'},
            'qq:GroupMessage:user2_group': {'group_id': 'group'},
            'qq:GroupMessage:group': {'group_id': 'group'},
            'qq:GroupMessage:another': {'group_id': 'another'},
            'other:GroupMessage:group': {'group_id': 'group'},
        })
        await self.plugin._check_tmp_plugin_update()
        await self.plugin._check_tmp_plugin_update()
        self.assertEqual(self.plugin.context.send_message.await_count, 3)
        self.assertNotIn('pending', self.plugin._tmp_update_state)

    async def test_update_retries_only_rate_limited_groups(self):
        rate_limit = RuntimeError('rate limited')
        rate_limit.status_code = 429
        self.prepare_update_notifications({
            'qq:GroupMessage:sent': {'group_id': 'sent'},
            'qq:GroupMessage:permission': {'group_id': 'permission'},
            'qq:GroupMessage:timeout': {'group_id': 'timeout'},
            'qq:GroupMessage:missing': {'group_id': 'missing'},
            'qq:GroupMessage:user1_limited': {'group_id': 'limited'},
        }, AsyncMock(side_effect=[True, PermissionError('denied'), TimeoutError(), False, rate_limit]))
        await self.plugin._check_tmp_plugin_update()
        self.assertEqual(self.plugin.context.send_message.await_count, 5)
        self.plugin._tmp_update_groups['qq:GroupMessage:user2_limited'] = {'group_id': 'limited'}
        del self.plugin._tmp_update_groups['qq:GroupMessage:user1_limited']
        self.plugin.context.send_message = AsyncMock(return_value=True)
        await self.plugin._check_tmp_plugin_update()
        await self.plugin._check_tmp_plugin_update()
        self.plugin.context.send_message.assert_awaited_once()
        self.assertEqual(self.plugin.context.send_message.await_args.args[0], 'qq:GroupMessage:user2_limited')

    async def test_update_reload_clears_legacy_retry_queue(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:user1_group': {'group_id': 'group'},
            'qq:GroupMessage:user2_group': {'group_id': 'group'},
            'qq:GroupMessage:failed': {'group_id': 'failed'},
        })
        snapshot = await self.plugin._fetch_tmp_plugin_version()
        self.plugin._tmp_update_state.update({
            'last_snapshot': snapshot,
            'pending': {'snapshot': snapshot, 'notified': ['qq:GroupMessage:user1_group'], 'attempts': 1},
        })
        self.plugin._save_tmp_update_state()
        self.plugin._load_tmp_update_state()
        await self.plugin._check_tmp_plugin_update()
        self.plugin.context.send_message.assert_not_awaited()
        state = json.loads(Path(self.plugin._tmp_update_state_file).read_text(encoding='utf-8'))
        self.assertNotIn('pending', state)
        self.assertEqual(state['last_snapshot'], snapshot)

    async def test_reimport_cancels_old_scheduled_checks_even_without_unload_hook(self):
        self.plugin.config['tmp_update_check_enable'] = True
        await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.terminate)
        previous = self.plugin._tmp_update_task
        previous_session = self.plugin.session
        self.assertIsNotNone(previous)

        # Simulate an old version that started the coroutine before the task registry existed.
        tasks, task_key = self.plugin._tmp_update_task_slot()
        tasks.pop(task_key)
        another_legacy_task = asyncio.create_task(self.plugin._tmp_update_loop())
        self.addAsyncCleanup(self.plugin._cancel_tmp_update_task, another_legacy_task)
        await asyncio.sleep(0)

        package_name = f'{PACKAGE_NAME}_reloaded'
        reloaded_package = ModuleType(package_name)
        reloaded_package.__path__ = [str(ROOT)]
        with patch.dict(sys.modules, {package_name: reloaded_package}):
            reloaded_main = importlib.import_module(f'{package_name}.main')
            self.assertIsNot(reloaded_main.TmpBotPlugin, type(self.plugin))
            new_plugin = reloaded_main.TmpBotPlugin(SimpleNamespace(), {'tmp_update_check_enable': True})
            new_plugin._tmp_update_state_file = self.plugin._tmp_update_state_file
            latest_plugin = reloaded_main.TmpBotPlugin(SimpleNamespace(), {'tmp_update_check_enable': True})
            latest_plugin._tmp_update_state_file = self.plugin._tmp_update_state_file
            self.addAsyncCleanup(new_plugin.terminate)
            self.addAsyncCleanup(latest_plugin.terminate)

            await new_plugin.initialize()
            self.assertTrue(previous.cancelled())
            self.assertTrue(another_legacy_task.cancelled())
            self.assertTrue(previous_session.closed)
            intermediate = new_plugin._tmp_update_task
            intermediate_session = new_plugin.session
            await latest_plugin.initialize()
            self.assertTrue(intermediate.cancelled())
            self.assertTrue(intermediate_session.closed)
            self.assertIs(tasks[task_key], latest_plugin._tmp_update_task)
            await self.plugin.terminate()
            self.assertFalse(latest_plugin._tmp_update_task.done())
            # AstrBot looks up terminate on the registered class during reload.
            current = latest_plugin._tmp_update_task
            await type(latest_plugin).__dict__['terminate'](latest_plugin)
            self.assertTrue(current.cancelled())
            self.assertNotIn(task_key, tasks)

    async def test_concurrent_update_checks_send_once(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def send_message(*args):
            entered.set()
            await release.wait()
            return True

        self.prepare_update_notifications({
            'qq:GroupMessage:group': {'group_id': 'group'},
        }, AsyncMock(side_effect=send_message))
        first = asyncio.create_task(self.plugin._check_tmp_plugin_update())
        await asyncio.wait_for(entered.wait(), timeout=1)
        second = asyncio.create_task(self.plugin._check_tmp_plugin_update())
        try:
            await asyncio.sleep(0)
            self.assertEqual(self.plugin.context.send_message.await_count, 1)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
        self.plugin.context.send_message.assert_awaited_once()

    async def test_update_excluded_session_excludes_all_aliases_of_group(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:user1_group': {'group_id': 'group'},
            'qq:GroupMessage:user2_group': {'group_id': 'group'},
        })
        self.plugin.config['tmp_update_exclude_groups'] = 'qq:GroupMessage:user2_group'
        await self.plugin._check_tmp_plugin_update()
        self.plugin.context.send_message.assert_not_awaited()

    async def test_update_include_list_sends_only_to_matching_groups(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:user1_allowed': {'group_id': 'allowed'},
            'qq:GroupMessage:blocked': {'group_id': 'blocked'},
            'other:GroupMessage:allowed': {'group_id': 'allowed'},
        })
        self.plugin.config['tmp_update_include_groups'] = 'allowed'
        await self.plugin._check_tmp_plugin_update()
        self.assertEqual(self.plugin.context.send_message.await_count, 2)
        self.assertEqual(
            {call.args[0] for call in self.plugin.context.send_message.await_args_list},
            {'qq:GroupMessage:user1_allowed', 'other:GroupMessage:allowed'},
        )

    async def test_update_include_list_supports_platform_and_wildcard_and_exclusions(self):
        groups = {
            'qq:GroupMessage:first': {'group_id': 'first'},
            'qq:GroupMessage:second': {'group_id': 'second'},
            'other:GroupMessage:first': {'group_id': 'first'},
        }
        for includes, excludes, expected in (
            ('qq:*', '', {'qq:GroupMessage:first', 'qq:GroupMessage:second'}),
            ('*', 'first', {'qq:GroupMessage:second'}),
            ('', '', set(groups)),
        ):
            with self.subTest(includes=includes, excludes=excludes):
                self.prepare_update_notifications(groups)
                self.plugin.config['tmp_update_include_groups'] = includes
                self.plugin.config['tmp_update_exclude_groups'] = excludes
                await self.plugin._check_tmp_plugin_update()
                self.assertEqual(
                    {call.args[0] for call in self.plugin.context.send_message.await_args_list},
                    expected,
                )

    async def test_update_baseline_is_silent_and_later_update_notifies_again(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:group': {'group_id': 'group'},
        })
        self.plugin._tmp_update_state = {}
        await self.plugin._check_tmp_plugin_update()
        self.plugin.context.send_message.assert_not_awaited()
        self.plugin._fetch_tmp_plugin_version.return_value = {
            'name': '0.7.13.2', 'ets2': '1.62.3.3s', 'ats': '1.62.2.2s',
            'official': {'ets2': '1.62.3.3s'},
        }
        await self.plugin._check_tmp_plugin_update()
        self.plugin.context.send_message.assert_awaited_once()

    async def test_update_uses_v1_plain_text_notification(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:group': {'group_id': 'group'},
        })
        expected = (
            '检测到联机插件有更新!\n'
            '联机插件版本: 0.7.13.1\n'
            '支持欧卡版本: 1.62.3.3s\n'
            '支持美卡版本: 1.62.2.2s\n'
            '-----------------------------\n'
            '📊 官方Steam版本: 1.62.3.3s\n'
            '🎮 欧卡兼容: ✅\n'
            '🎮 美卡兼容: ✅'
        )
        with patch(f'{PACKAGE_NAME}.features.updates.MessageEventResult') as message_type:
            await self.plugin._check_tmp_plugin_update()
        message_type.return_value.message.assert_called_once_with(expected)
        self.plugin.context.send_message.assert_awaited_once_with(
            'qq:GroupMessage:group', message_type.return_value.message.return_value,
        )

    async def test_update_first_run_option_notifies_once_across_reload(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:group': {'group_id': 'group'},
        })
        self.plugin.config['tmp_update_notify_first_run'] = True
        self.plugin._tmp_update_state = {}
        await self.plugin._check_tmp_plugin_update()
        self.plugin.context.send_message.assert_awaited_once()
        self.plugin._load_tmp_update_state()
        await self.plugin._check_tmp_plugin_update()
        self.plugin.context.send_message.assert_awaited_once()

    async def test_update_only_tmp_and_supported_game_changes_trigger_v1_push(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:group': {'group_id': 'group'},
        })
        self.plugin._tmp_update_state = {}
        await self.plugin._check_tmp_plugin_update()
        snapshot = dict(await self.plugin._fetch_tmp_plugin_version())
        snapshot.update({'official': {'ets2': '1.63.0s'}, 'api_time': 'new time'})
        self.plugin._fetch_tmp_plugin_version.return_value = snapshot
        await self.plugin._check_tmp_plugin_update()
        self.plugin.context.send_message.assert_not_awaited()

        for game, version in (('ets2', '1.63.0s'), ('ats', '1.63.1s')):
            snapshot = dict(snapshot, **{game: version})
            self.plugin._fetch_tmp_plugin_version.return_value = snapshot
            await self.plugin._check_tmp_plugin_update()
        self.assertEqual(self.plugin.context.send_message.await_count, 2)

    async def test_update_v1_onebot_group_list_replaces_old_sessions(self):
        self.prepare_update_notifications({
            'qq:GroupMessage:user1_group': {'group_id': 'group'},
            'qq:GroupMessage:user2_group': {'group_id': 'group'},
            'qq:GroupMessage:left': {'group_id': 'left'},
            'discord:GroupMessage:channel': {'group_id': 'channel'},
        })
        bot = SimpleNamespace(call_action=AsyncMock(return_value=[
            {'group_id': 'group', 'group_name': '当前群'},
        ]))
        self.plugin.context.platform_manager.get_insts = lambda: [
            SimpleNamespace(meta=lambda: SimpleNamespace(id='qq', name='aiocqhttp'), bot=bot),
            SimpleNamespace(meta=lambda: SimpleNamespace(id='discord', name='discord')),
        ]
        await self.plugin._check_tmp_plugin_update()
        bot.call_action.assert_awaited_once_with(action='get_group_list')
        self.plugin.context.send_message.assert_awaited_once()
        self.assertEqual(self.plugin.context.send_message.await_args.args[0], 'qq:GroupMessage:group')

    async def test_city_tables_load_and_existing_binding_format_remains_readable(self):
        self.assertEqual(self.plugin.CITY_MAP_EN_TO_CN.get("cologne"), "科隆")
        Path(self.plugin.bind_file).write_text('{"sender":"42"}', encoding="utf-8")
        self.assertEqual(self.plugin._get_bound_tmp_id("sender"), "42")
        self.assertTrue(self.plugin._bind_tmp_id("sender", "43", "Driver"))
        self.assertEqual(self.plugin._get_bound_tmp_id("sender"), "43")

    async def test_offline_location_dictionary_is_shared_by_commands(self):
        with patch.object(self.plugin, "_translate_text", AsyncMock(side_effect=lambda text, **_: text)) as external:
            self.assertEqual(
                await self.plugin._translate_country_city("Norway", "Norway - Svolvaer (City) - Low (1)"),
                ("挪威", "斯沃尔韦尔"),
            )
            self.assertEqual(await self.plugin._translate_country_city("Finland", "Joensuu"), ("芬兰", "约恩苏"))
            self.assertEqual(await self.plugin._translate_traffic_name("Kirkenes Quarry (Road)"), "希尔克内斯采石场")
            self.assertEqual(await self.plugin._translate_traffic_name("Calais Ferry (Port)"), "加来渡轮码头")
            self.assertEqual(
                self.plugin._format_event_route({
                    "departure": {"city": "Köln", "location": "Truck stop"},
                    "arrive": {"city": "Coeur d’Alene"},
                }),
                "科隆 · 卡车停靠站 → 科达伦",
            )
            external.assert_not_awaited()
            self.assertEqual(await self.plugin._translate_country_city(None, "Unlisted Depot"), ("", "Unlisted Depot"))

    async def test_external_targets_and_json_bodies_are_bounded(self):
        self.assertFalse(is_safe_http_url("https://127.0.0.1/private"))
        self.assertFalse(is_safe_http_url("https://224.0.0.1/data"))
        self.assertFalse(is_safe_http_url("https://example.com:invalid/data"))
        self.assertTrue(is_safe_http_url("http://localhost:8000", allow_local_http=True))
        self.assertFalse(is_safe_http_url("https://user:pass@example.com/data"))
        self.assertTrue(is_safe_http_url("https://api.example.com/data"))
        self.plugin._fullmap_cache = {
            "players": [],
            "tileUrl": "https://127.0.0.1/{z}/{x}/{y}.png",
        }
        self.assertIsNone(self.plugin._get_fullmap_tile_url("ets"))
        self.plugin._fullmap_cache["tileUrl"] = "https://map-cdn.krashnz.com/ets2map/ets2/v1.62/{z}/{x}/{y}.png"
        self.assertIn("map-cdn.krashnz.com", self.plugin._get_fullmap_tile_url("ets"))

        class Body:
            content_length = 4
            async def read(self):
                return b"{}"

        self.assertEqual(await read_json(Body()), {})
        with self.assertRaises(ValueError):
            await read_json(Body(), limit=1)

    async def test_configured_paths_and_urls_are_bounded(self):
        escaped = self.plugin.__class__(
            SimpleNamespace(),
            {"bind_file": "../../outside.json", "tmp_update_check_enable": False},
        )
        self.assertEqual(Path(escaped.bind_file).parent, Path(self.plugin.bind_file).parent)
        self.assertEqual(self.plugin._tile_url("ets", "https://default.test/{z}/{x}/{y}.png"), "https://default.test/{z}/{x}/{y}.png")
        escaped.config["extra_tile_ets_url"] = "http://169.254.169.254/{z}/{x}/{y}.png"
        self.assertEqual(escaped._tile_url("ets", "https://default.test/{z}/{x}/{y}.png"), "https://default.test/{z}/{x}/{y}.png")
        self.assertEqual(escaped._normalize_avatar_url("https://example.com/avatar.png"), None)

    async def test_vtc_history_returns_at_most_ten_entries(self):
        records = [{"name": f"VTC #{index:02}"} for index in range(1, 13)]
        with (
            patch.object(self.plugin, "_get_player_info", AsyncMock(return_value={})),
            patch.object(self.plugin, "_get_vtc_history", AsyncMock(return_value=records)),
        ):
            result, = await collect(self.plugin.tmpvtc_history(FakeEvent("历史车队 42")))
        self.assertIn("VTC #10", result)
        self.assertNotIn("VTC #11", result)
        self.assertIn("共 12 条记录", result)


if __name__ == "__main__":
    unittest.main()
