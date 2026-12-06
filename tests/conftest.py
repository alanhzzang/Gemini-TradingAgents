import os

import pytest

from gemini_tradingagents import providers


@pytest.fixture(autouse=True)
def _isolated_providers(monkeypatch):
    """Provider settings from the developer's shell or .env must not leak into tests."""
    from gemini_tradingagents import cli
    monkeypatch.setattr(cli, "load_env", lambda *args, **kwargs: None)  # never read the developer's .env
    for var in list(os.environ):
        if var.startswith(("GD_PROVIDER_", "GD_LLM_")) or var in providers.PROVIDER_KEY_VARS:
            monkeypatch.delenv(var, raising=False)
    providers.clear_overrides()
    providers.reset_run()
    yield
    providers.clear_overrides()
    providers.reset_run()
