"""Plex Media Server API client."""
import logging
from typing import Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

PLEX_TV_BASE = "https://plex.tv"


class PlexError(Exception):
    pass


class PlexClient:
    def __init__(self, token: str, client_id: str):
        self.token = token
        self.client_id = client_id
        self._server_url: Optional[str] = None
        self._headers = {
            "X-Plex-Token": token,
            "X-Plex-Client-Identifier": client_id,
            "X-Plex-Product": "Alexa Plex Music Skill",
            "X-Plex-Version": "1.0.0",
            "Accept": "application/json",
        }

    def _get(self, url: str, params: Optional[Dict] = None) -> Dict:
        resp = requests.get(url, headers=self._headers, params=params or {}, timeout=8)
        resp.raise_for_status()
        return resp.json()

    def get_server_url(self) -> str:
        """Return the best accessible URL of the user's primary Plex server."""
        if self._server_url:
            return self._server_url

        data = self._get(
            f"{PLEX_TV_BASE}/api/v2/resources",
            params={
                "X-Plex-Token": self.token,
                "X-Plex-Client-Identifier": self.client_id,
                "includeHTTPS": 1,
                "includeRelay": 1,
            },
        )

        for resource in data:
            if resource.get("provides") != "server" or not resource.get("owned"):
                continue
            connections = resource.get("connections", [])
            # Prefer relay so skill works even when server is behind NAT
            conn = (
                next((c for c in connections if c.get("relay")), None)
                or next((c for c in connections if c.get("protocol") == "https"), None)
                or (connections[0] if connections else None)
            )
            if conn:
                self._server_url = conn["uri"]
                return self._server_url

        raise PlexError("No accessible Plex server found for this account.")

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search_tracks(self, query: str, limit: int = 10) -> List[Dict]:
        """Full-text search for audio tracks across all music libraries."""
        server_url = self.get_server_url()
        data = self._get(
            f"{server_url}/hubs/search",
            params={"query": query, "limit": limit, "mediatype": 10},
        )
        tracks: List[Dict] = []
        for hub in data.get("MediaContainer", {}).get("Hub", []):
            if hub.get("type") == "track":
                tracks.extend(hub.get("Metadata", []))
        return tracks

    def search_albums(self, query: str, limit: int = 5) -> List[Dict]:
        """Search for albums; returns album metadata including ratingKey."""
        server_url = self.get_server_url()
        data = self._get(
            f"{server_url}/hubs/search",
            params={"query": query, "limit": limit, "mediatype": 9},
        )
        albums: List[Dict] = []
        for hub in data.get("MediaContainer", {}).get("Hub", []):
            if hub.get("type") == "album":
                albums.extend(hub.get("Metadata", []))
        return albums

    def get_album_tracks(self, rating_key: str) -> List[Dict]:
        """Retrieve all tracks for a given album ratingKey."""
        server_url = self.get_server_url()
        data = self._get(f"{server_url}/library/metadata/{rating_key}/children")
        return data.get("MediaContainer", {}).get("Metadata", [])

    # ------------------------------------------------------------------
    # Playlists
    # ------------------------------------------------------------------

    def get_playlists(self, name_filter: Optional[str] = None) -> List[Dict]:
        """Return all audio playlists, optionally filtered by name substring."""
        server_url = self.get_server_url()
        data = self._get(f"{server_url}/playlists", params={"playlistType": "audio"})
        playlists = data.get("MediaContainer", {}).get("Metadata", [])
        if name_filter:
            needle = name_filter.lower()
            playlists = [p for p in playlists if needle in p.get("title", "").lower()]
        return playlists

    def get_playlist_tracks(self, playlist_key: str) -> List[Dict]:
        """Return the tracks inside a playlist given its /playlists/{id} key."""
        server_url = self.get_server_url()
        # playlist_key is like /playlists/12345 — append /items
        data = self._get(f"{server_url}{playlist_key}/items")
        return data.get("MediaContainer", {}).get("Metadata", [])

    # ------------------------------------------------------------------
    # Stream URL
    # ------------------------------------------------------------------

    def get_stream_url(self, track: Dict) -> Optional[str]:
        """
        Build a direct-stream URL for a track.
        Uses the /file endpoint with an explicit .mp3 extension so Plex
        transcodes when needed; Alexa AudioPlayer requires MP3/AAC.
        """
        server_url = self.get_server_url()
        media = track.get("Media", [])
        if not media:
            return None
        parts = media[0].get("Part", [])
        if not parts:
            return None

        part_key = parts[0].get("key", "")
        # Request MP3 transcoding for broad Alexa compatibility
        url = f"{server_url}{part_key}?X-Plex-Token={self.token}"
        return url
