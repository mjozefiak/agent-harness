"""`ah` runs its tools by their `[clients]` paths, not through whatever PATH its caller has."""
import os
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from ah import config, launch, paths, state, wait
from ah.meters import agy
from support import HcTest, IsolatedTest

LAUNCHD_PATH = "/usr/bin:/bin"  # what `ah-supervisor` gets from launchd: no hc, no agy


class ClientPathTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, HOME=str(self.root / "home")))

    def test_defaults_come_from_providers_toml_and_expand_the_home_directory(self):
        self.assertEqual(config.client_path("hc"), str(self.root / "home/.local/bin/hc"))
        self.assertEqual(config.client_path("opencode"), "/opt/homebrew/bin/opencode")
        self.assertEqual(config.client_path("ah"), str(paths.ROOT / "bin/ah"))

    def test_local_settings_override_and_the_same_value_reaches_the_loaded_config(self):
        (self.root / "ah-local.toml").write_text('[clients]\nhc = "/tools/bin/hc"\nagy = "~/gemini/agy"\n')
        self.assertEqual(config.client_path("hc"), "/tools/bin/hc")
        self.assertEqual(config.client_path("agy"), str(self.root / "home/gemini/agy"))
        cfg = config.load()
        self.assertEqual(config.client_path("hc", cfg), "/tools/bin/hc")
        self.assertEqual(config.client_path("agy", cfg), config.client_path("agy"))

    def test_the_same_validation_applies_without_loading_the_rest_of_the_configuration(self):
        for bad in ('hc = "/tools/bin/herdr"', 'agy = "agy"', 'agy = "../agy"', 'ah = "/x/y:z/ah"', 'rm = "/bin/rm"'):
            (self.root / "ah-local.toml").write_text(f"[clients]\n{bad}\n")
            with self.subTest(bad), self.assertRaises(config.ConfigError):
                config.client_path("hc")
        # An unrelated mistake elsewhere must not stop an hc call in the middle of a cleanup.
        (self.root / "ah-local.toml").write_text('[roles]\nimpl = "typo"\n')
        self.assertEqual(config.client_path("hc"), str(self.root / "home/.local/bin/hc"))
        with self.assertRaises(config.ConfigError):
            config.load()

    def test_an_unknown_client_is_an_error(self):
        with self.assertRaises(config.ConfigError):
            config.client_path("curl")


class OwnProcessTests(HcTest):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, PATH=LAUNCHD_PATH))

    def test_wait_and_hc_calls_work_from_a_bare_launchd_path(self):
        self.assertIsNone(shutil.which("hc"))
        self.hc.add("t5", attempt="a_1", cwd="/")
        self.assertEqual([row["address"] for row in wait.terminals()], ["t5"])
        self.assertEqual(wait.hc("ls", "--json").count("t5"), 1)

    def test_the_event_streams_use_the_configured_hc_too(self):
        events = wait._Events(["a_1"])
        try:
            events._open()
            self.assertEqual(len(events.processes), 1)
            self.assertEqual(events.processes["a_1"].args[0], str(self.hc.dir / "hc"))
        finally:
            events.close()

    def test_a_missing_or_unconfigured_hc_is_an_hc_error(self):
        (self.root / "ah-local.toml").write_text('[clients]\nhc = "/nonexistent/bin/hc"\n')
        with self.assertRaises(wait.HcError):
            wait.hc("ls")
        (self.root / "ah-local.toml").write_text('[clients]\nhc = "hc"\n')
        with self.assertRaisesRegex(wait.HcError, "not configured"):
            wait.hc("ls")

    def test_the_agy_meter_uses_the_configured_agy_not_the_one_on_path(self):
        bin_dir = self.root / "on-path"
        bin_dir.mkdir()
        decoy = bin_dir / "agy"
        decoy.write_text("#!/bin/sh\necho decoy\n")
        decoy.chmod(0o755)
        (self.root / "ah-local.toml").write_text(
            f'[clients]\nhc = "{self.hc.dir / "hc"}"\nagy = "{self.root / "missing" / "agy"}"\n')
        with patch.dict(os.environ, PATH=f"{bin_dir}:{LAUNCHD_PATH}"):
            meter = agy.read()
        self.assertFalse(meter.ok)
        self.assertEqual(meter.error, "agy unavailable (FileNotFoundError)")

    def test_the_agy_meter_runs_exactly_the_configured_path(self):
        (self.root / "ah-local.toml").write_text('[clients]\nagy = "/opt/gemini/agy"\n')
        with patch.object(agy.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 1, "", "")) as run:
            agy.read()
        self.assertEqual(run.call_args.args[0], ["/opt/gemini/agy", "usage", "--json"])

    def test_the_hc_command_line_of_a_launch_starts_the_configured_binary(self):
        route = type("Route", (), dict(command=type("C", (), dict(cwd=Path("/w"), unset_env=[], env={}, argv=["x"])),
                                        provider="p", account="a", model="m", effort=None))
        argv = launch._hc_argv(route, "impl", "name", None, "a_1")
        self.assertEqual(argv[0], str(self.hc.dir / "hc"))


class NoLiteralToolNamesTests(IsolatedTest):
    def test_launch_wait_meters_and_cleanup_never_name_a_client_as_the_program(self):
        literal = re.compile(r'(?<![\w\]\)])\[\s*"(?:hc|agy|codex|claude|opencode)"')
        offenders = []
        for source in sorted((paths.ROOT / "ah").rglob("*.py")):
            for number, line in enumerate(source.read_text().splitlines(), 1):
                if literal.search(line) and "config.client_path" not in line:
                    offenders.append(f"{source.relative_to(paths.ROOT)}:{number}: {line.strip()}")
        self.assertEqual(offenders, [])
