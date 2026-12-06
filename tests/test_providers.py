"""Per-tool providers: which provider, model and key each tool runs on, and fallback when a plan is used up."""
import json

import pytest

from gemini_tradingagents import cli, providers, stages

MINIMAX = {"GD_PROVIDER_MINIMAX_KIND": "minimax", "GD_PROVIDER_MINIMAX_API_KEY": "mm-key",
           "GD_PROVIDER_MINIMAX_BASE_URL": "https://minimax.example/v1"}
STEPFUN = {"GD_PROVIDER_STEPFUN_KIND": "openai-compatible", "GD_PROVIDER_STEPFUN_API_KEY": "sf-key",
           "GD_PROVIDER_STEPFUN_BASE_URL": "https://stepfun.example/v1"}
SECRETS = {"OPENAI_API_KEY": "oa-key", "ANTHROPIC_API_KEY": "an-key", "GEMINI_API_KEY": "ge-key",
           "ALPACA_SECRET": "alpaca", "TAURIC_API_KEY": "tauric", "FINANCIAL_DATASETS_API_KEY": "fd-key"}


def setenv(monkeypatch, **values):
    for k, v in values.items():
        monkeypatch.setenv(k, v)


def capture_runs(monkeypatch, results=None):
    """Replace stages._run; record the environment each tool process would get."""
    calls = []
    results = list(results or [])

    def fake_run(name, cmd, env_extra, dry_run, cwd=None, tool=None):
        env = {**(providers.clean_env(tool) if tool else {}), **env_extra}
        calls.append({"name": name, "cmd": cmd, "env": env, "tool": tool})
        result = results.pop(0) if results else {"status": "ok", "output": "fine", "stderr": ""}
        return {"stage": name, "command": " ".join(cmd), **result}
    monkeypatch.setattr(stages, "_run", fake_run)
    return calls


def test_default_is_the_original_gemini_setup(monkeypatch):
    setenv(monkeypatch, GEMINI_API_KEY="ge-key")
    calls = capture_runs(monkeypatch)
    stages.trading_agents_raw("question")
    stages.committee("AAPL")
    ta, com = calls
    assert ta["cmd"][ta["cmd"].index("--model") + 1] == "google/gemini-4-neon"
    assert ta["env"]["GEMINI_API_KEY"] == "ge-key"
    assert com["env"]["LANGCHAIN_PROVIDER"] == "gemini" and com["env"]["LANGCHAIN_MODEL_NAME"] == "gemini-4-argon"


def test_each_tool_gets_only_its_own_key(monkeypatch):
    setenv(monkeypatch, **SECRETS, **MINIMAX, **STEPFUN, GD_LLM_VIBE="minimax:MiniMax-M3",
           GD_LLM_TA="stepfun:step-4", GD_LLM_COMMITTEE="claude:claude-opus-5-5")
    calls = capture_runs(monkeypatch)
    stages.vibe_trading("AAPL")
    stages.trading_agents_raw("question")
    stages.committee("AAPL")
    vibe, ta, com = calls
    assert vibe["env"]["LANGCHAIN_PROVIDER"] == "minimax" and vibe["env"]["MINIMAX_API_KEY"] == "mm-key"
    assert vibe["env"]["MINIMAX_BASE_URL"] == "https://minimax.example/v1"
    assert ta["cmd"][ta["cmd"].index("--model") + 1] == "openai-compatible/step-4"
    assert ta["env"]["TRADINGAGENTS_BASE_URL"] == "https://stepfun.example/v1"
    assert ta["env"]["TRADINGAGENTS_MODEL_API_KEY"] == "sf-key" and ta["env"]["TAURIC_API_KEY"] == "tauric"
    assert com["env"]["LANGCHAIN_PROVIDER"] == "anthropic" and com["env"]["ANTHROPIC_API_KEY"] == "an-key"
    secret_values = {"oa-key", "an-key", "ge-key", "mm-key", "sf-key", "alpaca", "fd-key"}
    for call, own in ((vibe, {"mm-key"}), (ta, {"sf-key"}), (com, {"an-key"})):
        leaked = (secret_values - own) & set(call["env"].values())
        assert not leaked, f"{call['name']} received {leaked}"
        assert not any(k.startswith("GD_PROVIDER_") for k in call["env"])
    # Vibe-Trading falls back to OPENAI_API_KEY when its provider key is missing: it must not be there
    assert "OPENAI_API_KEY" not in vibe["env"] and "OPENAI_API_KEY" not in com["env"]


def test_openai_compatible_paths_in_every_tool():
    entry = providers.Entry("stepfun", "openai-compatible", "step-4", "sf-key", "https://stepfun.example/v1")
    vibe = providers.spec("vibe", entry)
    assert vibe.env == {"LANGCHAIN_PROVIDER": "openai", "LANGCHAIN_MODEL_NAME": "step-4", "OPENAI_API_KEY": "sf-key",
                        "OPENAI_BASE_URL": "https://stepfun.example/v1"}
    aihf = providers.spec("aihf", entry)
    assert (aihf.provider, aihf.model_arg) == ("OpenAI", "step-4")
    assert aihf.env == {"OPENAI_API_KEY": "sf-key", "OPENAI_API_BASE": "https://stepfun.example/v1"}
    claude = providers.spec("aihf", providers.Entry("claude", "anthropic", "claude-opus-5-5", "k", ""))
    assert (claude.provider, claude.env) == ("Anthropic", {"ANTHROPIC_API_KEY": "k"})


def test_used_up_provider_falls_back_and_is_skipped_later(monkeypatch):
    setenv(monkeypatch, **MINIMAX, **STEPFUN, GD_LLM_TA="minimax:MiniMax-M3, stepfun:step-4",
           GD_LLM_VIBE="minimax:MiniMax-M3, stepfun:step-4")
    calls = capture_runs(monkeypatch, [
        {"status": "exit 1", "output": "", "stderr": "Error: insufficient_quota for this token plan"},
        {"status": "ok", "output": "TA report", "stderr": ""},
        {"status": "ok", "output": "{}", "stderr": ""},
    ])
    r = stages.trading_agents_raw("question")
    assert r["status"] == "ok" and r["output"] == "TA report" and r["model"] == "stepfun:step-4"
    assert "minimax:MiniMax-M3 exit 1" in r["stderr"] and "stepfun:step-4 ok" in r["stderr"]
    monkeypatch.setattr(stages, "_vibe_answer", lambda out, since: "")
    monkeypatch.setattr(stages, "vibe_usage", lambda since: {})
    v = stages.vibe_trading("AAPL")
    assert len(calls) == 3 and calls[2]["env"]["OPENAI_BASE_URL"] == "https://stepfun.example/v1"
    assert "used up earlier in this run" in v["stderr"]


def test_timeouts_and_research_failures_do_not_switch(monkeypatch):
    setenv(monkeypatch, **MINIMAX, **STEPFUN, GD_LLM_TA="minimax:MiniMax-M3, stepfun:step-4")
    calls = capture_runs(monkeypatch, [{"status": "timed out after 900s", "output": "", "stderr": ""}])
    assert stages.trading_agents_raw("q")["status"].startswith("timed out") and len(calls) == 1
    calls = capture_runs(monkeypatch, [{"status": "exit 2", "output": "", "stderr": "KeyError: 'close'"}])
    assert stages.trading_agents_raw("q")["status"] == "exit 2" and len(calls) == 1
    # a price of 429 in a successful report is not a quota error
    calls = capture_runs(monkeypatch, [{"status": "ok", "output": "Target 429.50, quota of shares", "stderr": ""}])
    assert stages.trading_agents_raw("q")["status"] == "ok" and len(calls) == 1


def test_profiles_without_a_key_are_skipped(monkeypatch):
    setenv(monkeypatch, OPENAI_API_KEY="oa-key", GD_LLM_TA="claude:claude-opus-5-5, openai:gpt-6-sol")
    calls = capture_runs(monkeypatch)
    r = stages.trading_agents_raw("q")
    assert len(calls) == 1 and calls[0]["env"]["OPENAI_API_KEY"] == "oa-key"
    assert "claude:claude-opus-5-5 skipped (no API key)" in r["stderr"]
    monkeypatch.delenv("OPENAI_API_KEY")
    assert stages.trading_agents_raw("q")["status"] == "no provider"


def test_minimax_needs_a_base_url_outside_vibe(monkeypatch):
    setenv(monkeypatch, MINIMAX_API_KEY="mm-key", GD_LLM_TA="minimax:MiniMax-M3")
    entry = providers.chain("ta")[0]
    assert providers.usable("vibe", entry) == "" and providers.usable("ta", entry) == "no base URL"


def test_aihf_refuses_models_missing_from_its_list(monkeypatch, tmp_path):
    setenv(monkeypatch, **STEPFUN, FINANCIAL_DATASETS_API_KEY="fd",
           GD_LLM_AIHF="stepfun:step-4, gemini:gemini-4-argon", GEMINI_API_KEY="ge-key")
    monkeypatch.setattr(stages, "aihf_registry", lambda: {"gemini-4-argon": "Google"})
    calls = capture_runs(monkeypatch)
    r = stages.ai_hedge_fund("AAPL", tmp_path)
    assert len(calls) == 1 and calls[0]["env"]["GOOGLE_API_KEY"] == "ge-key"
    assert calls[0]["env"]["FINANCIAL_DATASETS_API_KEY"] == "fd"
    assert "not in ai-hedge-fund's model list" in r["stderr"] and r["model"] == "gemini-4-argon"


@pytest.mark.parametrize(("value", "message"), [
    ("openai", "should look like profile:model"),
    ("nobody:model", "has no GD_PROVIDER_NOBODY_KIND"),
])
def test_bad_settings_stop_before_anything_runs(monkeypatch, tmp_path, capsys, value, message):
    setenv(monkeypatch, GD_LLM_TA=value)
    with pytest.raises(SystemExit) as error:
        cli.main(["AAPL", "--antigravity", "--dry-run", "--out", str(tmp_path)])
    assert error.value.code == 2 and message in capsys.readouterr().err


def test_llm_flag_overrides_env_for_one_run(monkeypatch, tmp_path):
    setenv(monkeypatch, GD_LLM_TA="gemini:gemini-4-neon", OPENAI_API_KEY="oa-key")
    seen = []
    monkeypatch.setattr(stages, "trading_agents", lambda sym, pack="", dry_run=False: seen.append(
        providers.chain("ta")[0]) or {"stage": "TradingAgents", "status": "dry-run", "model": "", "command": "",
                                      "output": "", "stderr": ""})
    assert cli.main(["AAPL", "--antigravity", "--dry-run", "--with-tools", "ta", "--llm", "ta=openai:gpt-6-sol",
                     "--out", str(tmp_path)]) == 0
    assert seen[0].profile == "openai" and seen[0].model == "gpt-6-sol"


def test_doctor_never_prints_keys(monkeypatch, capsys):
    setenv(monkeypatch, **MINIMAX, **STEPFUN, GD_LLM_TA="stepfun:step-4")
    for line in providers.describe():
        assert "mm-key" not in line and "sf-key" not in line
    text = "\n".join(providers.describe())
    assert "stepfun" in text and "minimax.example" in text and "GD_LLM_TA" in text


def test_patch_script_loads_providers_standalone(tmp_path):
    """tools/patch_aihf_models.py loads providers.py by path inside aihf's own environment."""
    import importlib.util
    import sys
    from pathlib import Path
    path = Path(providers.__file__)
    spec = importlib.util.spec_from_file_location("gta_providers_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    assert module.chain("aihf", {"GEMINI_API_KEY": "k"})[0].model == "gemini-4-argon"
    assert json.dumps([module.spec("aihf", e).provider for e in module.chain("aihf", {})]) == '["Google"]'
