"""The orchestrate skill (B6) stays short, complete and in step with the commands `ah` really has."""
import contextlib
import io
import re
from pathlib import Path

from ah import cli, paths
from support import IsolatedTest

SKILL = paths.ROOT / "skills" / "orchestrate" / "SKILL.md"
# Commands of the other Block B streams: documented in the skill, merged separately.
PENDING = {"queue", "bridge", "decision", "question", "supervise", "retry"}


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

    def test_every_ah_command_it_names_exists_or_is_pending(self):
        named = set(re.findall(r"`ah ([a-z]+)\b", self.text)) | set(re.findall(r"\bah ([a-z]+) (?:--|[A-Z]|LIN|RUN|ATTEMPT|REPO|new|next|ls|show|send|check)", self.text))
        known = self.commands()
        self.assertTrue({"launch", "wait", "package", "commit", "worktree", "usage"} <= known)
        self.assertEqual(sorted(named - known - PENDING), [])
        self.assertTrue(PENDING & named)

    def test_the_owner_rules_are_in_it(self):
        for rule in ("ah wait", "run_in_background", "pkill", "ah worktree new", "ah commit", "3 rund",
                     "retry_budget_per_ticket", "review_rounds_max", "AskUserQuestion", "kod wyjścia", "75",
                     "kontrakt", "hc kill", "mjozefiak", "scratchpad", "risk-high", "ah question ask"):
            self.assertIn(rule.lower(), self.text.lower(), rule)

    def test_it_is_a_replacement_not_a_copy_of_the_old_prompt(self):
        self.assertNotIn("lintel-launch --role", self.text)
        self.assertNotIn("lintel-done", self.text)
