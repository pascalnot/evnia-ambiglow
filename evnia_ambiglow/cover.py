"""Album-cover colour: reads the cover of whatever is playing from the
Windows media session (Spotify, browsers, media players...) and picks the
colour it uses most."""
import asyncio
import colorsys
import io
import logging
import threading
import time

import numpy as np
from PIL import Image

log = logging.getLogger(__name__)

POLL_S = 1.0
MIN_SHARE = 0.1  # colourful areas must cover this much of the cover to win over grey/black/white


def dominant_color(data):
    """Most used colour of an image (bytes) as (r, g, b) in 0..255 at full
    brightness, so the music alone decides how bright the LEDs are. Grey,
    black and white only win when the cover has hardly any colour."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail((64, 64))
    pal = img.quantize(colors=8, method=Image.Quantize.MEDIANCUT)
    rgb = pal.getpalette()
    counts = sorted(pal.getcolors(), reverse=True)  # [(count, index)], most used first
    total = sum(c for c, _ in counts)
    swatches = [(c, rgb[3 * i:3 * i + 3]) for c, i in counts]

    def colourful(col):
        _, s, v = colorsys.rgb_to_hsv(*(x / 255 for x in col))
        return s >= 0.25 and v >= 0.2

    vivid = [(c, col) for c, col in swatches if colourful(col)]
    if vivid and sum(c for c, _ in vivid) >= MIN_SHARE * total:
        col = vivid[0][1]
    else:
        col = swatches[0][1]
    h, s, v = colorsys.rgb_to_hsv(*(x / 255 for x in col))
    return np.array(colorsys.hsv_to_rgb(h, s, 1.0)) * 255.0


PLAYING = 4  # GlobalSystemMediaTransportControlsSessionPlaybackStatus.PLAYING


async def _current_cover():
    """(track key, cover bytes or None) of what is playing, or None.

    Windows' "current" session is just the last one that changed, which may
    be a paused browser tab without a cover, so every session is checked:
    playing ones with a cover win, then any with a cover."""
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
    from winrt.windows.storage.streams import DataReader

    manager = await Manager.request_async()
    current = manager.get_current_session()
    best = None
    for session in manager.get_sessions():
        props = await session.try_get_media_properties_async()
        info = session.get_playback_info()
        playing = info is not None and info.playback_status == PLAYING
        is_current = current is not None and session.source_app_user_model_id == current.source_app_user_model_id
        rank = (playing, props.thumbnail is not None, is_current)
        if best is None or rank > best[0]:
            best = (rank, session, props)
    if best is None:
        return None
    _, session, props = best
    key = (session.source_app_user_model_id, props.artist, props.album_title, props.title)
    if not props.thumbnail:
        return key, None
    stream = await props.thumbnail.open_read_async()
    reader = DataReader(stream)
    await reader.load_async(stream.size)
    data = bytearray(stream.size)
    reader.read_bytes(data)
    return key, bytes(data)


class CoverSource:
    """Polls the media session in its own thread; .color is the current
    cover's colour, or None when nothing with a cover is playing, and
    blend() fades between covers."""

    def __init__(self):
        self.color = None
        self.track = None
        self._from = None       # colour shown when the current one arrived
        self._changed = 0.0     # perf_counter time it arrived
        self._fade_s = 0.0      # fade time last asked for
        self._quit = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="cover")
        self.thread.start()

    def _run(self):
        last_key = last_error = None
        while not self._quit.is_set():
            try:
                cur = asyncio.run(_current_cover())
                if cur is None:
                    last_key, self.track = None, None
                    self._set(None)
                elif cur[0] != last_key:
                    key, data = cur
                    self.track = f"{key[1]} - {key[3]}" if key[1] else key[3]
                    # the cover often arrives a moment after the title: keep the
                    # previous colour meanwhile and retry until it does
                    if data:
                        self._set(dominant_color(data))
                        last_key = key
                        log.info("cover colour for %s: %s", self.track, self.color.round())
            except Exception as e:  # noqa: BLE001 - media apps come and go
                if repr(e) != last_error:  # log each new problem once, not every second
                    last_error = repr(e)
                    log.warning("media session: %r", e, exc_info=True)
            self._quit.wait(POLL_S)

    def _set(self, color):
        if color is None and self.color is None:
            return
        self._from = self.blend(None, self._fade_s)  # mid-fade: continue from where it is
        self._changed = time.perf_counter()
        self.color = color

    def blend(self, fallback, fade_s):
        """The colour to show now: fades from the previous cover's colour to
        the new one over fade_s seconds. fallback (the picked colour, or None)
        stands in while there is no cover."""
        self._fade_s = fade_s
        new = self.color if self.color is not None else fallback
        old = self._from if self._from is not None else fallback
        if new is None or old is None or fade_s <= 0:
            return new
        x = min((time.perf_counter() - self._changed) / fade_s, 1.0)
        x = x * x * (3 - 2 * x)  # smoothstep: eases in and out
        return old + (new - old) * x

    def close(self):
        self._quit.set()
