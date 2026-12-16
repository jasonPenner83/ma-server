"""
Podcast Briefing plugin provider for Music Assistant.

Offers one playlist that always holds the newest episode of each podcast the user picked, in the
order they picked them. Made for a daily news briefing: pick a few short news podcasts, and the
playlist is current whenever it is played, with no schedule or automation to keep it fresh.
"""

from __future__ import annotations

import time
from datetime import UTC, timedelta
from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, MediaType, ProviderFeature
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.media_items import (
    MediaItemImage,
    MediaItemMetadata,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    UniqueList,
)

from music_assistant.helpers.datetime import utc
from music_assistant.helpers.uri import parse_uri
from music_assistant.models.plugin import PluginProvider

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import BrowseFolder, ItemMapping, MediaItemType
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

PLAYLIST_ID = "briefing"
MAX_PODCASTS = 5
CONF_PLAYLIST_NAME = "playlist_name"
CONF_MAX_EPISODE_AGE = "max_episode_age"
PODCAST_SLOT_KEYS = tuple(f"podcast_{slot}" for slot in range(1, MAX_PODCASTS + 1))
DEFAULT_PLAYLIST_NAME = "Morning Briefing"
DEFAULT_MAX_EPISODE_AGE_HOURS = 24
# a news podcast can publish every hour, so its feed is fetched anew when the playlist is
# listed, but at most this often, so browsing the playlist does not refetch every feed each time
FEED_REFRESH_INTERVAL_SECONDS = 15 * 60

SUPPORTED_FEATURES: set[ProviderFeature] = {ProviderFeature.BROWSE}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return PodcastBriefingProvider(mass, manifest, config, SUPPORTED_FEATURES)


class PodcastBriefingProvider(PluginProvider):
    """Plugin that offers a playlist of the newest episode of each picked podcast."""

    _feed_refreshed_at: dict[str, float]

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        podcast_options = [
            ConfigValueOption(value=podcast.uri, title=podcast.name)
            for podcast in await self.mass.music.podcasts.library_items(
                limit=500, order_by="sort_name"
            )
        ]
        return (
            ConfigEntry(
                key=CONF_PLAYLIST_NAME,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_PLAYLIST_NAME,
            ),
            *(
                ConfigEntry(
                    key=slot_key,
                    type=ConfigEntryType.STRING,
                    options=podcast_options,
                    required=False,
                )
                for slot_key in PODCAST_SLOT_KEYS
            ),
            ConfigEntry(
                key=CONF_MAX_EPISODE_AGE,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_MAX_EPISODE_AGE_HOURS,
                range=(1, 24 * 14),
                required=False,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization."""
        self._feed_refreshed_at = {}

    async def loaded_in_mass(self) -> None:
        """Put the briefing playlist in the library, or bring its name and image up to date."""
        try:
            await self.mass.music.playlists.add_item_to_library(
                await self.get_playlist(PLAYLIST_ID), overwrite_existing=True
            )
        except MusicAssistantError as err:
            self.logger.warning("Could not add the briefing playlist to the library: %s", err)

    async def unload(self, is_removed: bool = False) -> None:
        """Remove the briefing playlist from the library when the plugin is removed."""
        if not is_removed:
            return
        try:
            library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
                PLAYLIST_ID, self.instance_id
            )
            if library_item is not None:
                await self.mass.music.remove_item_from_library(
                    MediaType.PLAYLIST, library_item.item_id
                )
        except MusicAssistantError as err:
            self.logger.debug("Could not remove the briefing playlist from the library: %s", err)

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse this plugin: its one briefing playlist.

        :param path: The path to browse.
        """
        return [await self.get_playlist(PLAYLIST_ID)]

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """
        Return the briefing playlist.

        :param prov_playlist_id: Provider-scoped playlist id.
        """
        if prov_playlist_id != PLAYLIST_ID:
            msg = f"Podcast briefing playlist {prov_playlist_id} not found"
            raise MediaNotFoundError(msg)
        podcasts = await self._picked_podcasts()
        images: UniqueList[MediaItemImage] = UniqueList()
        for podcast in podcasts:
            if podcast.metadata.images:
                images.append(podcast.metadata.images[0])
                break
        playlist = Playlist(
            item_id=PLAYLIST_ID,
            provider=self.instance_id,
            name=str(self.config.get_value(CONF_PLAYLIST_NAME) or DEFAULT_PLAYLIST_NAME),
            owner=self.name,
            is_editable=False,
            provider_mappings={
                ProviderMapping(
                    item_id=PLAYLIST_ID,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    is_unique=True,
                    in_library=True,
                )
            },
        )
        playlist.metadata = MediaItemMetadata(
            description=", ".join(podcast.name for podcast in podcasts) or None,
            images=images,
        )
        return playlist

    async def get_playlist_tracks(
        self, prov_playlist_id: str, page: int = 0
    ) -> list[PodcastEpisode]:
        """
        Return the newest episode of each picked podcast, in the order they were picked.

        An episode older than the configured maximum age is left out, so a show that did not
        publish today does not repeat yesterday's news.

        :param prov_playlist_id: Provider-scoped playlist id.
        :param page: Zero-based page index; the whole briefing is on page 0.
        """
        if page > 0 or prov_playlist_id != PLAYLIST_ID:
            return []
        max_age_hours = self.config.get_value(CONF_MAX_EPISODE_AGE)
        max_age = timedelta(
            hours=max_age_hours
            if isinstance(max_age_hours, int) and max_age_hours > 0
            else DEFAULT_MAX_EPISODE_AGE_HOURS
        )
        oldest_allowed = utc() - max_age
        episodes: list[PodcastEpisode] = []
        for podcast_uri in self._picked_podcast_uris():
            episode = await self._newest_episode(podcast_uri)
            if episode is None:
                continue
            if is_too_old(episode, oldest_allowed):
                self.logger.debug(
                    "Leaving out %s: its newest episode is older than %s", podcast_uri, max_age
                )
                continue
            episodes.append(episode)
        return episodes

    def _picked_podcast_uris(self) -> list[str]:
        """Return the uris of the picked podcasts in slot order, without blanks or repeats."""
        uris: list[str] = []
        for slot_key in PODCAST_SLOT_KEYS:
            value = self.config.get_value(slot_key)
            if isinstance(value, str) and value and value not in uris:
                uris.append(value)
        return uris

    async def _picked_podcasts(self) -> list[Podcast]:
        """Return the picked podcasts that are still in the library, in slot order."""
        podcasts: list[Podcast] = []
        for podcast_uri in self._picked_podcast_uris():
            try:
                _, provider, item_id = await parse_uri(podcast_uri)
                podcasts.append(await self.mass.music.podcasts.get(item_id, provider))
            except MusicAssistantError as err:
                self.logger.debug("Picked podcast %s is not available: %s", podcast_uri, err)
        return podcasts

    async def _newest_episode(self, podcast_uri: str) -> PodcastEpisode | None:
        """
        Return the newest episode of a podcast, or None when it can not be listed.

        :param podcast_uri: The uri of the podcast.
        """
        now = time.monotonic()
        last_refresh = self._feed_refreshed_at.get(podcast_uri)
        refresh = last_refresh is None or now - last_refresh >= FEED_REFRESH_INTERVAL_SECONDS
        try:
            _, provider, item_id = await parse_uri(podcast_uri)
            episodes = await self.mass.music.podcasts.episodes(
                item_id, provider, limit=1, force_refresh=refresh
            )
        except MusicAssistantError as err:
            self.logger.warning("Could not list the episodes of %s: %s", podcast_uri, err)
            return None
        if refresh:
            self._feed_refreshed_at[podcast_uri] = now
        return episodes[0] if episodes else None


def is_too_old(episode: PodcastEpisode, oldest_allowed: datetime) -> bool:
    """
    Return whether an episode was released before the oldest allowed time.

    An episode without a release date is never too old, as its age is unknown.

    :param episode: The podcast episode.
    :param oldest_allowed: The oldest release time that is still allowed.
    """
    release_date = episode.metadata.release_date if episode.metadata else None
    if release_date is None:
        return False
    if release_date.tzinfo is None:
        release_date = release_date.replace(tzinfo=UTC)
    return release_date < oldest_allowed
