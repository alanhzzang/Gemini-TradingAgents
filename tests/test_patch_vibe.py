"""Tests for tools/patch_vibe.py."""
import importlib.util
from pathlib import Path

import pytest

PATCH_PATH = Path(__file__).resolve().parent.parent / "tools" / "patch_vibe.py"


def _load_patch_vibe():
    spec = importlib.util.spec_from_file_location("patch_vibe_test", PATCH_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SAMPLE_CHAT = '''
class DummyChunk:
    def __init__(self, text="", usage_metadata=None):
        self.content = text
        self.usage_metadata = usage_metadata

    def __add__(self, other):
        u = None
        if self.usage_metadata or other.usage_metadata:
            a, b = self.usage_metadata or {}, other.usage_metadata or {}
            u = {k: a.get(k, 0) + b.get(k, 0) for k in set(a) | set(b)}
        return DummyChunk(self.content + other.content, u)


class DummyResp:
    def __init__(self, content, usage_metadata):
        self.content = content
        self.usage_metadata = usage_metadata


class FakeChat:
    def _parse_response(self, acc):
        return DummyResp(acc.content, acc.usage_metadata)

    def stream(self, chunks):
        try:
            cancelled_usage = None
            interrupted: Optional["StreamInterrupted"] = None
            accumulated = None
            if True:
                for chunk in chunks:
                    accumulated = chunk if accumulated is None else accumulated + chunk
            response = self._parse_response(accumulated)
            if cancelled_usage is not None:
                response.usage_metadata = cancelled_usage
            return response
        except Exception:
            raise
'''

SAMPLE_PRESET = """
agents:
  - id: bull_advocate
    max_iterations: 50
  - id: bear_advocate
    max_iterations: 50
  - id: risk_officer
    max_iterations: 50
  - id: portfolio_manager
    max_iterations: 50
"""


def test_patch_chat_fixes_cumulative_sse_usage_without_affecting_compliant_providers(tmp_path):
    mod = _load_patch_vibe()
    chat_file = tmp_path / "chat.py"
    chat_file.write_text(SAMPLE_CHAT, encoding="utf-8")

    assert mod.patch_chat(chat_file) == "patched"
    assert mod.patch_chat(chat_file) == "already patched"

    ns = {"Optional": object}
    exec(compile(chat_file.read_text(encoding="utf-8"), str(chat_file), "exec"), ns)
    DummyChunk, FakeChat = ns["DummyChunk"], ns["FakeChat"]
    client = FakeChat()

    # StepFun-style: every chunk echoes cumulative input_tokens + growing output_tokens
    stepfun_chunks = [
        DummyChunk("a", {"input_tokens": 15000, "output_tokens": 10, "total_tokens": 15010}),
        DummyChunk("b", {"input_tokens": 15000, "output_tokens": 25, "total_tokens": 15025}),
        DummyChunk("c", {"input_tokens": 15000, "output_tokens": 40, "total_tokens": 15040}),
        DummyChunk("", None),
    ]
    r = client.stream(stepfun_chunks)
    assert r.content == "abc"
    assert r.usage_metadata == {"input_tokens": 15000, "output_tokens": 40, "total_tokens": 15040}

    # Anthropic-style: input_tokens on first chunk, output_tokens delta on final chunk
    anthropic_chunks = [
        DummyChunk("x", {"input_tokens": 12000, "output_tokens": 5}),
        DummyChunk("y", None),
        DummyChunk("z", {"input_tokens": 0, "output_tokens": 95}),
    ]
    r2 = client.stream(anthropic_chunks)
    assert r2.usage_metadata == {"input_tokens": 12000, "output_tokens": 100}

    # OpenAI-style: usage only on final chunk
    openai_chunks = [
        DummyChunk("hi", None),
        DummyChunk("", {"input_tokens": 8000, "output_tokens": 50}),
    ]
    r3 = client.stream(openai_chunks)
    assert r3.usage_metadata == {"input_tokens": 8000, "output_tokens": 50}


def test_patch_committee_caps_and_is_idempotent(tmp_path):
    mod = _load_patch_vibe()
    preset = tmp_path / "investment_committee.yaml"
    preset.write_text(SAMPLE_PRESET, encoding="utf-8")

    assert mod.patch_committee(preset, 12) == "set to 12 (4 agents)"
    assert mod.patch_committee(preset, 12) == "already 12 (4 agents)"
    assert preset.read_text(encoding="utf-8").count("max_iterations: 12") == 4

    assert mod.patch_committee(preset, 50) == "set to 50 (4 agents)"
    assert preset.read_text(encoding="utf-8").count("max_iterations: 50") == 4


def test_patch_chat_raises_on_unexpected_file(tmp_path):
    mod = _load_patch_vibe()
    bad = tmp_path / "chat.py"
    bad.write_text("# unrelated file\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="unsupported vibe-trading-ai version"):
        mod.patch_chat(bad)
