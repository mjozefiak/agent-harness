from collections import namedtuple
from unittest.mock import patch

from ah import disk
from test_reap import ReapFixture

Space = namedtuple("Space", "free")


class DiskTests(ReapFixture):
    def setUp(self):
        super().setUp()
        self.disk_usage = self.enterContext(patch("ah.disk.shutil.disk_usage", return_value=Space(1)))
        self.enterContext(patch("ah.disk.terminals", return_value=[]))

    def cache(self, path, size=8192):
        cache = path / ".build"
        cache.mkdir()
        (cache / "cache").write_bytes(b"x" * size)
        return cache

    def test_plan_largest_first_and_apply_stops_at_target(self):
        smaller = self.cache(self.path)
        other, _ = self.worktree("bigger")
        bigger = self.cache(other, 1024 * 1024)
        plan = disk.plan()
        self.assertEqual([i["path"] for i in plan["items"]], [str(bigger), str(smaller)])
        self.assertTrue(smaller.exists() and bigger.exists())
        self.disk_usage.side_effect = [Space(1), Space(1), Space(30 * 10**9), Space(30 * 10**9)]
        result = disk.apply(plan)
        self.assertEqual([i["result"] for i in result["items"]], ["applied", "skipped"])
        self.assertFalse(bigger.exists())
        self.assertTrue(smaller.exists())

    def test_does_not_touch_symlink_tracked_cache_or_when_free_space_recovers(self):
        target = self.root / "keep"
        target.mkdir()
        cache = self.path / ".build"
        cache.symlink_to(target, target_is_directory=True)
        self.assertFalse(disk.plan()["items"][0]["safe"])
        cache.unlink()
        self.cache(self.path)
        self.tracked_cache = ".build/tracked\0"
        self.assertFalse(disk.plan()["items"][0]["safe"])
        self.tracked_cache = ""
        plan = disk.plan()
        self.disk_usage.return_value = Space(25 * 10**9)
        self.assertEqual(disk.plan()["items"], [])
        self.assertEqual(disk.apply(plan)["items"][0]["result"], "skipped")
        self.assertTrue(cache.exists())
        self.assertTrue(target.exists())
