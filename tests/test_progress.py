"""Live progress lines on stderr."""
import time

from gemini_tradingagents import cli, progress, providers, stages
from test_antigravity import _handle_invocation, _response, setup  # noqa: F401  (pytest fixture)
from test_providers import MINIMAX, STEPFUN, capture_runs, setenv


def test_step_reports_start_heartbeat_and_status(monkeypatch, capsys):
    monkeypatch.setenv("GD_PROGRESS_HEARTBEAT", "0.05")
    progress.reset()
    with progress.step("Slow tool", "minimax:M") as shown:
        time.sleep(0.18)
        shown["status"] = "ok"
    err = capsys.readouterr().err
    assert "start  Slow tool (minimax:M)" in err
    assert "Slow tool still running" in err
    assert "done   Slow tool: ok" in err
    assert err.splitlines()[0].startswith("[00:00]")


def test_failed_step_is_reported_and_reraised(capsys):
    try:
        with progress.step("Broken"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert "done   Broken: failed" in capsys.readouterr().err


def test_progress_can_be_turned_off(monkeypatch, capsys):
    monkeypatch.setenv("GD_PROGRESS", "0")
    with progress.step("Quiet") as shown:
        shown["status"] = "ok"
    progress.say("hidden")
    assert capsys.readouterr().err == ""


def test_provider_switch_is_announced(monkeypatch, capsys):
    setenv(monkeypatch, **MINIMAX, **STEPFUN, GD_LLM_TA="minimax:MiniMax-M3, stepfun:step-4")
    capture_runs(monkeypatch, [{"status": "quota (429)", "output": "", "stderr": "429"},
                               {"status": "ok", "output": "report", "stderr": ""}])
    stages.trading_agents_raw("q")
    err = capsys.readouterr().err
    assert "start  TradingAgents (minimax:MiniMax-M3)" in err
    assert "switch TradingAgents: minimax looks used up" in err
    assert "done   TradingAgents: ok" in err


def test_antigravity_run_shows_each_step(monkeypatch, tmp_path, setup, capsys):  # noqa: F811
    def agy(cmd, **kwargs):
        _, schema, streaming = _handle_invocation(cmd, kwargs)
        if "verdict" in schema["properties"]:
            answer = {"verdict": "NO-GO", "decision": "no trade", "reasons": ["Fixture"], "p_win": None,
                      "thesis": "", "edge": "", "other_side": "", "invalidation": "", "unpaid_risks": []}
        elif "strategies" in schema["properties"]:
            answer = {"direction": "long", "thesis": "T", "invalidation": "I", "strategies": [{"name": "long"}]}
        else:
            answer = {"analysis": "Fixture"}
        return _response(cmd, answer, streaming)
    monkeypatch.setattr(stages.providers, "reset_run", providers.reset_run)
    from gemini_tradingagents import antigravity
    monkeypatch.setattr(antigravity.subprocess, "run", agy)
    assert cli.main(["AAPL", "--antigravity", "--only", "brain,vibe", "--out", str(tmp_path)]) == 0
    err = capsys.readouterr().err
    for line in ("Researching AAPL (Antigravity workflow)", "start  Price history", "start  Antigravity research plan",
                 "done   Python backtest: ok", "done   Antigravity final judge: ok", "All steps finished"):
        assert line in err, line
