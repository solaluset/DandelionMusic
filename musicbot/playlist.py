import random
import weakref
from collections import deque
from enum import StrEnum
from itertools import chain

from discord import Embed

from config import config
from musicbot.song import Song
from musicbot.utils import songs_embed

LoopMode = StrEnum("LoopMode", config.get_dict("LoopMode"))
LoopState = StrEnum("LoopState", config.get_dict("LoopState"))
PauseState = StrEnum("PauseState", config.get_dict("PauseState"))


class Playlist:
    """Stores the youtube links of songs to be played and already played
    Offers basic operation on the queues"""

    def __init__(self):
        # Stores the links os the songs in queue and the ones already played
        self.playque: deque[Song] = deque()
        self.playhistory: deque[Song] = deque(maxlen=config.MAX_HISTORY_LENGTH)

        # A seperate history that remembers
        # the names of the tracks that were played
        self.trackname_history: deque[str] = deque(
            maxlen=config.MAX_TRACKNAME_HISTORY_LENGTH
        )

        self.loop = LoopMode.OFF

        # id() of songs in the order they were added, used to unshuffle
        self._original_order: list[int] | None = None

    def __len__(self):
        return len(self.playque)

    def __bool__(self) -> bool:
        return bool(self.playque)

    def __getitem__(self, key: int) -> Song:
        return self.playque[key]

    @property
    def shuffled(self) -> bool:
        return self._original_order is not None

    def add_name(self, trackname: str):
        if self.trackname_history and self.trackname_history[-1] == trackname:
            return
        self.trackname_history.append(trackname)

    def add(self, track: Song, priority: bool = False):
        if self._original_order is not None:
            track_id = id(track)
            if priority and self.playque:
                self._original_order.insert(
                    self._original_order.index(id(self.playque[0])) + 1,
                    track_id,
                )
            else:
                self._original_order.append(track_id)
            # remove song from order after it is garbage collected
            weakref.finalize(track, self._remove_from_original_order, track_id)
            # keep new songs shuffled in, but never before the current one
            self.playque.insert(
                1 if priority else random.randint(1, len(self.playque) or 1),
                track,
            )
        elif priority:
            self.playque.insert(1, track)
        else:
            self.playque.append(track)

    def has_next(self) -> bool:
        return len(self.playque) >= (2 if self.loop != LoopMode.ALL else 1)

    def has_prev(self) -> bool:
        return (
            len(
                self.playhistory if self.loop != LoopMode.ALL else self.playque
            )
            != 0
        )

    def next(self, ignore_single_loop=False) -> Song | None:
        if len(self.playque) == 0:
            return None

        if self.loop == LoopMode.OFF or (
            ignore_single_loop and self.loop == LoopMode.SINGLE
        ):
            self.playhistory.append(self.playque.popleft())
            if len(self.playque) != 0:
                return self.playque[0]
            else:
                return None

        if self.loop == LoopMode.ALL:
            self.playque.rotate(-1)

        return self.playque[0]

    def prev(self) -> Song | None:
        if self.loop != LoopMode.ALL:
            if len(self.playhistory) != 0:
                song = self.playhistory.pop()
                self.playque.appendleft(song)
                return song
            else:
                return None

        if len(self.playque) == 0:
            return None

        self.playque.rotate()

        return self.playque[0]

    def toggle_shuffle(self) -> bool:
        """
        Turns shuffle mode on or off and returns the new state
        """

        if self._original_order is None:
            self._shuffle()
            return True
        else:
            self._unshuffle()
            return False

    def _shuffle(self):
        self._original_order = [
            id(song) for song in chain(self.playhistory, self.playque)
        ]
        if not self.playque:
            return
        first = self.playque.popleft()
        random.shuffle(self.playque)
        self.playque.appendleft(first)

    def _unshuffle(self):
        """
        Restores the order the songs were added in
        """

        if self.playque:
            first = self.playque[0]
            # ValueError is not expected here - every song must go through add()
            original = sorted(
                self.playque,
                key=lambda song: self._original_order.index(id(song)),
            )
            self.playque.clear()
            self.playque.extend(original)
            self.playque.rotate(-original.index(first))
        self._original_order = None

    def _remove_from_original_order(self, id_: int) -> None:
        if self._original_order is not None:
            self._original_order.remove(id_)

    def clear(self):
        if self.playque:
            first = self.playque.popleft()
            self.playque.clear()
            self.playque.appendleft(first)

    def empty(self):
        self.playque.clear()
        self.playhistory.clear()
        if self._original_order:
            self._original_order.clear()

    def queue_embed(self) -> Embed:
        return songs_embed(
            config.QUEUE_TITLE.format(tracks_number=len(self.playque)),
            list(self.playque)[: config.MAX_SONG_PRELOAD],
        )
