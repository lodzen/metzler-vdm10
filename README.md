# vdm10-python

**Python library and indoor-station simulator for Metzler/Hikvision VDM10 SIP intercoms.**

Reverse-engineered implementation of the VDM10 private SIP dialect: registers as
a room station on the intercom's SIP registrar, receives door calls, bridges
them to a SIP provider (Linphone, Fritz!Box, Asterisk/any PBX) and back —
first answer wins, loser legs are cancelled.

## Features

- **Room-station registration** on the indoor unit's registrar (UDP 5065)
- **Door calls** — INVITE from the outdoor station, RTP media relay, DTMF unlock
- **Provider bridging** — SIP trunk to Linphone/Fritz!Box/PBX; inbound app calls
  ring the indoor stations, door calls fork to every registered endpoint
- **Local headset mode** — answer and talk directly on the machine running it
- **Media** — RTP relay, RTSP pull/talkback (PCMU), optional SRTP via `cryptography`
- **No mandatory dependencies** beyond `cryptography` — runs standalone with the
  Python stdlib at module level (`python3 src/metzler/__main__.py`)

## Install

```bash
pip install vdm10-python      # or: uv add vdm10-python
```

Requires Python ≥ 3.13.

## Run

```bash
indoor-station                # entry point, loads ./.env profile
python -m metzler             # equivalent
```

`.env` is the single profile: provider credentials, optional Fritz!Box trunk,
and local-audio toggles. See `docs/` for the full CLI surface. Offline
end-to-end check without hardware: `tools/simulate_call.py`.

### Local audio on Windows

Install the optional backend with `pip install "vdm10-python[windows-audio]"`
(or use `uv run --extra windows-audio indoor-station`). Run
`indoor-station --list-audio` to list PortAudio devices and their indices.
Enable `--local-audio --local-mic` to use the Windows default speaker and
microphone, or select each independently with `--audio-input INDEX` and
`--audio-output INDEX` (environment: `INDOOR_AUDIO_INPUT` and
`INDOOR_AUDIO_OUTPUT`). Device indices can change when devices are connected
or disconnected. Devices must support mono 8 kHz 16-bit PCM.

On Linux, local audio continues to use `aplay`/`arecord` and `--alsa-device`.
For an outbound call whose peer both negotiates RTP and uses symmetric RTSP
audio, `--rtsp-duplex` additionally pulls the peer's RTSP audio and serves the
microphone to its pull. It is enabled automatically only when calling the
identified v2 registrar directly and the answer's media IP matches it;
`--no-rtsp-duplex` disables it. Other calls retain the existing default.
Set `INDOOR_RTSP_PASSWORD` to the peer's admin password when it differs from
the extension's SIP password. Avoid placing passwords on the command line.

## Firmware support

- **VDM10 1.0** — fully supported
- **VDM10 2.x** — registration/call flow documented, support in progress

Set `INDOOR_DEVICE_PASSWORD` to the indoor station's administrator password
(and optionally `INDOOR_DEVICE_USER`, default `admin`) to read its firmware
through the authenticated SDK on TCP 8000 before registering. The SIP
extension password remains `INDOOR_PASSWORD`; do not assume they are equal.
The owner's provisional rule classifies indoor firmware through V2.0.24 as
v1 and later V2 firmware as v2. Other models, missing or malformed versions,
and read failures remain unknown. `INDOOR_FIRMWARE=v1|v2` overrides detection;
the default is `auto`. The profile identifies the registrar, not other
stations in a mixed installation. A direct call to the identified v2
registrar includes the v2 session version and enables RTSP duplex for an
RTP answer; routed calls and unknown peers keep the existing behavior.
For that direct RTSP connection, the SDK administrator password is used
unless `INDOOR_RTSP_PASSWORD` is set. RTSP Basic authentication is not
encrypted. Firmware V2.1.54 detection is live-tested; v1 and V2.2.x SDK
interoperability and generation mapping remain to be confirmed on hardware.

The registration log's `xml-key` value is a SIP response-format observation,
not a hardware generation.

## Documentation

| Path | Contents |
|---|---|
| `docs/protocol.md` | The Hikvision private-SIP dialect (registration, calls, media, teardown) |
| `docs/architecture.md` | Module map of `src/metzler/` |
| `docs/firmware/` | V1.0.x firmware specifics |
| `docs/firmware-v2/` | V2.x firmware specifics |
| `docs/version-comparison/` | V1 ↔ V2 protocol diff |

The reverse-engineering artifacts these docs are derived from live in
[`metzler-vdm-doc`](https://github.com/lodzen/metzler-vdm-doc). A Home Assistant
custom integration built on this library is
[`metzler-vdm10-ha`](https://github.com/lodzen/metzler-vdm10-ha).

## License

GPL-3.0-only — see [LICENSE](LICENSE).
