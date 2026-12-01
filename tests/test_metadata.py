import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ps5rpc


class TitleNameTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cache_path = Path(self.temp.name) / "games.json"
        self.cache_patch = patch.object(ps5rpc, "CACHE", self.cache_path)
        self.cache_patch.start()
        ps5rpc._tried.clear()

    def tearDown(self):
        self.cache_patch.stop()
        self.temp.cleanup()
        ps5rpc._tried.clear()

    def test_title_identifiers_are_not_valid_game_names(self):
        for value in (
            "PPSA12345",
            "CUSA04013_00",
            "UP0001-CUSA04013_00-TITANFALL2000000",
            "Grand Theft Auto VI (PPSA12345)",
        ):
            with self.subTest(value=value):
                self.assertIsNone(ps5rpc.safe_game_name(value))

        self.assertIsNone(ps5rpc.safe_game_name("PPSA12345", "ppsa12345"))
        self.assertEqual(ps5rpc.safe_game_name("  Grand   Theft Auto VI  "), "Grand Theft Auto VI")

    def test_invalid_cached_name_does_not_short_circuit_metadata_lookup(self):
        title_id = "PPSA12345"
        self.cache_path.write_text(json.dumps({
            title_id: {"name": title_id, "image": "https://example.test/cover.png"},
        }), encoding="utf-8")
        with patch.object(ps5rpc, "from_store", return_value=("Grand Theft Auto VI", "https://example.test/gta.png")) as store:
            with patch.object(ps5rpc, "from_console") as console:
                name, image = ps5rpc.lookup(ps5rpc.DEFAULTS, "192.168.1.2", title_id, "UP0001")

        self.assertEqual((name, image), ("Grand Theft Auto VI", "https://example.test/gta.png"))
        store.assert_called_once()
        console.assert_not_called()
        self.assertEqual(json.loads(self.cache_path.read_text(encoding="utf-8"))[title_id]["name"], name)

    def test_unavailable_or_identifier_metadata_uses_neutral_name(self):
        title_id = "PPSA12345"
        with patch.object(ps5rpc, "from_store", return_value=(title_id, None)):
            with patch.object(ps5rpc, "from_playstation_catalog", return_value=(None, None)):
                with patch.object(ps5rpc, "from_console", return_value=("UP0001-CUSA04013_00-TITANFALL2000000", None)):
                    name, image = ps5rpc.lookup(ps5rpc.DEFAULTS, "192.168.1.2", title_id, "UP0001")

        self.assertEqual(name, ps5rpc.UNKNOWN_GAME)
        self.assertIsNone(image)
        self.assertNotIn(title_id, name)

    def test_playstation_catalog_resolves_name_and_cover_by_title_id(self):
        image_url = "https://image.api.playstation.com/example/square-cover.png"
        responses = [
            [{"id": 1234, "titleIds": ["PPSA12345_00"]}],
            {
                "nameEn": "Example Game",
                "media": {"images": [
                    {"type": "BACKGROUND_LAYER_ART", "url": "https://image.api.playstation.com/example/bg.jpg"},
                    {"type": "GAMEHUB_COVER_ART", "url": "https://image.api.playstation.com/example/wide-cover.png"},
                    {"type": "MASTER", "url": image_url},
                ]},
            },
        ]
        with patch.object(ps5rpc, "get_json", side_effect=responses) as get_json:
            name, image = ps5rpc.from_playstation_catalog("PPSA12345")

        self.assertEqual((name, image), ("Example Game", image_url))
        self.assertIn("/titles/PPSA12345_00/concepts", get_json.call_args_list[0].args[0])

    def test_lookup_uses_playstation_catalog_cover_before_optional_upload(self):
        title_id = "PPSA12345"
        image_url = "https://image.api.playstation.com/example/cover.png"
        with patch.object(ps5rpc, "from_store", return_value=("Example Game", None)):
            with patch.object(ps5rpc, "from_playstation_catalog", return_value=("Example Game", image_url)):
                with patch.object(ps5rpc, "from_console") as console:
                    name, image = ps5rpc.lookup(ps5rpc.DEFAULTS, "192.168.1.2", title_id, "UP0001")

        self.assertEqual((name, image), ("Example Game", image_url))
        console.assert_not_called()

    def test_public_title_catalog_resolves_short_and_region_specific_ids(self):
        self.cache_path.write_text(json.dumps({}), encoding="utf-8")
        catalog_path = self.cache_path.with_name("ps5-titles.tsv")
        catalog_path.write_text(
            "titleId\tconceptId\tname\tcontentId\tregion\tpublisherId\n"
            "PPSA12345_00\t100\tJuego\tJP1234-PPSA12345_00-GAME\tJP\tJP1234\n"
            "PPSA12345_00\t100\tExample Game\tUP1234-PPSA12345_00-GAME\tUP\tUP1234\n",
            encoding="utf-8",
        )
        with patch.object(ps5rpc, "TITLE_CATALOG_CACHE", catalog_path):
            with patch.object(ps5rpc.urllib.request, "urlopen") as urlopen:
                self.assertEqual(ps5rpc.from_title_catalog("PPSA12345"), "Example Game")
                urlopen.assert_not_called()

    def test_public_catalog_is_a_last_resort_before_generic_fallback(self):
        title_id = "PPSA12345"
        catalog_path = self.cache_path.with_name("ps5-titles.tsv")
        catalog_path.write_text(
            "titleId\tconceptId\tname\tcontentId\tregion\tpublisherId\n"
            "PPSA12345_00\t100\tGrand Theft Auto VI\tUP1234-PPSA12345_00-GAME\tUP\tUP1234\n",
            encoding="utf-8",
        )
        with patch.object(ps5rpc, "TITLE_CATALOG_CACHE", catalog_path):
            with patch.object(ps5rpc, "from_store", return_value=(None, None)):
                with patch.object(ps5rpc, "from_playstation_catalog", return_value=(None, None)):
                    with patch.object(ps5rpc, "from_console", return_value=(None, None)):
                        with patch.object(ps5rpc, "from_steam", return_value=None):
                            name, _ = ps5rpc.lookup(ps5rpc.DEFAULTS, "192.168.1.2", title_id, None)

        self.assertEqual(name, "Grand Theft Auto VI")

    def test_transient_lookup_failure_is_retried_after_backoff(self):
        title_id = "PPSA12345"
        with patch.object(ps5rpc, "from_store", return_value=(None, None)):
            with patch.object(ps5rpc, "from_playstation_catalog", return_value=(None, None)):
                with patch.object(ps5rpc, "from_console", side_effect=[(None, None), ("Grand Theft Auto VI", None)]) as console:
                    with patch.object(ps5rpc, "from_steam", return_value=None):
                        with patch.object(ps5rpc.time, "monotonic", side_effect=[100, 101, 100 + ps5rpc.LOOKUP_RETRY_SECONDS + 1, 100 + ps5rpc.LOOKUP_RETRY_SECONDS + 1]):
                            first = ps5rpc.lookup(ps5rpc.DEFAULTS, "192.168.1.2", title_id, None)
                            second = ps5rpc.lookup(ps5rpc.DEFAULTS, "192.168.1.2", title_id, None)
                            third = ps5rpc.lookup(ps5rpc.DEFAULTS, "192.168.1.2", title_id, None)

        self.assertEqual(first[0], ps5rpc.UNKNOWN_GAME)
        self.assertEqual(second[0], ps5rpc.UNKNOWN_GAME)
        self.assertEqual(third[0], "Grand Theft Auto VI")
        self.assertEqual(console.call_count, 2)

    def test_discord_payload_never_contains_raw_title_id(self):
        title_id = "PPSA12345"
        published = {}

        class FakeRpc:
            def update(self, **kwargs):
                published.update(kwargs)

        client = ps5rpc.Discord(dict(ps5rpc.DEFAULTS))
        self.addCleanup(client.loop.close)
        client.rpc = FakeRpc()
        client.ensure = lambda: True

        with patch.object(ps5rpc, "lookup", return_value=(title_id, "https://example.test/cover.png")):
            client.apply("192.168.1.2", "game", title_id, None)

        self.assertEqual(published["details"], ps5rpc.UNKNOWN_GAME)
        self.assertEqual(published["large_text"], ps5rpc.UNKNOWN_GAME)
        self.assertEqual(published["name"], "PlayStation")
        self.assertEqual(published["small_image"], ps5rpc.DEFAULTS["fallback_image"])
        self.assertNotIn("state", published)
        self.assertNotIn(title_id, repr(published))

    def test_idle_mode_clears_presence_by_default(self):
        class FakeRpc:
            cleared = False

            def clear(self):
                self.cleared = True

        client = ps5rpc.Discord(dict(ps5rpc.DEFAULTS))
        self.addCleanup(client.loop.close)
        client.rpc = FakeRpc()
        client.ensure = lambda: True

        client.apply("192.168.1.2", "idle", None, None)

        self.assertTrue(client.rpc.cleared)
        self.assertEqual(client.status, "Idle")

    def test_optional_home_presence_has_no_duplicate_console_line(self):
        published = {}

        class FakeRpc:
            def update(self, **kwargs):
                published.update(kwargs)

        cfg = dict(ps5rpc.DEFAULTS, idle_mode="home")
        client = ps5rpc.Discord(cfg)
        self.addCleanup(client.loop.close)
        client.rpc = FakeRpc()
        client.ensure = lambda: True

        client.apply("192.168.1.2", "idle", None, None)

        self.assertEqual(published["name"], "PlayStation")
        self.assertEqual(published["details"], "On the home screen")
        self.assertNotIn("state", published)

    def test_artwork_refresh_does_not_restart_the_game_timer(self):
        updates = []

        class FakeRpc:
            def update(self, **kwargs):
                updates.append(kwargs)

        client = ps5rpc.Discord(dict(ps5rpc.DEFAULTS))
        self.addCleanup(client.loop.close)
        client.rpc = FakeRpc()
        client.ensure = lambda: True

        with patch.object(ps5rpc, "lookup", return_value=("Example Game", "https://image.api.playstation.com/example/cover.png")):
            with patch.object(ps5rpc.time, "monotonic", side_effect=[1000, 1001, 1301, 1302]):
                with patch.object(ps5rpc.time, "time", side_effect=[5000, 6000]):
                    client.apply("192.168.1.2", "game", "PPSA12345", None)
                    client.last_game_lookup = 0
                    client.apply("192.168.1.2", "game", "PPSA12345", None)

        self.assertEqual([update["start"] for update in updates], [5000, 5000])
        self.assertEqual(updates[-1]["large_image"], "https://image.api.playstation.com/example/cover.png")

    def test_auto_discovery_falls_back_to_payload_loader_scan(self):
        cfg = {"console_ip": ""}
        ps5rpc._auto_find["last"] = 0
        with patch.object(ps5rpc, "scan_lan", return_value=["192.168.1.50"]) as scan:
            with patch.object(ps5rpc, "save_config") as save:
                self.assertEqual(ps5rpc.resolve_ip(cfg), "192.168.1.50")

        scan.assert_called_once_with(timeout=0.35)
        save.assert_called_once_with(cfg)
        self.assertEqual(cfg["console_ip"], "192.168.1.50")


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp.name) / "config.json"
        self.config_patch = patch.object(ps5rpc, "CONFIG", self.config_path)
        self.config_patch.start()

    def tearDown(self):
        self.config_patch.stop()
        self.temp.cleanup()

    def test_config_rejects_invalid_ip_poll_interval_and_autostart_types(self):
        self.config_path.write_text(json.dumps({
            "console_ip": "999.1.1.1",
            "poll_seconds": 1,
            "autostart": "false",
        }), encoding="utf-8")

        cfg = ps5rpc.load_config()

        self.assertEqual(cfg["console_ip"], "")
        self.assertEqual(cfg["poll_seconds"], ps5rpc.DEFAULTS["poll_seconds"])
        self.assertIs(cfg["autostart"], ps5rpc.DEFAULTS["autostart"])

    def test_config_accepts_canonical_ipv4_and_integer_poll_interval_string(self):
        self.config_path.write_text(json.dumps({
            "console_ip": " 192.168.1.50 ",
            "poll_seconds": "30",
            "autostart": False,
        }), encoding="utf-8")

        cfg = ps5rpc.load_config()

        self.assertEqual(cfg["console_ip"], "192.168.1.50")
        self.assertEqual(cfg["poll_seconds"], 30)
        self.assertFalse(cfg["autostart"])

    def test_autostart_preference_is_saved_and_rolled_back_if_registry_update_fails(self):
        cfg = dict(ps5rpc.DEFAULTS)
        with patch.object(ps5rpc, "save_config") as save:
            with patch.object(ps5rpc, "set_autostart", return_value=True):
                self.assertTrue(ps5rpc.update_autostart_setting(cfg, False))
        self.assertFalse(cfg["autostart"])
        self.assertEqual(save.call_args.args[0]["autostart"], False)

        with patch.object(ps5rpc, "save_config") as save:
            with patch.object(ps5rpc, "set_autostart", return_value=False):
                self.assertFalse(ps5rpc.update_autostart_setting(cfg, True))
        self.assertFalse(cfg["autostart"])
        self.assertEqual(save.call_count, 2)
        self.assertEqual(save.call_args.args[0]["autostart"], False)

    def test_worker_does_not_resolve_console_twice_per_poll(self):
        cfg = dict(ps5rpc.DEFAULTS, console_ip="192.168.1.50")
        applied = []

        class FakeDiscord:
            def __init__(self, _cfg):
                pass

            def apply(self, *args):
                applied.append(args)

            def close(self):
                pass

        class OneCycleStop:
            stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _seconds):
                self.stopped = True

        with patch.object(ps5rpc, "Discord", FakeDiscord):
            with patch.object(ps5rpc, "poll", return_value=("off", None, None)) as poll:
                with patch.object(ps5rpc, "resolve_ip") as resolve:
                    ps5rpc.worker(cfg, lambda _status: None, OneCycleStop())

        poll.assert_called_once_with(cfg)
        resolve.assert_not_called()
        self.assertEqual(applied[0][0], "192.168.1.50")


if __name__ == "__main__":
    unittest.main()
