"""
End-to-end test for the podcast_briefing plugin.

Boots a hermetic MusicAssistant with the fake `test` provider, puts two of its podcasts in the
library, sets up a briefing that picks them, and checks the library playlist it adds lists the
newest episode of each podcast in the picked order, also when a player plays it.
"""

from __future__ import annotations

import asyncio

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import PodcastEpisode

from music_assistant.mass import MusicAssistant
from music_assistant.providers.podcast_briefing import PLAYLIST_ID
from tests.common import wait_for_sync_completion

from .conftest import demo_players, wait_for


async def _sync_and_wait(mass: MusicAssistant) -> None:
    """Run a full library sync and wait until it is done."""
    async with wait_for_sync_completion(mass):
        await mass.music.start_sync()


@pytest.mark.asyncio
async def test_briefing_playlist_lists_newest_episodes_in_order(e2e_mass: MusicAssistant) -> None:
    """The briefing adds a library playlist of each picked podcast's newest episode, in order."""
    mass = e2e_mass
    await _sync_and_wait(mass)
    podcasts = await mass.music.podcasts.library_items(limit=2, order_by="sort_name")
    assert len(podcasts) == 2
    first, second = podcasts[1], podcasts[0]

    config = await mass.config._create_provider_instance(
        "podcast_briefing",
        {"playlist_name": "Commute news", "podcast_1": first.uri, "podcast_3": second.uri},
    )
    assert await wait_for(lambda: mass.get_provider(config.instance_id) is not None)

    library_playlist = None
    for _ in range(40):
        library_playlist = await mass.music.playlists.get_library_item_by_prov_id(
            PLAYLIST_ID, config.instance_id
        )
        if library_playlist is not None:
            break
        await asyncio.sleep(0.25)
    assert library_playlist is not None
    assert library_playlist.name == "Commute news"

    items = await mass.music.playlists.tracks(library_playlist.item_id, "library")
    assert all(isinstance(item, PodcastEpisode) for item in items)
    newest_first = await mass.music.podcasts.episodes(first.item_id, "library", limit=1)
    newest_second = await mass.music.podcasts.episodes(second.item_id, "library", limit=1)
    assert [item.uri for item in items] == [newest_first[0].uri, newest_second[0].uri]

    player = demo_players(mass)[0]
    await mass.player_queues.play_media(player.player_id, library_playlist)
    queue_items = mass.player_queues.items(player.player_id)
    assert [item.media_item.uri for item in queue_items if item.media_item] == [
        newest_first[0].uri,
        newest_second[0].uri,
    ]
    assert all(
        item.media_item.media_type == MediaType.PODCAST_EPISODE
        for item in queue_items
        if item.media_item
    )

    await mass.config.remove_provider_config(config.instance_id)
    assert (
        await mass.music.playlists.get_library_item_by_prov_id(PLAYLIST_ID, config.instance_id)
        is None
    )
