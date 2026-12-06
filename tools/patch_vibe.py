"""Patch the installed Vibe-Trading copy in .tools/vibe for two third-party provider issues:

1. Cumulative streaming usage (StepFun and similar OpenAI-compatible servers):
   Some providers attach cumulative token usage to every streamed SSE chunk. LangChain's
   AIMessageChunk.__add__ sums usage across chunks, turning a ~15k-token call into ~2M tokens
   and tripping Vibe-Trading's swarm WorkerStatus.token_limit on iteration 0. When more than one
   chunk reports non-zero input_tokens, keep the last chunk's usage instead of the sum.
   Compliant providers (OpenAI, Anthropic, Gemini, DeepSeek, MiniMax) report input_tokens on at
   most one chunk and are unaffected.

2. Investment committee iteration cap (MiniMax and other token-limited plans):
   investment_committee.yaml hardcodes max_iterations: 50 on all four agents (ignoring
   SWARM_WORKER_MAX_ITER). Cap it (default 12, or pass --committee-max-iter N; 50 restores
   upstream default) so the committee wraps up before exhausting 5-hour token plans.

This edits the installed copy in .tools/vibe only; re-run after upgrading vibe-trading-ai:

    .tools/vibe/bin/python tools/patch_vibe.py
    .tools/vibe/bin/python tools/patch_vibe.py --committee-max-iter 10
"""
import argparse
import re
import sys
from pathlib import Path

MARKER = "gta-patch: avoid summing cumulative SSE usage"

_INIT_TARGET = (
    '            cancelled_usage = None\n'
    '            interrupted: Optional["StreamInterrupted"] = None\n'
)
_INIT_REPLACE = (
    '            cancelled_usage = None\n'
    f'            last_chunk_usage = None  # {MARKER}\n'
    '            usage_input_chunks = 0\n'
    '            interrupted: Optional["StreamInterrupted"] = None\n'
)

_ACCUM_TARGET = '                    accumulated = chunk if accumulated is None else accumulated + chunk\n'
_ACCUM_REPLACE = (
    '                    chunk_usage = getattr(chunk, "usage_metadata", None)\n'
    '                    if isinstance(chunk_usage, dict) and (chunk_usage.get("input_tokens") or 0) > 0:\n'
    '                        usage_input_chunks += 1\n'
    '                        last_chunk_usage = dict(chunk_usage)\n'
    '                    accumulated = chunk if accumulated is None else accumulated + chunk\n'
)

_RESP_TARGET = (
    '            response = self._parse_response(accumulated)\n'
    '            if cancelled_usage is not None:\n'
    '                response.usage_metadata = cancelled_usage\n'
)
_RESP_REPLACE = (
    '            response = self._parse_response(accumulated)\n'
    '            if usage_input_chunks > 1 and last_chunk_usage is not None:\n'
    '                response.usage_metadata = last_chunk_usage\n'
    '            if cancelled_usage is not None:\n'
    '                response.usage_metadata = cancelled_usage\n'
)


def patch_chat(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if MARKER in text:
        return "already patched"
    for name, target in (("init", _INIT_TARGET), ("accumulate", _ACCUM_TARGET), ("response", _RESP_TARGET)):
        count = text.count(target)
        if count != 1:
            raise RuntimeError(f"{path}: expected 1 '{name}' anchor, found {count} (unsupported vibe-trading-ai version)")
    text = text.replace(_INIT_TARGET, _INIT_REPLACE, 1)
    text = text.replace(_ACCUM_TARGET, _ACCUM_REPLACE, 1)
    text = text.replace(_RESP_TARGET, _RESP_REPLACE, 1)
    path.write_text(text, encoding="utf-8")
    return "patched"


def patch_committee(path: Path, max_iter: int) -> str:
    text = path.read_text(encoding="utf-8")
    updated, count = re.subn(r"(^\s*max_iterations:\s*)\d+", rf"\g<1>{max_iter}", text, flags=re.MULTILINE)
    if count == 0:
        raise RuntimeError(f"{path}: no max_iterations lines found")
    if updated == text:
        return f"already {max_iter} ({count} agents)"
    path.write_text(updated, encoding="utf-8")
    return f"set to {max_iter} ({count} agents)"


def _find_vibe_files() -> tuple[Path, Path]:
    """Locate chat.py and investment_committee.yaml in the current env or .tools/vibe without importing langchain."""
    candidates = [Path(p) for p in sys.path if p]
    root = Path(__file__).resolve().parent.parent
    candidates.extend(sorted((root / ".tools" / "vibe").glob("lib/python*/site-packages")))
    candidates.append(root / ".tools" / "vibe" / "Lib" / "site-packages")
    for base in candidates:
        chat = base / "src" / "providers" / "chat.py"
        preset = base / "src" / "swarm" / "presets" / "investment_committee.yaml"
        if chat.is_file() and preset.is_file():
            return chat, preset
    sys.exit("vibe-trading-ai not found in this Python environment or .tools/vibe (run install.sh / install.ps1 first)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Patch installed vibe-trading-ai for streaming usage and committee limits.")
    ap.add_argument("--committee-max-iter", type=int, default=12,
                    help="max_iterations per agent in investment_committee.yaml (default: 12; 0 leaves it unchanged)")
    args = ap.parse_args(argv)
    if args.committee_max_iter < 0:
        ap.error("--committee-max-iter must be >= 0")

    chat_path, preset_path = _find_vibe_files()
    chat_status = patch_chat(chat_path)
    print(f"{chat_path}: streaming usage {chat_status}")

    if args.committee_max_iter > 0:
        preset_status = patch_committee(preset_path, args.committee_max_iter)
        print(f"{preset_path}: max_iterations {preset_status}")
    else:
        print(f"{preset_path}: max_iterations unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
