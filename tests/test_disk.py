from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from ah import disk, reap
from support import APPLY_DISABLED, apply_disabled
from test_reap import ReapFixture

Space = namedtuple("Space", "free")


class DiskTests(ReapFixture):
    def setUp(self):
        super().setUp()
        self.disk_usage = self.enterContext(patch("ah.disk.shutil.disk_usage", return_value=Space(1)))

    def cache(self, path, size=8192):
        cache = path / ".build"
        cache.mkdir()
        (cache / "cache").write_bytes(b"x" * size)
        return cache

    @apply_disabled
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
        self.skipTest(APPLY_DISABLED)
        self.assertEqual(disk.apply(plan)["items"][0]["result"], "skipped")
        self.assertTrue(cache.exists())
        self.assertTrue(target.exists())

    @apply_disabled
    def test_every_item_is_checked_against_its_own_fresh_hc_snapshot(self):
        for index in range(3):
            self.hc.add(f"t{index}", cwd=str(self.root))
        first = self.cache(self.path)
        other, _ = self.worktree("bigger")
        self.cache(other, 1024 * 1024)
        plan = disk.plan()
        listings = len(self.hc.called("ls"))
        self.disk_usage.side_effect = None
        self.disk_usage.return_value = Space(1)
        self.assertEqual([i["result"] for i in disk.apply(plan)["items"]], ["applied", "applied"])
        # Two snapshots per cache (the eligibility check and the one right before the deletion).
        self.assertEqual(len(self.hc.called("ls")) - listings, 4)
        self.assertFalse(first.exists())

    @apply_disabled
    def test_a_terminal_that_enters_a_later_worktree_stops_its_deletion(self):
        smaller = self.cache(self.path)
        other, _ = self.worktree("bigger")
        bigger = self.cache(other, 1024 * 1024)
        plan = disk.plan()
        self.assertEqual([Path(i["path"]).parent for i in plan["items"]], [other, self.path])  # largest first
        real = disk.reap._inactive
        seen = []

        def entering(path, view):
            seen.append(path)
            # After the first cache is gone, a terminal enters the second worktree between its two checks.
            if path == self.path and seen.count(self.path) == 2:
                self.hc.add("t77", cwd=str(self.path), foreground_cwd=str(self.path))
            return real(path, view)

        self.disk_usage.return_value = Space(1)
        with patch.object(disk.reap, "_inactive", entering):
            result = disk.apply(plan)
        self.assertEqual([i["result"] for i in result["items"]], ["applied", "skipped"])
        self.assertIn("live hc terminal", result["items"][1]["reason"])
        self.assertFalse(bigger.exists())
        self.assertTrue(smaller.exists())


class DiskCleanupDisabledTests(ReapFixture):
    def test_apply_refuses_after_import_and_removes_nothing(self):
        cache = self.path / ".build"
        cache.mkdir()
        (cache / "cache").write_bytes(b"x" * 4096)
        plan = disk.plan()
        with patch("ah.disk.shutil.rmtree") as rmtree, patch("ah.disk.shutil.disk_usage", return_value=Space(1)), \
                patch("os.rename") as rename, patch("shutil.move") as move:
            with self.assertRaisesRegex(reap.CleanupDisabled, r"disk apply disabled until Block B"):
                disk.apply(plan)
            with self.assertRaisesRegex(reap.CleanupDisabled, r"disabled until Block B"):
                disk._remove(dict(path=str(cache), action="remove-build-cache", run_id=self.run_id), {}, 0)
        for mock in (rmtree, rename, move):
            mock.assert_not_called()
        self.assertTrue((cache / "cache").exists())
