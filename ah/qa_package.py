"""Receiving package for the owner (HARNESS-v3 B5): one built, signed and described Lintel-QA.app.

`ah package build --block LIN-124 | --pr lintel#412` collects the merged commits of a block (or one
PR) from a `PackageSource`, builds the QA app under the build lock, verifies its signature, starts it
once under the QA lock, and writes `<state dir>/packages/<block>-<UTC>/` with the app, `card.md`
(from `templates/test-card.md`) and `package.json`. With a locked or unknown screen nothing is
built: the request is recorded as `deferred` (exit code 75) for the supervisor to retry."""
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol

from . import commit, config, locks, paths, reap, state, worktree

EXIT_DEFERRED = 75  # EX_TEMPFAIL: nothing is wrong, try again when the reason is gone
REASONS = ("screen_locked", "screen_unknown", "build_slot_busy", "qa_lock_busy")
RESUME = {"screen_locked": "screen_unlocked", "screen_unknown": "screen_unlocked",
          "build_slot_busy": "build_slot_free", "qa_lock_busy": "qa_lock_free"}
APP_NAME = "Lintel-QA.app"
_SHA = re.compile(r"[0-9a-f]{40}")
_BLOCK = re.compile(r"[A-Z][A-Z0-9]*-[0-9]+")
_PR = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)#([1-9][0-9]*)")
_MAX_SHOTS = 40
_IMAGES = {".png", ".jpg", ".jpeg"}
_DEFAULTS = dict(app_repo="lintel", app_script="scripts/make-app.sh", lock_timeout=3600,
                 smoke=True, smoke_quit_after=6, preview_url="")


class PackageError(ValueError):
    """The request cannot be turned into a package; nothing about it will change by waiting."""


class Deferred(Exception):
    """Nothing is wrong, but the package cannot be built now."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason, self.detail = reason, detail


@dataclass(frozen=True)
class Ticket:
    key: str                      # Linear key, e.g. LIN-125
    title: str
    repo: str                     # key in config/repos, e.g. lintel
    sha: str                      # merge commit of a closed ticket or a merged PR
    pr: int | None = None
    body: str = ""                # PR description: untrusted text
    artifacts: str | None = None  # directory with QA evidence (screenshots)
    preview_url: str | None = None

    def check(self) -> "Ticket":
        if not (isinstance(self.key, str) and _BLOCK.fullmatch(self.key) and isinstance(self.title, str)
                and isinstance(self.body, str) and (self.artifacts is None or isinstance(self.artifacts, str))
                and isinstance(self.repo, str) and isinstance(self.sha, str)
                and _SHA.fullmatch(self.sha)):
            raise PackageError("invalid ticket: Linear key, text, repo and a 40-digit commit are required")
        if self.preview_url is not None and not config.valid_preview_url(self.preview_url):
            raise PackageError(f"invalid preview_url for {self.key}: expected HTTPS without credentials")
        if self.pr is not None and (type(self.pr) is not int or self.pr < 1):
            raise PackageError(f"invalid PR number for {self.key}")
        return self


class PackageSource(Protocol):
    """Read-only ticket and PR data for a receiving package."""

    def block(self, key: str) -> list[Ticket]:
        """Closed tickets of the block `key` (e.g. LIN-124) with the commit each one landed as."""

    def pull_request(self, repo: str, number: int) -> Ticket:
        """One PR of the repository `repo` (a config key) with its merge commit."""


class BridgeSource:
    """Take a local snapshot first. No GitHub request holds a database transaction."""

    def __init__(self, cfg):
        self.repos = cfg["repos"]
        self.gh = config.client_path("gh", cfg)

    def block(self, key):
        with state.readonly() as db:
            if not state.has_table(db, "tickets"):
                raise PackageError("no tickets. Run ah bridge sync --apply")
            rows = db.execute("""SELECT c.linear_id, c.title, c.repo, c.gh_pr FROM tickets b
                                 LEFT JOIN tickets c ON c.parent_id=b.linear_id AND c.state='accepted'
                                 WHERE b.linear_id=? AND b.is_block=1 ORDER BY c.linear_id""",
                              (key,)).fetchall()
        if not rows:
            raise PackageError(f"unknown block {key}. Run ah bridge sync --apply")
        return [self._ticket(row) for row in rows if row["linear_id"] is not None]

    def pull_request(self, repo, number):
        rows = []
        with state.readonly() as db:
            if state.has_table(db, "tickets"):
                rows = db.execute("""SELECT linear_id, title, repo, gh_pr FROM tickets
                                     WHERE repo=? AND gh_pr=?""", (repo, number)).fetchall()
        if len(rows) != 1:
            raise PackageError(f"{repo}#{number}: expected one linked ticket. Check ah bridge sync --apply")
        return self._ticket(rows[0])

    def _ticket(self, row):
        key, repo, number = row["linear_id"], row["repo"], row["gh_pr"]
        if type(number) is not int or number < 1:
            raise PackageError(f"{key}: no linked PR. Check ah bridge sync --apply")
        if repo not in self.repos:
            raise PackageError(f"{key}: unknown repository")
        settings = self.repos[repo]
        ref = f"{key} ({repo}#{number})"
        env = commit.gh_environment(settings)
        token = commit._token(settings, gh=self.gh)
        if not token:
            raise PackageError(f"{ref}: no gh token for the repository account")
        env["GH_TOKEN"] = token
        command = [self.gh, "pr", "view", str(number), "-R", settings["github"],
                   "--json", "mergeCommit,body,headRefOid,state"]
        try:
            data = json.loads(reap._external(command, "gh pr view", env=env).stdout)
        except ValueError:
            raise PackageError(f"{ref}: cannot read PR with gh pr view") from None
        if not isinstance(data, dict) or data.get("state") != "MERGED":
            raise PackageError(f"{ref}: PR is not merged")
        merge = data.get("mergeCommit")
        sha = merge.get("oid") if isinstance(merge, dict) else None
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise PackageError(f"{ref}: missing or invalid merge commit")
        return Ticket(key, row["title"], repo, sha, number, body=data.get("body") or "")


class StaticSource:
    """A PackageSource over fixed data for tests and --source-file."""

    def __init__(self, blocks: dict | None = None, pulls: dict | None = None):
        self.blocks, self.pulls = blocks or {}, pulls or {}

    @classmethod
    def from_file(cls, path: str) -> "StaticSource":
        try:
            data = json.loads(Path(path).read_text())
            blocks = {k: [Ticket(**t) for t in v] for k, v in data.get("blocks", {}).items()}
            pulls = {k: Ticket(**v) for k, v in data.get("pulls", {}).items()}
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise PackageError(f"unreadable source file ({type(exc).__name__})") from None
        return cls(blocks, pulls)

    def block(self, key):
        if key not in self.blocks:
            raise PackageError(f"unknown block {key}")
        return list(self.blocks[key])

    def pull_request(self, repo, number):
        ref = f"{repo}#{number}"
        if ref not in self.pulls:
            raise PackageError(f"unknown pull request {ref}")
        return self.pulls[ref]


@dataclass(frozen=True)
class Request:
    kind: str   # block | pr
    key: str    # LIN-124 | lintel#412

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.key}"

    @property
    def label(self) -> str:
        return self.key if self.kind == "block" else "pr-" + self.key.replace("#", "-")


def parse_request(block: str | None = None, pr: str | None = None) -> Request:
    if bool(block) == bool(pr):
        raise PackageError("give exactly one of --block and --pr")
    if block:
        if not _BLOCK.fullmatch(block):
            raise PackageError("a block is a Linear key such as LIN-124")
        return Request("block", block)
    if not _PR.fullmatch(pr):
        raise PackageError("a pull request is <repo>#<number>, for example lintel#412")
    return Request("pr", pr)


@dataclass
class Tools:
    """Everything that touches the machine, so tests can replace it."""
    run: Callable = None       # (argv) -> (returncode, output)
    hold: Callable = None     # (kind, repo, timeout, program) -> lock context
    execute: Callable = None  # (command, timeout=...) -> returncode
    screen: Callable = None    # () -> True locked / False unlocked / None unknown
    new_worktree: Callable = None  # (repo, branch, base, run_id=...) -> Path
    clock: Callable = None     # () -> aware UTC datetime

    def __post_init__(self):
        self.run = self.run or _run
        self.hold = self.hold or locks.hold
        self.execute = self.execute or locks.execute
        self.screen = self.screen or locks._screen_locked
        self.new_worktree = self.new_worktree or worktree.new
        self.clock = self.clock or (lambda: datetime.now(timezone.utc))


def _run(argv, timeout=120):
    env = reap._git_env()
    try:
        proc = subprocess.run(argv, text=True, capture_output=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PackageError(f"{os.path.basename(argv[0])} could not run ({type(exc).__name__})") from None
    return proc.returncode, proc.stdout + proc.stderr


def settings(cfg: dict) -> dict:
    section = {**_DEFAULTS, **cfg.get("pkg", {})}
    section["_repos"] = cfg["repos"]
    return section


# -- text helpers ------------------------------------------------------------------------------

def _clean(text, limit=200) -> str:
    """One line of untrusted text: no control characters, bounded."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text)).strip()
    text = re.sub(r"/Users/[^/\s]+", "~", text, flags=re.I)
    text = text.replace("<", "&lt;").replace("![", "&#33;[")
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _heading(line):
    m = re.match(r"(#{1,6})\s+(.*?)\s*#*\s*$", line)
    return (len(m.group(1)), m.group(2).strip().lower()) if m else None


def _section(body: str, names: tuple[str, ...]) -> list[str]:
    """Lines under the first heading whose text starts with one of `names`, up to the next heading
    of the same or a higher level."""
    lines = re.sub(r"<!--.*?(?:-->|$)", "", body or "", flags=re.S).splitlines()
    for i, line in enumerate(lines):
        h = _heading(line)
        if h and h[1].startswith(names):
            out = []
            for follow in lines[i + 1:]:
                f = _heading(follow)
                if f and f[0] <= h[0]:
                    break
                out.append(follow)
            return out
    return []


_ITEM = re.compile(r"\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.+)")
_TEST = ("test plan", "testing", "how to test", "scenario", "scenariusz", "plan test", "jak test")
_SUMMARY = ("summary", "podsumowanie", "what changed", "co się zmieniło", "co sie zmienilo",
            "zmiany", "changes", "description", "opis")


def scenarios(body: str) -> list[str]:
    return [_clean(m.group(1), 300) for line in _section(body, _TEST) if (m := _ITEM.fullmatch(line))]


def summary(body: str) -> str:
    text = " ".join(_clean(line, 300) for line in _section(body, _SUMMARY) if line.strip())
    return _clean(text, 500)


# -- card --------------------------------------------------------------------------------------

def _shots(ticket: Ticket, target: Path) -> list[tuple[str, str | None, str | None]]:
    """Copy light/dark screenshots of the ticket's QA artifacts; rows of (name, light, dark)."""
    if not ticket.artifacts:
        return []
    root = Path(ticket.artifacts)
    if not root.is_dir():
        return []
    found, copied = {}, 0
    for path in sorted(root.rglob("*")):
        if (copied >= 2 * _MAX_SHOTS or path.suffix.lower() not in _IMAGES or path.is_symlink()
                or not path.is_file() or not path.resolve().is_relative_to(root.resolve())
                or len(path.relative_to(root).parts) > 3):
            continue
        theme = re.search(r"(?i)(?<![a-z])(light|dark)(?![a-z])", path.stem)
        if theme is None:
            continue
        name = re.sub(r"(?i)[-_.]*(?<![a-z])(light|dark)(?![a-z])[-_.]*", "-", path.stem).strip("-_.") or "ekran"
        dest = target / "screenshots" / re.sub(r"[^A-Za-z0-9._-]", "_", ticket.key)
        dest.mkdir(parents=True, exist_ok=True)
        copy = dest / re.sub(r"[^A-Za-z0-9._-]", "_", path.name)
        shutil.copyfile(path, copy)
        copied += 1
        found.setdefault(name, {})[theme.group(1).lower()] = str(copy.relative_to(target))
    return [(name, v.get("light"), v.get("dark")) for name, v in list(found.items())[:_MAX_SHOTS]]


def render(template: str, values: dict) -> str:
    """Fill `{{name}}` in one pass, so a value can never be expanded again; a name the template
    uses but the card does not know is a bug, not an empty string."""
    def fill(m):
        if m.group(1) not in values:
            raise PackageError(f"test-card.md uses unknown placeholder {m.group(1)}")
        return values[m.group(1)]
    return re.sub(r"\{\{([a-z_]+)\}\}", fill, template)


def card(request: Request, tickets: list[Ticket], build: dict, cfg: dict, target: Path, created: str) -> str:
    repos = cfg["_repos"]
    changes, plans, rows = [], [], []
    for t in tickets:
        t.check()
        slug = repos[t.repo]["github"]
        ref = f"[#{t.pr}](https://github.com/{slug}/pull/{t.pr}), " if t.pr else ""
        changes.append(f"- **{_clean(t.key, 40)}**: {_clean(t.title)} ({ref}`{t.sha[:9]}`)")
        if text := summary(t.body):
            changes.append(f"  {text}")
        plans += [f"- [ ] {s} ({_clean(t.key, 40)})" for s in scenarios(t.body)]
        rows += [(t.key, *row) for row in _shots(t, target)]
    table = ["| Ticket | Ekran | Jasny | Ciemny |", "|---|---|---|---|"]
    table += [f"| {_clean(k, 40)} | {_clean(n).replace('|', '/')} | {_img(light)} | {_img(dark)} |" for k, n, light, dark in rows]
    previews = [t.preview_url for t in tickets if t.preview_url]
    preview = _clean(previews[0] if previews else cfg["preview_url"], 300) or "brak: źródło nie podało adresu podglądu"
    app = (f"`{APP_NAME}` (odizolowany profil QA), uruchom `launch.command` z tego katalogu"
           if build.get("app") else "brak: w tym pakiecie nie ma zmian aplikacji")
    verification = ([f"- codesign: {build['codesign']}", f"- start aplikacji (smoke): {build['smoke']}",
                     f"- zbudowano z commitu `{build['sha']}`"] if build.get("app")
                    else ["- brak buildu aplikacji"])
    title = f"blok {request.key}" if request.kind == "block" else f"PR {request.key}"
    ticket = (f"ticketem bloku {request.key}" if request.kind == "block"
              else f"ticketem {_clean(tickets[0].key, 40)}")
    return render(_template(), dict(
        title=title, created=created, sha=f"`{build['sha']}`" if build.get("sha") else "—", app=app,
        preview=preview, changes="\n".join(changes) or "Brak ticketów.",
        scenarios="\n".join(plans) or "Brak scenariuszy w opisach PR: zapytaj autora, nie zgaduję.",
        screenshots="\n".join(table) if rows else "Brak zrzutów w artefaktach QA tego pakietu.",
        verification="\n".join(verification), ticket=ticket))


def _img(path):
    return f"![]({path})" if path else "—"


def _template() -> str:
    return (paths.ROOT / "templates" / "test-card.md").read_text()


# -- build -------------------------------------------------------------------------------------

def _tip(shas: list[str], checkout: str, tools: Tools) -> str:
    """The one commit that contains all the others (squash merges on main are one line)."""
    unique = list(dict.fromkeys(shas))
    for candidate in unique:
        for other in unique:
            if other == candidate and len(unique) > 1:
                continue
            code, _ = tools.run(["git", "-C", checkout, "merge-base", "--is-ancestor", other, candidate])
            if code == 1:
                break
            if code:
                raise PackageError("cannot compare ticket commits (is the checkout up to date? fetch and retry)")
        else:
            return candidate
    raise PackageError("ticket commits do not lie on one line of history; fetch origin and retry")


def _fingerprint(tickets: list[Ticket]) -> str:
    rows = sorted((t.key, t.repo, t.pr or 0, t.sha, t.preview_url or "") for t in tickets)
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()[:16]


def _resolve(request: Request, source: PackageSource, cfg: dict) -> list[Ticket]:
    try:
        if request.kind == "block":
            tickets = list(source.block(request.key))
        else:
            repo, number = request.key.split("#")
            tickets = [source.pull_request(repo, int(number))]
    except PackageError:
        raise
    except (OSError, ValueError, KeyError, LookupError) as exc:
        raise PackageError(f"the package source failed ({type(exc).__name__})") from None
    if not tickets:
        raise PackageError(f"{request.key} has no closed tickets to package")
    for t in tickets:
        t.check()
        if t.repo not in cfg["_repos"]:
            raise PackageError(f"{t.key} names unknown repo {_clean(t.repo, 40)}")
    return tickets


def _build_target(tickets, cfg, tools):
    app = [t for t in tickets if t.repo == cfg["app_repo"]]
    if not app:
        return None
    checkout = str(Path(cfg["_repos"][cfg["app_repo"]]["checkout"]).expanduser())
    return _tip([t.sha for t in app], checkout, tools)


def _defer(request, reason, detail, fingerprint=None):
    with state.transaction() as db:
        db.execute("DELETE FROM packages WHERE request=? AND status='deferred'", (request.id,))
        db.execute("""INSERT INTO packages (id, request, status, reason, fingerprint, created, updated, detail)
                      VALUES (?,?,?,?,?,?,?,?)""",
                   ("p_" + hashlib.sha256(f"{request.id}{state.now()}".encode()).hexdigest()[:12],
                    request.id, "deferred", reason, fingerprint, state.now(), state.now(), detail))


def _finish(request, status, fingerprint, build_sha, path, detail=None):
    with state.transaction() as db:
        db.execute("DELETE FROM packages WHERE request=? AND status='deferred'", (request.id,))
        db.execute("""INSERT INTO packages (id, request, status, fingerprint, build_sha, path, created,
                      updated, detail) VALUES (?,?,?,?,?,?,?,?,?)""",
                   ("p_" + hashlib.sha256(f"{request.id}{state.now()}{path}".encode()).hexdigest()[:12],
                    request.id, status, fingerprint, build_sha, str(path), state.now(), state.now(), detail))


def _reusable(request, fingerprint):
    with state.transaction() as db:
        rows = db.execute("""SELECT path FROM packages WHERE request=? AND status='ready' AND fingerprint=?
                             ORDER BY created DESC""", (request.id, fingerprint)).fetchall()
    for row in rows:
        folder = Path(row["path"])
        if (folder / "card.md").is_file() and (folder / "package.json").is_file():
            return folder
    return None


def _write(path: Path, text: str, mode=0o644):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def plan(request: Request, source: PackageSource, tools: Tools | None = None, cfg: dict | None = None) -> dict:
    """Everything `build` would do, decided from read-only facts."""
    tools = tools or Tools()
    cfg = cfg or settings(config.load())
    tickets = _resolve(request, source, cfg)
    sha = _build_target(tickets, cfg, tools)
    lock = tools.screen() if sha else False
    return dict(request=request.id, tickets=[dict(key=t.key, repo=t.repo, pr=t.pr, sha=t.sha) for t in tickets],
                build_sha=sha, app_repo=cfg["app_repo"] if sha else None,
                screen={True: "locked", False: "unlocked", None: "unknown"}[lock],
                would_defer=bool(sha) and lock is not False,
                fingerprint=_fingerprint(tickets))


def build(request: Request, source: PackageSource, tools: Tools | None = None, *,
          force: bool = False, cfg: dict | None = None) -> dict:
    """Returns {"status": "ready"|"deferred", ...}; raises PackageError when it cannot be done."""
    tools = tools or Tools()
    cfg = cfg or settings(config.load())
    with locks.state_lock("package-" + re.sub(r"[^A-Za-z0-9_-]", "_", request.label)):
        tickets = _resolve(request, source, cfg)
        fingerprint = _fingerprint(tickets)
        if not force and (folder := _reusable(request, fingerprint)):
            with state.transaction() as db:
                db.execute("DELETE FROM packages WHERE request=? AND status='deferred'", (request.id,))
            return dict(status="ready", path=str(folder), card=str(folder / "card.md"), reused=True)
        sha = _build_target(tickets, cfg, tools)
        try:
            return _build(request, tickets, sha, fingerprint, tools, cfg)
        except Deferred as wait:
            _defer(request, wait.reason, wait.detail, fingerprint)
            return dict(status="deferred", reason=wait.reason, resume_when=RESUME[wait.reason],
                        request=request.id)


def _build(request, tickets, sha, fingerprint, tools, cfg):
    if sha:
        locked = tools.screen()
        if locked is not False:
            raise Deferred("screen_locked" if locked else "screen_unknown")
    stamp = tools.clock().strftime("%Y%m%dT%H%M%SZ")
    root = paths.state_dir() / "packages"
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    for n in range(1, 100):  # two builds in the same second must not share a folder or a branch
        suffix = "" if n == 1 else f"-{n}"
        target = root / f"{request.label}-{stamp}{suffix}"
        try:
            target.mkdir(mode=0o755)
            break
        except FileExistsError:
            continue
    else:
        raise PackageError("could not create a package folder")
    stamp += suffix
    build = dict(sha=sha, app=None, codesign="nie dotyczy", smoke="nie dotyczy")
    try:
        if sha:
            build.update(_app(request, sha, stamp, target, tools, cfg))
        created = tools.clock().strftime("%Y-%m-%d %H:%M UTC")
        _write(target / "card.md", card(request, tickets, build, cfg, target, created))
        _write(target / "package.json", json.dumps(dict(
            schema=1, request=request.id, created=state.now(), build_sha=sha, fingerprint=fingerprint,
            app=build["app"], codesign=build["codesign"], smoke=build["smoke"],
            tickets=[dict(key=t.key, repo=t.repo, pr=t.pr, sha=t.sha) for t in tickets]), indent=2))
    except Deferred:
        shutil.rmtree(target, ignore_errors=True)  # nothing of value yet: only the attempt itself
        raise
    except (ValueError, OSError) as exc:
        for entry in target.iterdir():
            if entry.is_symlink():
                entry.unlink()
            elif entry.is_dir():
                shutil.rmtree(entry)
            elif entry.name not in {"build.log", "codesign.txt"}:
                entry.unlink()
        _write(target / "FAILED.txt", str(exc) + "\n")
        _finish(request, "failed", fingerprint, sha, target, str(exc))
        raise
    _finish(request, "ready", fingerprint, sha, target)
    return dict(status="ready", path=str(target), card=str(target / "card.md"), build_sha=sha, reused=False)


def _app(request, sha, stamp, target, tools, cfg):
    repo = cfg["app_repo"]
    branch = f"pkg/{request.label.lower()}-{stamp.lower()}-{secrets.token_hex(3)}"
    log = target / "build.log"
    try:
        with tools.hold("build", repo, cfg["lock_timeout"], cfg["app_script"]):
            run_id = state.create_run(branch, repo)
            try:
                tree = tools.new_worktree(repo, branch, sha, run_id=run_id)
                command = ["/bin/sh", "-c", 'cd "$1" && log=$2 && shift 2 && exec "$@" >"$log" 2>&1',
                           "sh", str(tree), str(log), "/usr/bin/env", "CONFIGURATION=debug",
                           f"DIST_DIR={target}", "/bin/zsh", cfg["app_script"]]
                code = tools.execute(command)
            finally:
                with state.transaction() as db:
                    db.execute("UPDATE runs SET status='closed' WHERE run_id=?", (run_id,))
    except TimeoutError:
        raise Deferred("build_slot_busy", f"no free build slot within {cfg['lock_timeout']:g}s") from None
    if code:
        raise PackageError(f"build failed (exit {code}); see {log}")
    app = target / APP_NAME
    if not app.is_dir():
        raise PackageError(f"the build produced no {APP_NAME}; see {log}")
    code, output = tools.run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app)])
    _write(target / "codesign.txt", output)
    if code:
        raise PackageError(f"codesign verification failed (exit {code}); see {target / 'codesign.txt'}")
    smoke = "pominięty (wyłączony w konfiguracji)"
    profile = target / "profile"
    profile.mkdir(mode=0o700, exist_ok=True)
    if cfg["smoke"]:
        probe = [str(app / "Contents" / "MacOS" / "Lintel-QA"), "--qa", "--qa-data-root", str(profile / "smoke"),
                 "--qa-quit-after", str(cfg["smoke_quit_after"])]
        try:
            with tools.hold("qa", repo, cfg["lock_timeout"], probe[0]):
                code = tools.execute(probe, timeout=cfg["smoke_quit_after"] + 30)
        except subprocess.TimeoutExpired:
            raise PackageError("the QA app smoke start timed out") from None
        except TimeoutError:
            raise Deferred("qa_lock_busy", f"QA lock busy for {cfg['lock_timeout']:g}s") from None
        except ValueError as exc:
            if "unlocked screen" in str(exc):
                raise Deferred("screen_locked", "the screen locked during the build") from None
            raise
        if code:
            raise PackageError(f"the QA app did not start cleanly (exit {code})")
        shutil.rmtree(profile / "smoke", ignore_errors=True)
        smoke = "ok"
    _write(target / "launch.command", _LAUNCH, 0o755)
    return dict(app=str(app), codesign="ok (`codesign --verify --deep --strict`)", smoke=smoke)


_LAUNCH = """#!/bin/sh
# Starts the QA app with its own profile (never the installed Lintel's data).
d=$(cd "$(dirname "$0")" && pwd)
exec "$d/Lintel-QA.app/Contents/MacOS/Lintel-QA" --qa --qa-data-root "$d/profile" --qa-persistent-settings
"""


# -- queue view and CLI ------------------------------------------------------------------------

def deferred_requests() -> list[dict]:
    """Deferred package requests with their reason: what the supervisor retries by running
    `ah package build` again once `resume_when` holds."""
    return packages(status="deferred")


def packages(status: str | None = None) -> list[dict]:
    with state.transaction() as db:
        rows = db.execute("SELECT * FROM packages" + (" WHERE status=?" if status else "")
                          + " ORDER BY created, id", (status,) if status else ())
        out = [dict(r) for r in rows]
    for r in out:
        if r["status"] == "deferred" and r["reason"] in RESUME:
            r["resume_when"] = RESUME[r["reason"]]
    return out


def _source(args, cfg):
    return StaticSource.from_file(args.source_file) if args.source_file else BridgeSource(cfg)


def _handle(args) -> int:
    if args.action == "ls":
        rows = packages(args.status)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False))
        else:
            print("ID\tREQUEST\tSTATUS\tREASON\tPATH")
            for r in rows:
                print(r["id"], r["request"], r["status"], r["reason"] or "-", r["path"] or "-", sep="\t")
        return 0
    request = parse_request(args.block, args.pr)
    cfg = config.load()
    source = _source(args, cfg)
    if args.dry_run:
        print(json.dumps(plan(request, source, cfg=settings(cfg)), ensure_ascii=False))
        return 0
    result = build(request, source, force=args.force, cfg=settings(cfg))
    print(json.dumps(result, ensure_ascii=False))
    return EXIT_DEFERRED if result["status"] == "deferred" else 0


def register(subparsers):
    parser = subparsers.add_parser("package", help="build the owner's test package")
    commands = parser.add_subparsers(dest="action", required=True)
    build_cmd = commands.add_parser("build")
    build_cmd.add_argument("--block", metavar="LIN-124")
    build_cmd.add_argument("--pr", metavar="REPO#N")
    build_cmd.add_argument("--dry-run", action="store_true")
    build_cmd.add_argument("--force", action="store_true", help="build again even if a package of the same commits exists")
    build_cmd.add_argument("--source-file", metavar="JSON")
    listing = commands.add_parser("ls")
    listing.add_argument("--status", choices=("deferred", "ready", "failed"))
    listing.add_argument("--json", action="store_true")
    parser.set_defaults(func=_handle)
