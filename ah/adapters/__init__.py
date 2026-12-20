"""Build interactive agent commands without invoking a client."""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import config, models

_ANTHROPIC = ("claude", "opus", "sonnet", "haiku", "fable")
_GEMINI_LEVELS = {"low", "medium", "high", "xhigh"}
_CLAUDE_ENV = ("CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
               "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
_UNSET = {
    "claude": _CLAUDE_ENV,
    "claude-go": _CLAUDE_ENV,
    "codex": ("CODEX_HOME", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
    "agy": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "opencode": (),
}


@dataclass(frozen=True)
class Spec:
    model: str
    effort: str | None
    prompt: str
    cwd: Path
    sandbox: str | None
    permission: str | None
    account: str
    name: str
    advisor: str | None = None
    add_dirs: tuple[Path, ...] = ()
    orchestrator: bool = False


@dataclass(frozen=True)
class Command:
    argv: list[str]
    env: dict[str, str]
    cwd: Path
    interactive: bool = True
    unset_env: list[str] = field(default_factory=list)


class Adapter:
    def __init__(self, client, cfg):
        self.client = client
        self.cfg = cfg

    def build(self, spec: Spec) -> Command:
        client = self.client
        account = self.cfg["accounts"].get(spec.account)
        if not account or client not in account["clients"]:
            raise ValueError(f"{client}: incompatible account")
        if not isinstance(spec.model, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", spec.model):
            raise ValueError(f"{client}: an explicit model ID is required")
        if client in {"claude-go", "opencode"} and spec.model.startswith(_ANTHROPIC):
            raise ValueError(f"{client}: Anthropic models are forbidden on Go")
        if client == "agy":
            if not spec.model.startswith("gemini-"):
                raise ValueError("agy: only Gemini models are allowed")
            if spec.effort is not None and (
                spec.model.rsplit("-", 1)[-1] in _GEMINI_LEVELS
                or spec.model.startswith("gemini-pro-orchestrator")
            ):
                raise ValueError("agy: a model with a fixed or embedded effort rejects --effort")
        model, effort = models.resolve(self.cfg, spec.model, spec.effort)
        route = self.cfg["models"].get(model)
        if not route or client not in route["clients"] or route["provider"] != account["provider"]:
            raise ValueError(f"{client}: model has no configured route")
        if effort is not None and effort not in route["efforts"]:
            raise ValueError(f"{client}: unsupported effort")
        if client != "codex" and (spec.sandbox is not None or spec.add_dirs):
            raise ValueError(f"{client}: sandbox and add-dir are only supported by Codex")
        if client != "claude" and spec.advisor is not None:
            raise ValueError(f"{client}: advisor is only supported by Anthropic Claude")

        env = {}
        if client in {"claude", "claude-go"}:
            permission = spec.permission or "bypassPermissions"
            if permission not in {"bypassPermissions", "read-only"}:
                raise ValueError(f"{client}: unsupported permission")
            directory = account.get("claude_config_dir")
            if directory:
                env["CLAUDE_CONFIG_DIR"] = str(Path(directory).expanduser().resolve())
            executable = Path.home() / ".local/bin/claude"
            argv = [str(executable) if os.access(executable, os.X_OK) else "claude",
                    "--permission-mode", "bypassPermissions", "--model", model]
            if effort:
                argv += ["--effort", effort]
            if spec.advisor is not None:
                advisor = models.normalize(spec.advisor, self.cfg["aliases"])
                advisor_route = self.cfg["models"].get(advisor)
                if not advisor_route or advisor_route["provider"] != "anthropic" or advisor_route.get("dominated"):
                    raise ValueError("claude: unsupported advisor model")
                argv += ["--advisor", advisor]
            if spec.orchestrator:
                argv += ["--disallowedTools", "Edit Write NotebookEdit"]
            if permission == "read-only":
                argv += ["--tools", "Read,Grep,Glob,WebSearch,WebFetch", "--strict-mcp-config"]
            argv += ["-n", spec.name, "--", spec.prompt]
        elif client == "codex":
            sandbox = spec.sandbox or "workspace-write"
            if sandbox not in {"read-only", "workspace-write"}:
                raise ValueError("codex: unsupported sandbox")
            if spec.permission not in {None, "never"}:
                raise ValueError("codex: approval policy must be never")
            effort = effort or ("medium" if "medium" in route["efforts"] else route["efforts"][0])
            argv = ["codex", "--no-daemon", "-m", model, "-c", f'model_reasoning_effort="{effort}"',
                    "-s", sandbox, "-a", "never"]
            for directory in spec.add_dirs:
                argv += ["--add-dir", str(directory)]
            argv += ["--", spec.prompt]
        elif client == "agy":
            argv = ["agy", "--model", spec.model]
            if spec.effort:
                argv += ["--effort", spec.effort]
            if spec.permission in {None, "dangerously-skip-permissions"}:
                argv += ["--dangerously-skip-permissions"]
            elif spec.permission == "plan":
                argv += ["--mode", spec.permission]
            else:
                raise ValueError("agy: unsupported permission")
            argv += ["-i", spec.prompt]
        else:
            if spec.permission is not None:
                raise ValueError("opencode: unsupported permission")
            argv = ["opencode", "mini", "-m", f"opencode-go/{model}", "--prompt", spec.prompt]
        return Command(argv, env, spec.cwd, unset_env=[key for key in _UNSET[client] if key not in env])


def get(client: str, *, cfg: dict | None = None) -> Adapter:
    if client not in {"claude", "claude-go", "codex", "agy", "opencode"}:
        raise ValueError("unknown agent client")
    return Adapter(client, cfg if cfg is not None else config.load())
