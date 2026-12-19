import random
from collections import deque
from enum import StrEnum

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

        # songs in the order they were added, used to undo shuffle
        self.shuffled = False
        self._original_order: list[Song] = []

    def __len__(self):
        return len(self.playque)

    def __bool__(self) -> bool:
        return bool(self.playque)

    def __getitem__(self, key: int) -> Song:
        return self.playque[key]

    def add_name(self, trackname: str):
        if self.trackname_history and self.trackname_history[-1] == trackname:
            return
        self.trackname_history.append(trackname)

    def add(self, track: Song, priority: bool = False):
        if self.shuffled:
            if priority:
                self._insert_after_current(track)
            else:
                self._original_order.append(track)
        if priority:
            self.playque.insert(1, track)
        elif self.shuffled and len(self.playque) > 1:
            # keep new songs shuffled in, but never before the current one
            self.playque.insert(random.randint(1, len(self.playque)), track)
        else:
            self.playque.append(track)

    def _insert_after_current(self, track: Song):
        if self.playque:
            current = self.playque[0]
            for i, song in enumerate(self._original_order):
                if song is current:
                    self._original_order.insert(i + 1, track)
                    return
        self._original_order.insert(0, track)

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

    def shuffle(self):
        if not self.playque:
            return
        first = self.playque.popleft()
        random.shuffle(self.playque)
        self.playque.appendleft(first)

    def toggle_shuffle(self) -> bool:
        """Turns shuffle mode on or off and returns the new state"""
        if self.shuffled:
            self.unshuffle()
        else:
            self._original_order = list(self.playque)
            self.shuffled = True
            self.shuffle()
        return self.shuffled

    def unshuffle(self):
        """Restores the order the songs were added in"""
        self.shuffled = False
        original, self._original_order = self._original_order, []
        if len(self.playque) < 2:
            return
        current = self.playque.popleft()
        position = {id(song): i for i, song in enumerate(original)}
        start = position.get(id(current), -1) + 1
        count = len(original)

        def key(song: Song) -> int:
            i = position.get(id(song))
            if i is None:
                # unknown songs go to the end
                return count
            # continue after the current song, wrapping around for loop all
            return (i - start) % count

        rest = sorted(self.playque, key=key)
        self.playque.clear()
        self.playque.append(current)
        self.playque.extend(rest)

    def clear(self):
        if self.playque:
            first = self.playque.popleft()
            self.playque.clear()
            self.playque.appendleft(first)

    def empty(self):
        self.playque.clear()
        self.playhistory.clear()
        self.shuffled = False
        self._original_order.clear()

    def queue_embed(self) -> Embed:
        return songs_embed(
            config.QUEUE_TITLE.format(tracks_number=len(self.playque)),
            list(self.playque)[: config.MAX_SONG_PRELOAD],
        )
