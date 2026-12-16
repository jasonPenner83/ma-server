"""Tests for the podcast_briefing provider: the newest episode of each picked podcast."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import MediaNotFoundError, ProviderUnavailableError

from music_assistant.providers import podcast_briefing
from music_assistant.providers.podcast_briefing import (
    CONF_MAX_EPISODE_AGE,
    CONF_PLAYLIST_NAME,
    PLAYLIST_ID,
    PodcastBriefingProvider,
    is_too_old,
)

if TYPE_CHECKING:
    from music_assistant import MusicAssistant

NOW = datetime.now(UTC)


def _episode(podcast_id: str, age_hours: float | None = 1) -> MagicMock:
    episode = MagicMock()
    episode.item_id = f"{podcast_id}-newest"
    episode.metadata.release_date = None if age_hours is None else NOW - timedelta(hours=age_hours)
    return episode


def _podcast(podcast_id: str) -> MagicMock:
    podcast = MagicMock()
    podcast.name = f"Podcast {podcast_id}"
    podcast.metadata.images = [f"image-{podcast_id}"]
    return podcast


def _make_provider(
    config: dict[str, Any], episodes_by_podcast: dict[str, list[MagicMock] | Exception]
) -> PodcastBriefingProvider:
    """Build a provider with its config and the podcasts controller stubbed out."""
    prov = PodcastBriefingProvider.__new__(PodcastBriefingProvider)
    mass = MagicMock()

    async def episodes(item_id: str, *_args: Any, **_kwargs: Any) -> list[MagicMock]:
        result = episodes_by_podcast[item_id]
        if isinstance(result, Exception):
            raise result
        return result

    mass.music.podcasts.episodes = AsyncMock(side_effect=episodes)
    mass.music.podcasts.get = AsyncMock(side_effect=lambda item_id, *_args: _podcast(item_id))
    prov.mass = cast("MusicAssistant", mass)
    prov.config = MagicMock()
    prov.config.get_value = MagicMock(side_effect=config.get)
    prov.logger = MagicMock()
    prov._feed_refreshed_at = {}
    return prov


@pytest.mark.asyncio
async def test_newest_episode_of_each_podcast_in_slot_order() -> None:
    """The briefing lists each podcast's newest episode in slot order, skipping blank slots."""
    prov = _make_provider(
        {
            "podcast_1": "library://podcast/2",
            "podcast_2": "",
            "podcast_3": "library://podcast/1",
            "podcast_4": "library://podcast/2",
        },
        {"1": [_episode("1")], "2": [_episode("2")]},
    )

    result = await prov.get_playlist_tracks(PLAYLIST_ID)

    assert [episode.item_id for episode in result] == ["2-newest", "1-newest"]
    for call in prov.mass.music.podcasts.episodes.call_args_list:
        assert call.kwargs["limit"] == 1


@pytest.mark.asyncio
async def test_old_episode_is_left_out() -> None:
    """A podcast whose newest episode is older than the maximum age is left out."""
    prov = _make_provider(
        {
            "podcast_1": "library://podcast/1",
            "podcast_2": "library://podcast/2",
            CONF_MAX_EPISODE_AGE: 12,
        },
        {"1": [_episode("1", age_hours=13)], "2": [_episode("2", age_hours=11)]},
    )

    result = await prov.get_playlist_tracks(PLAYLIST_ID)

    assert [episode.item_id for episode in result] == ["2-newest"]


@pytest.mark.asyncio
async def test_unavailable_or_empty_podcast_is_skipped() -> None:
    """A podcast that can not be listed, or has no episodes, does not stop the briefing."""
    prov = _make_provider(
        {
            "podcast_1": "library://podcast/1",
            "podcast_2": "library://podcast/2",
            "podcast_3": "library://podcast/3",
            "podcast_4": "library://podcast/4",
        },
        {
            "1": MediaNotFoundError("gone"),
            "2": ProviderUnavailableError("feed down"),
            "3": [],
            "4": [_episode("4")],
        },
    )

    result = await prov.get_playlist_tracks(PLAYLIST_ID)

    assert [episode.item_id for episode in result] == ["4-newest"]


@pytest.mark.asyncio
async def test_feed_refresh_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A feed is fetched anew on the first listing and then at most once per interval."""
    clock = [1000.0]
    monkeypatch.setattr(podcast_briefing.time, "monotonic", lambda: clock[0])
    prov = _make_provider({"podcast_1": "library://podcast/1"}, {"1": [_episode("1")]})

    await prov.get_playlist_tracks(PLAYLIST_ID)
    clock[0] += 60
    await prov.get_playlist_tracks(PLAYLIST_ID)
    clock[0] += podcast_briefing.FEED_REFRESH_INTERVAL_SECONDS
    await prov.get_playlist_tracks(PLAYLIST_ID)

    refreshes = [
        call.kwargs["force_refresh"] for call in prov.mass.music.podcasts.episodes.call_args_list
    ]
    assert refreshes == [True, False, True]


@pytest.mark.asyncio
async def test_failed_listing_is_refreshed_again() -> None:
    """A listing that failed does not count as a refresh, so the next one fetches the feed."""
    prov = _make_provider({"podcast_1": "library://podcast/1"}, {"1": ProviderUnavailableError()})

    await prov.get_playlist_tracks(PLAYLIST_ID)
    await prov.get_playlist_tracks(PLAYLIST_ID)

    refreshes = [
        call.kwargs["force_refresh"] for call in prov.mass.music.podcasts.episodes.call_args_list
    ]
    assert refreshes == [True, True]


@pytest.mark.asyncio
async def test_later_pages_and_other_ids_are_empty() -> None:
    """The whole briefing is on page 0, and only the briefing playlist has items."""
    prov = _make_provider({"podcast_1": "library://podcast/1"}, {"1": [_episode("1")]})

    assert await prov.get_playlist_tracks(PLAYLIST_ID, page=1) == []
    assert await prov.get_playlist_tracks("other") == []


@pytest.mark.asyncio
async def test_playlist_has_configured_name_and_lists_the_podcasts() -> None:
    """The playlist carries its configured name, the picked podcasts and the first image."""
    prov = _make_provider(
        {
            CONF_PLAYLIST_NAME: "Commute news",
            "podcast_1": "library://podcast/7",
            "podcast_2": "library://podcast/3",
        },
        {},
    )
    prov.manifest = MagicMock()
    prov.manifest.domain = "podcast_briefing"
    prov.config.instance_id = "podcast_briefing--abc"
    prov.config.name = "Podcast Briefing"

    playlist = await prov.get_playlist(PLAYLIST_ID)

    assert playlist.name == "Commute news"
    assert playlist.metadata.description == "Podcast 7, Podcast 3"
    assert list(playlist.metadata.images or []) == ["image-7"]
    assert not playlist.is_dynamic


@pytest.mark.asyncio
async def test_unknown_playlist_id_raises() -> None:
    """Only the briefing playlist exists."""
    prov = _make_provider({}, {})
    with pytest.raises(MediaNotFoundError):
        await prov.get_playlist("other")


def test_episode_without_release_date_is_never_too_old() -> None:
    """An episode whose age is unknown is kept."""
    assert not is_too_old(_episode("1", age_hours=None), NOW)


def test_naive_release_date_is_read_as_utc() -> None:
    """A release date without a time zone is compared as UTC."""
    episode = _episode("1")
    episode.metadata.release_date = (NOW - timedelta(hours=2)).replace(tzinfo=None)
    assert is_too_old(episode, NOW - timedelta(hours=1))
    assert not is_too_old(episode, NOW - timedelta(hours=3))
