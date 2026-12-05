"""Album-cover colour: reads the cover of whatever is playing from the
Windows media session (Spotify, browsers, media players...) and picks the
colour it uses most."""
import asyncio
import colorsys
import io
import logging
import threading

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


async def _current_cover():
    """(track key, cover bytes or None) of the current media session, or None."""
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
    from winrt.windows.storage.streams import DataReader

    session = (await Manager.request_async()).get_current_session()
    if not session:
        return None
    props = await session.try_get_media_properties_async()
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
    cover's colour, or None when nothing with a cover is playing."""

    def __init__(self):
        self.color = None
        self.track = None
        self._quit = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="cover")
        self.thread.start()

    def _run(self):
        last_key = None
        while not self._quit.is_set():
            try:
                cur = asyncio.run(_current_cover())
                if cur is None:
                    last_key, self.color, self.track = None, None, None
                elif cur[0] != last_key:
                    key, data = cur
                    # the cover often arrives a moment after the title: retry until it does
                    self.color = dominant_color(data) if data else None
                    self.track = f"{key[1]} - {key[3]}" if key[1] else key[3]
                    if data:
                        last_key = key
                        log.info("cover colour for %s: %s", self.track, self.color.round())
            except Exception as e:  # noqa: BLE001 - media apps come and go
                log.debug("media session: %s", e)
            self._quit.wait(POLL_S)

    def close(self):
        self._quit.set()
