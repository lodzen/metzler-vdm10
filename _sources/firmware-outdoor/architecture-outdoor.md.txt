# Outdoor architecture — `hicore` (V2.2.56)

Module map of the outdoor door-station firmware, reconstructed from
`OUTDOOR_2.2.56/decompiled/` (524 module files grouped by embedded
`__FILE__` source paths; 8,925 additional functions assigned by
linker-contiguity inference — see `coverage.json`).

## Process layout

- **`/home/app/hicore`** (8.8 MB) — the single userspace process doing
  almost everything: web/REST surface, SIP client, ONVIF server, media
  pipeline, door/reader HAL, EZVIZ cloud. Decrypted `start.sh` unpacks
  `visdoor.tar.lzma` and launches it.
- **`sipServer`** (208 KB, `fw3_extracted/rootfs/sipServer`) — standalone
  YATE registrar/proxy shipped in the rootfs. Imported as program
  `/sipServer` in `ghidra_proj_outdoor`. **Unverified:** whether production
  builds launch it or run SIP in-process; the binary exists either way.

## SIP stack — YATE 5.5.0, not eXosip

The indoor units link eXosip; the outdoor binary embeds **YATE**
(`/home/app/lib/yate`, `yate_sip_client_init` string at `0x00709524`).
SIP client glue lives in `netConn_sip_ysipc_ysipClientInterface.cpp.c`:
`ysipc_send_heart_beat` (`0x0020adb8`), `ysipc_send_std_call_req`,
`ysipc_get_device_id`, feeding `voipSentMsgInfo`/`voipSendStdCallReq`.
Registration state is kept in a C++ `std::map` keyed by line id
(`sipc_reg_manager.cpp`, `get_reg_line_map_instance`/`reg_line_map_find`
at `0x0020d180–0x0020d408`; agent pass `sip`).

## REST surface — ISAPI / PSIA / HIKCGI / goahead

Three overlapping HTTP stacks in one binary:

- **ISAPI**: `ISAPI_*` modules (~114 files). Session table of 32 entries
  with ~121 s expiry in `ISAPI_isapi_entry.c.c` (`0x268–0x358` per
  `isapi_b` pass); digest parser `isapi_parse_digest_params`
  (`0x002c96e4`); permission gate `isapi_check_permission` (`0x002a64d0`
  — stubbed OK in this build). Video-intercom endpoints present, e.g.
  `PUT /ISAPI/VideoIntercom/deviceCommunication` (`0x006a2454`),
  `/ISAPI/VideoIntercom/SystemSwitchCfg`.
- **HIKCGI** (`web` bundle): `hikcgi_*` XML handlers for mail/event
  notification, motion-detection regions, user admin, streams —
  `hikcgi_event_notification` dispatcher `0x003f6260`, motion region
  handlers `0x0040d1a4+`.
- **goahead/appweb**: `start_appweb` (`0x003965cc`), `appwebTask` config
  (`http_port`/`https_port`/`host`). MPR/libwebsockets internals are in
  the excluded library bundle.

## ONVIF server

`onvif_entry` (`0x0025d644`) → `ixml_onvif_process` (`0x0025d1f8`) parses
the SOAP Envelope (1.1 vs 1.2 by namespace) → `onvif_service_handle`
(`0x0025ce0c`) dispatches via a 3-field service table after `ws_security`.
Includes WS-Discovery multicast (239.255.255.250/FF02::C,
`onvif_wsdiscovery_init` `0x0029e664`), an IPv4 link-local ARP
claim/conflict loop (`zeroconf_claim_addr`/`send_arp_packet`/
`gen_linklocal_addr` `0x0029f114+`), pull-point event subscriptions on
`/onvifeventMsgQ` (`onvif_event_server` `0x0028f99c`) and a shunting-yard
topic/boolean filter engine (`eval_notify_filter`).

## Media pipeline — Hi3516cv300 MPP

`platform_b` pass recovered the vendor MPP wrapper layer almost
completely via `[Func]`-string PIC-pool decoding: `HI_MPI_VI/VENC/VPSS/
VO/VGS_*` in `mpi_venc.c.c`/`mpi_vb.c.c`, `HI_MPI_AENC/ADEC/AI/AO_*` audio,
`HI_MPI_IVE_*`/`HI_IVS_MD_*` intelligent-video (motion detect) operators,
and the DNVQE/UPVQE voice-quality pipelines (`HI_DNVQE_*`,
`HI_UPVQE_*` — noise suppression for the call audio). RTSP serving is a
C++ `CRtspServer`/`CRtspSession`/`CRtspSessionManager` set
(`0x0041de3c`–`0x00425518`, `web` bundle).

## Door hardware — HAL, RS-485, readers

- `HAL_DAL_extension_module_*` + `hardwareif_hi3516cv300_*`: GPIO pin map
  (`hardwareif_hi3516cv300_gpio_gpio.c.c:142–155`), watchdog memory
  monitor, infrared control, `hwif_setrs485`/`hwif_setrs485Baud` ioctls.
- A complete RS-485 device class in `talkback_control.cpp`
  (`rs485_dev_create/open/close/read/write/flush/drain/set_baud/
  set_direction/apply_config/get_fd`, `0x00229e10–0x0022a414`) using
  `DDM_IOC_MISC_485DIR` — the sub-door/panel expansion bus.
- `semi_digital_main`: session state machine (session status +0x10,
  talkback status +0x14, type +0x18) plus `SemiCmdSend2RS485` message
  posters; `talkback_rules_control` = singleton rules object with a
  vector of 0x50-byte call-session entries and a listener list.

## visNet push channel

`visNetServer` (`0x000b005c`, thread name `taskVisNetServ`) accepts the
indoor unit's connections — the counterpart of the indoor side's visNet
dial-out documented in `../firmware-v2/doorbell-pairing.md`. Helpers:
`visNet_gen_nonce`, `visNet_make_xor_key`, `visNet_calc_signature`,
`visNet_xor_buf`/`_r`, `visNet_parse_request`, `visNet_parse_uri_query`.
Downstream handlers are the `netClient*`/`dvrNetParam` family
(`netconn` pass: `netClientKeepAlive` `0x0005c8f4`,
`netClientVerifyUserID`, `netClientReboot`, …).

## Cloud — EZVIZ

`Ezviz2.0_*` modules (alarm/base/common/control/kernel/preview):
cloud message transport, alarm UUID generation, SDK key persistence,
QR binding — parallel in role to the indoor `ezviz/` tree; see
[`../firmware-v2/hikconnect.md`](../firmware-v2/hikconnect.md) for the
documented counterpart.

## Excluded / unanalysed

The `library` bundle (~4,648 functions: OpenSSL libcrypto/libssl,
Makoweb/mpr, libwebsockets, STL, WPA supplicant core, minizip) was
skipped per project convention; `FUN_*` names remain there by design.
