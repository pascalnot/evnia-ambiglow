"""Music-reactive source: captures whatever the PC is playing (WASAPI
loopback of the default output device) and turns it into LED colours."""
import logging
import math
import threading
import time

import numpy as np
import pyaudiowpatch as pa

from .colors import hsv_to_rgb

log = logging.getLogger(__name__)

STYLES = {
    "spectrum": "Spectrum",
    "pulse": "Pulse",
    "color": "Pulse (static color)",
    "screen": "Pulse (screen colors)",
}

TRIGGERS = {
    "all": "Everything",
    "bass": "Bass only",
    "beat": "Beats only",
}

BANDS = 10
FFT = 2048
PEAK_FLOOR = 2.0    # keeps quiet noise from being auto-gained into light
RELEASE_S = 0.12    # how fast levels fall back after a hit
GAIN_DECAY_S = 4.0  # auto-gain memory
BASS_HZ = (35, 150)
BEAT_RATIO = 0.35       # a beat is bass this far above its recent average (at sensitivity 1)
BEAT_AVG_S = 0.5        # how long "recent" is, so a sustained bassline doesn't count
BEAT_HOLDOFF_S = 0.13   # minimum time between two beats
BEAT_RELEASE_S = 0.11   # how fast the flash fades
BASS_GATE = 0.45        # bass below this share of its recent peak stays dark (at sensitivity 1)
SCREEN_DARK = 40.0      # screen colours dimmer than this blend towards the picked colour


def screen_palette(screen, color, n):
    """Screen colours at full brightness, so the music alone decides how bright
    the LEDs are. Dark parts of the screen have no real hue, so they fade
    towards the picked colour instead of flickering."""
    if screen is None:
        return np.tile(color, (n, 1))
    peak = screen.max(1, keepdims=True)
    full = screen * (255.0 / np.maximum(peak, 1e-6))
    w = np.clip(peak / SCREEN_DARK, 0, 1)
    return full * w + color * (1 - w)


class AudioSource:
    def __init__(self):
        self.p = pa.PyAudio()
        dev = self.p.get_default_wasapi_loopback()
        self.name = dev["name"]
        self.channels = dev["maxInputChannels"]
        self._init_analysis(int(dev["defaultSampleRate"]))
        # callback mode: WASAPI loopback delivers nothing while the PC is silent,
        # so a blocking read would hang
        self.stream = self.p.open(format=pa.paFloat32, channels=self.channels, rate=self.rate,
                                  input=True, input_device_index=dev["index"],
                                  frames_per_buffer=self.rate // 100, stream_callback=self._cb)
        log.info("music source: %s, %d Hz", self.name, self.rate)

    def _init_analysis(self, rate):
        self.rate = rate
        self.buf = np.zeros(FFT, np.float32)
        self.lock = threading.Lock()
        self.last_data = 0.0
        self.levels = np.zeros(BANDS)
        self.peaks = np.full(BANDS, PEAK_FLOOR)
        edges = np.geomspace(40, min(12000, rate / 2 - 1), BANDS + 1)
        freqs = np.fft.rfftfreq(FFT, 1 / rate)
        self.masks = [(freqs >= lo) & (freqs < hi) for lo, hi in zip(edges[:-1], edges[1:])]
        self.bass_mask = (freqs >= BASS_HZ[0]) & (freqs < BASS_HZ[1])
        self.window = np.hanning(FFT).astype(np.float32)
        self.blocks = 0        # audio blocks received
        self.blocks_seen = 0   # audio blocks already analysed
        self.spec = np.zeros(len(freqs))
        self.last_block = 0.0
        self.bass_prev = 0.0
        self.bass_avg = 0.0
        self.bass_peak = PEAK_FLOOR
        self.last_beat = 0.0
        self.envelope = 0.0

    def _cb(self, in_data, frame_count, time_info, status):
        mono = np.frombuffer(in_data, np.float32).reshape(-1, self.channels).mean(1)
        with self.lock:
            n = min(len(mono), FFT)
            self.buf = np.roll(self.buf, -n)
            self.buf[-n:] = mono[-n:]
            self.blocks += 1
        self.last_data = time.perf_counter()
        return (None, pa.paContinue)

    def _spectrum(self):
        """(magnitude spectrum, is it new audio?). The engine asks far more often
        than audio arrives, so the FFT only runs for new blocks."""
        if time.perf_counter() - self.last_data > 0.15:  # nothing playing
            self.spec = np.zeros_like(self.spec)
            return self.spec, False
        with self.lock:
            fresh = self.blocks != self.blocks_seen
            self.blocks_seen = self.blocks
            x = self.buf * self.window if fresh else None
        if fresh:
            self.spec = np.abs(np.fft.rfft(x))
        return self.spec, fresh

    def _analyse(self, dt, sensitivity):
        spec, _ = self._spectrum()
        mags = np.array([math.sqrt(float(np.mean(spec[m] ** 2))) if m.any() else 0.0
                         for m in self.masks])
        self.peaks = np.maximum(np.maximum(self.peaks * math.exp(-dt / GAIN_DECAY_S), mags), PEAK_FLOOR)
        lvl = np.clip(mags / self.peaks * sensitivity, 0, 1) ** 1.5
        self.levels = np.maximum(lvl, self.levels * math.exp(-dt / RELEASE_S))
        return self.levels

    def _bass_envelope(self, dt, trigger, sensitivity):
        """0..1 light level driven only by the low end: following the bass
        ("bass") or flashing on each kick ("beat")."""
        spec, fresh = self._spectrum()
        bass = math.sqrt(float(np.mean(spec[self.bass_mask] ** 2)))
        self.bass_peak = max(self.bass_peak * math.exp(-dt / GAIN_DECAY_S), bass, PEAK_FLOOR)
        if trigger == "bass":
            gate = min(BASS_GATE / sensitivity, 0.9)
            level = max(bass / self.bass_peak - gate, 0.0) / (1 - gate)
            self.envelope = max(level ** 1.5, self.envelope * math.exp(-dt / RELEASE_S))
            return self.envelope

        self.envelope *= math.exp(-dt / BEAT_RELEASE_S)
        if fresh:
            now = time.perf_counter()
            is_beat = (bass > PEAK_FLOOR and bass > self.bass_prev
                       and bass > self.bass_avg * (1 + BEAT_RATIO / sensitivity)
                       and now - self.last_beat > BEAT_HOLDOFF_S)
            if is_beat:
                self.last_beat = now
                self.envelope = max(self.envelope, 0.5 + 0.5 * bass / self.bass_peak)  # harder hit, brighter
            self.bass_avg += (bass - self.bass_avg) * (1 - math.exp(-(now - self.last_block) / BEAT_AVG_S))
            self.bass_prev, self.last_block = bass, now
        return self.envelope

    def colors(self, uv, style, trigger, sensitivity, color, t, dt, screen=None):
        """screen: (n, 3) colours at the screen edges, for the "screen" style;
        None falls back to the picked colour."""
        n = len(uv)
        if trigger != "all":
            level = self._bass_envelope(dt, trigger, sensitivity)
            if style == "spectrum":
                return hsv_to_rgb(np.clip(np.abs(uv[:, 0] - 0.5) * 2, 0, 1) * 0.75 + t * 0.02, 1.0, level)
        else:
            lv = self._analyse(dt, sensitivity)
            if style == "spectrum":
                # bass in the middle, treble towards the sides
                d = np.clip(np.abs(uv[:, 0] - 0.5) * 2, 0, 1)
                level = np.interp(d * (BANDS - 1), np.arange(BANDS), lv)
                return hsv_to_rgb(d * 0.75 + t * 0.02, 1.0, level)
            level = float(lv[:3].max())  # pulse on the bass
        if style == "color":
            return np.tile(color * level, (n, 1))
        if style == "screen":
            return screen_palette(screen, color, n) * level
        return np.tile(hsv_to_rgb(t * 0.05, 1.0, level), (n, 1))

    def close(self):
        try:
            self.stream.stop_stream()
            self.stream.close()
        finally:
            self.p.terminate()
