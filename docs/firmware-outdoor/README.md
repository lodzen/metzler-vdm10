# Firmware internals — `hicore` (OUTDOOR_V2.2.56_build230608)

Topic docs built from the decompiled, renamed pseudocode in
[`OUTDOOR_2.2.56/`](../../OUTDOOR_2.2.56/) — the **outdoor door-station**
counterpart of [`../firmware-v2/`](../firmware-v2/) (indoor V2.2.100,
`VDM10_2.0/`) and [`../firmware/`](../firmware/) (indoor V2.0.24,
`vdm10_1.0/`). The unit is a Hikvision DS-KD-series outdoor station
(Metzler rebrand) — i.e. the *calling* side of the intercom pair, not an
indoor monitor.

Each claim cites the source file, function name and original `0x…` address
so it can be traced back to the binary. Items the decompile couldn't prove
are marked **unverified**.

| Doc | Covers | Main source areas |
|---|---|---|
| [architecture-outdoor.md](architecture-outdoor.md) | Process/module map: `hicore` + standalone `sipServer`, YATE 5.5.0 SIP engine, MPP media pipeline, HAL/RS-485, thread model | `OUTDOOR_2.2.56/decompiled/` bundles `sip`, `platform_*`, `system_*`, `netconn` |
| [protocol-surface.md](protocol-surface.md) | All inbound protocol handlers found in the binary: ONVIF/SOAP + WS-Discovery, ISAPI/PSIA/HIKCGI REST, visNet push channel, `ysipc` SIP client, RTSP server | `decompiled/` bundles `onvif`, `isapi_*`, `web`, `netconn`, `sip` |

## Key facts

- Target binary `fw3_extracted/trees/visdoor/hicore`: 8,782,960 B, SHA-256
  `70affa22610af57507bc69a7c0cfa66143100915388bdc5a5d6b24b4e5b63387`,
  **ARM32 LE** (not ARM v8 like indoor V2.2.100), uClibc, stripped,
  14,975 Ghidra function records, 45,412 defined strings.
- **5,976 functions renamed** (evidence cited inline) plus **1,504**
  decompiler variables; ~6,556 `FUN_*` remain, mostly in the excluded
  library bundle (OpenSSL/Makoweb/libwebsockets/STL) or thin helpers.
- The boot flow unpacks `visdoor.tar.lzma` → `/home/app/hicore`; the
  rootfs also ships a standalone `sipServer` (208 KB registrar) imported
  as second program `sipServer` in the same Ghidra project.
- Product strings name DS-KH6210/6310/8300/8330-C, DS-K2201/2210 and
  DS-KD9613-AF/AFY/AY hardware.

## Isolation

All V2.2.56 outdoor evidence lives under
[`../../OUTDOOR_2.2.56/`](../../OUTDOOR_2.2.56/): `decompiled/` (524
module files), `names/*.tsv` (applied + proposed name maps),
`analysis/` (extraction, naming spec, candidate maps),
`function_index.tsv`, `coverage.json`. The saved Ghidra project is
`../../ghidra_proj_outdoor/hicore_outdoor.gpr` (programs `/hicore` and
`/sipServer`).

The `fw3_extracted/` rootfs is gitignored; re-derive it via the cramfs
carve at `.dav` offset `0x6c` — all payload tarballs are **cleartext
LZMA** (`5d 00 00 80`), only `start.sh` needed the old 3DES key
(`2102034d561311120102034d561011120102034d5612111d`). Full recipe:
`OUTDOOR_2.2.56/analysis/EXTRACTION.md` and `OUTDOOR_2.2.56/README.md`.

Indoor material stays authoritative for the monitor side:
`../../VDM10_2.0/` (V2.2.100) and `../../vdm10_1.0/` (V2.0.24). The
simulator's wire-level protocol docs in [../protocol.md](../protocol.md)
were written against the indoor firmware; protocol differences found in
the outdoor binary are called out in
[protocol-surface.md](protocol-surface.md).
