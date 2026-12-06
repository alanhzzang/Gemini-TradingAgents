"""gemini-tradingagents command line.

  gemini-tradingagents AAPL                     run all 4 stages, write one report
  gemini-tradingagents AAPL --antigravity       use the signed-in Antigravity CLI for research
  gemini-tradingagents AAPL --only vibe,ta      run some stages (vibe, aihf, ta); the Carbon judge always runs
  gemini-tradingagents AAPL --paper             print the Alpaca PAPER order from the latest AAPL verdict
  gemini-tradingagents AAPL --paper --send      send it to Alpaca PAPER (paper-api only)
  gemini-tradingagents audit strategy.py --report backtest.txt
  gemini-tradingagents doctor                   what is installed, which keys are set
  gemini-tradingagents models                   which model does which job
  gemini-tradingagents --dry-run AAPL           show every command, call nothing
"""
import argparse
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from .llm import Gemini
from .roles import PRICES, ROLES, model_for

JOBS = {"collector": "Vibe-Trading: data, backtest, walk-forward", "analyst": "ai-hedge-fund: investor committee",
        "strategist": "TradingAgents: deep research with sources", "judge": "ADK judge: final verdict + target position"}


def load_env(path=".env"):
    for p in (Path(path), Path(__file__).resolve().parent.parent / ".env"):
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    if v.strip():
                        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return


def _ver(cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=60, env={**os.environ, "WSL_UTF8": "1"})
        raw = p.stdout or p.stderr
        txt = raw.decode("utf-16-le" if b"\x00" in raw else "utf-8", errors="replace").strip()  # wsl.exe may answer in UTF-16
        return txt.splitlines()[0][:90] if txt else f"exit {p.returncode}"
    except (OSError, subprocess.TimeoutExpired, IndexError) as e:  # OSError: missing or not executable
        return f"missing ({type(e).__name__})"


def doctor():
    print("Tools:")
    from .stages import aihf_exe, vibe_exe
    print(f"  agy            {_ver(['agy', '--version'])}")
    for label, exe in (("vibe-trading", vibe_exe()), ("aihf (optional)", aihf_exe())):
        print(f"  {label:15s} {_ver([exe, '--version'])}  [{exe}]")
    if shutil.which("tradingagents") or platform.system() != "Windows":
        print(f"  tradingagents  {_ver(['tradingagents', '--version'])}")
    else:
        print(f"  tradingagents  (WSL) {_ver(['wsl', '-e', 'bash', '-lc', '~/.local/bin/tradingagents --version'])}")
    try:
        import google.adk
        print(f"  google-adk     {getattr(google.adk, '__version__', 'installed')}")
    except ImportError:
        print("  google-adk     missing (judge falls back to plain HTTPS)")
    print("Keys (set or not, values never printed):")
    for k in ["GEMINI_API_KEY", "FINANCIAL_DATASETS_API_KEY", "X402_WALLET_PRIVATE_KEY", "TAURIC_API_KEY", "ALPACA_KEY", "ALPACA_SECRET", "SEC_USER_AGENT"]:
        print(f"  {k:28s} {'set' if os.environ.get(k) else '-'}")
    from . import providers
    for line in providers.describe():
        print(line)


def _api_tools(ap, value, dry_run):
    """Validate --with-tools: known names, a usable provider for each tool, and the tools actually installed."""
    if not value:
        return set()
    from . import providers
    from .stages import tool_exe
    tools = {part.strip() for part in value.split(",") if part.strip()}
    if not tools or not tools <= {"vibe", "committee", "ta"}:
        ap.error("--with-tools requires one or more of vibe, committee, ta")
    if dry_run:
        return tools
    for tool in sorted(tools):
        entries = providers.chain(tool)
        if not any(not providers.usable(tool, e) for e in entries):
            tried = ", ".join(f"{e.profile}:{e.model} ({providers.usable(tool, e)})" for e in entries)
            ap.error(f"--with-tools {tool}: no provider with a key ({tried}). Set GEMINI_API_KEY, or GD_PROVIDER_* "
                     f"and GD_LLM_{tool.upper()} in .env")
    missing = []
    if tools & {"vibe", "committee"} and not shutil.which(tool_exe("vibe", "vibe-trading")):
        missing.append("Vibe-Trading (.tools/vibe)")
    if "ta" in tools and not shutil.which("tradingagents") and platform.system() != "Windows":
        missing.append("TradingAgents")
    if missing:
        ap.error(f"--with-tools: {', '.join(missing)} not installed; see install.sh / install.ps1")
    return tools


def main(argv=None):
    load_env()
    from .certs import env as ca_env
    for k, v in ca_env().items():  # same CA fix for google-adk / httpx in this process
        os.environ.setdefault(k, v)
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="gemini-tradingagents", description="Three proven trading repos, four Gemini 4 models, one verdict.")
    ap.add_argument("--dry-run", action="store_true", help="show every command, call nothing (no key needed)")
    ap.add_argument("--antigravity", action="store_true", help="research a symbol with the local Google login in agy")
    ap.add_argument("--out", default="reports")
    cmds = {"audit", "doctor", "models", "score"}
    takes_value = {"--out", "--only", "--capital", "--report", "--with-tools", "--llm"}
    first = next((a for i, a in enumerate(argv) if not a.startswith("-") and (i == 0 or argv[i - 1] not in takes_value)), None)
    if first and first not in cmds:
        ap.add_argument("symbol")
        ap.add_argument("--only", help="comma list of stages: brain, vibe, committee, aihf")
        ap.add_argument("--capital", type=float, default=10_000)
        ap.add_argument("--deep", action="store_true", help="heavier Vibe-Trading run (2 years, 30 steps): slower and costlier")
        ap.add_argument("--fast", action="store_true", help="cheapest: Vibe-Trading 4 steps + one Argon committee call")
        ap.add_argument("--paper", action="store_true", help="build the Alpaca PAPER order from the latest verdict")
        ap.add_argument("--with-tools", help="with --antigravity: also run these installed tools on their API providers "
                        "(comma list: vibe, committee, ta)")
        ap.add_argument("--llm", action="append", default=[], metavar="TOOL=PROFILE:MODEL[,...]",
                        help="for this run, the provider list of one tool (vibe, committee, ta, aihf), e.g. "
                             "ta=openai:gpt-6-sol,gemini:gemini-4-neon; repeatable")
        ap.add_argument("--send", action="store_true", help="with --paper: send it (paper-api.alpaca.markets only)")
        args = ap.parse_args(argv)
        from . import providers
        try:
            providers.clear_overrides()
            for item in args.llm:
                tool, sep, value = item.partition("=")
                if not sep:
                    raise providers.ConfigError(f"--llm {item}: use TOOL=PROFILE:MODEL, e.g. ta=openai:gpt-6-sol")
                providers.set_override(tool.strip(), value)
            providers.validate()
        except providers.ConfigError as e:
            ap.error(f"provider settings: {e}")
        if args.paper and args.send and args.dry_run:
            ap.error("--dry-run cannot be combined with --paper --send")
        if args.antigravity:
            if not re.fullmatch(r"[A-Za-z0-9^][A-Za-z0-9.^=_-]{0,39}", args.symbol):
                ap.error("invalid market symbol")
            if not math.isfinite(args.capital) or args.capital <= 0:
                ap.error("--capital must be a positive finite number")
        out = Path(args.out)
        out.mkdir(exist_ok=True)
        if args.paper:
            from .paper import paper
            return paper(args.symbol, out, send=args.send)
        from .desk import report_md, run
        from . import progress
        progress.reset()
        if not args.dry_run:
            mode = "Antigravity" + (f" + tools {args.with_tools}" if args.with_tools else "") if args.antigravity else "API"
            progress.say(f"Researching {args.symbol.upper()} ({mode} workflow); progress below, set GD_PROGRESS=0 to hide")
        if args.antigravity:
            from .antigravity import AntigravityError
            from .subscription import run as run_antigravity
            selected = None
            if args.only is not None:
                selected = {part.strip() for part in args.only.split(",")}
                if "ta" in selected:
                    selected = (selected - {"ta"}) | {"brain"}
                if not selected <= {"brain", "vibe", "committee", "aihf"}:
                    ap.error("--only requires one or more of brain, vibe, committee, aihf")
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-antigravity")
            if args.dry_run:
                stamp += "-dryrun"
            try:
                r, usage = run_antigravity(args.symbol, out, stamp, args.capital, args.dry_run,
                                          only=selected, fast=args.fast, deep=args.deep,
                                          tools=_api_tools(ap, args.with_tools, args.dry_run))
            except (AntigravityError, OSError, ValueError) as e:
                ap.exit(1, f"Antigravity research failed: {e}\n")
        else:
            if args.with_tools:
                ap.error("--with-tools only applies to --antigravity (the API workflow already runs every tool)")
            llm = Gemini(dry_run=args.dry_run)
            r = run(llm, args.symbol, out, args.capital, args.dry_run, args.only.split(",") if args.only else None, deep=args.deep, fast=args.fast)
            stamp = datetime.now().strftime("%Y%m%d-%H%M") + ("-dryrun" if args.dry_run else "")
            usage = llm.usage.table()
        if not args.dry_run:
            progress.say("All steps finished; writing the report")
        path = out / f"{r['symbol']}-{stamp}.md"
        path.write_text(report_md(r, usage), encoding="utf-8")
        if not (args.antigravity and args.dry_run):
            from .rules import mandate
            (out / f"{r['symbol']}-latest.order.json").write_text(json.dumps(
                {"order": r["order"], "final": r["final"], "generated": r["generated"], "dry_run": args.dry_run,
                 "capital": args.capital, "max_position_pct": mandate()["max_position_pct"]},
                indent=1))
        for s in r["stages"]:
            print(f"{s['stage']:14s} {s.get('model', ''):18s} {s['status']}" + (f"  $ {s['command']}" if args.dry_run else ""))
            if s["status"] in ("needs billing", "failed") and s.get("stderr"):
                print("               " + s["stderr"].splitlines()[0][:200])
        print(f"Judge          {r.get('judge_model') or model_for('judge'):18s} {r['judge_engine']}")
        print(f"Verdict: {r['final']}")
        o = r["order"]
        if o:
            print(f"{o['side'].upper()} {o['qty']} {o['symbol']} · entry {o['entry']} · stop {o['stop']} · Target 1 {o['target_1']} · Target 2 {o['target_2']}")
        print(f"Report: {path}")
        if not args.dry_run:
            from .laws import journal
            journal(out / "journal.csv", r)
        from .pine import write as write_pine
        pine_path = write_pine(r, out, stamp)
        print(f"TradingView: open Pine Editor, paste {pine_path}, click Add to chart")
        return 0
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("audit", help="second opinion on a strategy's code and backtest report (Neon finds, Carbon confirms)")
    a.add_argument("code", nargs="+")
    a.add_argument("--report")
    a.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)
    d = sub.add_parser("doctor")
    m = sub.add_parser("models")
    s = sub.add_parser("score", help="hit rate, Brier score and calibration of past GO calls in reports/journal.csv")
    for command in (a, d, m, s):
        command.add_argument("--antigravity", action="store_true", default=argparse.SUPPRESS)
        command.add_argument("--out", default=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.cmd == "score":
        from . import data, score
        print(score.report(Path(args.out) / "journal.csv", data.daily_bars))
        return 0
    if args.cmd == "doctor":
        return doctor()
    if args.cmd == "models":
        if args.antigravity:
            from .antigravity import model_for as agy_model
            for role, job in {"strategist": "Research plan and strategy audit", "analyst": "Committee and investor review",
                              "judge": "Final risk and audit verification"}.items():
                print(f"{role:12s} {agy_model(role) or 'agy default':24s} {job}")
            print("collector    Python daily-bar backtests and market data")
            return 0
        for role, m in ((r, model_for(r)) for r in ROLES):
            print(f"{m:20s} ${PRICES[m][0]}/{PRICES[m][1]} per 1M  {JOBS[role]}")
        from . import providers
        try:
            for line in providers.describe()[-5:]:
                print(line)
        except providers.ConfigError as e:
            print(f"provider settings: {e}")
        return 0
    from .audit import audit, audit_antigravity, audit_md
    if args.antigravity:
        from .antigravity import AntigravityError
        try:
            findings, v, usage, models = audit_antigravity(args.code, args.report, args.dry_run)
        except (AntigravityError, OSError, ValueError) as e:
            ap.exit(1, f"Antigravity audit failed: {e}\n")
    else:
        llm = Gemini(dry_run=args.dry_run)
        findings, v = audit(llm, args.code, args.report)
        usage, models = llm.usage.table(), None
    out = Path(args.out)
    out.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-antigravity" if args.antigravity else "%Y%m%d-%H%M")
    path = out / f"audit-{stamp}{'-dryrun' if args.dry_run else ''}.md"
    path.write_text(audit_md(findings, v, usage, models=models), encoding="utf-8")
    print(f"Verdict: {v.get('verdict', 'n/a')}\nReport: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
