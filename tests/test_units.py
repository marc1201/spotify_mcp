"""Pure-function unit tests — no network, no secrets. Locks in the security-critical id parsing
and the defensive normalizers (which must tolerate fields the RESTRICTED regime strips)."""

from __future__ import annotations

import pytest

from spotify_mcp import models
from spotify_mcp.client import parse_id, split_ids_and_uris, spotify_uri
from spotify_mcp.errors import SpotifyBadRequest
from spotify_mcp.regime import Regime, playlist_items_segment

ID = "4iV5W9uYEdYUVa79Axb7Rh"


@pytest.mark.parametrize(
    "raw,expected",
    [
        (ID, ID),
        (f"spotify:track:{ID}", ID),
        (f"https://open.spotify.com/track/{ID}?si=abcd", ID),
        ("some.user_name", "some.user_name"),  # user ids may contain . and _
    ],
)
def test_parse_id_accepts_valid(raw, expected):
    assert parse_id(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "../../users/victim",
        f"spotify:track:../../playlists/{ID}/followers",
        "a/b",
        "",
        "..",
        ".",
        "with space",
        "-",
    ],
)
def test_parse_id_rejects_traversal_and_junk(bad):
    with pytest.raises(SpotifyBadRequest):
        parse_id(bad)


def test_spotify_uri_and_split():
    assert spotify_uri("track", ID) == f"spotify:track:{ID}"
    assert spotify_uri("track", f"spotify:track:{ID}") == f"spotify:track:{ID}"
    ids, uris = split_ids_and_uris("album", [ID, f"spotify:album:{ID}"])
    assert ids == [ID, ID]
    assert uris == [f"spotify:album:{ID}", f"spotify:album:{ID}"]
    # a URI is rebuilt, never passed through: no smuggled list entry, no other type
    assert spotify_uri("track", f"spotify:album:{ID}") == f"spotify:track:{ID}"
    smuggled = spotify_uri("track", f"spotify:track:{ID},spotify:album:{ID}")
    assert smuggled == f"spotify:track:{ID}" and "," not in smuggled


def test_regime_segment():
    assert playlist_items_segment(Regime.FULL) == "tracks"
    assert playlist_items_segment(Regime.RESTRICTED) == "items"


def test_models_are_defensive():
    # RESTRICTED strips popularity/available_markets/etc — normalizers must use .get(), never KeyError.
    assert models.track(None) is None
    assert models.track({"name": "t", "artists": [{"name": "a"}]})["artists"] == ["a"]
    assert models.playback(None) == {"active": False}
    pb = models.playback(
        {"is_playing": True, "item": {"type": "track", "name": "t", "artists": []}}
    )
    assert pb["active"] is True
    assert pb["item"]["name"] == "t"
    assert models.device({"id": "d", "name": "n", "type": "Computer"})["id"] == "d"
    # item() dispatches on type
    assert models.item({"type": "artist", "name": "A"})["name"] == "A"


def test_remove_playlist_items_request_shape_by_regime():
    """Regression: the remove DELETE body key is `tracks` (full /tracks) vs `items` (restricted
    /items) — same {"uri": ...} object shape, both in the request body (confirmed vs the API ref)."""
    import asyncio

    import httpx

    from spotify_mcp.client import SpotifyClient
    from spotify_mcp.regime import Regime

    client = SpotifyClient(httpx.AsyncClient())
    captured: dict = {}

    async def fake_json(method, path, **kw):
        captured.clear()
        captured.update(method=method, path=path, json=kw.get("json"), params=kw.get("params"))
        return {"snapshot_id": "s"}

    client._json = fake_json  # type: ignore[method-assign]

    client._regime = Regime.RESTRICTED
    asyncio.run(client.remove_playlist_items("PL", ["spotify:track:abc"]))
    assert captured["path"].endswith("/items")
    assert captured["json"] == {"items": [{"uri": "spotify:track:abc"}]}
    assert captured["params"] is None

    client._regime = Regime.FULL
    asyncio.run(client.remove_playlist_items("PL", ["spotify:track:abc"]))
    assert captured["path"].endswith("/tracks")
    assert captured["json"] == {"tracks": [{"uri": "spotify:track:abc"}]}
    assert captured["params"] is None


def test_library_and_follow_use_query_uris_in_restricted():
    """Restricted /me/library save/remove/follow pass uris as a comma-separated QUERY param
    (not a JSON body), per the 2026 consolidated endpoints."""
    import asyncio

    import httpx

    from spotify_mcp.client import SpotifyClient
    from spotify_mcp.regime import Regime

    client = SpotifyClient(httpx.AsyncClient())
    client._regime = Regime.RESTRICTED
    captured: dict = {}

    async def fake_json(method, path, **kw):
        captured.clear()
        captured.update(method=method, path=path, json=kw.get("json"), params=kw.get("params"))
        return None

    client._json = fake_json  # type: ignore[method-assign]

    asyncio.run(client.save_to_library("track", ["spotify:track:abc"]))
    assert (captured["method"], captured["path"]) == ("PUT", "/me/library")
    assert captured["json"] is None and captured["params"] == {"uris": "spotify:track:abc"}

    asyncio.run(client.remove_from_library("track", ["spotify:track:abc"]))
    assert captured["method"] == "DELETE" and captured["params"] == {"uris": "spotify:track:abc"}

    asyncio.run(client.follow("artist", ["spotify:artist:xyz"]))
    assert captured["method"] == "PUT" and captured["params"] == {"uris": "spotify:artist:xyz"}

    asyncio.run(client.follow_playlist("PL"))
    assert (captured["method"], captured["path"]) == ("PUT", "/me/library")
    assert captured["params"] == {"uris": "spotify:playlist:PL"}


@pytest.mark.parametrize(
    "method,args",
    [
        ("get_item", ("../me/player", ID)),
        ("get_items_batch", ("playlist", [ID])),
        ("get_saved", ("track/../../me/player",)),
        ("save_to_library", ("artist", [ID])),
        ("remove_from_library", ("track:x,spotify:album", [ID])),
        ("check_saved", ("user", [ID])),
        ("follow", ("track", [ID])),
        ("unfollow", ("../player", [ID])),
        ("check_following", ("", [ID])),
    ],
)
def test_item_type_outside_its_set_never_reaches_a_request(method, args):
    """An item type becomes a path segment and part of a URI, so one outside the method's fixed set
    is refused before any request is built (FULL builds paths from it, RESTRICTED URIs)."""
    import asyncio

    import httpx
    from fastmcp.exceptions import ToolError

    from spotify_mcp.client import SpotifyClient

    calls: list = []

    async def fake_json(m, path, **kw):
        calls.append(path)
        return None

    for regime in (Regime.FULL, Regime.RESTRICTED):
        client = SpotifyClient(httpx.AsyncClient())
        client._regime = regime
        client._json = fake_json  # type: ignore[method-assign]
        with pytest.raises(ToolError, match="item_type must be one of"):
            asyncio.run(getattr(client, method)(*args))
        assert calls == []


def test_allowed_item_types_still_build_their_paths():
    import asyncio

    import httpx

    from spotify_mcp.client import SpotifyClient

    client = SpotifyClient(httpx.AsyncClient())
    client._regime = Regime.FULL
    paths: list = []

    async def fake_json(m, path, **kw):
        paths.append(path)
        return None

    client._json = fake_json  # type: ignore[method-assign]
    asyncio.run(client.get_item("album", ID))
    asyncio.run(client.get_saved("audiobook"))
    asyncio.run(client.check_following("user", ["some.user_name"]))
    asyncio.run(client.get_items_batch("chapter", [ID]))
    asyncio.run(client.save_to_library("show", [ID]))
    asyncio.run(client.remove_from_library("episode", [ID]))
    asyncio.run(client.check_saved("track", [ID]))
    asyncio.run(client.follow("artist", [ID]))
    asyncio.run(client.unfollow("user", ["some.user_name"]))
    assert paths == [
        f"/albums/{ID}",
        "/me/audiobooks",
        "/me/following/contains",
        "/chapters",
        "/me/shows",
        "/me/episodes",
        "/me/tracks/contains",
        "/me/following",
        "/me/following",
    ]


@pytest.mark.parametrize("bad", [None, 1, ["track"]])
def test_check_type_refuses_non_strings(bad):
    from spotify_mcp.client import LIBRARY_TYPES, check_type

    with pytest.raises(SpotifyBadRequest):
        check_type(bad, LIBRARY_TYPES)


def test_replace_playlist_items_request_shape_by_regime():
    import asyncio

    import httpx

    from spotify_mcp.client import SpotifyClient

    client = SpotifyClient(httpx.AsyncClient())
    captured: dict = {}

    async def fake_json(method, path, **kw):
        captured.update(method=method, path=path, json=kw.get("json"))
        return {"snapshot_id": "s"}

    client._json = fake_json  # type: ignore[method-assign]
    for regime, seg in ((Regime.RESTRICTED, "items"), (Regime.FULL, "tracks")):
        client._regime = regime
        asyncio.run(client.replace_playlist_items("PL", ["spotify:track:abc"]))
        assert captured == {
            "method": "PUT",
            "path": f"/playlists/PL/{seg}",
            "json": {"uris": ["spotify:track:abc"]},
        }
    with pytest.raises(Exception, match="at most 100"):
        asyncio.run(client.replace_playlist_items("PL", ["spotify:track:abc"] * 101))


def test_track_keeps_the_album_release_date():
    t = models.track({"name": "x", "album": {"name": "A", "release_date": "1984-07-16"}})
    assert t["release_date"] == "1984-07-16"
    assert models.track({"name": "x"})["release_date"] is None


def test_a_long_429_reaches_callers_as_rate_limited_error():
    import asyncio

    import httpx

    from spotify_mcp.client import RateLimitedError, SpotifyClient

    hits: list = []

    def handler(request):
        hits.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "3600"})

    client = SpotifyClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    client._token = lambda: "test-token"  # type: ignore[method-assign]
    with pytest.raises(RateLimitedError, match="Wait ~3600s") as exc:
        asyncio.run(client.get_item("track", ID))
    assert exc.value.retry_after == 3600 and hits == [f"/v1/tracks/{ID}"]  # no retry for 1 h
