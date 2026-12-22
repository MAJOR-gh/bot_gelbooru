"""Next/status/tag-help regressions. All tests offline; no Discord or bot tokens."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nextcord
import bot_gelbooru as bot
import delivery
import content_filter as cf
import diagnostics
import search
import sources
import tag_help
from search_index import SearchIndex
from search_ui import NextView
from selection import HistoryView, ShownMemory, LEGACY_SCOPE


def post(i, tags="1girl nude", tier_score=None):
    return {"id": i, "_site": "Gelbooru", "md5": f"m{i}", "tags": tags,
            "rating": "explicit", "score": 20000-i if tier_score is None else tier_score}


class Interaction:
    def __init__(self, owner=1, channel=100, nsfw=True):
        self.user = SimpleNamespace(id=owner)
        self.channel_id, self.guild_id = channel, 1
        self.guild = None
        self.channel = SimpleNamespace(is_nsfw=lambda: nsfw)
        self.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(),
                                        send_autocomplete=AsyncMock(), is_done=lambda: True)
        self.followup = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))
        self.message = SimpleNamespace(edit=AsyncMock())
        self.edit_original_message = AsyncMock()
        self.delete_original_message = AsyncMock()


class FeatureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"DATA_DIR": self.tmp.name})
        self.env.start()
        search.clear_search_cache()
        tag_help._cache.clear()
        tag_help._aliases.clear()
        diagnostics._health.clear()
        diagnostics._locks.clear()
        diagnostics._searches.clear()
        self.previous_memory = bot.memory
        self.history_state = patch.multiple(bot, _history_tasks={}, _history_progress={},
                                            _recovered_booru_channels=set())
        self.history_state.start()
        bot.memory = ShownMemory(os.path.join(self.tmp.name, "shown.sqlite3"))
        self.source = sources.Gelbooru(None, None)

    async def asyncTearDown(self):
        tasks = list(bot._history_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.history_state.stop()
        search.clear_search_cache()
        bot.memory.close()
        bot.memory = self.previous_memory
        self.env.stop()
        self.tmp.cleanup()

    async def test_finish_panel_and_pending_privacy(self):
        advance = AsyncMock()
        view = NextView(1, 100, advance)
        await view.finish_button.callback(Interaction())
        self.assertTrue(view.consumed)
        self.assertTrue(view.is_finished())
        advance.assert_not_awaited()

    async def test_unrelated_page_does_not_prevent_matching_next_page(self):
        rows = [post(i, "sky" if i < 100 else "landscape") for i in range(200)]
        async def fetch(source, tags, page, cursor=None):
            return rows[page*100:(page+1)*100], 200
        with patch("search.fetch_page", fetch):
            result = await search.search(self.source, ["landscape"], set(), require_nudity=False)
        self.assertEqual(result.candidates[0]["id"], 100)
        self.assertTrue(all("landscape" in p["tags"] for p in result.candidates))

    async def test_old_panel_deleted_only_after_replacement(self):
        events = []
        interaction = Interaction()
        async def advance(current):
            events.extend(["art", "new-panel"])
            return True
        async def delete():
            events.append("delete-old-panel")
        interaction.delete_original_message.side_effect = delete
        view = NextView(1, 100, advance)
        await view.next_button.callback(interaction)
        self.assertEqual(events, ["art", "new-panel", "delete-old-panel"])
        self.assertTrue(view.is_finished())

    async def test_replacement_failure_keeps_old_panel(self):
        interaction = Interaction()
        view = NextView(1, 100, AsyncMock(side_effect=RuntimeError("send failed")))
        with self.assertLogs("gelbooru_bot.ui", level="ERROR"):
            await view.next_button.callback(interaction)
        interaction.delete_original_message.assert_not_awaited()
        self.assertFalse(view.consumed)
        view.stop()

    async def test_next_rejects_other_user(self):
        advance = AsyncMock(return_value=True)
        view = NextView(1, 100, advance)
        await view.next_button.callback(Interaction(owner=2))
        advance.assert_not_awaited()
        self.assertFalse(view.consumed)
        view.stop()

    async def test_next_rejects_other_channel(self):
        advance = AsyncMock(return_value=True)
        view = NextView(1, 100, advance)
        await view.next_button.callback(Interaction(channel=101))
        advance.assert_not_awaited()
        view.stop()

    async def test_next_success_is_single_use(self):
        advance = AsyncMock(return_value=True)
        view = NextView(1, 100, advance)
        await view.next_button.callback(Interaction())
        await view.next_button.callback(Interaction())
        advance.assert_awaited_once()
        self.assertTrue(view.consumed)
        self.assertTrue(view.next_button.disabled)

    async def test_next_failed_cooldown_does_not_consume(self):
        view = NextView(1, 100, AsyncMock(return_value=False))
        await view.next_button.callback(Interaction())
        self.assertFalse(view.consumed)
        self.assertFalse(view.next_button.disabled)
        view.stop()

    async def test_double_click_only_one_search(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def advance(interaction):
            entered.set()
            await release.wait()
            return True
        mock = AsyncMock(side_effect=advance)
        view = NextView(1, 100, mock)
        first = asyncio.create_task(view.next_button.callback(Interaction()))
        await entered.wait()
        second = Interaction()
        await view.next_button.callback(second)
        second.response.send_message.assert_awaited_once()
        release.set()
        await first
        mock.assert_awaited_once()

    async def test_timeout_disables_button(self):
        view = NextView(1, 100, AsyncMock())
        view.message = SimpleNamespace(edit=AsyncMock())
        await view.on_timeout()
        self.assertTrue(view.next_button.disabled)
        self.assertTrue(view.consumed)
        view.message.edit.assert_awaited_once_with(view=view)
        view.stop()

    async def test_next_has_absolute_expiry_even_after_cooldown_clicks(self):
        advance = AsyncMock(return_value=True)
        view = NextView(1, 100, advance)
        view.expires_at = 0
        await view.next_button.callback(Interaction())
        advance.assert_not_awaited()
        self.assertTrue(view.consumed)
        self.assertTrue(view.next_button.disabled)

    async def test_next_rechecks_nsfw_gate(self):
        interaction = Interaction(nsfw=False)
        view = bot.next_view(interaction, ("1girl",), self.source, bot.CooldownManager(5, 30), True)
        with patch("search.search", AsyncMock()) as find:
            await view.next_button.callback(interaction)
            find.assert_not_awaited()
        self.assertFalse(view.consumed)
        view.stop()

    async def test_next_real_cooldown_is_shared(self):
        interaction = Interaction()
        cooldown = bot.CooldownManager(1, 30)
        cooldown.retry_after(1)
        view = bot.next_view(interaction, ("1girl",), self.source, cooldown, True)
        with patch("search.search", AsyncMock()) as find:
            await view.next_button.callback(interaction)
            find.assert_not_awaited()
        self.assertFalse(view.consumed)
        view.stop()

    async def test_search_continues_to_next_page_after_downloaded_duplicates(self):
        interaction = Interaction()
        old_hashes = delivery.content_uids(b"old")
        bot.memory.remember_many("discord:1:100", old_hashes)
        rows = [post(i, "landscape") for i in range(200)]

        async def fetch(source, tags, page, cursor=None):
            return rows[page * 100:(page + 1) * 100], 200

        async def payload(source, item, display, max_size):
            hashes = old_hashes if item["id"] < 100 else delivery.content_uids(b"fresh")
            return {"content": f"image-{item['id']}", "_uids": hashes}, ""

        with (patch("bot_gelbooru.random.random", return_value=0.1),
              patch("search.fetch_page", fetch), patch("delivery.build_booru_payload", payload)):
            await bot.run_booru_search(interaction, ("landscape",), self.source,
                                      bot.CooldownManager(5, 30), nsfw=False)
        self.assertEqual(interaction.followup.send.call_args_list[0].kwargs["content"], "image-100")
        self.assertEqual(interaction.followup.send.await_count, 2)
        interaction.followup.send.call_args.kwargs["view"].stop()

    async def test_history_backfill_resumes_after_failure_and_reaches_newer_posts(self):
        scope = "discord:1:100"

        def message(i):
            return SimpleNamespace(id=i, author=SimpleNamespace(id=80), webhook_id=80,
                                   embeds=[], attachments=[SimpleNamespace(filename=f"gelbooru_{i}.png")])

        async def interrupted(*, limit, after, oldest_first):
            self.assertIsNone(limit)
            self.assertTrue(oldest_first)
            self.assertEqual(after.id, 0)
            for i in range(1, 251):
                yield message(i)
            raise TimeoutError()

        channel = SimpleNamespace(history=interrupted)
        self.assertFalse(await delivery.recover_booru_history(bot.memory, channel, scope, 80, 80))
        self.assertEqual(bot.memory.history_checkpoint(scope), 250)
        bot.memory.close()

        async def remaining(*, limit, after, oldest_first):
            self.assertIsNone(limit)
            self.assertTrue(oldest_first)
            self.assertEqual(after.id, 250)
            for i in range(251, 451):
                yield message(i)

        channel.history = remaining
        self.assertTrue(await delivery.recover_booru_history(bot.memory, channel, scope, 80, 80))
        self.assertEqual(bot.memory.history_checkpoint(scope), 450)
        self.assertEqual(len(bot.memory.recent(scope)), 450)
        self.assertIsNone(bot.memory.reserve(scope, {"Gelbooru:1"}))

    async def test_real_nextcord_pagination_across_restarts(self):
        # Реальный итератор nextcord, подменён только ответ HTTP и разбор сообщения.
        scope = "discord:1:100"
        requests = []
        latest = 450

        async def logs_from(channel_id, limit, before, after, around):
            requests.append(after)
            if len(requests) > 12:
                self.fail("История зациклилась")
            end = latest if after is None else min(latest, after + limit)
            return [{"id": str(i)} for i in range(end, max(0, end - limit, after or 0), -1)]

        def create_message(channel, data):
            i = int(data["id"])
            return SimpleNamespace(id=i, author=SimpleNamespace(id=80), webhook_id=None,
                                   embeds=[], attachments=[SimpleNamespace(filename=f"gelbooru_{i}.jpg")])

        class Channel(nextcord.abc.Messageable):
            id = 100

            async def _get_channel(self):
                return self

        channel = Channel()
        channel._state = SimpleNamespace(http=SimpleNamespace(logs_from=logs_from),
                                         create_message=create_message)
        self.assertTrue(await delivery.recover_booru_history(bot.memory, channel, scope, 80, 80))
        self.assertEqual(requests, [0, 100, 200, 300, 400])
        self.assertEqual(len(bot.memory.recent(scope)), 450)
        bot.memory.close()
        latest = 805
        requests.clear()
        self.assertTrue(await delivery.recover_booru_history(bot.memory, channel, scope, 80, 80))
        self.assertEqual(requests, [450, 550, 650, 750])
        self.assertEqual(bot.memory.recent(scope), {f"Gelbooru:{i}" for i in range(1, 806)})
        self.assertEqual(bot.memory.history_checkpoint("discord:1:101"), 0)

    async def test_repeated_discord_page_cannot_finish_or_rewind_recovery(self):
        scope = "discord:1:100"

        async def repeated(**kwargs):
            for _ in range(2):
                for i in range(1, 101):
                    yield SimpleNamespace(id=i, author=SimpleNamespace(id=99), webhook_id=None)

        channel = SimpleNamespace(history=repeated)
        self.assertFalse(await delivery.recover_booru_history(bot.memory, channel, scope, 80, 80))
        self.assertEqual(bot.memory.history_checkpoint(scope), 100)
        self.assertEqual(bot.memory.recent(scope), set())
        bot.memory.remember_many(scope, {"Gelbooru:7"}, discord_after=50)
        self.assertEqual(bot.memory.history_checkpoint(scope), 100)
        self.assertIsNone(bot.memory.reserve(scope, {"Gelbooru:7"}))

    async def test_no_history_permission_prevents_search(self):
        interaction = Interaction()
        interaction.application_id = 80
        interaction.channel.guild = SimpleNamespace(me=object())
        interaction.channel.permissions_for = lambda _: SimpleNamespace(read_message_history=False)
        interaction.channel.history = AsyncMock()
        with (patch.object(bot.bot._connection, "user", SimpleNamespace(id=80)),
              patch.object(bot, "_recovered_booru_channels", set()),
              patch("search.search", AsyncMock()) as find):
            await bot.run_booru_search(interaction, ("landscape",), self.source,
                                       bot.CooldownManager(5, 30), nsfw=False)
        find.assert_not_awaited()
        interaction.channel.history.assert_not_called()
        self.assertTrue(interaction.followup.send.call_args.kwargs["ephemeral"])
        self.assertIn("Читать историю", interaction.followup.send.call_args.args[0])
        self.assertNotIn("view", interaction.followup.send.call_args.kwargs)

    async def test_history_timeout_is_per_page_not_whole_scan(self):
        scope = "discord:1:100"
        async def pages(**kwargs):
            for page in range(4):
                await asyncio.sleep(.10)
                for i in range(1, 101):
                    yield SimpleNamespace(id=page * 100 + i, author=SimpleNamespace(id=99),
                                          webhook_id=None)

        with patch.object(delivery, "DISCORD_HISTORY_TIMEOUT", .30):
            self.assertTrue(await delivery.recover_booru_history(
                bot.memory, SimpleNamespace(history=pages), scope, 80, 80))
        self.assertEqual(bot.memory.history_checkpoint(scope), 400)

    async def test_timeout_auto_resumes_then_sends_without_next(self):
        interaction = Interaction()
        interaction.application_id = 80
        scope = "discord:1:100"
        calls = []

        async def history(*, after, **kwargs):
            calls.append(after.id)
            if len(calls) == 1:
                yield SimpleNamespace(id=41, author=SimpleNamespace(id=80), webhook_id=80,
                                      attachments=[SimpleNamespace(filename="gelbooru_1.png")], embeds=[])
                raise TimeoutError()
            yield SimpleNamespace(id=42, author=SimpleNamespace(id=99), webhook_id=None)

        interaction.channel.history = history
        with (patch.object(bot.bot._connection, "user", SimpleNamespace(id=80)),
              patch("search.fetch_page", AsyncMock(side_effect=[([post(1), post(2)], 2),
                                                                ([], 2), ([], 2), ([], 2)])),
              patch("bot_gelbooru.random.random", return_value=.10),
              patch("delivery.build_booru_payload", AsyncMock(return_value=({"content": "ok"}, ""))) as build):
            await bot.run_booru_search(interaction, ("1girl",), self.source, bot.CooldownManager(5, 30))
        self.assertEqual(calls, [0, 41])
        self.assertIn(scope, bot._recovered_booru_channels)
        self.assertEqual(bot._history_progress[scope].scanned, 2)
        self.assertEqual(bot._history_progress[scope].restored, 1)
        self.assertEqual(build.await_args.args[1]["id"], 2)
        interaction.followup.send.call_args.kwargs["view"].stop()

    async def test_stalled_history_stops_after_retry_and_reports_timeout(self):
        interaction = Interaction()
        interaction.application_id = 80
        calls = []

        async def history(**kwargs):
            calls.append(kwargs["after"].id)
            await asyncio.sleep(10)
            yield None

        interaction.channel.history = history
        with (patch.object(bot.bot._connection, "user", SimpleNamespace(id=80)),
              patch.object(delivery, "DISCORD_HISTORY_TIMEOUT", .02)):
            self.assertFalse(await bot.ensure_history(interaction, "discord:1:100", False))
        self.assertEqual(calls, [0, 0])
        message = interaction.followup.send.call_args.args[0]
        self.assertIn("Таймаут", message)
        self.assertNotIn("прав", message)
        self.assertNotIn("Next", message)
        self.assertFalse(bot._recovered_booru_channels)

    async def test_long_sync_is_shared_and_continues_in_background(self):
        scope = "discord:1:100"
        interaction = Interaction()
        interaction.application_id = 80
        release = asyncio.Event()
        calls = []

        async def history(**kwargs):
            calls.append(kwargs["after"].id)
            await release.wait()
            yield SimpleNamespace(id=33, author=SimpleNamespace(id=99), webhook_id=None)

        interaction.channel.history = history
        with (patch.object(bot.bot._connection, "user", SimpleNamespace(id=80)),
              patch.object(bot, "HISTORY_FOREGROUND_SECONDS", .12),
              patch.object(bot, "HISTORY_PROGRESS_SECONDS", .02)):
            self.assertFalse(await bot.ensure_history(interaction, scope, False))
            self.assertIn("в фоне", interaction.followup.send.call_args.args[0])
            self.assertTrue(interaction.edit_original_message.await_count)
            self.assertIn(scope, bot._history_tasks)
            release.set()
            self.assertTrue(await bot.ensure_history(interaction, scope, False))
        self.assertEqual(calls, [0])
        self.assertIn(scope, bot._recovered_booru_channels)
        self.assertFalse(bot._history_tasks)

    async def test_history_uses_resolved_permissions_and_reports_http_status(self):
        interaction = Interaction()
        interaction.application_id = 80
        interaction.channel.guild = SimpleNamespace(me=object())
        interaction.channel.permissions_for = lambda _: SimpleNamespace(read_message_history=False)
        interaction.app_permissions = SimpleNamespace(view_channel=True, read_message_history=True)
        response = SimpleNamespace(status=403, reason="Forbidden")

        async def history(**kwargs):
            raise nextcord.Forbidden(response, {"code": 50013, "message": "secret message"})
            yield None

        interaction.channel.history = history
        with patch.object(bot.bot._connection, "user", SimpleNamespace(id=80)):
            self.assertFalse(await bot.ensure_history(interaction, "discord:1:100", False))
        message = interaction.followup.send.call_args.args[0]
        self.assertIn("HTTP 403", message)
        self.assertIn("50013", message)
        self.assertNotIn("secret message", message)
        self.assertNotIn("Next", message)

    async def test_gelbooru_rolls_again_on_next_and_keeps_score_cursor(self):
        requests = []

        async def fetch(source, tags, page, cursor=None):
            requests.append((page, bool(cursor and cursor.by_id)))
            return [post(i) for i in range(page * 100, page * 100 + 100)], 1100

        async def payload(source, p, display, max_size):
            return {"content": str(p["id"])}, ""

        first, second, third = Interaction(), Interaction(), Interaction()
        with (patch("bot_gelbooru.random.random", side_effect=[.2999, .30, .1]) as roll,
              patch("search.random.randrange", return_value=1043),
              patch("search.fetch_page", fetch), patch("delivery.build_booru_payload", payload)):
            await bot.run_booru_search(first, ("1girl",), self.source, bot.CooldownManager(5, 30))
            await first.followup.send.call_args.kwargs["view"].next_button.callback(second)
            self.assertTrue(diagnostics.last_search("discord:1:100")["sampled"])
            await second.followup.send.call_args.kwargs["view"].next_button.callback(third)
        third.followup.send.call_args.kwargs["view"].stop()
        self.assertEqual(roll.call_count, 3)
        self.assertEqual(requests, [(0, False), (0, True), (10, True)])
        self.assertEqual(first.followup.send.call_args_list[0].kwargs["content"], "0")
        self.assertIn(int(second.followup.send.call_args_list[0].kwargs["content"]), range(1000, 1100))
        self.assertEqual(third.followup.send.call_args_list[0].kwargs["content"], "1")

    async def test_sample_beyond_20000_uses_id_not_score(self):
        async def fetch(source, tags, page, cursor=None):
            self.assertEqual(page, 0)
            query = source.query_tags(tags, cursor)
            self.assertIn("sort:id:desc", query)
            self.assertFalse(any("score" in t for t in query))
            if cursor.before_id is None:
                return [post(i) for i in range(50000, 49900, -1)], 50000
            self.assertIn("id:<501", query)
            return [post(500, tier_score=-50)], 500

        with patch("search.random.randint", return_value=500), patch("search.fetch_page", fetch):
            result = await search.search(self.source, ["1girl"], set(), explore=True)
        self.assertTrue(result.sampled)
        self.assertEqual(result.candidates[0]["id"], 500)

    async def test_medium_query_and_retry_never_request_pid_11(self):
        requests = []
        async def fetch(source, tags, page, cursor=None):
            requests.append((page, cursor.before_id))
            self.assertTrue(cursor.by_id)
            if cursor.before_id:
                return [post(3000, "sky")], 3000
            return [post(10000 - page * 100 - i) for i in range(100)], 10000

        with (patch("search.random.randint", return_value=3000),
              patch("search.random.randrange", side_effect=lambda n: n - 1),
              patch("search.fetch_page", fetch)):
            result = await search.search(self.source, ["1girl"], set(), explore=True)
        self.assertTrue(result.sampled)
        self.assertEqual(requests, [(0, None), (0, 3001), (10, None)])

    async def test_unexpected_deep_retries_by_id_and_remembers_limit(self):
        requests = []
        async def fetch(source, tags, page, cursor=None):
            requests.append((page, cursor.before_id))
            self.assertTrue(cursor.by_id)
            if page >= 4:
                raise sources.SourceError("deep", "earlier limit")
            if cursor.before_id:
                return [post(25), post(26)], 2
            return [post(i) for i in range(100, 200)], 800

        with (patch("search.random.randint", return_value=40),
              patch("search.random.randrange", return_value=450),
              patch("search.fetch_page", fetch)):
            for _ in range(2):
                result = await search.search(self.source, ["1girl"], {"m26"}, explore=True)
                self.assertTrue(result.sampled)
                self.assertEqual([p["id"] for p in result.candidates], [25])
        self.assertEqual(requests, [(0, None), (4, None), (0, 41), (0, None), (0, 41)])

    async def test_alias_matches_api_in_both_modes_and_as_an_exclusion(self):
        tags = cf.clean_user_tags(["Blowjob", "blow job", "fellatio"])
        self.assertEqual(tags, ["fellatio"])
        self.assertEqual(cf.clean_user_tags(["-blowjob"]), ["-fellatio"])
        self.assertFalse(cf.matches_query(post(3, "fellatio"), ["-blowjob"]))
        self.assertFalse(cf.matches_query(post(4, "blow_job"), ["-fellatio"]))
        rows = [post(i, "fellatio") for i in range(6)]
        with patch("search.fetch_page", AsyncMock(return_value=(rows, len(rows)))):
            for explore in (True, False):
                result = await search.search(self.source, tags, {"m3"}, explore=explore)
                self.assertEqual(result.sampled, explore)
                self.assertEqual({p["id"] for p in result.candidates}, {0, 1, 2, 4, 5})

    async def test_sample_filters_by_tags_priority_and_history_after_reopen(self):
        scope = "discord:1:100"
        bot.memory.remember_many(scope, {"Gelbooru:1", "m2"})
        bot.memory.failed(scope, {"Gelbooru:3"})
        bot.memory.reserve(scope, {"m4"})
        bot.memory.close()
        good = "1girl nude breasts large_breasts"
        rows = [post(i, good) for i in range(1, 6)]
        rows.extend([post(6, good + " glasses"), post(7, good + " ass_focus"),
                     post(8, "landscape"), post(9, good + " fully_clothed"),
                     dict(post(10, good), rating="safe")])
        with patch("search.fetch_page", AsyncMock(return_value=(rows, len(rows)))):
            result = await search.search(self.source, ["breasts", "-glasses"],
                                         bot.memory.search_history(scope), explore=True)
        self.assertTrue(result.sampled)
        self.assertEqual([p["id"] for p in result.candidates], [5, 7])

    async def test_sample_without_perfect_focus_keeps_matching_unseen_posts(self):
        rows = [post(1, "nude breasts large_breasts ass_focus"),
                post(2, "nude breasts"), post(3, "nude breasts glasses"),
                post(4, "nude breasts large_breasts"), post(5, "nude sky")]
        fetch = AsyncMock(return_value=(rows, len(rows)))
        with patch("search.fetch_page", fetch):
            result = await search.search(self.source, ["breasts", "-glasses"],
                                         {"Gelbooru:4"}, explore=True)
        fetch.assert_awaited_once()
        self.assertTrue(result.sampled)
        self.assertEqual([p["id"] for p in result.candidates], [1, 2])

    async def test_exhausted_sample_falls_back_without_repeating(self):
        async def fetch(source, tags, page, cursor=None):
            if cursor and cursor.by_id:
                return [post(1)], 1
            return ([post(1), post(2)] if page == 0 else []), 2
        with patch("search.fetch_page", fetch):
            result = await search.search(self.source, ["1girl"], {"m1"}, explore=True)
        self.assertFalse(result.sampled)
        self.assertEqual([p["id"] for p in result.candidates], [2])

    async def test_sample_retries_another_page_if_first_is_filtered(self):
        async def fetch(source, tags, page, cursor=None):
            self.assertTrue(cursor.by_id)
            if not page:
                return [post(i, "sky") for i in range(100)], 101
            return [post(101)], 101
        with (patch("search.fetch_page", fetch),
              patch("search.random.randrange", side_effect=[0, 0, 1])):
            result = await search.search(self.source, ["1girl"], set(), explore=True)
        self.assertTrue(result.sampled)
        self.assertEqual(result.candidates[0]["id"], 101)

    async def test_duplicate_sample_retries_ranked_without_another_roll(self):
        interaction = Interaction()
        hashes = delivery.content_uids(b"old")
        bot.memory.remember_many("discord:1:100", hashes)

        async def fetch(source, tags, page, cursor=None):
            if cursor and cursor.by_id:
                return [post(20)], 1
            return ([post(10)] if page == 0 else []), 1

        async def payload(source, p, display, max_size):
            ids = hashes if p["id"] == 20 else delivery.content_uids(b"new")
            return {"content": str(p["id"]), "_uids": ids}, ""

        with (patch("search.fetch_page", fetch), patch("delivery.build_booru_payload", payload),
              patch("bot_gelbooru.random.random", return_value=.8) as roll):
            await bot.run_booru_search(interaction, ("1girl",), self.source, bot.CooldownManager(5, 30))
        roll.assert_called_once()
        self.assertEqual(interaction.followup.send.call_args_list[0].kwargs["content"], "10")
        interaction.followup.send.call_args.kwargs["view"].stop()

    async def test_sample_respects_api_limits_and_other_sources(self):
        for kind in ("auth", "rate"):
            fetch = AsyncMock(side_effect=sources.SourceError(kind, "test"))
            with patch("search.fetch_page", fetch):
                result = await search.search(self.source, ["1girl"], set(), explore=True)
            self.assertEqual(result.errors, [kind])
            self.assertFalse(result.candidates)
            fetch.assert_awaited_once()
        for source in (sources.Konachan(), sources.Safebooru()):
            with (patch("search._sample_gelbooru", AsyncMock()) as sample,
                  patch("search.fetch_page", AsyncMock(return_value=([], 0)))):
                await search.search(source, ["landscape"], set(), explore=True)
            sample.assert_not_awaited()

    async def test_next_keeps_input_label_separate_from_search_after_pending(self):
        first, pending, last = Interaction(), Interaction(), Interaction()
        results = [search.SearchResult([post(1, "fellatio")]),
                   search.SearchResult([], errors=["scan_pending"]),
                   search.SearchResult([post(2, "fellatio")])]
        with (patch("search.search", AsyncMock(side_effect=results)) as find,
              patch("delivery.build_booru_payload", AsyncMock(return_value=({"content": "art"}, "")))):
            await bot.run_booru_search(first, ("blowjob", None, "-Long Hair", ""),
                                       self.source, bot.CooldownManager(5, 30))
            await first.followup.send.call_args.kwargs["view"].next_button.callback(pending)
            await pending.followup.send.call_args.kwargs["view"].next_button.callback(last)
        self.assertEqual([call.args[1] for call in find.await_args_list],
                         [["fellatio", "-long_hair"]] * 3)
        for interaction in (first, last):
            panel = interaction.followup.send.call_args.kwargs
            self.assertEqual(panel["content"].splitlines()[0], "Твой поиск: blowjob + -Long Hair · Gelbooru")
        last.followup.send.call_args.kwargs["view"].stop()

    async def test_next_sends_different_art_and_keeps_query(self):
        rows = [post(i) for i in range(100)]
        async def fetch(source, tags, page, cursor=None):
            self.assertIs(source, self.source)
            self.assertEqual(tags, ["1girl", "-glasses"])
            return rows if page == 0 else [], 100
        async def payload(source, p, display, max_size):
            return {"content": f"art-{p['id']}"}, ""
        first, second = Interaction(), Interaction()
        with (patch("bot_gelbooru.random.random", return_value=0.1),
              patch("search.fetch_page", fetch), patch("delivery.build_booru_payload", payload)):
            await bot.run_booru_search(first, ("1girl", "-glasses"), self.source,
                                      bot.CooldownManager(5, 30))
            public = first.followup.send.call_args_list[0].kwargs
            self.assertEqual(public["content"], "art-0")
            self.assertNotIn("view", public)
            kwargs = first.followup.send.call_args.kwargs
            self.assertTrue(kwargs["ephemeral"])
            view = kwargs["view"]
            await view.next_button.callback(second)
        self.assertEqual(second.followup.send.call_args_list[0].kwargs["content"], "art-1")
        self.assertEqual(second.followup.send.await_count, 2)  # public art + private panel
        second.response.send_message.assert_not_awaited()
        second.response.defer.assert_awaited_once_with(with_message=False)
        first.delete_original_message.assert_awaited_once()  # initial acknowledgement removed
        second.delete_original_message.assert_awaited_once()  # previous panel removed
        second.followup.send.call_args.kwargs["view"].stop()

    async def test_search_recovers_pre_restart_posts_from_discord_with_empty_db(self):
        interaction = Interaction()
        interaction.application_id = 80
        scope = "discord:1:100"
        self.assertEqual(bot.memory.recent(scope), set())

        async def history(*, limit, after, oldest_first):
            self.assertIsNone(limit)
            yield SimpleNamespace(id=1, author=SimpleNamespace(id=80), webhook_id=80, attachments=[],
                                  embeds=[SimpleNamespace(footer=SimpleNamespace(text="Gelbooru • ID 1"))])
            yield SimpleNamespace(id=2, author=SimpleNamespace(id=81), webhook_id=80, embeds=[],
                                  attachments=[SimpleNamespace(filename="gelbooru_2.mp4")])
            yield SimpleNamespace(id=3, author=SimpleNamespace(id=99), webhook_id=None, embeds=[],
                                  attachments=[SimpleNamespace(filename="gelbooru_3.png")])

        async def fetch(source, tags, page, cursor=None):
            return [post(i, "landscape") for i in (1, 2, 3)], 3

        interaction.channel.history = history
        with (patch.object(bot.bot._connection, "user", SimpleNamespace(id=80)),
              patch.object(bot, "_recovered_booru_channels", set()),
              patch("search.fetch_page", fetch),
              patch("delivery.build_booru_payload", AsyncMock(return_value=({"content": "new"}, ""))) as build):
            await bot.run_booru_search(interaction, ("landscape",), self.source,
                                      bot.CooldownManager(5, 30), nsfw=False)
        build.assert_awaited_once()
        self.assertEqual(build.await_args.args[1]["id"], 3)
        self.assertTrue({"Gelbooru:1", "Gelbooru:2"} <= bot.memory.recent(scope))
        interaction.followup.send.call_args.kwargs["view"].stop()

    async def test_priority_returns_best_available_then_next_finds_better(self):
        rows = [post(i, "1girl nude breasts large_breasts ass_focus" if i < 700
                     else "1girl nude breasts large_breasts") for i in range(1000)]
        async def fetch(source, tags, page, cursor=None):
            return rows[page*100:(page+1)*100], 1000
        with patch("search.fetch_page", fetch):
            result = await search.search(self.source, ["breasts"], set())
            self.assertEqual(result.errors, [])
            self.assertFalse(result.ranking_proven)
            self.assertEqual(result.candidates[0]["id"], 0)
            self.assertEqual(result.fetched, 600)
            result = await search.search(self.source, ["breasts"], {"m0"})
        self.assertTrue(result.ranking_proven)
        self.assertEqual(result.candidates[0]["id"], 700)
        self.assertEqual(cf.focus_tier(result.candidates[0], {"breasts"}), cf.TOP_TIER)
        self.assertEqual(result.candidates[-1]["id"], 699)

    async def test_one_top_match_is_enough_on_huge_query(self):
        rows = [post(i, "nude breasts") for i in range(99)]
        rows.append(post(99, "nude breasts large_breasts", tier_score=1))
        fetch = AsyncMock(return_value=(rows, 684002))
        with patch("search.fetch_page", fetch):
            result = await search.search(self.source, ["breasts"], set())
        fetch.assert_awaited_once()
        self.assertEqual(result.errors, [])
        self.assertEqual(result.candidates[0]["id"], 99)
        self.assertEqual(result.candidates[1]["id"], 0)

    async def test_focus_keeps_new_matches_if_next_page_times_out(self):
        async def fetch(source, tags, page, cursor=None):
            if not page:
                return [post(1, "nude breasts"), post(2, "nude breasts")], 684002
            await asyncio.sleep(2)
        with patch("search.fetch_page", fetch), patch("search.SCAN_TIMEOUT", .15):
            result = await search.search(self.source, ["breasts"], {"m1"})
        self.assertFalse(result.errors)
        self.assertEqual([p["id"] for p in result.candidates], [2])

    async def test_pending_search_has_next_and_no_download(self):
        rows = [post(i, "landscape") for i in range(1000)]
        async def fetch(source, tags, page, cursor=None):
            return rows[page*100:(page+1)*100], 1000
        interaction = Interaction()
        with patch("search.fetch_page", fetch), patch("delivery.build_booru_payload", AsyncMock()) as download:
            await bot.run_booru_search(interaction, ("breasts",), self.source, bot.CooldownManager(5, 30))
            download.assert_not_awaited()
        kwargs = interaction.followup.send.call_args.kwargs
        self.assertIn("Пока нет новых совпадений", interaction.followup.send.call_args.args[0])
        self.assertTrue(kwargs["ephemeral"])
        self.assertIsInstance(kwargs["view"], NextView)
        self.assertIsNotNone(kwargs["view"].message)
        kwargs["view"].stop()

    async def test_complete_focus_search_can_fall_back_if_no_top_tier_exists(self):
        rows = [post(i, "1girl nude breasts large_breasts ass_focus") for i in range(100)]
        async def fetch(source, tags, page, cursor=None):
            return rows if page == 0 else [], 100
        with patch("search.fetch_page", fetch):
            result = await search.search(self.source, ["breasts"], set())
        self.assertTrue(result.complete)
        self.assertFalse(result.errors)
        self.assertTrue(result.candidates)

    async def test_incomplete_focus_pagination_does_not_offer_endless_next(self):
        rows = [post(i, "1girl nude breasts large_breasts ass_focus") for i in range(100)]
        async def fetch(source, tags, page, cursor=None):
            return rows if page == 0 else [], 10000
        with patch("search.fetch_page", fetch):
            result = await search.search(self.source, ["breasts"], set())
        self.assertEqual(result.stop_reason, "api_end_before_count")
        self.assertFalse(result.errors)
        self.assertEqual(result.candidates[0]["id"], 0)

    async def test_exact_gelbooru_alias_is_cached_and_respects_direction(self):
        source = sources.Gelbooru("example", "example")
        def row(left, right):
            return (f'<tr class="even"><td><a href="index.php?page=post&amp;s=list&amp;tags={left}">'
                    f'{left}</a> <span>1</span> <b>&rarr;</b> '
                    f'<a href="index.php?page=post&amp;s=list&amp;tags={right}">{right}</a></td></tr>')
        html = ('<div id="aliases"><table>' + row("rain_clouds", "storm") +
                row("weather", "clouds") + row("clouds", "cloud") + '</table></div>')
        with patch("sources.fetch_text", AsyncMock(return_value=html)) as get:
            for term in ("clouds", "-clouds"):
                result = await tag_help.resolve_gelbooru_tags(source, [term, "rating:general", "sky*"])
                self.assertEqual(result, [term.removesuffix("s"), "rating:general", "sky*"])
            get.assert_awaited_once_with(source.URL, {"page": "alias", "s": "list", "search": "clouds"},
                                         retries=1)

    async def test_alias_timeout_blocked_target_and_other_sources_preserve_query(self):
        source = sources.Gelbooru("example", "example")
        with patch.object(source, "alias_for", AsyncMock(side_effect=[TimeoutError(), "ai_generated",
                                                                     "rating:safe", "-unexpected"])):
            for name in ("clouds", "other_tag", "tag_a", "tag_b"):
                self.assertEqual(await tag_help.resolve_gelbooru_tags(source, [name]), [name])
        with patch("sources.fetch_text", AsyncMock()) as fetch:
            for site in (sources.Konachan(), sources.Safebooru()):
                self.assertEqual(await tag_help.resolve_gelbooru_tags(site, ["clouds"]), ["clouds"])
            fetch.assert_not_awaited()

    async def test_alias_used_for_query_and_final_delivery_check(self):
        source = sources.Gelbooru("example", "example")
        interaction = Interaction()
        async def fetch(site, tags, page, cursor=None):
            self.assertEqual(tags, ["cloud"])
            return [post(i, "cloud") for i in range(5)], 5
        with (patch.object(source, "alias_for", AsyncMock(return_value="cloud")),
              patch("search.fetch_page", fetch),
              patch("delivery.build_booru_payload", AsyncMock(return_value=({"content":"new"}, ""))) as build):
            await bot.run_booru_search(interaction, ("clouds",), source, bot.CooldownManager(5, 30),
                                       nsfw=False)
        build.assert_awaited_once()
        self.assertEqual(build.await_args.args[2], "cloud")
        self.assertIn("Твой поиск: clouds · Gelbooru", interaction.followup.send.call_args.kwargs["content"])
        interaction.followup.send.call_args.kwargs["view"].stop()

    async def test_fuzzy_local_spelling(self):
        hints = await tag_help.suggestions(self.source, "smille", nsfw=True)
        self.assertEqual(hints[0], "smile")

    async def test_negative_tag_suggestions_keep_minus(self):
        hints = await tag_help.suggestions(self.source, "-long ha", nsfw=True)
        self.assertIn("-long_hair", hints)
        self.assertTrue(all(h.startswith("-") for h in hints))

    async def test_safe_channel_never_calls_tag_api(self):
        source = sources.Safebooru()
        with patch.object(source, "similar_tags", AsyncMock()) as remote:
            hints = await tag_help.suggestions(source, "bre", nsfw=False)
        remote.assert_not_awaited()
        self.assertNotIn("breasts", hints)

    async def test_live_tag_cache_and_blocked_suggestions(self):
        source = sources.Gelbooru("secret", "private")
        remote = AsyncMock(return_value=[
            {"name": "megumin_(character)", "count": 10},
            {"name": "megumin_loli", "count": 100},
            {"name": "megumin_fake", "count": 0}])
        with patch.object(source, "similar_tags", remote):
            first = await tag_help.suggestions(source, "megu", nsfw=True)
            second = await tag_help.suggestions(source, "megu", nsfw=True)
        remote.assert_awaited_once()
        self.assertEqual(first, second)
        self.assertIn("megumin_(character)", first)
        self.assertNotIn("megumin_loli", first)
        self.assertNotIn("megumin_fake", first)

    async def test_tag_api_timeout_falls_back(self):
        source = sources.Gelbooru("secret", "private")
        async def slow(*args, **kwargs):
            await asyncio.sleep(1)
        with patch.object(source, "similar_tags", slow), patch("tag_help.API_BUDGET", .01):
            hints = await tag_help.suggestions(source, "smille", nsfw=True)
        self.assertEqual(hints[0], "smile")

    async def test_tag_api_auth_error_falls_back(self):
        source = sources.Gelbooru("secret", "private")
        with patch.object(source, "similar_tags", AsyncMock(side_effect=sources.SourceError("auth", "secret"))):
            hints = await tag_help.suggestions(source, "smille", nsfw=True)
        self.assertEqual(hints[0], "smile")

    async def test_tag_hint_limit_and_input_bound(self):
        self.assertLessEqual(len(await tag_help.suggestions(self.source, "", nsfw=True)), 25)
        self.assertEqual(await tag_help.suggestions(self.source, "a"*101, nsfw=True), [])
        self.assertEqual(await tag_help.suggestions(self.source, "@everyone", nsfw=True), [])

    async def test_status_missing_credentials_skips_network(self):
        with patch("sources.fetch_text", AsyncMock()) as fetch:
            result = await diagnostics.probe(self.source)
        fetch.assert_not_awaited()
        self.assertEqual(result.state, "not_configured")

    async def test_status_probe_is_cached_and_sanitized(self):
        source = sources.Gelbooru("API_SUPER_SECRET", "PRIVATE_ID")
        with patch("sources.fetch_text", AsyncMock(return_value='{"@attributes":{"count":0}}')) as fetch:
            first = await diagnostics.probe(source)
            second = await diagnostics.probe(source)
        self.assertEqual(first.state, "ok")
        self.assertEqual(first, second)
        fetch.assert_awaited_once()
        self.assertNotIn("API_SUPER_SECRET", diagnostics.health_text(first))
        self.assertNotIn("PRIVATE_ID", diagnostics.health_text(first))

    async def test_status_probe_rejects_html(self):
        with patch("sources.fetch_text", AsyncMock(return_value="<html>challenge</html>")):
            result = await diagnostics.probe(sources.Safebooru())
        self.assertEqual(result.state, "bad")

    async def test_tag_parser_accepts_safebooru_xml(self):
        xml = ('<?xml version="1.0"?><tags type="array">'
               '<tag name="landscape" count="300" type="0"/></tags>')
        self.assertEqual(sources.parse_tag_list(xml),
                         [{"name": "landscape", "count": "300", "type": "0"}])
        self.assertEqual(sources.parse_tag_list("<html>blocked</html>"), [])

    async def test_status_probe_uses_nonempty_known_query(self):
        async def fetch(url, params, **kwargs):
            self.assertIn("scenery", params["tags"])
            self.assertEqual(params["limit"], "1")
            return json.dumps([{"id": 123, "tags": "scenery", "rating": "safe"}])
        with patch("sources.fetch_text", fetch):
            self.assertEqual((await diagnostics.probe(sources.Safebooru())).state, "ok")

    async def test_first_and_next_both_send_art_even_with_late_focus(self):
        rows = [post(i, "1girl nude breasts large_breasts ass_focus" if i < 700
                     else "1girl nude breasts large_breasts") for i in range(1000)]
        async def fetch(source, tags, page, cursor=None):
            return rows[page*100:(page+1)*100], 1000
        async def payload(source, p, display, max_size):
            return {"content": f"art-{p['id']}"}, ""
        first, second = Interaction(), Interaction()
        with (patch("bot_gelbooru.random.random", return_value=0.1),
              patch("search.fetch_page", fetch), patch("delivery.build_booru_payload", payload)):
            await bot.run_booru_search(first, ("breasts",), self.source, bot.CooldownManager(5, 30))
            view = first.followup.send.call_args.kwargs["view"]
            await view.next_button.callback(second)
        self.assertEqual(first.followup.send.call_args_list[0].kwargs["content"], "art-0")
        self.assertEqual(second.followup.send.call_args_list[0].kwargs["content"], "art-700")
        self.assertIn("m0", bot.memory.recent("discord:1:100"))
        self.assertIn("m700", bot.memory.recent("discord:1:100"))
        second.followup.send.call_args.kwargs["view"].stop()

    async def test_status_probe_has_timeout(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(1)
        with patch("sources.fetch_text", slow), patch("diagnostics.PROBE_TIMEOUT", .01):
            result = await diagnostics.probe(sources.Safebooru())
        self.assertEqual(result.state, "timeout")

    async def test_status_data_is_scoped_to_channel(self):
        diagnostics.record_search("one", self.source, search.SearchResult([], fetched=10), 4)
        self.assertIsNone(diagnostics.last_search("two"))
        self.assertEqual(diagnostics.last_search("one")["fetched"], 10)

    async def test_new_commands_have_autocomplete(self):
        commands = {c.name: c for c in bot.bot._application_commands_to_add}
        self.assertIn("status", commands)
        for name in ("gelbooru", "konachan", "safebooru"):
            commands[name].from_callback(commands[name].callback)
            for option in commands[name].options.values():
                self.assertTrue(option.autocomplete)

    async def test_status_command_reply_is_private(self):
        interaction = Interaction(owner=99)
        bot._history_progress["discord:1:100"] = delivery.HistoryProgress(scanned=2350, restored=151)
        bot._recovered_booru_channels.add("discord:1:100")
        states = diagnostics.Health("ok", 1, time.monotonic())
        with patch("diagnostics.probe", AsyncMock(return_value=states)):
            await bot.status_command.callback(interaction)
        self.assertTrue(interaction.response.defer.call_args.kwargs["ephemeral"])
        self.assertTrue(interaction.followup.send.call_args.kwargs["ephemeral"])
        embed = interaction.followup.send.call_args.kwargs["embed"]
        history = next(f.value for f in embed.fields if f.name.startswith("История повторов"))
        self.assertIn("сверена", history)
        self.assertIn("2350", history)
        self.assertIn("151", history)


class HistorySQLTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"DATA_DIR": self.tmp.name})
        self.env.start()
        self.memory = ShownMemory(os.path.join(self.tmp.name, "history with space.sqlite3"))
        self.memory.load()
        self.index = SearchIndex(("history-test",))
        self.index.add([(f"m{i}", f"Gelbooru:{i}", json.dumps(post(i)), 1, 1, 0, 100-i, i)
                        for i in range(20)])

    def tearDown(self):
        self.index.close()
        self.memory.close()
        self.env.stop()
        self.tmp.cleanup()

    def test_sql_reference_avoids_temporary_history_copy(self):
        self.memory.remember("channel", "m0")
        seen = self.memory.search_history("channel")
        self.assertIsInstance(seen, HistoryView)
        candidates = self.index.candidates(seen)
        self.assertEqual(candidates[0]["id"], 1)
        self.assertEqual(self.index.db.execute("SELECT COUNT(*) FROM excluded").fetchone()[0], 0)

    def test_sql_history_matches_set_history(self):
        self.memory.remember("channel", "m0")
        self.memory.remember("channel", "Gelbooru:1")
        self.memory.failed("channel", {"m2"})
        self.memory.reserve("channel", {"m3"})
        self.memory.remember(LEGACY_SCOPE, "m4")
        self.memory.remember("other-channel", "m5")
        sql = self.index.candidates(self.memory.search_history("channel"))
        snapshot = self.index.candidates(self.memory.recent("channel"))
        self.assertEqual(list(sql), list(snapshot))
        self.assertEqual(sql[0]["id"], 5)
        self.assertEqual(sql.proven_count(0, 0, 5), 5)
        self.assertEqual(len(sql), 15)

    def test_sql_history_sees_new_reservations(self):
        candidates = self.index.candidates(self.memory.search_history("channel"))
        self.assertEqual(candidates[0]["id"], 0)
        self.memory.reserve("channel", {"m0"})
        self.assertEqual(candidates[0]["id"], 1)

    def test_failed_quarantine_expiry_is_respected(self):
        self.memory.failed("channel", {"m0"}, ttl=-1)
        candidates = self.index.candidates(self.memory.search_history("channel"))
        self.assertEqual(candidates[0]["id"], 0)

    def test_attached_history_is_read_only(self):
        self.index.candidates(self.memory.search_history("channel"))
        alias = next(iter(self.index.histories.values()))
        with self.assertRaises(sqlite3.OperationalError):
            self.index.db.execute(f'DELETE FROM "{alias}".shown')

    def test_in_memory_history_keeps_compatibility(self):
        memory = ShownMemory(":memory:")
        memory.remember("channel", "m0")
        self.assertEqual(memory.search_history("channel"), {"m0"})
        memory.close()

    def test_proven_count_does_not_hide_fallback(self):
        candidates = self.index.candidates(set())
        self.assertEqual(candidates.proven_count(0, 98, 5), 3)
        self.assertEqual([p["id"] for p in candidates[:4]], [0, 1, 2, 3])


if __name__ == "__main__":
    unittest.main()
