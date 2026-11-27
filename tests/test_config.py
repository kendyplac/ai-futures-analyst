from app.config.settings import Settings
from app.core.logging import redact


def test_secrets_are_masked_in_repr_and_summary():
    s = Settings(telegram_bot_token="super-secret-123", database_url="postgresql://u:pw@h/db")
    assert "super-secret-123" not in repr(s)
    assert "pw@h" not in repr(s)
    summary = s.safe_summary()
    assert "super-secret-123" not in str(summary)
    assert summary["telegram_configured"] is True


def test_health_exposes_only_whitelisted_fields():
    from fastapi.testclient import TestClient

    from app.main import app

    body = TestClient(app).get("/health").json()
    assert set(body) == {"status", "version", "app", "environment", "database"}


def test_log_redaction():
    assert "abc123" not in redact("token=abc123 and password: abc123")
