"""Windows PortAudio input and output for the local headset."""

import logging

log = logging.getLogger("indoor")


def _sounddevice():
    try:
        import sounddevice
    except ImportError as exc:
        raise RuntimeError(
            "Windows audio requires the optional package: pip install 'vdm10-python[windows-audio]'"
        ) from exc
    return sounddevice


def list_devices():
    """Return PortAudio's device listing, including default input and output."""
    return str(_sounddevice().query_devices())


class WindowsAudio:
    """Provide mono signed 16-bit PCM at 8 kHz to the existing media bridges."""

    def __init__(self, input_device=None, output_device=None):
        self.input_device = input_device
        self.output_device = output_device
        self.input = None
        self.output = None

    def start(self, *, microphone, speaker):
        sd = _sounddevice()
        try:
            if speaker:
                self.output = sd.RawOutputStream(
                    samplerate=8000, channels=1, dtype="int16", device=self.output_device, blocksize=160
                )
                self.output.start()
            if microphone:
                self.input = sd.RawInputStream(
                    samplerate=8000, channels=1, dtype="int16", device=self.input_device, blocksize=160
                )
                self.input.start()
        except (sd.PortAudioError, ValueError) as exc:
            self.stop()
            raise OSError(f"Windows audio device failed to start: {exc}") from exc

    def read(self):
        if self.input is None:
            return None
        try:
            data, overflowed = self.input.read(160)
        except _sounddevice().PortAudioError as exc:
            log.error("Windows microphone read failed: %s", exc)
            return None
        if overflowed:
            log.warning("Windows microphone buffer overflow")
        return bytes(data)

    def write(self, pcm):
        if self.output is None:
            return
        try:
            underflowed = self.output.write(pcm)
        except _sounddevice().PortAudioError as exc:
            log.error("Windows speaker write failed: %s", exc)
            return
        if underflowed:
            log.warning("Windows speaker buffer underflow")

    def stop(self):
        for name in ("input", "output"):
            stream = getattr(self, name)
            if stream is not None:
                try:
                    stream.abort()
                    stream.close()
                except _sounddevice().PortAudioError as exc:
                    log.warning("Windows audio %s shutdown failed: %s", name, exc)
                setattr(self, name, None)
