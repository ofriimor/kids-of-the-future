
import pytest
from pydantic import SecretStr

from app.providers.base import ProviderError
from app.providers.telegram_provider import TelethonGateway

pytestmark = pytest.mark.anyio


class FakeClient:
    created: list = []

    def __init__(self, session, api_id, api_hash, **kw):
        FakeClient.created.append(session)
        self._connected = False

    def is_connected(self):
        return self._connected

    async def connect(self):
        self._connected = True

    async def is_user_authorized(self):
        return True

    async def get_entity(self, target):
        return object()

    async def disconnect(self):
        self._connected = False


@pytest.fixture
def fake_telethon(monkeypatch):
    import telethon

    FakeClient.created = []
    monkeypatch.setattr(telethon, "TelegramClient", FakeClient)
    return FakeClient


def cloud_settings(settings, **kw):
    return settings.model_copy(update=dict(
        provider="telegram", telegram_api_id=12345, telegram_api_hash=SecretStr("h" * 32),
        telegram_bot="SomeBot", telegram_session=settings.workspace_dir / "missing.session", **kw))


async def test_session_string_used_without_session_file(settings, fake_telethon):
    from telethon.crypto import AuthKey
    from telethon.sessions import StringSession

    sample = StringSession()
    sample.set_dc(2, "149.154.167.51", 443)
    sample.auth_key = AuthKey(bytes(range(256)))  # fake key: well-formed, not a real login
    valid = sample.save()
    assert valid
    s = cloud_settings(settings, telegram_session_string=SecretStr(valid))
    gw = TelethonGateway(s)
    await gw.start()
    assert isinstance(fake_telethon.created[0], StringSession)


async def test_missing_login_has_clear_error(settings, fake_telethon):
    gw = TelethonGateway(cloud_settings(settings))
    with pytest.raises(ProviderError, match="No Telegram session"):
        await gw.start()


async def test_invalid_session_string_is_not_echoed(settings, fake_telethon):
    secret = "not-a-real-session-string-SECRET123"
    gw = TelethonGateway(cloud_settings(settings, telegram_session_string=SecretStr(secret)))
    with pytest.raises(ProviderError) as info:
        await gw.start()
    assert "SECRET123" not in str(info.value)
    assert "SECRET123" not in repr(gw.settings)  # SecretStr hides it in logs/reprs
