import json
import os
from pathlib import Path
import shutil

from ah import ledger, paths
from tests.support import IsolatedTest

IDS = dict(run_id="r", attempt_id="a", task_id="t")


def writer(barrier, i):
    barrier.wait()
    for j in range(30):
        ledger.append("start", run_id="r", task_id="t", attempt_id=f"{i}-{j}", name="x"*8192)


class LedgerTests(IsolatedTest):
    def test_private_ledger(self):
        previous = os.umask(0)
        try:
            ledger.append("start", **IDS)
        finally:
            os.umask(previous)
        self.assertEqual(paths.ledger().stat().st_mode & 0o777, 0o600)

    def test_end_status_and_outcomes(self):
        with self.assertRaises(ValueError):
            ledger.append("end", **IDS)
        for status in ("failed", "abandoned", "blocked", "completed", "reported"):
            ids = {**IDS, "attempt_id": status}
            ledger.append("start", **ids)
            ledger.append("end", **ids, status=status)
            event = list(ledger.read())[-1]
            self.assertEqual(event["status"], status)
            expected = status if status in ("failed", "abandoned", "blocked") else None
            self.assertEqual(event.get("outcome"), expected)
        self.assertEqual(ledger.stats()[0]["outcomes"], {"failed": 1, "abandoned": 1, "blocked": 1})

    def test_legacy_end_and_adjudication(self):
        for status in ("failed", "abandoned"):
            ids = {**IDS, "attempt_id": status}
            ledger.append("start", **ids)
            with paths.ledger().open("a") as f:
                f.write(json.dumps(dict(ids, ev="end", v=2, status=status)) + "\n")
        ledger.append("start", **IDS)
        ledger.append("end", **IDS, status="reported", outcome="blocked")
        self.assertEqual(ledger.stats()[0]["outcomes"], {"failed": 1, "abandoned": 1, "blocked": 1})
        ledger.append("outcome", **IDS, outcome="accepted")
        self.assertEqual(ledger.stats()[0]["outcomes"], {"failed": 1, "abandoned": 1, "accepted": 1})

    def test_effort_suffix(self):
        paths.ledger().write_text('{"model":"gemini-4-carbon-high"}\n')
        ledger.append("start", **IDS, model="gemini-4-carbon-medium")
        event = list(ledger.read())[-1]
        self.assertEqual((event["model"], event["effort"]), ("gemini-4-carbon", "medium"))
        self.assertEqual(ledger.stats()[0]["starts"], 2)

    def test_parallel(self):
        self.race(writer)
        rows = [json.loads(line) for line in paths.ledger().read_text().splitlines()]
        self.assertEqual(len(rows), 60)
        self.assertEqual({e["attempt_id"] for e in rows}, {f"{i}-{j}" for i in range(2) for j in range(30)})

    def test_fragment_and_events(self):
        fixture = Path(__file__).parent / "fixtures" / "ledger-v1.jsonl"
        shutil.copyfile(fixture, paths.ledger())
        rows = list(ledger.read())
        self.assertEqual(len(rows), 50)
        for row in rows:
            self.assertLessEqual(row.keys(), {"t", "provider", "account", "role", "model", "effort", "advisor"})
        self.assertTrue({"sonnet", "opus"} <= {r.get("model") for r in rows})
        ledger.append("start", **IDS, t="2026-12-01T10:00:00Z", model="opus",
                      role="routine", provider="anthropic")
        ledger.append("end", **IDS, status="reported", t="2026-12-01T11:00:15+01:00")
        ledger.append("outcome", **IDS, outcome="accepted")
        ledger.append("outcome", **IDS, outcome="accepted")
        rows = list(ledger.read())
        self.assertEqual(rows[50]["v"], 2)
        self.assertEqual(rows[50]["model"], "claude-opus-5-6")
        stats = ledger.stats()
        self.assertEqual(sum(r["starts"] for r in stats), 51)
        self.assertFalse({"sonnet", "opus"} & {r["model"] for r in stats})
        row = next(r for r in stats if r["timed"])
        self.assertEqual((row["starts"], row["seconds"], row["outcomes"]), (1, 15, {"accepted": 1}))  # the v1 "opus" row stays 5.5
        self.assertEqual(ledger.stats("2026-12-01")[0]["starts"], 1)
        self.assertFalse(ledger.stats("2026-12-02"))

    def test_v1_aliases_keep_their_old_model_and_effort_splits_rows(self):
        paths.ledger().write_text('{"model":"opus","effort":"high"}\n{"model":"sonnet","effort":"high"}\n')
        ledger.append("start", **IDS, model="opus", effort="medium")
        self.assertEqual({r["model"] for r in ledger.stats()},
                         {"claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-5-6"})
        self.assertEqual({(r["model"], r["effort"]) for r in ledger.stats(by_effort=True)},
                         {("claude-opus-5-5", "high"), ("claude-sonnet-5-5", "high"), ("claude-opus-5-6", "medium")})

    def test_effort_comes_from_a_v1_model_suffix(self):
        paths.ledger().write_text("".join(json.dumps({"model": m}) + "\n" for m in
                                          ("gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon")))
        self.assertEqual([r["effort"] for r in ledger.stats(by_effort=True)], ["?", "high", "medium"])

    def test_local_alias_and_snapshot(self):
        self.local_toml.write_text('[aliases]\ncustom="claude-haiku-5-5"\n')
        paths.ledger().write_text('{"model":"custom"}\n{"model":"haiku"}\n')
        events = ledger.read()
        next(events)
        ledger.append("start", **IDS, model="custom")
        self.assertEqual(len(list(events)), 1)
        self.assertEqual(list(ledger.read())[-1]["model"], "claude-haiku-5-5")
        self.assertEqual(ledger.stats()[0]["starts"], 3)

    def test_partial_tail_and_bad_rows(self):
        self.assertEqual(ledger.stats(), [])
        self.assertFalse(paths.ledger().exists())
        paths.ledger().write_bytes(b'{}\nnull\n\xff\n{"v":2}\n{"broken"')
        ledger.append("start", **IDS)
        self.assertEqual(len(list(ledger.read())), 2)
        with self.assertRaises(ValueError):
            ledger.append("unknown", **IDS)
        with self.assertRaises(ValueError):
            ledger.append("start", attempt_id="", run_id="r", task_id="t")
