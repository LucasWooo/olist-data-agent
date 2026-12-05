"""Security guard tests ensuring API keys never leak into repr, logs, or Streamlit UI."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from agent.client import LLMConfig, redact_secrets

ROOT = Path(__file__).resolve().parent.parent
APP_PATH = str(ROOT / "web" / "app.py")


def test_llm_config_repr_hides_api_key() -> None:
    secret = "sk-super-secret-guard-123456"
    cfg = LLMConfig(api_key=secret, base_url="https://api.commandcode.ai/provider/v1", model="gpt-4o-mini")
    assert secret not in repr(cfg)
    assert secret not in str(cfg)


def test_redact_secrets_masks_keys_and_bearer_tokens() -> None:
    secret = "cc-secret-key-987654"
    raw = f"Auth failed: Bearer {secret} and sk-abcdef123456 with key={secret}"
    masked = redact_secrets(raw, [secret])
    assert secret not in masked
    assert "sk-abcdef123456" not in masked
    assert "[REDACTED]" in masked


def test_web_ui_never_exposes_env_api_key(monkeypatch) -> None:
    fake_secret = "sk-top-secret-guard-999999"
    monkeypatch.setenv("COMMAND_CODE_API_KEY", fake_secret)
    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    assert not at.exception

    # Collect all visible text values across Streamlit widgets/elements
    visible_chunks: list[str] = []
    for attr in ("text", "markdown", "caption", "info", "success", "warning", "error", "title", "header"):
        for elem in getattr(at, attr, []):
            visible_chunks.append(str(getattr(elem, "value", "")))
    for ti in getattr(at, "text_input", []):
        visible_chunks.append(str(getattr(ti, "value", "")))

    combined = "\n".join(visible_chunks)
    assert fake_secret not in combined
    assert at.session_state["session_api_key"] == ""


def test_streamlit_error_details_disabled_and_env_gitignored() -> None:
    toml_text = (ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8")
    assert "showErrorDetails = false" in toml_text

    gi_text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gi_text.splitlines()
