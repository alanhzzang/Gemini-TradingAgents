"""Which AI provider, model and API key each third-party tool runs on, and what to try next when a plan is used up.

Providers are defined once in .env and named freely:

    GD_PROVIDER_STEPFUN_KIND=openai-compatible
    GD_PROVIDER_STEPFUN_API_KEY=...
    GD_PROVIDER_STEPFUN_BASE_URL=https://...

Each tool gets an ordered list of profile:model entries; the next entry is tried only when a provider reports that
its quota, billing or key is the problem:

    GD_LLM_TA=claude:claude-opus-5-5, stepfun:step-4, gemini:gemini-4-neon

Nothing set keeps the original setup: every tool on Gemini with GEMINI_API_KEY and the GD_MODEL_* roles.
Each tool process receives only the one key it is running on. Standard library only, so tools/patch_aihf_models.py
can load this file inside ai-hedge-fund's own environment.
"""
import os
import re
import threading
from dataclasses import dataclass

TOOLS = ("vibe", "committee", "ta", "aihf")
TOOL_NAMES = {"vibe": "Vibe-Trading", "committee": "Vibe-Trading committee", "ta": "TradingAgents", "aihf": "ai-hedge-fund"}
ROLE_FOR = {"vibe": "collector", "committee": "analyst", "ta": "strategist", "aihf": "analyst"}  # Gemini defaults
DEFAULT_ROLES = {"collector": "gemini-4-hydrogen", "analyst": "gemini-4-argon", "strategist": "gemini-4-neon",
                 "judge": "gemini-4-carbon"}  # same as roles.ROLES; kept here so this file stays standalone
COMPATIBLE = "openai-compatible"

# kind -> standard key variables (first set wins), standard base-URL variable, and each tool's own name for it.
# Verified against Vibe-Trading 0.1.19 (src/providers/capabilities.py), TradingAgents 1.0.1 (docs/models.md) and
# ai-hedge-fund 2.7.2 (hedge_fund/llm/registry.py, client.py). None = the tool has no native client: use its
# OpenAI-compatible path, which needs a base URL.
KINDS = {
    "google": {"keys": ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "url": None,
               "vibe": ("gemini", "GEMINI_API_KEY", "GEMINI_BASE_URL"), "ta": ("google", "GEMINI_API_KEY"),
               "aihf": ("Google", "GOOGLE_API_KEY")},
    "openai": {"keys": ("OPENAI_API_KEY",), "url": None,
               "vibe": ("openai", "OPENAI_API_KEY", "OPENAI_BASE_URL"), "ta": ("openai", "OPENAI_API_KEY"),
               "aihf": ("OpenAI", "OPENAI_API_KEY")},
    "anthropic": {"keys": ("ANTHROPIC_API_KEY",), "url": None,
                  "vibe": ("anthropic", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"), "ta": ("anthropic", "ANTHROPIC_API_KEY"),
                  "aihf": ("Anthropic", "ANTHROPIC_API_KEY")},
    "deepseek": {"keys": ("DEEPSEEK_API_KEY",), "url": None,
                 "vibe": ("deepseek", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL"), "ta": ("deepseek", "DEEPSEEK_API_KEY"),
                 "aihf": ("DeepSeek", "DEEPSEEK_API_KEY")},
    "openrouter": {"keys": ("OPENROUTER_API_KEY",), "url": "https://openrouter.ai/api/v1",
                   "vibe": ("openrouter", "OPENROUTER_API_KEY", "OPENROUTER_BASE_URL"),
                   "ta": ("openrouter", "OPENROUTER_API_KEY"), "aihf": None},
    "minimax": {"keys": ("MINIMAX_API_KEY",), "url": None, "url_var": "MINIMAX_BASE_URL",
                "vibe": ("minimax", "MINIMAX_API_KEY", "MINIMAX_BASE_URL"), "ta": None, "aihf": None},
    COMPATIBLE: {"keys": (), "url": None, "vibe": None, "ta": None, "aihf": None},
}
ALIASES = {"gemini": "google", "claude": "anthropic", "compatible": COMPATIBLE, "openai_compatible": COMPATIBLE}

# Model-provider credentials that must never reach a tool unless it is running on them.
PROVIDER_KEY_VARS = {
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY",
    "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "MINIMAX_API_KEY", "STEPFUN_API_KEY", "GROQ_API_KEY", "XAI_API_KEY",
    "KIMI_API_KEY", "MOONSHOT_API_KEY", "DASHSCOPE_API_KEY", "ZHIPU_API_KEY", "MIMO_API_KEY", "NOVITA_API_KEY",
    "SPARK_API_KEY", "ZAI_API_KEY", "MODELSCOPE_API_KEY", "NVIDIA_API_KEY", "SILICONFLOW_API_KEY",
    "SILICONFLOW_GLOBAL_API_KEY", "OPENCODE_API_KEY", "TYPESAFE_API_KEY", "TRADINGAGENTS_MODEL_API_KEY",
}
PROVIDER_URL_VARS = {
    "OPENAI_BASE_URL", "OPENAI_API_BASE", "ANTHROPIC_BASE_URL", "GEMINI_BASE_URL", "DEEPSEEK_BASE_URL",
    "OPENROUTER_BASE_URL", "MINIMAX_BASE_URL", "TRADINGAGENTS_BASE_URL", "TRADINGAGENTS_MODEL",
    "LANGCHAIN_PROVIDER", "LANGCHAIN_MODEL_NAME",
}
# Other secrets no tool gets unless listed for it in TOOL_EXTRA_KEYS.
OTHER_SECRETS = {"ALPACA_KEY", "ALPACA_SECRET", "X402_WALLET_PRIVATE_KEY", "FINANCIAL_DATASETS_API_KEY",
                 "TAURIC_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"}
TOOL_EXTRA_KEYS = {"vibe": (), "committee": (), "ta": ("TAURIC_API_KEY",),
                   "aihf": ("FINANCIAL_DATASETS_API_KEY", "X402_WALLET_PRIVATE_KEY")}

# Signs that a provider, not the research, is the problem: quota, billing, rate limit or a bad key.
USED_UP = re.compile(
    r"\b(401|402|403|429)\b|insufficient[_ ]quota|quota|rate[ _-]?limit|billing|credit balance|"
    r"exceeded your|out of credits|unauthori[sz]ed|invalid[_ ]api[_ ]key|incorrect api key|authentication|"
    r"permission[_ ]denied|no api key|api key not|resource[_ ]exhausted", re.IGNORECASE)


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Entry:
    profile: str  # lower-case profile name, e.g. "stepfun"
    kind: str
    model: str
    key: str
    base_url: str

    @property
    def label(self):
        """Model name for reports. Plain for Gemini so its list prices still apply."""
        return self.model if self.kind == "google" and self.profile in ("gemini", "google") else f"{self.profile}:{self.model}"


@dataclass(frozen=True)
class Spec:
    """How one tool runs on one entry: its provider name, model argument, the variables to add, and whether it goes
    through the tool's OpenAI-compatible path (which needs a base URL)."""
    entry: Entry
    provider: str
    model_arg: str
    env: dict
    compatible: bool = False


_overrides = {}
_spent = set()
_lock = threading.Lock()


def _env(environ=None):
    return os.environ if environ is None else environ


def kind_of(name):
    name = name.strip().lower().replace("_", "-")
    name = ALIASES.get(name.replace("-", "_"), ALIASES.get(name, name))
    if name not in KINDS:
        raise ConfigError(f"unknown provider kind '{name}'; use one of {', '.join(KINDS)}")
    return name


def profile_names(environ=None):
    names = set()
    for var in _env(environ):
        m = re.fullmatch(r"GD_PROVIDER_(.+)_(KIND|API_KEY|BASE_URL)", var)
        if m:
            names.add(m.group(1).lower())
    return sorted(names)


def profile(name, environ=None):
    """Kind, key and base URL of a profile. Undefined names that match a kind (openai, claude, gemini...) work too."""
    env = _env(environ)
    up = name.strip().upper().replace("-", "_")
    if not re.fullmatch(r"[A-Z0-9_]+", up):
        raise ConfigError(f"invalid provider profile name '{name}'")
    declared = env.get(f"GD_PROVIDER_{up}_KIND", "").strip()
    if declared:
        kind = kind_of(declared)
    else:
        try:
            kind = kind_of(up)
        except ConfigError:
            raise ConfigError(f"provider profile '{name.lower()}' has no GD_PROVIDER_{up}_KIND") from None
    info = KINDS[kind]
    key = env.get(f"GD_PROVIDER_{up}_API_KEY", "").strip() or next(
        (env[v].strip() for v in info["keys"] if env.get(v, "").strip()), "")
    url = (env.get(f"GD_PROVIDER_{up}_BASE_URL", "").strip() or env.get(info.get("url_var") or "", "").strip()
           or (info["url"] or ""))
    if url and not re.match(r"https?://", url):
        raise ConfigError(f"GD_PROVIDER_{up}_BASE_URL must start with http:// or https://")
    return kind, key, url.rstrip("/")


def parse(text, environ=None):
    entries = []
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        name, sep, model = part.partition(":")
        if not sep or not name.strip() or not model.strip():
            raise ConfigError(f"'{part}' should look like profile:model, e.g. openai:gpt-6-sol")
        kind, key, url = profile(name, environ)
        entries.append(Entry(name.strip().lower(), kind, model.strip(), key, url))
    if not entries:
        raise ConfigError("empty provider list")
    return entries


def set_override(tool, text):
    if tool not in TOOLS:
        raise ConfigError(f"unknown tool '{tool}'; use one of {', '.join(TOOLS)}")
    parse(text)  # fail early on a bad value
    _overrides[tool] = text


def clear_overrides():
    _overrides.clear()


def source(tool, environ=None):
    env = _env(environ)
    if tool in _overrides:
        return "--llm", _overrides[tool]
    for var in (f"GD_LLM_{tool.upper()}", "GD_LLM_DEFAULT"):
        if env.get(var, "").strip():
            return var, env[var]
    return "default", None


def chain(tool, environ=None):
    """Ordered entries for a tool. The default is today's setup: Gemini with the GD_MODEL_<ROLE> model."""
    if tool not in TOOLS:
        raise ConfigError(f"unknown tool '{tool}'")
    env = _env(environ)
    _, text = source(tool, env)
    if text:
        return parse(text, env)
    role = ROLE_FOR[tool]
    model = env.get(f"GD_MODEL_{role.upper()}", DEFAULT_ROLES[role])
    kind, key, url = profile("gemini", env)
    return [Entry("gemini", kind, model, key, url)]


def validate(environ=None):
    """Parse every tool's list so a typo stops the run before anything is spent."""
    for tool in TOOLS:
        chain(tool, environ)


def spec(tool, entry):
    """The provider name, model argument and environment variables for one tool on one entry."""
    native = KINDS[entry.kind].get("vibe" if tool == "committee" else tool)
    if tool in ("vibe", "committee"):
        if native:
            provider, key_var, url_var = native
            env = {"LANGCHAIN_PROVIDER": provider, "LANGCHAIN_MODEL_NAME": entry.model, key_var: entry.key}
            if entry.base_url and not (entry.kind == "openrouter" and entry.base_url == KINDS["openrouter"]["url"]):
                env[url_var] = entry.base_url
            return Spec(entry, provider, entry.model, env)
        return Spec(entry, "openai", entry.model, {"LANGCHAIN_PROVIDER": "openai", "LANGCHAIN_MODEL_NAME": entry.model,
                                                   "OPENAI_API_KEY": entry.key, "OPENAI_BASE_URL": entry.base_url}, True)
    if tool == "ta":
        if native and not (entry.kind == "openai" and entry.base_url):
            provider, key_var = native
            return Spec(entry, provider, f"{provider}/{entry.model}", {key_var: entry.key})
        return Spec(entry, COMPATIBLE, f"{COMPATIBLE}/{entry.model}",
                    {"TRADINGAGENTS_BASE_URL": entry.base_url, "TRADINGAGENTS_MODEL_API_KEY": entry.key}, True)
    if tool == "aihf":
        if native and not (entry.kind == "openai" and entry.base_url):
            provider, key_var = native
            return Spec(entry, provider, entry.model, {key_var: entry.key})
        return Spec(entry, "OpenAI", entry.model, {"OPENAI_API_KEY": entry.key, "OPENAI_API_BASE": entry.base_url}, True)
    raise ConfigError(f"unknown tool '{tool}'")


def usable(tool, entry):
    """'' if the entry can run for this tool, otherwise why not."""
    if not entry.key:
        return "no API key"
    if spec(tool, entry).compatible and not entry.base_url:
        return "no base URL"
    return ""


def clean_env(tool, environ=None):
    """The environment without any provider key, provider URL, profile secret or unrelated credential."""
    env = _env(environ)
    keep = set(TOOL_EXTRA_KEYS.get(tool, ()))
    drop = PROVIDER_KEY_VARS | PROVIDER_URL_VARS | (OTHER_SECRETS - keep)
    return {k: v for k, v in env.items()
            if k not in drop and not k.startswith("GD_PROVIDER_") and not re.fullmatch(r"GD_.*API_KEY", k)}


def used_up(result):
    """Did this attempt fail because of the provider (quota, billing, key) rather than the research?"""
    status = str(result.get("status", ""))
    if status.startswith("ok") or status.startswith("timed out") or status in ("not installed", "not available",
                                                                                  "dry-run", "skipped"):
        return False
    if status.startswith("quota"):
        return True
    return bool(USED_UP.search(f"{result.get('stderr', '')}\n{result.get('output', '')}"[-6000:]))


def spent(profile_name):
    with _lock:
        return profile_name in _spent


def mark_spent(profile_name):
    with _lock:
        _spent.add(profile_name)


def reset_run():
    with _lock:
        _spent.clear()


def _progress():
    """The progress module, or None when this file is loaded on its own (tools/patch_aihf_models.py)."""
    try:
        from . import progress
        return progress
    except ImportError:
        return None


def run_with_fallback(tool, label, attempt, dry_run=False):
    """Try each entry of the tool's list. attempt(spec) returns a stage dict. Moves on only when a provider is used
    up, has no key, or is not set up for this tool; any other failure is the answer."""
    show = None if dry_run else _progress()
    tried, result = [], None
    entries = chain(tool)
    if dry_run:  # preview the entry a real run would pick, or the first one when none is usable yet
        entries = [e for e in entries if not usable(tool, e)][:1] or entries[:1]
    for entry in entries:
        name = f"{entry.profile}:{entry.model}"
        if spent(entry.profile):
            tried.append(f"{name} skipped (used up earlier in this run)")
            if show:
                show.say(f"skip   {label} on {name}: used up earlier in this run")
            continue
        why = usable(tool, entry)
        if why and not dry_run:
            tried.append(f"{name} skipped ({why})")
            if show:
                show.say(f"skip   {label} on {name}: {why}")
            continue
        if show:
            with show.step(label, name) as shown:
                result = attempt(spec(tool, entry))
                shown["status"] = result.get("status", "")
        else:
            result = attempt(spec(tool, entry))
        result["model"] = entry.label
        status = str(result.get("status", ""))
        why = "" if status.startswith(("ok", "dry")) else (result.get("stderr") or "").strip().splitlines()[:1]
        tried.append(f"{name} {status}" + (f" ({why[0][:160]})" if why else ""))
        if result.get("status") == "not configured":
            continue
        if used_up(result):
            mark_spent(entry.profile)
            if show:
                show.say(f"switch {label}: {entry.profile} looks used up (quota, billing or key); trying the next provider")
            continue
        break
    if result is None:
        return {"stage": label, "status": "no provider", "model": "", "command": "", "output": "",
                "stderr": "No usable provider: " + "; ".join(tried) + ". Check GD_PROVIDER_* and GD_LLM_* in .env.",
                "providers": tried}
    result["providers"] = tried
    if len(tried) > 1:
        result["stderr"] = "Providers tried: " + " -> ".join(tried) + "\n" + (result.get("stderr") or "")
    return result


def describe(environ=None):
    """Lines for `doctor`: every profile and every tool's list. Key values are never shown."""
    env = _env(environ)
    lines = ["Providers (keys never printed):"]
    names = profile_names(env) or []
    for name in names:
        try:
            kind, key, url = profile(name, env)
            host = re.sub(r"^https?://([^/]+).*$", r"\1", url) if url else "default"
            lines.append(f"  {name:16s} {kind:18s} key {'set' if key else '-':4s} url {host}")
        except ConfigError as e:
            lines.append(f"  {name:16s} error: {e}")
    if not names:
        lines.append("  (none defined; tools use GEMINI_API_KEY)")
    lines.append("Tool providers (first usable entry runs; the next is tried when a plan is used up):")
    for tool in TOOLS:
        where, _ = source(tool, env)
        try:
            entries = chain(tool, env)
            shown = ", ".join(f"{e.profile}:{e.model}" + (f" [{usable(tool, e)}]" if usable(tool, e) else "")
                              for e in entries)
        except ConfigError as e:
            shown = f"error: {e}"
        lines.append(f"  {tool:10s} {shown}   ({where})")
    return lines
