import socket

import pytest
import requests

from bot import __main__ as cli
from bot import config

SECRETS = (
    "EXCHANGE_API_KEY",
    "EXCHANGE_API_SECRET",
    "I_ACCEPT_LIVE_TRADING_RISK",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)


@pytest.fixture(autouse=True)
def sealed_off(monkeypatch):
    """Tests never use your keys, your settings or the internet, and do not mind a running bot."""
    for name in SECRETS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "load_dotenv", lambda *_a, **_k: None)
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        monkeypatch.setattr(cli, "LOCK_PORT", spare.getsockname()[1])

    def blocked(*_a, **_k):
        raise AssertionError("a test tried to use the internet")

    monkeypatch.setattr(requests.Session, "send", blocked)


@pytest.fixture
def defaults(tmp_path):
    """The settings in config.default.toml, whatever your own config.toml says."""
    return config.load(tmp_path / "no-such-file.toml")
