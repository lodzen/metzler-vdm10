"""Local headset mode for door calls: RTP <-> aplay/arecord (+ optional ffplay video)."""

import collections
import logging
import math
import random
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time

from metzler.media.g711 import alaw_to_pcm, pcm_to_ulaw, ulaw_encode_sample, ulaw_to_pcm
from metzler.media.rtp import bind_rtp
from metzler.media.rtsp_puller import RtspPuller

log = logging.getLogger("indoor")


def _feed(proc, data):
    """write to a player's stdin; a player that went away is not an error"""
    if proc and proc.stdin:
        try:
            proc.stdin.write(data)
        except (BrokenPipeError, OSError, ValueError):
            pass


class LocalMediaBridge(threading.Thread):
    """Door RTP <-> local speaker/mic via aplay/arecord; optional video pipe to ffplay."""

    def __init__(self, o, door_a, door_v, fixed=False):
        """fixed=True: hicore 'talkback' mode - audio RTP on the fixed port (9654) and RTCP on
        port+1, video (PT 96) arrives on the same socket; used when the offer has no m= lines"""
        super().__init__(daemon=True)
        self.o = o
        self.fixed = fixed
        self.audio_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.video_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rtcp_sock = None
        if fixed:
            self.audio_sock.bind((o.local_ip, o.talkback_port))
            try:
                self.rtcp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.rtcp_sock.bind((o.local_ip, o.talkback_port + 1))
            except OSError:
                self.rtcp_sock = None
            bind_rtp(self.video_sock)
        else:
            bind_rtp(self.audio_sock)
            bind_rtp(self.video_sock)
        self.audio_port = self.audio_sock.getsockname()[1]
        self.video_port = self.video_sock.getsockname()[1]
        self.pt_seen = set()
        self.door_a = door_a  # (ip, port) from door SDP
        self.door_v = door_v
        self.running = True
        self.aplay = self.arecord = self.ffplay = None
        self.windows_audio = None
        self.rtsp_server = None
        self.rtsp_puller = None
        self.rtsp_mic_frames = collections.deque(maxlen=8)
        self.rtsp_rx = 0
        self.rtsp_tx = 0
        self.rx = {True: 0, False: 0}  # packets received: audio / video
        self.tx = 0  # audio packets sent
        self.seq = random.getrandbits(16)
        self.ts = random.getrandbits(32)
        self.ssrc = random.getrandbits(32)

    def _spawn(self, cmd):
        try:
            return subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if cmd[0] == "aplay" else None,
                stdout=subprocess.PIPE if cmd[0] != "aplay" else None,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError:
            log.warning("%s not found — %s disabled", cmd[0], "playback" if cmd[0] == "aplay" else "capture")
            return None

    def start(self):
        o = self.o
        dev = o.alsa_device
        if sys.platform == "win32" and (o.local_audio or o.local_mic):
            from metzler.media.windows_audio import WindowsAudio

            self.windows_audio = WindowsAudio(o.audio_input, o.audio_output)
            self.windows_audio.start(microphone=o.local_mic, speaker=o.local_audio)
        elif o.local_audio:
            self.aplay = self._spawn(["aplay", "-q", "-D", dev, "-f", "S16_LE", "-r", "8000", "-c", "1"])
        if sys.platform != "win32" and o.local_mic:
            self.arecord = self._spawn(["arecord", "-q", "-D", dev, "-f", "S16_LE", "-r", "8000", "-c", "1"])
        if o.video_player and shutil.which("ffplay"):
            self.ffplay = subprocess.Popen(
                ["ffplay", "-f", "h264", "-fflags", "nobuffer", "-probesize", "32", "-"],
                stdin=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        threading.Thread(target=self.rx_loop, daemon=True).start()
        threading.Thread(target=self.tx_loop, daemon=True).start()
        time.sleep(0.4)
        for name, p in (("aplay (speaker)", self.aplay), ("arecord (microphone)", self.arecord)):
            if p and p.poll() is not None:
                log.warning(
                    "%s exited at once (code %s): %s",
                    name,
                    p.returncode,
                    (p.stderr.read() or b"").decode(errors="replace").strip() or "no error text",
                )

    def rx_loop(self):
        """door -> speaker (+ video -> ffplay)"""
        while self.running:
            socks = [self.audio_sock, self.video_sock] + ([self.rtcp_sock] if self.rtcp_sock else [])
            try:
                r, _, _ = select.select(socks, [], [], 0.5)
            except (OSError, ValueError):
                return
            for s in r:
                try:
                    data, addr = s.recvfrom(65535)
                except OSError:
                    return
                if s is not self.rtcp_sock and len(data) >= 13:
                    self.on_packet(s, data, addr)

    def on_packet(self, sock, data, addr):
        """one RTP packet from the door: classify audio/video, then play it"""
        pt = data[1] & 0x7F
        # fixed (talkback) mode: audio and video share the socket, tell them apart by PT
        is_audio = pt in (0, 2, 8, 9, 98) if self.fixed else sock is self.audio_sock
        self.rx[is_audio] += 1
        if pt not in self.pt_seen:
            self.pt_seen.add(pt)
            log.info(
                "first RTP packet with payload type %d from %s:%d (%d bytes) on the %s socket",
                pt,
                addr[0],
                addr[1],
                len(data),
                "audio" if sock is self.audio_sock else "video",
            )
        if is_audio:
            self._play_audio(pt, data[12:], addr)
        else:
            self._play_video(data[12:], addr)

    def _play_audio(self, pt, payload, addr):
        if self.door_a is None or (self.fixed and self.rx[True] == 1 and addr != self.door_a):
            if self.door_a:
                log.info("RTP peer is %s:%d (not %s:%d), following it", *addr, *self.door_a)
            self.door_a = addr
        decode = {0: ulaw_to_pcm, 8: alaw_to_pcm}.get(pt)
        if decode is None:
            if self.rx[True] == 1:
                log.warning("audio payload type %d is not decoded (only PCMU/PCMA)", pt)
            return
        pcm = decode(payload)
        if self.windows_audio:
            self.windows_audio.write(pcm)
        else:
            _feed(self.aplay, pcm)

    def _play_video(self, payload, addr):
        if self.door_v is None and not self.fixed:
            self.door_v = addr
        _feed(self.ffplay, payload)

    def _mic_frame(self):
        if self.windows_audio and self.o.local_mic:
            pcm = self.windows_audio.read()
            return pcm_to_ulaw(pcm) if pcm else b"\xff" * 160
        if self.arecord and self.arecord.stdout:
            try:
                pcm = self.arecord.stdout.read(320)  # 160 samples = 20 ms
                if pcm:
                    return pcm_to_ulaw(pcm)
            except (OSError, ValueError):
                pass
        if self.o.local_tone:
            f = self.o.local_tone
            return bytes(
                ulaw_encode_sample(int(8000 * math.sin(2 * math.pi * f * (self.ts + n) / 8000))) for n in range(160)
            )
        return b"\xff" * 160  # ulaw silence

    def enable_rtsp(self, server, peer_ip, password=None):
        """Share outbound microphone frames and play the peer's RTSP audio."""
        self.rtsp_server = server
        self.rtsp_server.mic = self._rtsp_mic_frame
        self.rtsp_puller = RtspPuller(self.o, peer_ip, self._play_rtsp_audio, None, password=password)
        self.rtsp_puller.start()

    def _rtsp_mic_frame(self):
        try:
            frame = self.rtsp_mic_frames.popleft()
        except IndexError:
            return b"\xff" * 160
        self.rtsp_tx += 1
        return frame

    def _play_rtsp_audio(self, payload):
        self.rtsp_rx += 1
        pcm = ulaw_to_pcm(payload)
        if self.windows_audio:
            self.windows_audio.write(pcm)
        else:
            _feed(self.aplay, pcm)

    def tx_loop(self):
        """mic/tone -> door"""
        while self.running:
            if not self.door_a:
                time.sleep(0.05)
                continue
            started = time.monotonic()
            payload = self._mic_frame()
            if self.rtsp_server:
                self.rtsp_mic_frames.append(payload)
            hdr = struct.pack(">BBHII", 0x80, 0, self.seq & 0xFFFF, self.ts & 0xFFFFFFFF, self.ssrc)
            try:
                self.audio_sock.sendto(hdr + payload, self.door_a)
                self.tx += 1
                if self.tx == 1:
                    log.info("first RTP audio packet sent to %s:%d", *self.door_a)
            except OSError:
                pass
            self.seq += 1
            self.ts += 160
            time.sleep(max(0, 0.02 - (time.monotonic() - started)))

    def stop(self):
        self.running = False
        if self.rtsp_puller:
            self.rtsp_puller.stop()
        if self.rtsp_server and self.rtsp_server.mic == self._rtsp_mic_frame:
            self.rtsp_server.mic = None
        if self.windows_audio:
            self.windows_audio.stop()
        log.info(
            "media stopped: RTP rx audio=%d video=%d, tx audio=%d (peer %s); RTSP rx audio=%d, tx frames=%d",
            self.rx[True],
            self.rx[False],
            self.tx,
            self.door_a,
            self.rtsp_rx,
            self.rtsp_tx,
        )
        for p in (self.aplay, self.arecord, self.ffplay):
            if not p:
                continue
            # aplay/arecord restart blocked pipe I/O after SIGTERM: close the pipes first
            # or they linger and keep the headset busy
            for f in (p.stdin, p.stdout, p.stderr):
                try:
                    f and f.close()
                except (OSError, ValueError):
                    pass
            p.terminate()
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        for s in (self.audio_sock, self.video_sock):
            try:
                s.close()
            except OSError:
                pass
