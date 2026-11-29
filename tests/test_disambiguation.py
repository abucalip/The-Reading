"""Tests for generic-title disambiguation (IMDb/TMDB IDs, network, year, creator)."""

from __future__ import annotations

from datetime import datetime, timezone
import re

from pytest_httpx import HTTPXMock

from the_reading.config import EditionConfig
from the_reading.connectors.jellyfin import JellyfinConnector
from the_reading.connectors.navidrome import NavidromeConnector
from the_reading.connectors.seerr import SeerrConnector
from the_reading.curator.gemini import _build_curation_prompt
from the_reading.feeds.discovery import build_discovery_queries
from the_reading.feeds.models import CandidatePool
from the_reading.interest.models import InterestProfile, SignalItem

NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)


def test_jellyfin_enriches_series_metadata_from_parent(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=(
            "http://192.168.1.12:8096/Users/0123456789abcdef0123456789abcdef/Items"
            "?SortBy=DatePlayed&SortOrder=Descending&Filters=IsPlayed&Recursive=true"
            "&IncludeItemTypes=Movie%2CEpisode"
            "&Fields=Genres%2CDateLastPlayed%2CSeriesName%2CSeriesId%2CProductionYear%2CStudios%2CProviderIds"
            "&Limit=50"
        ),
        json={
            "Items": [
                {
                    "Type": "Episode",
                    "Name": "Episode 1",
                    "SeriesName": "Time",
                    "SeriesId": "series-time-id",
                    "Genres": ["Crime", "Drama"],
                    "UserData": {"LastPlayedDate": "2026-11-24T21:00:00Z"},
                }
            ]
        },
    )
    httpx_mock.add_response(
        url=(
            "http://192.168.1.12:8096/Users/0123456789abcdef0123456789abcdef/Items"
            "?Ids=series-time-id&Fields=ProductionYear%2CStudios%2CProviderIds%2CPeople"
        ),
        json={
            "Items": [
                {
                    "Id": "series-time-id",
                    "Name": "Time",
                    "ProductionYear": 2021,
                    "Studios": [{"Name": "BBC One"}],
                    "ProviderIds": {"Imdb": "tt13138834", "Tmdb": "124101"},
                    "People": [{"Name": "Jimmy McGovern", "Type": "Writer"}],
                }
            ]
        },
    )

    connector = JellyfinConnector(
        base_url="http://192.168.1.12:8096",
        api_key="test-key",
        user_id="0123456789abcdef0123456789abcdef",
        now=NOW,
    )
    signals = connector.fetch_signals(lookback_days=14)

    assert len(signals) == 1
    sig = signals[0]
    assert sig.title == "Time — Episode 1"
    assert sig.year == 2021
    assert sig.network == "BBC One"
    assert sig.imdb_id == "tt13138834"
    assert sig.tmdb_id == "124101"
    assert sig.creator == "Jimmy McGovern"


def test_seerr_enriches_tv_metadata_from_detail_endpoint(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="http://192.168.1.12:5055/api/v1/request?take=50&sort=added",
        json={
            "results": [
                {
                    "type": "tv",
                    "createdAt": "2026-11-24T10:00:00Z",
                    "media": {"tmdbId": 124101},
                }
            ]
        },
    )
    httpx_mock.add_response(
        url="http://192.168.1.12:5055/api/v1/tv/124101",
        json={
            "name": "Time",
            "firstAirDate": "2021-06-06",
            "genres": [{"name": "Crime"}, {"name": "Drama"}],
            "networks": [{"name": "BBC One"}],
            "createdBy": [{"name": "Jimmy McGovern"}],
            "externalIds": {"imdbId": "tt13138834"},
        },
    )

    connector = SeerrConnector(
        base_url="http://192.168.1.12:5055",
        api_key="test-key",
        now=NOW,
    )
    signals = connector.fetch_signals(lookback_days=14)

    assert len(signals) == 1
    sig = signals[0]
    assert sig.title == "Time"
    assert sig.year == 2021
    assert sig.network == "BBC One"
    assert sig.creator == "Jimmy McGovern"
    assert sig.imdb_id == "tt13138834"
    assert sig.tmdb_id == "124101"


def test_discovery_disambiguates_generic_series_and_film_titles() -> None:
    profile = InterestProfile(
        edition_date="2026-11-28",
        lookback_days=14,
        signals=[
            SignalItem(
                source="jellyfin",
                kind="series",
                title="Time — Episode 1",
                creator="Jimmy McGovern",
                genres=["Crime", "Drama"],
                timestamp="2026-11-24T21:00:00Z",
                year=2021,
                network="BBC One",
                imdb_id="tt13138834",
            ),
            SignalItem(
                source="letterboxd",
                kind="film",
                title="Drive (2011)",
                timestamp="2026-11-23T20:00:00Z",
                year=2011,
            ),
        ],
    )

    queries = build_discovery_queries(profile, max_queries=4)
    by_topic = {topic: query for _, topic, query in queries}

    assert '"Time" "BBC" 2021' in by_topic["Time"]
    assert '"Drive" 2011 film' in by_topic["Drive"]


def test_prompt_summary_includes_year_network_and_imdb_id() -> None:
    profile = InterestProfile(
        edition_date="2026-11-28",
        lookback_days=14,
        signals=[
            SignalItem(
                source="jellyfin",
                kind="series",
                title="Time — Episode 1",
                creator="Jimmy McGovern",
                genres=["Crime", "Drama"],
                timestamp="2026-11-24T21:00:00Z",
                year=2021,
                network="BBC One",
                imdb_id="tt13138834",
            )
        ],
    )

    summary = profile.to_prompt_summary()
    assert "(2021, BBC One)" in summary
    assert "[imdb:tt13138834]" in summary
    assert "by Jimmy McGovern" in summary


def test_navidrome_enriches_artist_mbid_and_disambiguation(httpx_mock: HTTPXMock) -> None:
    santana_mbid = "9a3bf45c-347d-4630-894d-7cf3e8e0b632"

    httpx_mock.add_response(
        url=re.compile(r"http://192\.168\.1\.12:4533/rest/getAlbumList2\.view.*"),
        json={
            "subsonic-response": {
                "status": "ok",
                "albumList2": {
                    "album": [
                        {
                            "name": "Abraxas",
                            "artist": "Santana",
                            "artistId": "ar-santana",
                            "genre": "Latin Rock",
                            "year": 1970,
                            "played": "2026-11-24T14:00:00Z",
                        }
                    ]
                },
            }
        },
    )
    httpx_mock.add_response(
        url=re.compile(r"http://192\.168\.1\.12:4533/rest/getArtistInfo2\.view.*id=ar-santana.*"),
        json={
            "subsonic-response": {
                "status": "ok",
                "artistInfo2": {
                    "musicBrainzId": santana_mbid,
                    "biography": "Santana is an American rock band formed in San Francisco in 1966.",
                },
            }
        },
    )
    httpx_mock.add_response(
        url=f"https://musicbrainz.org/ws/2/artist/{santana_mbid}?fmt=json",
        json={
            "id": santana_mbid,
            "name": "Santana",
            "disambiguation": "US Latin rock band led by Carlos Santana",
        },
    )

    connector = NavidromeConnector(
        base_url="http://192.168.1.12:4533",
        user="nikky",
        password="secret",
        now=NOW,
    )
    signals = connector.fetch_signals(lookback_days=14)

    assert len(signals) == 1
    sig = signals[0]
    assert sig.creator == "Santana"
    assert sig.year == 1970
    assert sig.mbid == santana_mbid
    assert sig.disambiguation == "US Latin rock band led by Carlos Santana"


def test_navidrome_resolves_mbid_via_musicbrainz_album_when_missing_in_subsonic(
    httpx_mock: HTTPXMock,
) -> None:
    santana_mbid = "9a3bf45c-347d-4630-894d-7cf3e8e0b632"

    httpx_mock.add_response(
        url=re.compile(r"http://192\.168\.1\.12:4533/rest/getAlbumList2\.view.*"),
        json={
            "subsonic-response": {
                "status": "ok",
                "albumList2": {
                    "album": [
                        {
                            "name": "Abraxas",
                            "artist": "Santana",
                            "artistId": "ar-santana",
                            "genre": "Latin Rock",
                            "played": "2026-11-24T14:00:00Z",
                        }
                    ]
                },
            }
        },
    )
    httpx_mock.add_response(
        url=re.compile(r"http://192\.168\.1\.12:4533/rest/getArtistInfo2\.view.*"),
        json={
            "subsonic-response": {
                "status": "ok",
                "artistInfo2": {},
            }
        },
    )
    httpx_mock.add_response(
        url=re.compile(r"https://musicbrainz\.org/ws/2/release-group\?.*"),
        json={
            "release-groups": [
                {
                    "title": "Abraxas",
                    "artist-credit": [
                        {
                            "artist": {
                                "id": santana_mbid,
                                "name": "Santana",
                                "disambiguation": "US Latin rock band led by Carlos Santana",
                            }
                        }
                    ],
                }
            ]
        },
    )

    connector = NavidromeConnector(
        base_url="http://192.168.1.12:4533",
        user="nikky",
        password="secret",
        now=NOW,
    )
    signals = connector.fetch_signals(lookback_days=14)

    assert len(signals) == 1
    assert signals[0].mbid == santana_mbid
    assert signals[0].disambiguation == "US Latin rock band led by Carlos Santana"


def test_discovery_disambiguates_generic_artist_name() -> None:
    profile = InterestProfile(
        edition_date="2026-11-29",
        lookback_days=14,
        signals=[
            SignalItem(
                source="navidrome",
                kind="music",
                title="Abraxas",
                creator="Santana",
                genres=["Latin Rock"],
                timestamp="2026-11-28T20:00:00Z",
                year=1970,
                mbid="9a3bf45c-347d-4630-894d-7cf3e8e0b632",
                disambiguation="US Latin rock band led by Carlos Santana",
            ),
            SignalItem(
                source="navidrome",
                kind="music",
                title="Music for Airports",
                creator="Brian Eno",
                genres=["Ambient"],
                timestamp="2026-11-27T20:00:00Z",
            ),
        ],
    )

    queries = build_discovery_queries(profile, max_queries=4)
    by_topic = {topic: query for _, topic, query in queries}

    assert '"Santana" ("Carlos Santana" OR "Abraxas" OR "Latin Rock") music' in by_topic["Santana"]
    assert by_topic["Brian Eno"].startswith('"Brian Eno" music')


def test_prompt_summary_includes_mbid_and_disambiguation() -> None:
    santana_mbid = "9a3bf45c-347d-4630-894d-7cf3e8e0b632"
    profile = InterestProfile(
        edition_date="2026-11-29",
        lookback_days=14,
        signals=[
            SignalItem(
                source="navidrome",
                kind="music",
                title="Abraxas",
                creator="Santana",
                genres=["Latin Rock"],
                timestamp="2026-11-28T20:00:00Z",
                year=1970,
                mbid=santana_mbid,
                disambiguation="US Latin rock band led by Carlos Santana",
            )
        ],
    )

    summary = profile.to_prompt_summary()
    assert f"[mbid:{santana_mbid}]" in summary
    assert "(US Latin rock band led by Carlos Santana)" in summary
    assert "(1970)" in summary

    pool = CandidatePool(edition_date="2026-11-29", articles=[])
    prompt = _build_curation_prompt(profile, pool, EditionConfig())
    assert "MusicBrainz ID" in prompt
    assert "namesake false positives" in prompt
