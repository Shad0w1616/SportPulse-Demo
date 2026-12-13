import json

import pytest

from app.core.config import Settings
from app.telegram_bot import __main__ as cli
from app.telegram_bot.config import BotConfig
from app.telegram_bot.transport import Reply

ORIGIN = "https://sandbox.example.invalid"
TOKEN = "123456:fictional_setup_token_00000000000000"
HOOK = "fictional_setup_webhook_secret_000000000"


@pytest.fixture
def setup(monkeypatch):
    settings = Settings(
        auth_origin=ORIGIN,
        telegram_bot_token=TOKEN,
        telegram_bot_username="fictional_setup_bot",
        telegram_webhook_secret=HOOK,
        telegram_delivery_enabled=True,
    )
    monkeypatch.setattr(cli, "Settings", lambda: settings)
    calls = []
    replies = {
        "getMe": Reply(
            200,
            {"ok": True, "result": {"is_bot": True, "username": "fictional_setup_bot"}},
        ),
        "setWebhook": Reply(200, {"ok": True, "result": True}),
        "getWebhookInfo": Reply(
            200,
            {
                "ok": True,
                "result": {
                    "url": ORIGIN + "/api/v1/telegram/webhook",
                    "pending_update_count": 0,
                },
            },
        ),
    }

    class Client:
        def __init__(self, config):
            assert config == BotConfig.load(settings)

        def call(self, method, data):
            calls.append((method, data))
            return replies[method]

    monkeypatch.setattr(cli, "BotClient", Client)
    return calls, replies


def test_setup_uses_origin_preserves_pending_and_can_be_repeated(
    setup, monkeypatch, capsys
):
    calls, _ = setup
    monkeypatch.setattr("sys.argv", ["telegram", "set-webhook"])
    for _ in range(2):
        cli.main()
        output = capsys.readouterr().out
        assert json.loads(output)["webhook_matches"]
        assert TOKEN not in output and HOOK not in output
    payload = next(data for method, data in calls if method == "setWebhook")
    assert payload == {
        "url": ORIGIN + "/api/v1/telegram/webhook",
        "secret_token": HOOK,
        "allowed_updates": ["message", "my_chat_member"],
        "drop_pending_updates": False,
    }


def test_status_is_read_only_and_redacts_provider_errors(setup, monkeypatch, capsys):
    calls, replies = setup
    replies["getWebhookInfo"].body["result"].update(
        last_error_message=TOKEN, last_error_date=123
    )
    monkeypatch.setattr("sys.argv", ["telegram", "status"])
    cli.main()
    output = capsys.readouterr().out
    assert TOKEN not in output and HOOK not in output
    assert json.loads(output)["last_error_date"] == 123
    assert [method for method, _ in calls] == ["getMe", "getWebhookInfo"]


def test_wrong_username_cannot_replace_another_bots_webhook(setup, monkeypatch):
    calls, replies = setup
    replies["getMe"].body["result"]["username"] = "another_fictional_bot"
    monkeypatch.setattr("sys.argv", ["telegram", "set-webhook"])
    with pytest.raises(SystemExit, match="does not match"):
        cli.main()
    assert [method for method, _ in calls] == ["getMe"]


def test_relocation_accepts_explicit_url_and_checks_result(setup, monkeypatch, capsys):
    _, replies = setup
    target = "https://vps.example.invalid/api/v1/telegram/webhook"
    replies["getWebhookInfo"].body["result"]["url"] = target
    monkeypatch.setattr("sys.argv", ["telegram", "set-webhook", target])
    cli.main()
    assert json.loads(capsys.readouterr().out)["expected_webhook_url"] == target


def test_status_mismatch_fails_without_leaking_unexpected_url(
    setup, monkeypatch, capsys
):
    _, replies = setup
    replies["getWebhookInfo"].body["result"]["url"] = (
        "https://untrusted.invalid/?secret=" + TOKEN
    )
    monkeypatch.setattr("sys.argv", ["telegram", "status"])
    with pytest.raises(SystemExit, match="differs"):
        cli.main()
    assert TOKEN not in capsys.readouterr().out


@pytest.mark.parametrize(
    "value",
    [
        None,
        "http://vps.invalid/api/v1/telegram/webhook",
        "https://user:pass@vps.invalid/api/v1/telegram/webhook",
        "https://vps.invalid/wrong",
        ORIGIN + "/api/v1/telegram/webhook?token=secret",
    ],
)
def test_setup_rejects_invalid_destination(value):
    with pytest.raises(ValueError):
        cli.webhook_url(value, None)


def test_provider_failure_does_not_mutate_webhook(setup, monkeypatch):
    calls, replies = setup
    replies["getMe"] = Reply(401, {"ok": False})
    monkeypatch.setattr("sys.argv", ["telegram", "set-webhook"])
    with pytest.raises(SystemExit, match="check failed"):
        cli.main()
    assert [method for method, _ in calls] == ["getMe"]
