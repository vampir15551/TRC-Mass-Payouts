from __future__ import annotations

import os
from unittest.mock import patch

import pytest


class TestValidateConfig:
    def test_valid_config_passes(self):
        from app.config import validate_config
        # Should not raise (env set by conftest)
        validate_config()

    def test_missing_auth_token_exits(self):
        with patch.dict(os.environ, {"AUTH_TOKEN": ""}):
            # Re-import to pick up env change
            import importlib
            import app.config as cfg
            importlib.reload(cfg)
            with pytest.raises(SystemExit):
                cfg.validate_config()
            # Restore
            os.environ["AUTH_TOKEN"] = "test-secret-token"
            importlib.reload(cfg)

    def test_invalid_network_exits(self):
        with patch.dict(os.environ, {"TRON_NETWORK": "bogus", "AUTH_TOKEN": "test-secret-token"}):
            import importlib
            import app.config as cfg
            importlib.reload(cfg)
            with pytest.raises(SystemExit):
                cfg.validate_config()
            os.environ["TRON_NETWORK"] = "nile"
            importlib.reload(cfg)

    def test_comment_parsed_as_value_is_caught(self):
        """python-dotenv keeps an inline comment as the value when the value
        is empty (KEY=  # comment) — validate_config must flag it."""
        with patch.dict(os.environ, {"TRONGRID_API_KEY": "# Optional but recommended",
                                     "AUTH_TOKEN": "test-secret-token"}):
            import importlib
            import app.config as cfg
            importlib.reload(cfg)
            with pytest.raises(SystemExit):
                cfg.validate_config()
        os.environ.pop("TRONGRID_API_KEY", None)
        import importlib
        import app.config as cfg
        importlib.reload(cfg)
