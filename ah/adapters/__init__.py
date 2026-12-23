"""Build interactive agent commands without invoking a client."""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import config, models

_ANTHROPIC = ("claude", "opus", "sonnet", "haiku", "fable")
_GEMINI_LEVELS = {"low", "medium", "high", "xhigh"}
# `hc run` does not forward the caller's environment, but the hc core's own environment
# still reaches the agent. Everything that could redirect billing, the account or the
# model is removed explicitly, in addition to the variables the adapter sets itself.
_CLAUDE_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
               "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
               "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
               "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
               "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
_PROVIDER_KEYS = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
                  "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
                  "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY", "DEEPSEEK_API_KEY",
                  "XAI_API_KEY", "TOGETHER_API_KEY", "FIREWORKS_API_KEY", "AZURE_OPENAI_API_KEY",
                  "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                  "AWS_BEARER_TOKEN_BEDROCK", "OPENCODE_API_KEY")
_UNSET = {
    "claude": _CLAUDE_ENV,
    "claude-go": _CLAUDE_ENV,
    "codex": ("CODEX_HOME", "CODEX_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
    "agy": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
            "GOOGLE_APPLICATION_CREDENTIALS"),
    # opencode picks up any provider key it finds in the environment.
    "opencode": _PROVIDER_KEYS,
}
# Research may read and run searches, and must be able to write its report and call `ah done`.
# Staying out of the repository is a rule of the brief, not something this tool set enforces.
_RESEARCH_TOOLS = "Read,Grep,Glob,WebSearch,WebFetch,Bash,Write"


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


def _executable(client: str, cfg: dict) -> str:
    """Clients start by the absolute path in the config, never through the caller's PATH."""
    return config.client_path(client, cfg)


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
            # Fail closed: Go and the company account must never fall back to the private login.
            if client == "claude-go" or spec.account == "anthropic-company":
                if not isinstance(directory, str) or not directory.strip():
                    raise ValueError(f"{spec.account}: claude_config_dir is required")
            if directory:
                env["CLAUDE_CONFIG_DIR"] = str(Path(directory).expanduser().resolve())
            argv = [_executable("claude", self.cfg), "--permission-mode", "bypassPermissions",
                    "--model", model]
            if account.get("paid_usage"):
                # Fable bills credits here. The allowlist also covers /model and the agent's own subagents.
                argv += ["--settings", json.dumps({"availableModels": ["opus", "sonnet", "haiku"]})]
            if effort:
                argv += ["--effort", effort]
            if spec.advisor is not None:
                advisor = models.normalize(spec.advisor, self.cfg["aliases"])
                advisor_route = self.cfg["models"].get(advisor)
                if not advisor_route or advisor_route["provider"] != "anthropic" or advisor_route.get("dominated"):
                    raise ValueError("claude: unsupported advisor model")
                if advisor_route.get("required_window") == "fable" or advisor_route.get("requires_included_plan"):
                    raise ValueError("claude: Fable advisor sublimit is not reserved")
                argv += ["--advisor", advisor]
            if spec.orchestrator:
                argv += ["--disallowedTools", "Edit Write NotebookEdit"]
            if permission == "read-only":
                argv += ["--tools", _RESEARCH_TOOLS, "--strict-mcp-config"]
            argv += ["-n", spec.name, "--", spec.prompt]
        elif client == "codex":
            sandbox = spec.sandbox or "workspace-write"
            if sandbox not in {"read-only", "workspace-write"}:
                raise ValueError("codex: unsupported sandbox")
            if spec.permission not in {None, "never"}:
                raise ValueError("codex: approval policy must be never")
            effort = effort or ("medium" if "medium" in route["efforts"] else route["efforts"][0])
            # `ah done` cannot write state.db from inside the sandbox: it leaves its report in the inbox.
            env["AH_SANDBOXED"] = "1"
            argv = [_executable("codex", self.cfg), "--no-daemon", "-m", model, "-c", f'model_reasoning_effort="{effort}"',
                    "-s", sandbox, "-a", "never"]
            for directory in spec.add_dirs:
                argv += ["--add-dir", str(directory)]
            argv += ["--", spec.prompt]
        elif client == "agy":
            argv = [_executable("agy", self.cfg), "--model", spec.model]
            if spec.effort:
                argv += ["--effort", spec.effort]
            # `plan` mode would stop the agent from reporting; research is read-only by brief rule.
            if spec.permission not in {None, "dangerously-skip-permissions"}:
                raise ValueError("agy: unsupported permission")
            argv += ["--dangerously-skip-permissions"]
            argv += ["-i", spec.prompt]
        else:
            if spec.permission is not None:
                raise ValueError("opencode: unsupported permission")
            argv = [_executable("opencode", self.cfg), "mini", "-m", f"opencode-go/{model}", "--prompt", spec.prompt]
        return Command(argv, env, spec.cwd, unset_env=[key for key in _UNSET[client] if key not in env])


def get(client: str, *, cfg: dict | None = None) -> Adapter:
    if client not in {"claude", "claude-go", "codex", "agy", "opencode"}:
        raise ValueError("unknown agent client")
    return Adapter(client, cfg if cfg is not None else config.load())
