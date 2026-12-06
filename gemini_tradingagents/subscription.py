"""Trading research workflow using the signed-in Antigravity CLI."""

import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree.ElementTree import ParseError

from . import antigravity, backtest, brain, data, desk, judge, laws, progress, rules, stages

STRING = {"type": "STRING"}
ANALYSIS = {"type": "OBJECT", "properties": {"analysis": STRING}, "required": ["analysis"]}
COMMITTEE = {"type": "OBJECT", "properties": {
    "direction": {"type": "STRING", "enum": ["long", "short", "neutral", "split"]},
    "bull_case": STRING, "bear_case": STRING, "risk": STRING, "rationale": STRING,
}, "required": ["direction", "bull_case", "bear_case", "risk", "rationale"]}
PLAN = {**brain.PLAN_SCHEMA, "properties": {
    **brain.PLAN_SCHEMA["properties"],
    "strategies": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "name": {"type": "STRING", "enum": list(backtest.STRATEGIES)},
        "rules": STRING,
    }, "required": ["name"]}},
}}
BACKTEST_FIELDS = ("oos_end", "backtest_recent_return", "backtest_older_return",
                   "embargo_bars", "max_lookback_bars", "horizon_bars")
VERDICT = {**judge.SCHEMA, "properties": {
    **{k: v for k, v in judge.SCHEMA["properties"].items() if k not in BACKTEST_FIELDS},
    "strategy": {"type": "STRING", "enum": ["none", *backtest.STRATEGIES]},
}}
DEFAULT_PLAN = {**brain.DEFAULT_PLAN, "source": "Python fallback", "thesis": "Evaluate the default SMA rules against buy-and-hold.",
                "strategies": [{"name": name, "rules": backtest.DESCRIPTIONS[name]} for name in ("long", "short")]}
NO_TRADE = {"verdict": "NO-GO", "decision": "no trade", "reasons": ["Dry run: no model called."]}
API_TOOLS = ("vibe", "committee", "ta")  # real tools run with GEMINI_API_KEY next to the agy stages
PANEL = {
    "Bull analyst": "Develop the strongest support for a long thesis and identify what could disprove it.",
    "Bear analyst": "Develop the strongest adverse case, with verifiable evidence and an explicit invalidation.",
    "Risk officer": "Examine gap, event, data quality, price and liquidity risks. Identify who takes the other side.",
}


def _snapshot(symbol, *, dry_run, include_investor):
    if dry_run:
        return {"status": "dry run"}
    crypto = data.is_crypto(symbol) or symbol.endswith(("-USD", "-USDC"))
    fetchers = {"news": data.headlines}
    if not crypto:
        fetchers["fundamentals"] = data.financials
        if os.environ.get("SEC_USER_AGENT"):
            fetchers["sec"] = data.sec_snapshot
        if include_investor and os.environ.get("FINANCIAL_DATASETS_API_KEY"):
            fetchers["investor_financials"] = lambda ticker: data.investor_financials(
                ticker, os.environ["FINANCIAL_DATASETS_API_KEY"]
            )
    snapshot = {}
    with ThreadPoolExecutor(max_workers=len(fetchers)) as pool:
        pending = {key: pool.submit(fetch, symbol) for key, fetch in fetchers.items()}
        for key, job in pending.items():
            try:
                snapshot[key] = job.result()
            except (OSError, ValueError, ParseError, TypeError, KeyError) as e:
                snapshot[key] = {"status": "unavailable", "error": type(e).__name__}
    if crypto:
        snapshot["fundamentals"] = {"status": "not applicable"}
    return snapshot


def _optional_task(agent, name, role, prompt, schema, preview):
    try:
        return agent.task(name, role, prompt, schema, preview)
    except antigravity.AntigravityError as e:
        return preview, {"stage": name, "status": "failed", "model": antigravity.model_for(role) or "agy default",
                         "command": "", "output": "", "stderr": str(e)}


def _research_plan(agent, evidence):
    choices = json.dumps(backtest.DESCRIPTIONS)
    prompt = f"""Write an investment research brief for the asset in this market evidence.
Assess a 2–6 week thesis, the trade direction, invalidation, risks and sourced fundamentals and headlines.
Name two or three tests from the executable strategy catalog. Explain what each selected strategy tests.
Catalog: {choices}

MARKET EVIDENCE
{evidence}"""
    preview = {**DEFAULT_PLAN, "thesis": "Dry run: no model called."} if agent.dry_run else DEFAULT_PLAN
    plan, stage = _optional_task(agent, "Antigravity research plan", "strategist", prompt, PLAN, preview)
    if stage["status"] == "ok":
        plan["source"] = f"Antigravity ({stage['model']})"
    names = list(dict.fromkeys(s["name"] for s in plan["strategies"]))[:3] or ["long", "short"]
    plan["strategies"] = [{"name": name, "rules": backtest.DESCRIPTIONS[name]} for name in names]
    return plan, stage


def _committee(agent, evidence, fast):
    reviews = []
    if not fast:
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [pool.submit(_optional_task, agent, role, "analyst",
                                f"{assignment} Write an independent research review using this market evidence.\n{evidence}",
                                ANALYSIS, {"analysis": "Dry run: no review."}) for role, assignment in PANEL.items()]
            reviews = [job.result()[1] for job in jobs]
    notes = "\n".join(f"{s['stage']}: {s['output'] or s['status']}" for s in reviews)
    prompt = f"""Act as the investment committee's portfolio manager. Determine a direction for the asset
using only the market evidence and any panel notes below. Give a thesis for each side, quantify risks
where supported, and state the rationale for the directional vote. Include a substantive bear case.

MARKET EVIDENCE
{evidence}

COMMITTEE NOTES
{notes or 'You are the sole reviewer in fast mode.'}"""
    preview = {"direction": "neutral", "bull_case": "", "bear_case": "", "risk": "", "rationale": ""}
    vote, stage = _optional_task(agent, "Independent committee", "analyst", prompt, COMMITTEE, preview)
    if stage["status"] == "ok":
        stage["output"] = (f"BULL: {vote['bull_case']}\nBEAR: {vote['bear_case']}\nRISK: {vote['risk']}\n"
                           f"{vote['rationale']}\nPM DECISION: {vote['direction']}")
        if any(review["status"] != "ok" for review in reviews):
            stage["status"] = "incomplete"
        else:
            _, has_bear_case = laws.committee_view(f"BEAR: {vote['bear_case']}")
            stage["committee_signal"] = vote["direction"], has_bear_case
    return [*reviews, stage]


def _investor_review(agent, evidence, bars, snapshot, out_dir, symbol):
    limits = laws.mandate()
    replay = {"status": "dry run"} if agent.dry_run else backtest.investor_replay(
        bars, snapshot.get("sec", {}).get("quarterly_eps", []), limits["fee_bps"], limits["slippage_atr"],
        365 if data.is_crypto_bars(bars) else 252,
    )
    prompt = f"""Write an investor review from four perspectives: Graham-style downside protection,
Buffett-style business quality, Munger-style adverse cases and earnings/price momentum.
Compare the views, cite only supplied evidence, and flag missing valuation or historical earnings inputs.

MARKET EVIDENCE
{evidence}

INVESTOR REPLAY
{json.dumps(replay)}"""
    answer, stage = _optional_task(agent, "Investor review", "analyst", prompt, ANALYSIS,
                                  {"analysis": "Dry run: no investor review."})
    if stage["status"] == "ok":
        stage["output"] = answer["analysis"] + "\n\nPYTHON INVESTOR REPLAY\n" + json.dumps(replay)
        path = Path(out_dir) / f"aihf-{symbol}.json"
        path.write_text(json.dumps({"symbol": symbol, "source": "Antigravity", **answer, "replay": replay}, indent=1),
                        encoding="utf-8")
    return stage


def _api_tools(tools, symbol, evidence, plan_txt, dry_run, fast, deep):
    """Run the installed API-key tools (Vibe-Trading, its committee, TradingAgents) as extra research stages.
    Their output is evidence for the agy judge; the Python backtest still gates every GO."""
    iters = os.environ.get("GD_VIBE_MAX_ITER_FAST", "4") if fast else None
    calls = {
        "vibe": ("Vibe-Trading", lambda: stages.vibe_trading(symbol, dry_run, deep, plan_txt, iters)),
        "committee": ("Investment committee (Vibe-Trading)", lambda: stages.committee(symbol, dry_run)),
        "ta": ("TradingAgents", lambda: stages.trading_agents(symbol, f"{evidence}\n\n{plan_txt}", dry_run)),
    }
    selected = [name for name in API_TOOLS if name in tools]
    results = []
    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        jobs = [(calls[name][0], pool.submit(calls[name][1])) for name in selected]
        for label, job in jobs:
            try:
                stage = job.result()
            except Exception as e:  # a broken third-party tool must not stop the run
                stage = {"stage": label, "status": "failed", "model": "", "command": "", "output": "",
                         "stderr": f"{type(e).__name__}: {str(e)[:300]}"}
            # API tokens are billed to the key, so keep them out of the Antigravity usage table
            stage["api_usage"] = stage.pop("usage", None)
            stage["stage"] = f"{stage['stage']} (API key)"
            results.append(stage)
    return results


def _judge(agent, symbol, metrics, research_stages, mandate, bt, ran_backtest):
    prompt = (
        "Issue the final risk review based on the independent research stages below.\n"
        f"{judge.RISK_INSTRUCTION}\nUse strategy to name the specific Python-tested strategy behind a long or short judgment. "
        "Use strategy=none if no test is selected. Return the final verdict and supporting rationale.\n\n"
        + judge._prompt(symbol, metrics, research_stages, {k: v for k, v in mandate.items() if k != "kill_switch_file"})
    )
    verdict, stage = agent.task("Antigravity final judge", "judge", prompt, VERDICT, NO_TRADE)
    if agent.dry_run:
        return verdict, stage, ""
    for key in ("entry", "stop", "target"):
        if verdict.get(key) is not None and verdict[key] <= 0:
            raise antigravity.AntigravityError(f"agy supplied a non-positive {key}.")
    if verdict.get("p_win") is not None and not 0 <= verdict["p_win"] <= 1:
        raise antigravity.AntigravityError("agy supplied a probability outside [0, 1].")

    name = verdict.get("strategy")
    stats = bt.get("strategies", {}).get(name)
    validated = stats and stats.get("direction") == verdict["decision"]
    if validated:
        verdict.update(oos_end=bt["test_end"], backtest_recent_return=stats["recent_return"],
                       backtest_older_return=stats["older_return"], embargo_bars=bt["embargo_bars"],
                       max_lookback_bars=stats["max_lookback_bars"], horizon_bars=stats["horizon_bars"])
    if ran_backtest and verdict["verdict"] != "NO-GO" and (not validated or stats["trades"] < 30):
        verdict["verdict"] = "NO-GO"
        verdict["reasons"].append("Python found no selected, same-direction backtest with at least 30 closed test trades.")
    return verdict, stage, bt["test_end"] if validated else ""


def run(symbol, out_dir, stamp, capital=10_000, dry_run=False, only=None, *, fast=False, deep=False, tools=()):
    symbol = symbol.upper()
    stages.providers.reset_run()  # every report starts with all providers available
    todo = only if only is not None else {"brain", "vibe", "committee"} | ({"aihf"} if stages.has_aihf_data() else set())
    agent = antigravity.Antigravity(dry_run)
    if dry_run:
        bars, metrics, metrics_txt = [], {}, "Dry run: no market data fetched."
    else:
        days = (730 if data.is_crypto(symbol) else 504) if deep else (252 if fast else 400)
        with progress.step("Price history", f"{symbol}, {days} days"):
            try:
                bars = data.daily_bars(symbol, days=days)
            except (IndexError, KeyError, TypeError) as e:
                raise antigravity.AntigravityError(f"The market data source returned no daily bars for {symbol}.") from e
        if not bars or any(not all(math.isfinite(price) and price > 0 for price in bar[1:5]) for bar in bars):
            raise antigravity.AntigravityError(f"No usable daily price history for {symbol}.")
        metrics = data.metrics(bars)
        metrics_txt = data.fmt_metrics(metrics)

    if dry_run:
        snapshot = _snapshot(symbol, dry_run=dry_run, include_investor="aihf" in todo)
    else:
        with progress.step("News, fundamentals and filings", symbol):
            snapshot = _snapshot(symbol, dry_run=dry_run, include_investor="aihf" in todo)
    evidence = f"ASSET {symbol}\n{metrics_txt}\n{json.dumps(snapshot, ensure_ascii=False)}"
    research_stages = [{"stage": "Market evidence", "model": "Python", "command": "",
                        "status": "dry run" if dry_run else "collected", "output": evidence}]
    tool_set = set(tools)
    use_tool_committee = "committee" in tool_set
    with ThreadPoolExecutor(max_workers=3) as pool:
        plan_job = pool.submit(_research_plan, agent, evidence) if "brain" in todo else None
        committee_job = (pool.submit(_committee, agent, evidence, fast)
                         if "committee" in todo and not use_tool_committee else None)
        plan = DEFAULT_PLAN
        if plan_job:
            plan, stage = plan_job.result()
            research_stages.append(stage)
        tools_job = (pool.submit(_api_tools, tool_set, symbol, evidence, brain.plan_text(plan), dry_run, fast, deep)
                     if tool_set else None)
        bt = {"status": "not run"}
        if "vibe" in todo:
            if dry_run:
                bt = {"status": "dry run"}
            else:
                limits = laws.mandate()
                with progress.step("Python backtest", ", ".join(s["name"] for s in plan["strategies"])) as shown:
                    bt = backtest.compare(bars, limits["fee_bps"], names=[s["name"] for s in plan["strategies"]],
                                          slippage_atr=limits["slippage_atr"], windows=2 if fast else (5 if deep else 3),
                                          annualization=365 if data.is_crypto_bars(bars) else 252)
                    shown["status"] = bt["status"]
        bt_stage = {"stage": "Python backtest", "status": bt["status"], "model": "Python", "command": "",
                    "output": json.dumps(bt, indent=1), "results": bt}
        if "vibe" in todo:
            research_stages.append(bt_stage)
        if committee_job:
            research_stages.extend(committee_job.result())
        tool_stages = tools_job.result() if tools_job else []
        research_stages.extend(tool_stages)
    if use_tool_committee and "committee" in todo and not dry_run:
        tool_committee = next((s for s in tool_stages if "ommittee" in s["stage"]), None)
        if not (tool_committee and tool_committee.get("status") == "ok" and tool_committee.get("output")):
            progress.say("fallback Independent committee: Vibe-Trading committee failed; using Antigravity committee")
            research_stages.extend(_committee(agent, evidence, fast))

    if "aihf" in todo:
        research_stages.append(_investor_review(agent, evidence, bars, snapshot, out_dir, symbol))
    verdict, judge_stage, test_end = _judge(agent, symbol, metrics_txt, research_stages, rules.mandate(),
                                           bt, "vibe" in todo)
    ptxt = brain.plan_text(plan)
    result = desk._finalize(symbol, out_dir, capital, metrics, metrics_txt, plan, ptxt, research_stages, test_end,
                            verdict, "dry run" if dry_run else "Antigravity CLI", check_history=not dry_run)
    desk.data_pack(symbol, metrics_txt, bt_stage, out_dir, stamp, ptxt, subscription=True, market=snapshot)
    result.update(judge_model=judge_stage["model"], subscription=True, tested_strategy=verdict.get("strategy"))
    return result, antigravity.usage_summary([*research_stages, judge_stage])
