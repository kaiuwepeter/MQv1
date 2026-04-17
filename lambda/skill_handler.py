"""
Alexa Plex Music Skill — main Lambda handler.

Supports:
  - PlaySongIntent      "Spiele {song} [von {artist}]"
  - PlayArtistIntent    "Spiele Musik von {artist}"
  - PlayAlbumIntent     "Spiele [das Album] {album} [von {artist}]"
  - PlayPlaylistIntent  "Spiele die Playlist {playlistName}"
  - AMAZON.PauseIntent / ResumeIntent / NextIntent / PreviousIntent
  - AMAZON.StopIntent / CancelIntent / HelpIntent
  - AudioPlayer lifecycle events (PlaybackNearlyFinished for gapless queueing)

Per-user state (queue, position) is stored in DynamoDB via the
ask-sdk-dynamodb-persistence-adapter so AudioPlayer callbacks work
across session boundaries.
"""

import logging
import os
import random
from typing import Dict, List, Optional

from ask_sdk_core.dispatch_components import (
    AbstractExceptionHandler,
    AbstractRequestHandler,
)
from ask_sdk_core.handler_input import HandlerInput
from ask_sdk_core.skill_builder import CustomSkillBuilder
from ask_sdk_core.utils import is_intent_name, is_request_type
from ask_sdk_dynamodb_persistence_adapter import DynamoDbPersistenceAdapter
from ask_sdk_model import Response
from ask_sdk_model.interfaces.audioplayer import (
    AudioItem,
    AudioItemMetadata,
    ClearBehavior,
    ClearQueueDirective,
    PlayBehavior,
    PlayDirective,
    StopDirective,
    Stream,
)
from ask_sdk_model.ui import LinkAccountCard

from plex_client import PlexClient, PlexError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

PLEX_CLIENT_ID = os.environ.get("PLEX_CLIENT_ID", "alexa-plex-music-skill-v1")
DYNAMODB_TABLE = os.environ.get("DYNAMODB_TABLE", "plex-skill-state")
MAX_QUEUE = 50  # tracks stored per user session

# ---------------------------------------------------------------------------
# Persistence adapter (needed for AudioPlayer cross-session state)
# ---------------------------------------------------------------------------
persistence_adapter = DynamoDbPersistenceAdapter(table_name=DYNAMODB_TABLE)
sb = CustomSkillBuilder(persistence_adapter=persistence_adapter)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _plex(handler_input: HandlerInput) -> Optional[PlexClient]:
    token = handler_input.request_envelope.context.system.user.access_token
    if not token:
        return None
    return PlexClient(token=token, client_id=PLEX_CLIENT_ID)


def _user_id(handler_input: HandlerInput) -> str:
    return handler_input.request_envelope.context.system.user.user_id


def _make_token(user_id: str, index: int) -> str:
    return f"{index}__{user_id}"


def _index_from_token(token: str) -> int:
    try:
        return int(token.split("__")[0])
    except (ValueError, IndexError):
        return 0


def _link_account_response(handler_input: HandlerInput) -> Response:
    return (
        handler_input.response_builder
        .speak(
            "Um diesen Skill zu nutzen, verbinde bitte zuerst deinen Plex-Account "
            "in der Alexa-App."
        )
        .set_card(LinkAccountCard())
        .response
    )


def _build_queue_items(plex: PlexClient, tracks: List[Dict]) -> List[Dict]:
    """
    Convert Plex track metadata into lightweight queue entries.
    Stream URLs are resolved eagerly so AudioPlayer callbacks don't
    need to hit Plex again for each ENQUEUE.
    """
    items = []
    for t in tracks[:MAX_QUEUE]:
        url = plex.get_stream_url(t)
        if url:
            items.append({
                "url": url,
                "title": t.get("title", "Unbekannter Titel"),
                "artist": t.get("grandparentTitle", ""),
                "album": t.get("parentTitle", ""),
                "rating_key": t.get("ratingKey", ""),
            })
    return items


def _play_queue(
    handler_input: HandlerInput,
    queue: List[Dict],
    speech: str,
    shuffle: bool = False,
) -> Response:
    if not queue:
        return (
            handler_input.response_builder
            .speak("Ich konnte keine Titel finden. Bitte versuche es erneut.")
            .response
        )

    if shuffle:
        random.shuffle(queue)

    uid = _user_id(handler_input)
    token = _make_token(uid, 0)

    # Persist queue for AudioPlayer callbacks
    attrs = handler_input.attributes_manager.persistent_attributes
    attrs["queue"] = queue
    attrs["current_index"] = 0
    attrs["offset_ms"] = 0
    handler_input.attributes_manager.save_persistent_attributes()

    first = queue[0]
    subtitle = f"{first['artist']} – {first['album']}" if first["album"] else first["artist"]

    return (
        handler_input.response_builder
        .speak(speech)
        .add_directive(
            PlayDirective(
                play_behavior=PlayBehavior.REPLACE_ALL,
                audio_item=AudioItem(
                    stream=Stream(
                        token=token,
                        url=first["url"],
                        offset_in_milliseconds=0,
                    ),
                    metadata=AudioItemMetadata(
                        title=first["title"],
                        subtitle=subtitle,
                    ),
                ),
            )
        )
        .response
    )


# ---------------------------------------------------------------------------
# Launch
# ---------------------------------------------------------------------------

class LaunchHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("LaunchRequest")(handler_input)

    def handle(self, handler_input):
        if not handler_input.request_envelope.context.system.user.access_token:
            return _link_account_response(handler_input)
        return (
            handler_input.response_builder
            .speak(
                "Willkommen beim Plex Musik Skill. Du kannst sagen: "
                "Spiele einen Song, spiele Musik von einem Künstler, "
                "spiele ein Album, oder spiele eine Playlist."
            )
            .response
        )


# ---------------------------------------------------------------------------
# Play intents
# ---------------------------------------------------------------------------

class PlaySongHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("PlaySongIntent")(handler_input)

    def handle(self, handler_input):
        plex = _plex(handler_input)
        if not plex:
            return _link_account_response(handler_input)

        slots = handler_input.request_envelope.request.intent.slots or {}
        song = (slots.get("song") or {}).value
        artist = (slots.get("artist") or {}).value

        if not song:
            return (
                handler_input.response_builder
                .speak("Welchen Song möchtest du hören?")
                .response
            )

        query = f"{song} {artist}".strip() if artist else song
        try:
            tracks = plex.search_tracks(query)
        except PlexError as e:
            logger.error(e)
            return handler_input.response_builder.speak(str(e)).response

        speech = f"Ich spiele {song}"
        if artist:
            speech += f" von {artist}"

        return _play_queue(
            handler_input,
            _build_queue_items(plex, tracks),
            speech=speech,
        )


class PlayArtistHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("PlayArtistIntent")(handler_input)

    def handle(self, handler_input):
        plex = _plex(handler_input)
        if not plex:
            return _link_account_response(handler_input)

        slots = handler_input.request_envelope.request.intent.slots or {}
        artist = (slots.get("artist") or {}).value

        if not artist:
            return (
                handler_input.response_builder
                .speak("Von welchem Künstler möchtest du Musik hören?")
                .response
            )

        try:
            tracks = plex.search_tracks(artist, limit=MAX_QUEUE)
        except PlexError as e:
            logger.error(e)
            return handler_input.response_builder.speak(str(e)).response

        return _play_queue(
            handler_input,
            _build_queue_items(plex, tracks),
            speech=f"Ich spiele Musik von {artist}",
            shuffle=True,
        )


class PlayAlbumHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("PlayAlbumIntent")(handler_input)

    def handle(self, handler_input):
        plex = _plex(handler_input)
        if not plex:
            return _link_account_response(handler_input)

        slots = handler_input.request_envelope.request.intent.slots or {}
        album = (slots.get("album") or {}).value
        artist = (slots.get("artist") or {}).value

        if not album:
            return (
                handler_input.response_builder
                .speak("Welches Album möchtest du hören?")
                .response
            )

        query = f"{album} {artist}".strip() if artist else album
        try:
            albums = plex.search_albums(query)
            if not albums:
                return (
                    handler_input.response_builder
                    .speak(f"Ich konnte das Album {album} nicht finden.")
                    .response
                )
            tracks = plex.get_album_tracks(albums[0]["ratingKey"])
        except PlexError as e:
            logger.error(e)
            return handler_input.response_builder.speak(str(e)).response

        speech = f"Ich spiele das Album {album}"
        if artist:
            speech += f" von {artist}"

        return _play_queue(handler_input, _build_queue_items(plex, tracks), speech=speech)


class PlayPlaylistHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("PlayPlaylistIntent")(handler_input)

    def handle(self, handler_input):
        plex = _plex(handler_input)
        if not plex:
            return _link_account_response(handler_input)

        slots = handler_input.request_envelope.request.intent.slots or {}
        playlist_name = (slots.get("playlistName") or {}).value

        try:
            playlists = plex.get_playlists(name_filter=playlist_name)
            if not playlists:
                msg = "Ich konnte keine passende Playlist finden."
                if playlist_name:
                    msg = f"Ich konnte die Playlist {playlist_name} nicht finden."
                return handler_input.response_builder.speak(msg).response

            playlist = playlists[0]
            tracks = plex.get_playlist_tracks(playlist["key"])
        except PlexError as e:
            logger.error(e)
            return handler_input.response_builder.speak(str(e)).response

        return _play_queue(
            handler_input,
            _build_queue_items(plex, tracks),
            speech=f"Ich spiele die Playlist {playlist.get('title', playlist_name)}",
        )


# ---------------------------------------------------------------------------
# Playback control
# ---------------------------------------------------------------------------

class PauseHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.PauseIntent")(handler_input)

    def handle(self, handler_input):
        return handler_input.response_builder.add_directive(StopDirective()).response


class StopCancelHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.StopIntent")(handler_input) or is_intent_name(
            "AMAZON.CancelIntent"
        )(handler_input)

    def handle(self, handler_input):
        return (
            handler_input.response_builder
            .speak("Tschüss!")
            .add_directive(ClearQueueDirective(clear_behavior=ClearBehavior.CLEAR_ALL))
            .add_directive(StopDirective())
            .response
        )


class ResumeHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.ResumeIntent")(handler_input)

    def handle(self, handler_input):
        attrs = handler_input.attributes_manager.persistent_attributes
        queue: List[Dict] = attrs.get("queue", [])
        idx: int = attrs.get("current_index", 0)
        offset: int = attrs.get("offset_ms", 0)

        if not queue or idx >= len(queue):
            return (
                handler_input.response_builder
                .speak("Es gibt nichts zum Fortsetzen.")
                .response
            )

        track = queue[idx]
        uid = _user_id(handler_input)
        return (
            handler_input.response_builder
            .add_directive(
                PlayDirective(
                    play_behavior=PlayBehavior.REPLACE_ALL,
                    audio_item=AudioItem(
                        stream=Stream(
                            token=_make_token(uid, idx),
                            url=track["url"],
                            offset_in_milliseconds=offset,
                        ),
                        metadata=AudioItemMetadata(
                            title=track["title"],
                            subtitle=track["artist"],
                        ),
                    ),
                )
            )
            .response
        )


class NextHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.NextIntent")(handler_input)

    def handle(self, handler_input):
        attrs = handler_input.attributes_manager.persistent_attributes
        queue: List[Dict] = attrs.get("queue", [])
        idx: int = attrs.get("current_index", 0)
        next_idx = idx + 1

        if not queue or next_idx >= len(queue):
            return (
                handler_input.response_builder
                .speak("Das war der letzte Titel in der Warteschlange.")
                .response
            )

        attrs["current_index"] = next_idx
        attrs["offset_ms"] = 0
        handler_input.attributes_manager.save_persistent_attributes()

        track = queue[next_idx]
        uid = _user_id(handler_input)
        return (
            handler_input.response_builder
            .add_directive(
                PlayDirective(
                    play_behavior=PlayBehavior.REPLACE_ALL,
                    audio_item=AudioItem(
                        stream=Stream(
                            token=_make_token(uid, next_idx),
                            url=track["url"],
                            offset_in_milliseconds=0,
                        ),
                        metadata=AudioItemMetadata(
                            title=track["title"],
                            subtitle=track["artist"],
                        ),
                    ),
                )
            )
            .response
        )


class PreviousHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.PreviousIntent")(handler_input)

    def handle(self, handler_input):
        attrs = handler_input.attributes_manager.persistent_attributes
        queue: List[Dict] = attrs.get("queue", [])
        idx: int = attrs.get("current_index", 0)
        prev_idx = max(0, idx - 1)

        if not queue:
            return (
                handler_input.response_builder
                .speak("Es gibt keinen vorherigen Titel.")
                .response
            )

        attrs["current_index"] = prev_idx
        attrs["offset_ms"] = 0
        handler_input.attributes_manager.save_persistent_attributes()

        track = queue[prev_idx]
        uid = _user_id(handler_input)
        return (
            handler_input.response_builder
            .add_directive(
                PlayDirective(
                    play_behavior=PlayBehavior.REPLACE_ALL,
                    audio_item=AudioItem(
                        stream=Stream(
                            token=_make_token(uid, prev_idx),
                            url=track["url"],
                            offset_in_milliseconds=0,
                        ),
                        metadata=AudioItemMetadata(
                            title=track["title"],
                            subtitle=track["artist"],
                        ),
                    ),
                )
            )
            .response
        )


class HelpHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.HelpIntent")(handler_input)

    def handle(self, handler_input):
        return (
            handler_input.response_builder
            .speak(
                "Du kannst sagen: Spiele den Song Titel, "
                "spiele Musik von Künstler, "
                "spiele das Album Name, "
                "oder spiele die Playlist Name. "
                "Während der Wiedergabe kannst du sagen: "
                "weiter, zurück, pause oder stop."
            )
            .response
        )


# ---------------------------------------------------------------------------
# AudioPlayer lifecycle
# ---------------------------------------------------------------------------

class AudioPlayerStartedHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("AudioPlayer.PlaybackStarted")(handler_input)

    def handle(self, handler_input):
        token = handler_input.request_envelope.request.token or ""
        idx = _index_from_token(token)
        attrs = handler_input.attributes_manager.persistent_attributes
        attrs["current_index"] = idx
        attrs["offset_ms"] = 0
        handler_input.attributes_manager.save_persistent_attributes()
        return handler_input.response_builder.response


class AudioPlayerStoppedHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("AudioPlayer.PlaybackStopped")(handler_input)

    def handle(self, handler_input):
        req = handler_input.request_envelope.request
        offset = getattr(req, "offset_in_milliseconds", 0) or 0
        token = getattr(req, "token", "") or ""
        idx = _index_from_token(token)
        attrs = handler_input.attributes_manager.persistent_attributes
        attrs["current_index"] = idx
        attrs["offset_ms"] = offset
        handler_input.attributes_manager.save_persistent_attributes()
        return handler_input.response_builder.response


class AudioPlayerNearlyFinishedHandler(AbstractRequestHandler):
    """Enqueue the next track before the current one ends for gapless playback."""

    def can_handle(self, handler_input):
        return is_request_type("AudioPlayer.PlaybackNearlyFinished")(handler_input)

    def handle(self, handler_input):
        token = handler_input.request_envelope.request.token or ""
        idx = _index_from_token(token)
        attrs = handler_input.attributes_manager.persistent_attributes
        queue: List[Dict] = attrs.get("queue", [])
        next_idx = idx + 1

        if not queue or next_idx >= len(queue):
            return handler_input.response_builder.response

        next_track = queue[next_idx]
        uid = _user_id(handler_input)
        next_token = _make_token(uid, next_idx)

        return (
            handler_input.response_builder
            .add_directive(
                PlayDirective(
                    play_behavior=PlayBehavior.ENQUEUE,
                    audio_item=AudioItem(
                        stream=Stream(
                            token=next_token,
                            url=next_track["url"],
                            offset_in_milliseconds=0,
                            expected_previous_token=token,
                        ),
                        metadata=AudioItemMetadata(
                            title=next_track["title"],
                            subtitle=next_track["artist"],
                        ),
                    ),
                )
            )
            .response
        )


class AudioPlayerFinishedHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return (
            is_request_type("AudioPlayer.PlaybackFinished")(handler_input)
            or is_request_type("AudioPlayer.PlaybackFailed")(handler_input)
        )

    def handle(self, handler_input):
        return handler_input.response_builder.response


# ---------------------------------------------------------------------------
# Exception handler
# ---------------------------------------------------------------------------

class CatchAllExceptionHandler(AbstractExceptionHandler):
    def can_handle(self, handler_input, exception):
        return True

    def handle(self, handler_input, exception):
        logger.error("Unhandled exception", exc_info=exception)
        return (
            handler_input.response_builder
            .speak("Es ist ein Fehler aufgetreten. Bitte versuche es erneut.")
            .response
        )


# ---------------------------------------------------------------------------
# Register
# ---------------------------------------------------------------------------

sb.add_request_handler(LaunchHandler())
sb.add_request_handler(PlaySongHandler())
sb.add_request_handler(PlayArtistHandler())
sb.add_request_handler(PlayAlbumHandler())
sb.add_request_handler(PlayPlaylistHandler())
sb.add_request_handler(PauseHandler())
sb.add_request_handler(StopCancelHandler())
sb.add_request_handler(ResumeHandler())
sb.add_request_handler(NextHandler())
sb.add_request_handler(PreviousHandler())
sb.add_request_handler(HelpHandler())
sb.add_request_handler(AudioPlayerStartedHandler())
sb.add_request_handler(AudioPlayerStoppedHandler())
sb.add_request_handler(AudioPlayerNearlyFinishedHandler())
sb.add_request_handler(AudioPlayerFinishedHandler())
sb.add_exception_handler(CatchAllExceptionHandler())

lambda_handler = sb.lambda_handler()
