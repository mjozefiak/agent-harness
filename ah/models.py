"""Model identity and route selection shared by launch and reporting."""
import tomllib

from . import paths


def normalize(model: str, aliases: dict[str, str] | None = None) -> str:
    if aliases is None:
        with (paths.CONFIG / "models.toml").open("rb") as f:
            aliases = tomllib.load(f)["aliases"]
    return aliases.get(model, model)


def resolve(cfg: dict, model: str, effort: str | None = None) -> tuple[str, str | None]:
    """Split only registered client suffixes. Keep unknown historical IDs intact."""
    name = normalize(model, cfg["aliases"])
    base, _, suffix = name.rpartition("-")
    entry = cfg["models"].get(base)
    if entry and entry["effort_mode"] == "suffix_or_flag" and suffix in entry["efforts"]:
        if effort is not None:
            raise ValueError(f"{name}: effort specified twice")
        return base, suffix
    return name, effort


def routes(cfg: dict, role: str) -> list[dict]:
    """Return canonical choices in policy order, before live account checks."""
    profile = cfg["roles"].get(role, role)
    choices = cfg["role_routes"].get(role, cfg["profiles"][profile])
    restricted = cfg["policy"]["anthropic_only"]
    result = []
    for choice in choices:
        name, effort = resolve(cfg, choice["model"], choice.get("effort"))
        if role in restricted or profile in restricted:
            if cfg["models"][name]["provider"] != "anthropic":
                continue
        route = {**choice, "model": name}
        if effort is not None:
            route["effort"] = effort
        result.append(route)
    return result
