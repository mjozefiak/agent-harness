"""The orchestrate skill (B6) stays short, complete and in step with the commands `ah` really has."""
import contextlib
import io
import re
from pathlib import Path

from ah import cli, paths
from support import IsolatedTest

SKILL = paths.ROOT / "skills" / "orchestrate" / "SKILL.md"


class SkillTest(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.text = SKILL.read_text()

    def commands(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["--help"])
        return set(re.search(r"\{([a-z,-]+)\}", out.getvalue()).group(1).split(","))

    def test_frontmatter_and_size(self):
        self.assertLessEqual(len(self.text.splitlines()), 250)
        head = self.text.split("---")[1]
        self.assertRegex(head, r"(?m)^name: orchestrate$")
        self.assertRegex(head, r"(?m)^description: .{40,}")
        self.assertIn("## Komendy", self.text)

    def test_every_ah_command_it_names_exists(self):
        named = set(re.findall(r"`ah ([a-z]+)\b", self.text)) | set(re.findall(r"\bah ([a-z]+) (?:--|[A-Z]|LIN|RUN|ATTEMPT|REPO|new|next|ls|show|send|check)", self.text))
        known = self.commands()
        self.assertTrue({"launch", "wait", "package", "commit", "worktree", "usage"} <= known)
        self.assertEqual(sorted(named - known), [])

    def test_owner_approval_before_sync_and_l0_recovery(self):
        flow = self.text.split("## Od pomysłu do ticketu")[1].split("## Pętla pracy")[0]
        steps = ["om-brainstorm", "om-ux-shape", "om-mockup-prototype", ".ai/prototypes/<funkcja>/",
                 "przeglądarce", "om-prepare-issue", "om-backlog", "--dry-run", "„ok”", "DoR",
                 "state:agent-ready", "state:needs-decision", "ah bridge sync --apply", "ah queue next"]
        positions = [flow.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))
        for term in ("hc label <adres> role=l0", "migracji `state.db`", "ponownie działające `ah wait`",
                     "stale: refresh", "budget check --fresh"):
            self.assertIn(term, self.text)

    def test_the_owner_rules_are_in_it(self):
        for rule in ("ah wait", "run_in_background", "pkill", "ah worktree new", "ah commit", "3 rund",
                     "retry_budget_per_ticket", "review_rounds_max", "AskUserQuestion", "kod wyjścia", "75",
                     "kontrakt", "hc kill", "mjozefiak", "scratchpad", "risk-high", "ah question ask"):
            self.assertIn(rule.lower(), self.text.lower(), rule)

    def test_it_is_a_replacement_not_a_copy_of_the_old_prompt(self):
        self.assertNotIn("lintel-launch --role", self.text)
        self.assertNotIn("lintel-done", self.text)
