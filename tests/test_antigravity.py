import json
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest

from gemini_tradingagents import antigravity, backtest, cli, data, paper


def prices(count=400):
    start = date.today() - timedelta(days=count)
    return [((start + timedelta(days=i)).isoformat(), 100.0, 151.0, 99.0, 100.0, 1e7)
            for i in range(count)]


def test_walk_forward_never_trades_on_the_signal_bar():
    bars = prices()
    first = 2 * 60 + 40
    for i in range(first, len(bars)):
        day, _, high, low, _, volume = bars[i]
        bars[i] = day, 100.0 if i == first else 150.0, high, low, 150.0, volume
    result = backtest.compare(bars, fee_bps=0)
    strategies = result["strategies"]
    long = strategies["long"]
    assert len(long["windows"]) == 3
    by_date = {bar[0]: i for i, bar in enumerate(bars)}
    assert all(by_date[w["start"]] - by_date[w["train_end"]] - 1 >= result["embargo_bars"] for w in long["windows"])
    assert long["trades"] > 0
    assert long["net_return"] == 0
    assert strategies["buy_and_hold"]["net_return"] == 0.5
    assert long["monte_carlo"]["p05_net_return"] == 0
    assert backtest.compare(bars, fee_bps=10)["strategies"]["long"]["net_return"] < 0


def test_investor_replay_uses_only_already_filed_earnings():
    bars = prices()
    future = (date.today() + timedelta(days=1)).isoformat()
    last_year = (date.today() - timedelta(days=400)).isoformat()
    old_filing = (date.today() - timedelta(days=369)).isoformat()
    more_recent = (date.today() - timedelta(days=35)).isoformat()
    filed_during_replay = (date.today() - timedelta(days=12)).isoformat()
    earnings = [{"period_end": last_year, "available": old_filing, "eps": 1},
                {"period_end": more_recent, "available": future, "eps": 2}]
    unavailable = backtest.investor_replay(bars, earnings, 0, 0, 252)
    assert set(unavailable["results"]) == {"buy_and_hold", "price_momentum_20"}
    earnings[1]["available"] = filed_during_replay
    available = backtest.investor_replay(bars, earnings, 0, 0, 252)
    assert available["results"]["reported_eps_drift_long"]["trades"] == 1
    assert available["results"]["reported_eps_drift_short"]["trades"] == 0


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "must-not-reach-agy")
    monkeypatch.setenv("GOOGLE_API_KEY", "must-not-reach-agy")
    monkeypatch.setenv("AGY_ADC_AUTH", "true")
    monkeypatch.setenv("ALPACA_SECRET", "must-not-reach-agy")
    monkeypatch.setenv("GD_ANTIGRAVITY_MODEL", "gemini-4-neon-high")
    monkeypatch.setenv("GD_ANTIGRAVITY_MODEL_JUDGE", "gemini-4-carbon-low")
    monkeypatch.delenv("FINANCIAL_DATASETS_API_KEY", raising=False)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.delenv("X402_WALLET_PRIVATE_KEY", raising=False)
    monkeypatch.setattr(data, "daily_bars", lambda symbol, days=400: prices(days))
    monkeypatch.setattr(data, "headlines", lambda symbol: {"headlines": [{"title": "Test headline", "url": "https://example.test"}]})
    monkeypatch.setattr(data, "financials", lambda symbol: {"quarters": {"net_income": 1234}})
    monkeypatch.setattr(antigravity.shutil, "which", lambda name: "/local/bin/agy")

    def unexpected_api(*args, **kwargs):
        pytest.fail("Subscription mode started the direct Gemini API client")
    monkeypatch.setattr(cli, "Gemini", unexpected_api)


def _handle_invocation(cmd, kwargs):
    assert cmd[0] == "/local/bin/agy"
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH", "ALPACA_SECRET"):
        assert key not in kwargs["env"]
    assert Path(kwargs["cwd"]).is_dir()
    streaming = "--input-format" in cmd
    prompt = json.loads(kwargs["input"])["message"]["content"] if streaming else cmd[-1]
    schema = json.loads(cmd[cmd.index("--json-schema") + 1])
    return prompt, schema, streaming


def _response(cmd, answer, streaming=False):
    envelope = {"status": "SUCCESS", "structured_output": answer, "usage": {"input_tokens": 100}}
    if streaming:
        envelope = {"event": "result", "result": envelope}
    return subprocess.CompletedProcess(cmd, 0, json.dumps(envelope), "")


def test_default_committees_are_blind_then_reach_the_judge(monkeypatch, tmp_path, setup):
    workspaces = []

    def agy(cmd, **kwargs):
        prompt, schema, streaming = _handle_invocation(cmd, kwargs)
        workspaces.append(kwargs["cwd"])
        fields = schema["properties"]
        if "strategies" in fields:
            assert "Test headline" in prompt and "net_income" in prompt
            answer = {"direction": "long", "thesis": "PLAN_MARKER", "invalidation": "New evidence",
                      "strategies": [{"name": "momentum_long"}, {"name": "breakout_short"}]}
        elif "bull_case" in fields:
            assert "PLAN_MARKER" not in prompt and prompt.count("PANEL_MARKER") == 3
            answer = {"direction": "short", "bull_case": "Test bull case", "risk": "Test risk", "rationale": "Test ruling",
                      "bear_case": "Declining demand and high financing costs can compress margins enough to invalidate the underlying revenue growth thesis."}
        elif "analysis" in fields:
            assert "PLAN_MARKER" not in prompt and "COMMITTEE NOTES" not in prompt
            answer = {"analysis": "PANEL_MARKER"}
        else:
            assert cmd[cmd.index("--model") + 1] == "gemini-4-carbon-low"
            assert "PLAN_MARKER" in prompt and "PM DECISION: short" in prompt and '"embargo_bars"' in prompt
            answer = {"verdict": "NO-GO", "decision": "no trade", "reasons": ["Flat prices"], "p_win": None,
                      "thesis": "No edge", "edge": "", "other_side": "", "invalidation": "", "unpaid_risks": []}
        return _response(cmd, answer, streaming)

    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    assert cli.main(["AAPL", "--antigravity", "--out", str(tmp_path)]) == 0
    assert len(workspaces) == len(set(workspaces)) == 6
    pack_file = next(tmp_path.glob("*-datapack.json"))
    pack = json.loads(pack_file.read_text(encoding="utf-8"))
    bt = pack["python_backtest"]["results"]
    assert set(bt["strategies"]) == {"buy_and_hold", "momentum_long", "breakout_short"}
    assert pack["market_evidence"]["fundamentals"]["quarters"]["net_income"] == 1234
    report = pack_file.with_name(pack_file.name.replace("-datapack.json", ".md")).read_text(encoding="utf-8")
    assert "Independent committee" in report and "| Antigravity final judge | gemini-4-carbon-low | 100 |" in report
    assert json.loads((tmp_path / "AAPL-latest.order.json").read_text())["order"] is None
    assert "Independent committee: ok" in next(tmp_path.glob("*.pine")).read_text(encoding="utf-8")


@pytest.mark.parametrize(("direction", "expected_rule"), [
    ("short", "the committee says short, the judge wants long"),
    ("long", "committee long, with a bear case on record"),
])
def test_fast_committee_direction_reaches_the_risk_rules(monkeypatch, tmp_path, setup, direction, expected_rule):
    stages = []
    def agy(cmd, **kwargs):
        prompt, schema, streaming = _handle_invocation(cmd, kwargs)
        fields = schema["properties"]
        if "bull_case" in fields:
            assert "sole reviewer in fast mode" in prompt
            stages.append("committee")
            answer = {"direction": direction, "bull_case": "A bull case", "risk": "Risk", "rationale": "Fixture",
                      "bear_case": "Declining demand and high financing costs can compress margins enough to invalidate the underlying revenue growth thesis."}
        else:
            assert f"PM DECISION: {direction}" in prompt
            stages.append("judge")
            answer = {"verdict": "GO", "decision": "long", "entry": 100, "stop": 70, "target": 170,
                      "reasons": ["Fixture"], "p_win": 0.65, "thesis": "Fixture", "edge": "Fixture",
                      "other_side": "Fixture", "invalidation": "Fixture", "unpaid_risks": []}
        return _response(cmd, answer, streaming)

    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    assert cli.main(["AAPL", "--antigravity", "--fast", "--only", "committee", "--out", str(tmp_path)]) == 0
    report = next(path for path in tmp_path.glob("*.md") if "-datapack" not in path.name).read_text(encoding="utf-8")
    assert stages == ["committee", "judge"]
    assert expected_rule in report
    order = json.loads((tmp_path / "AAPL-latest.order.json").read_text())["order"]
    if direction == "short":
        assert order is None
    else:
        assert order["side"] == "buy"


def test_failed_judge_cannot_replace_latest_order(monkeypatch, tmp_path, setup):
    def agy(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, '{"status":"ERROR","error":"Login required"}', "")

    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    previous = tmp_path / "AAPL-latest.order.json"
    previous.write_text('{"final":"NO-GO"}', encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        cli.main(["AAPL", "--antigravity", "--only", "vibe", "--out", str(tmp_path)])
    assert error.value.code == 1
    assert previous.read_text(encoding="utf-8") == '{"final":"NO-GO"}'
    assert not list(tmp_path.glob("*.md"))


def test_deep_mode_requests_two_years_and_five_test_windows(monkeypatch, tmp_path, setup):
    history = []
    def bars(symbol, days):
        history.append(days)
        return prices(days)

    def agy(cmd, **kwargs):
        _, _, streaming = _handle_invocation(cmd, kwargs)
        answer = {"verdict": "NO-GO", "decision": "no trade", "reasons": ["Fixture"],
                  "p_win": None, "thesis": "", "edge": "", "other_side": "", "invalidation": "", "unpaid_risks": []}
        return _response(cmd, answer, streaming)

    monkeypatch.setattr(data, "daily_bars", bars)
    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    assert cli.main(["AAPL", "--antigravity", "--deep", "--only", "vibe", "--out", str(tmp_path)]) == 0
    bt = json.loads(next(tmp_path.glob("*-datapack.json")).read_text())["python_backtest"]["results"]
    assert history == [504]
    assert len(bt["strategies"]["long"]["windows"]) == 5


def test_audit_streams_large_evidence_to_two_isolated_tasks(monkeypatch, tmp_path, setup):
    code = tmp_path / "example.py"
    code.write_text("# example\n" * 2000)
    used = []
    def agy(cmd, **kwargs):
        prompt, schema, streaming = _handle_invocation(cmd, kwargs)
        assert streaming and "example.py" in prompt
        used.append(kwargs["cwd"])
        if "findings" in schema["properties"]:
            answer = {"findings": [{"severity": "major", "where": "example.py:5", "issue": "AUDIT_MARKER"}]}
        else:
            assert "AUDIT_MARKER" in prompt
            answer = {"confirmed": [], "verdict": "FIX FIRST", "summary": "Audit result"}
        return _response(cmd, answer, streaming)

    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    assert cli.main(["audit", str(code), "--antigravity", "--out", str(tmp_path)]) == 0
    assert len(set(used)) == 2
    assert "FIX FIRST" in next(tmp_path.glob("audit-*.md")).read_text(encoding="utf-8")


def test_paper_uses_the_same_execution_path_without_model_auth(monkeypatch, tmp_path, setup):
    seen = []
    monkeypatch.setattr(paper, "paper", lambda symbol, out, send: seen.append((symbol, out, send)))
    cli.main(["AAPL", "--antigravity", "--paper", "--out", str(tmp_path)])
    assert seen == [("AAPL", tmp_path, False)]


def test_research_dry_run_makes_no_external_calls(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("Dry run tried to contact an external service")
    monkeypatch.setattr(data, "daily_bars", forbidden)
    monkeypatch.setattr(data, "headlines", forbidden)
    monkeypatch.setattr(antigravity.subprocess, "run", forbidden)
    assert cli.main(["AAPL", "--antigravity", "--deep", "--only", "brain,vibe,committee,aihf",
                     "--dry-run", "--out", str(tmp_path)]) == 0
    assert not (tmp_path / "AAPL-latest.order.json").exists()
    assert "Investor review" in next(p for p in tmp_path.glob("*.md") if "-datapack" not in p.name).read_text()


def test_with_tools_adds_api_tool_output_for_the_judge(monkeypatch, tmp_path, setup):
    from gemini_tradingagents import cli as cli_module, stages
    calls = []

    def tool(name):
        def fake(*args, **kwargs):
            calls.append(name)
            return {"stage": name, "status": "ok", "model": "api-model", "command": name,
                    "output": f"{name.upper()}_MARKER", "stderr": "", "usage": {"input_tokens": 999}}
        return fake

    monkeypatch.setattr(stages, "vibe_trading", tool("Vibe-Trading"))
    monkeypatch.setattr(stages, "trading_agents", tool("TradingAgents"))
    monkeypatch.setattr(stages, "committee", tool("Investment committee (Vibe-Trading)"))
    monkeypatch.setattr(cli_module.shutil, "which", lambda name: "/local/bin/" + str(name).split("/")[-1])

    def agy(cmd, **kwargs):
        prompt, schema, streaming = _handle_invocation(cmd, kwargs)
        if "verdict" in schema["properties"]:
            assert "VIBE-TRADING_MARKER" in prompt and "TRADINGAGENTS_MARKER" in prompt
            assert "Vibe-Trading (API key)" in prompt
            answer = {"verdict": "NO-GO", "decision": "no trade", "reasons": ["Fixture"], "p_win": None,
                      "thesis": "", "edge": "", "other_side": "", "invalidation": "", "unpaid_risks": []}
        else:
            answer = {"analysis": "Fixture"}
        return _response(cmd, answer, streaming)

    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    assert cli.main(["AAPL", "--antigravity", "--only", "vibe", "--with-tools", "vibe,ta",
                     "--out", str(tmp_path)]) == 0
    assert sorted(calls) == ["TradingAgents", "Vibe-Trading"]
    report = next(p for p in tmp_path.glob("*.md") if "-datapack" not in p.name).read_text(encoding="utf-8")
    assert "| 999 |" not in report  # API-key tokens stay out of the Antigravity usage table


@pytest.mark.parametrize(("argv", "message"), [
    (["--with-tools", "vibe,unknown"], "one or more of vibe, committee, ta"),
    (["--with-tools", "ta"], "no provider with a key"),
])
def test_with_tools_validation(monkeypatch, tmp_path, setup, capsys, argv, message):
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.delenv("GOOGLE_API_KEY")
    with pytest.raises(SystemExit) as error:
        cli.main(["AAPL", "--antigravity", *argv, "--out", str(tmp_path)])
    assert error.value.code == 2
    assert message in capsys.readouterr().err


def test_with_tools_requires_antigravity(monkeypatch, tmp_path, setup, capsys):
    with pytest.raises(SystemExit):
        cli.main(["AAPL", "--with-tools", "vibe", "--dry-run", "--out", str(tmp_path)])
    assert "only applies to --antigravity" in capsys.readouterr().err


def test_with_tools_committee_replaces_antigravity_committee(monkeypatch, tmp_path, setup):
    from gemini_tradingagents import cli as cli_module, stages
    monkeypatch.setattr(cli_module.shutil, "which", lambda name: "/local/bin/" + str(name).split("/")[-1])
    monkeypatch.setattr(stages, "committee", lambda sym, dry_run=False: {
        "stage": "Investment committee (Vibe-Trading)", "status": "ok", "model": "stepfun:step-5",
        "command": "vibe-trading", "stderr": "",
        "output": "BEAR: Margin compression and slowing demand could reverse the trend quickly.\nPM DECISION: short",
    })
    agy_calls = []

    def agy(cmd, **kwargs):
        prompt, schema, streaming = _handle_invocation(cmd, kwargs)
        agy_calls.append(set(schema["properties"]))
        assert "bull_case" not in schema["properties"]  # Antigravity committee must not run when tool committee succeeds
        if "strategies" in schema["properties"]:
            answer = {"direction": "long", "thesis": "T", "invalidation": "I", "strategies": [{"name": "long"}]}
        else:
            assert "Investment committee (Vibe-Trading) (API key)" in prompt and "PM DECISION: short" in prompt
            answer = {"verdict": "GO", "decision": "long", "entry": 100, "stop": 70, "target": 170,
                      "reasons": ["Fixture"], "p_win": 0.65, "thesis": "Fixture", "edge": "Fixture",
                      "other_side": "Fixture", "invalidation": "Fixture", "unpaid_risks": []}
        return _response(cmd, answer, streaming)

    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    assert cli.main(["AAPL", "--antigravity", "--only", "brain,committee", "--with-tools", "committee",
                     "--out", str(tmp_path)]) == 0
    assert len(agy_calls) == 2  # research plan + final judge only
    report = next(p for p in tmp_path.glob("*.md") if "-datapack" not in p.name).read_text(encoding="utf-8")
    assert "the committee says short, the judge wants long" in report


def test_with_tools_committee_falls_back_to_antigravity_on_failure(monkeypatch, tmp_path, setup):
    from gemini_tradingagents import cli as cli_module, stages
    monkeypatch.setattr(cli_module.shutil, "which", lambda name: "/local/bin/" + str(name).split("/")[-1])
    monkeypatch.setattr(stages, "committee", lambda sym, dry_run=False: {
        "stage": "Investment committee (Vibe-Trading)", "status": "quota (429)", "model": "stepfun:step-5",
        "command": "vibe-trading", "output": "", "stderr": "429 quota exceeded",
    })
    ran_agy_committee = []

    def agy(cmd, **kwargs):
        _, schema, streaming = _handle_invocation(cmd, kwargs)
        if "bull_case" in schema["properties"]:
            ran_agy_committee.append(True)
            answer = {"direction": "long", "bull_case": "Bull", "risk": "Risk", "rationale": "Fallback",
                      "bear_case": "Slowing enterprise demand and higher financing costs could compress margins significantly."}
        else:
            answer = {"verdict": "NO-GO", "decision": "no trade", "reasons": ["Fixture"], "p_win": None,
                      "thesis": "", "edge": "", "other_side": "", "invalidation": "", "unpaid_risks": []}
        return _response(cmd, answer, streaming)

    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    assert cli.main(["AAPL", "--antigravity", "--fast", "--only", "committee", "--with-tools", "committee",
                     "--out", str(tmp_path)]) == 0
    assert ran_agy_committee == [True]
