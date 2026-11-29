"""Navidrome (Subsonic API) connector for recent music playback."""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import datetime
from typing import Any

import httpx

from the_reading.connectors.base import (
    DEFAULT_TIMEOUT_SECONDS,
    cutoff_datetime,
    parse_iso_datetime,
    utc_now,
)
from the_reading.interest.models import SignalItem

logger = logging.getLogger(__name__)

_MUSICBRAINZ_BASE = "https://musicbrainz.org/ws/2"
_MUSICBRAINZ_HEADERS = {
    "User-Agent": "TheReading/0.1 (https://github.com/abucalip/the-reading)",
    "Accept": "application/json",
}
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clean_bio_snippet(bio: str | None) -> str | None:
    """Extract a concise first-sentence disambiguation snippet from a Subsonic biography."""
    if not bio:
        return None
    text = _HTML_TAG_RE.sub("", bio).strip()
    text = re.sub(r"\s+", " ", text)
    if not text:
        return None
    # Take the first sentence if reasonably short, otherwise truncate cleanly
    first_sentence = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0].strip()
    if len(first_sentence) > 140:
        first_sentence = first_sentence[:137].rstrip() + "..."
    return first_sentence or None


def _parse_year(raw: Any) -> int | None:
    if isinstance(raw, int) and 1900 <= raw <= 2100:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
        if 1900 <= val <= 2100:
            return val
    return None


class NavidromeConnector:
    """Fetches recently played albums from Navidrome via the Subsonic API."""

    name = "navidrome"

    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        now: datetime | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.user = user.strip()
        self.password = password
        self.timeout = timeout
        self._now = now

    def _auth_params(self) -> dict[str, str]:
        salt = secrets.token_hex(4)
        token = hashlib.md5((self.password + salt).encode("utf-8")).hexdigest()
        return {
            "u": self.user,
            "t": token,
            "s": salt,
            "v": "1.16.1",
            "c": "the-reading",
            "f": "json",
        }

    def _fetch_artist_info(
        self,
        client: httpx.Client,
        artist_id: str,
    ) -> tuple[str | None, str | None]:
        """Fetch (mbid, biography_snippet) from Navidrome's getArtistInfo2 endpoint."""
        url = f"{self.base_url}/rest/getArtistInfo2.view"
        params = {**self._auth_params(), "id": artist_id}
        try:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.debug("Navidrome getArtistInfo2 failed for %s: %s", artist_id, exc)
            return None, None

        subsonic = payload.get("subsonic-response") or {}
        if subsonic.get("status") != "ok":
            return None, None

        info = subsonic.get("artistInfo2") or {}
        raw_mbid = info.get("musicBrainzId")
        mbid = str(raw_mbid).strip() if raw_mbid else None
        bio = _clean_bio_snippet(info.get("biography"))
        return (mbid or None), bio

    def _lookup_musicbrainz_artist(
        self,
        client: httpx.Client,
        mbid: str,
    ) -> str | None:
        """Fetch canonical disambiguation text for a known MusicBrainz Artist ID."""
        try:
            resp = client.get(
                f"{_MUSICBRAINZ_BASE}/artist/{mbid}",
                params={"fmt": "json"},
                headers=_MUSICBRAINZ_HEADERS,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.debug("MusicBrainz artist lookup failed for %s: %s", mbid, exc)
            return None

        disambiguation = str(data.get("disambiguation") or "").strip()
        if disambiguation:
            return disambiguation

        # Fallback to concise type + area if no explicit disambiguation comment exists
        parts: list[str] = []
        area = (data.get("area") or {}).get("name") or data.get("country")
        artist_type = data.get("type")
        if area:
            parts.append(str(area))
        if artist_type:
            parts.append(str(artist_type).lower())
        return " ".join(parts) if parts else None

    def _resolve_musicbrainz_by_album(
        self,
        client: httpx.Client,
        artist: str,
        album_title: str,
    ) -> tuple[str | None, str | None]:
        """Resolve an artist's MBID and disambiguation via MusicBrainz release-group search."""
        clean_artist = artist.replace('"', "").strip()
        clean_album = album_title.replace('"', "").strip()
        if not clean_artist or not clean_album:
            return None, None

        try:
            resp = client.get(
                f"{_MUSICBRAINZ_BASE}/release-group",
                params={
                    "query": f'artist:"{clean_artist}" AND releasegroup:"{clean_album}"',
                    "fmt": "json",
                    "limit": 3,
                },
                headers=_MUSICBRAINZ_HEADERS,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.debug(
                "MusicBrainz release-group search failed for %s / %s: %s",
                artist,
                album_title,
                exc,
            )
            return None, None

        for rg in data.get("release-groups") or []:
            for credit in rg.get("artist-credit") or []:
                artist_obj = credit.get("artist") or {}
                mbid = str(artist_obj.get("id") or "").strip()
                if not mbid:
                    continue
                disambiguation = str(artist_obj.get("disambiguation") or "").strip() or None
                return mbid, disambiguation
        return None, None

    def fetch_signals(self, lookback_days: int) -> list[SignalItem]:
        if not self.base_url or not self.user or not self.password:
            return []

        url = f"{self.base_url}/rest/getAlbumList2.view"
        params = {
            **self._auth_params(),
            "type": "recent",
            "size": 30,
        }

        with httpx.Client(timeout=self.timeout) as client:
            response = client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()

            subsonic = payload.get("subsonic-response") or {}
            if subsonic.get("status") == "failed":
                err = subsonic.get("error") or {}
                raise ValueError(f"Subsonic error {err.get('code')}: {err.get('message')}")

            albums = (subsonic.get("albumList2") or {}).get("album") or []
            cutoff = cutoff_datetime(lookback_days, now=self._now)
            fallback_ts = (self._now or utc_now()).isoformat()
            artist_cache: dict[str, tuple[str | None, str | None]] = {}
            signals: list[SignalItem] = []

            for album in albums:
                played_raw = album.get("played") or album.get("created")
                played_dt = parse_iso_datetime(played_raw)
                if played_dt is not None and played_dt < cutoff:
                    continue

                title = str(album.get("name") or album.get("title") or "Unknown Album")
                artist = str(album.get("artist")).strip() if album.get("artist") else None
                genre = album.get("genre")
                year = _parse_year(album.get("year"))
                artist_id = str(album.get("artistId") or "").strip()

                mbid: str | None = None
                disambiguation: str | None = None

                if artist_id:
                    if artist_id not in artist_cache:
                        mbid, bio_snippet = self._fetch_artist_info(client, artist_id)
                        if mbid:
                            mb_disamb = self._lookup_musicbrainz_artist(client, mbid)
                            disambiguation = mb_disamb or bio_snippet
                        elif artist:
                            mbid, mb_disamb = self._resolve_musicbrainz_by_album(
                                client, artist, title
                            )
                            disambiguation = mb_disamb or bio_snippet
                        else:
                            disambiguation = bio_snippet
                        artist_cache[artist_id] = (mbid, disambiguation)
                    else:
                        mbid, disambiguation = artist_cache[artist_id]

                signals.append(
                    SignalItem(
                        source="navidrome",
                        kind="music",
                        title=title,
                        creator=artist,
                        genres=[str(genre)] if genre else [],
                        timestamp=played_dt.isoformat() if played_dt else fallback_ts,
                        year=year,
                        mbid=mbid,
                        disambiguation=disambiguation,
                    )
                )

        return signals
