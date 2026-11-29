from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.miniapp import MEDIA_CDN, PROFILE_AVATAR_TTL, SECURITY_HEADERS, MiniApp, deal_json, media_url


@pytest.mark.parametrize(("url", "expected"), [
    ("https://cdn.playerok.com/avatar.webp", "https://cdn.playerok.com/avatar.webp"),
    (f"https://{MEDIA_CDN}/avatar.webp", f"https://{MEDIA_CDN}/avatar.webp"),
    (f"//{MEDIA_CDN}/avatar.webp", f"https://{MEDIA_CDN}/avatar.webp"),
    ("/avatar.webp", "https://playerok.com/avatar.webp"),
    ("https://unknown.selcdn.net/avatar.webp", None),
    ("https://playerok.com.invalid/avatar.webp", None),
    ("https://playerok.com@invalid.example/avatar.webp", None),
    ("https://cdn.playerok.com:8080/avatar.webp", None),
    ("http://cdn.playerok.com/avatar.webp", None),
    ("javascript:alert(1)", None),
    (None, None),
])
def test_media_hosts_are_consistent_and_restricted(url, expected):
    assert media_url(url) == expected
    assert f"https://{MEDIA_CDN}" in SECURITY_HEADERS["Content-Security-Policy"]
    assert "https://*.selcdn.net" not in SECURITY_HEADERS["Content-Security-Policy"]


@pytest.mark.asyncio
async def test_profile_avatar_refreshes_and_cache_is_account_scoped():
    initial = "https://cdn.playerok.com/old.webp"
    updated = f"https://{MEDIA_CDN}/new.webp"
    app = object.__new__(MiniApp)
    app.profile_avatars = {}
    record = NS(id="one", playerok_user_id="seller", username="seller")
    foreign = NS(id="two", playerok_user_id="foreign", username="foreign")
    client = NS(account=NS(profile=NS(avatar_url=initial)), call=AsyncMock(return_value=NS(avatar_url=updated)))
    assert await app.profile_avatar(record, client) == updated
    client.call.assert_awaited_once_with("get_user", id="seller")
    assert app.account_summary(record)["avatar"] == updated
    assert app.account_summary(foreign)["avatar"] is None
    assert await app.profile_avatar(record, client) == updated
    assert client.call.await_count == 1
    key = app.profile_avatar_key(record)
    cached_time, cached_avatar = app.profile_avatars[key]
    app.profile_avatars[key] = (cached_time - PROFILE_AVATAR_TTL - 1, cached_avatar)
    client.call.return_value = NS(avatar_url=None)
    assert await app.profile_avatar(record, client) is None
    assert app.account_summary(record)["avatar"] is None
    assert client.call.await_count == 2


def test_deal_includes_buyer_avatar():
    avatar = f"https://{MEDIA_CDN}/buyer.webp"
    deal = NS(id="deal", item=None, user=NS(username="buyer", avatar_url=avatar), status="PAID")
    assert deal_json(deal)["buyerAvatar"] == avatar
