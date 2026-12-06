"""Helper for the one install script (install.ps1 / install.sh), which sets up all 3 trading repos
(TradingAgents, Vibe-Trading, Google ADK) plus the optional ai-hedge-fund plugin, each in its own environment.

Add the four Gemini 4 models, and every model in GD_LLM_AIHF / GD_LLM_DEFAULT from .env, to ai-hedge-fund's model list.

aihf routes any model id that is not in hedge_fund/llm/api_models.json to Anthropic, so each id must be listed with the
provider it is really served by ("Google" for gemini-4-*, "OpenAI" for OpenAI-compatible providers such as MiniMax or
StepFun). This edits the installed copy only; run again after upgrading aihf or changing GD_LLM_AIHF:

    .tools/aihf/bin/python tools/patch_aihf_models.py
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

try:
    import hedge_fund.llm as llm_pkg
except ImportError:
    sys.exit("aihf is not installed in this Python environment")

ROOT = Path(__file__).resolve().parent.parent


def load_env(path):
    """Same simple KEY=VALUE reading as gemini_tradingagents.cli.load_env; the environment wins."""
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def configured_models():
    """(model id, aihf provider) for every entry the aihf tool may run on, via gemini_tradingagents/providers.py.
    That file is standard library only, so it loads here without the rest of the package."""
    spec = importlib.util.spec_from_file_location("gta_providers", ROOT / "gemini_tradingagents" / "providers.py")
    providers = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = providers  # dataclasses look their module up here
    spec.loader.exec_module(providers)
    try:
        return [(s.model_arg, s.provider) for s in (providers.spec("aihf", e) for e in providers.chain("aihf"))]
    except providers.ConfigError as e:
        sys.exit(f"provider settings in .env: {e}")


load_env(ROOT / ".env")
path = Path(llm_pkg.__file__).parent / "api_models.json"
models = json.loads(path.read_text(encoding="utf-8"))
listed = {m["model_name"]: m for m in models}
wanted = [(mid, "Google", name) for mid, name in [
    ("gemini-4-hydrogen", "Gemini 4 Hydrogen"), ("gemini-4-argon", "Gemini 4 Argon"),
    ("gemini-4-neon", "Gemini 4 Neon"), ("gemini-4-carbon", "Gemini 4 Carbon")]]
wanted += [(mid, provider, mid) for mid, provider in configured_models()]
added, changed = [], []
for mid, provider, name in wanted:
    if mid not in listed:
        entry = {"display_name": name, "model_name": mid, "provider": provider}
        models.append(entry)
        listed[mid] = entry
        added.append(mid)
    elif listed[mid]["provider"] != provider:
        changed.append(f"{mid} ({listed[mid]['provider']} -> {provider})")
        listed[mid]["provider"] = provider
path.write_text(json.dumps(models, indent=2), encoding="utf-8")
print(f"{path}: added {', '.join(added) or 'nothing'}; provider changed {', '.join(changed) or 'for nothing'}")
