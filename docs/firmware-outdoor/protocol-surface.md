# Outdoor protocol surface (V2.2.56)

Everything the outdoor station speaks, mapped to the functions that
handle it. Complements [architecture-outdoor.md](architecture-outdoor.md)
(module map) and the indoor-side [../protocol.md](../protocol.md).

## Inbound listeners

| Channel | Transport | Handler entry | Evidence |
|---|---|---|---|
| HTTP/HTTPS REST | TCP 80/443 | `appwebTask` → `start_appweb` | `0x003965cc`, web cfg fields `http_port`/`https_port`/`host` |
| ONVIF SOAP | HTTP POST `/onvif/…` | `onvif_entry` → `ixml_onvif_process` → `onvif_service_handle` | `0x0025d644`, `0x0025d1f8`, `0x0025ce0c` |
| WS-Discovery | UDP 3702 multicast | `onvif_wsdiscovery_init` → probe-match builders | `0x0029e664`, `make_xml_probematch` |
| visNet push | TCP 8102 | `visNetServer` (`taskVisNetServ` accept loop) | `0x000b005c`; matches the indoor side's documented push port |
| RTSP | TCP 554 | `CRtspServer`/`CRtspSession` | `0x0041de3c`–`0x0041f514` |
| SADP discovery | UDP probe | `sadp_rsa_encrypt`, `isdiscovery_activate_dev` | `0x0025af24`+ (onvif pass) |
| EZVIZ cloud | outbound TLS/mqtt | `Ezviz2.0_*` kernel/alarm modules | `decompiled/Ezviz2.0_*` |
| SIP | UDP 5060 client | `ysipc_*` over YATE engine | `ysipc_send_std_call_req`, `yate_sip_client_init` `0x00709524` |

## ISAPI — video-intercom endpoints

Confirmed strings: `PUT /ISAPI/VideoIntercom/deviceCommunication`
(`0x006a2454`), `/ISAPI/VideoIntercom/SystemSwitchCfg`
(`0x0069e44c`), `/ISAPI/Material`, plus the phone-number/room-number
management family recovered by name: `isapi_videointercom_phone_number_
records_get`, `isapi_check_exist_room_no`, `checkMaxNumOfRoom`,
`gen_room_num_to_long_num`/`gen_long_num_to_room_num`,
`checkNotSameRoomNo`/`checkNotExistRoomNo` — the outdoor side owns the
room-numbering master data the indoor units register against.

Notable auth/flow facts (`isapi_*` passes):

- `isapi_parse_digest_params` (`0x002c96e4`) — full HTTP-digest `k=v`
  parser (realm/nonce/opaque/cnonce/qop/auth-param, quoted-strings,
  backslash escapes).
- `isapi_check_permission` (`0x002a64d0`) — called as
  `(req, 0x800000|0x8000)` right after the method/scope log; returns
  `0x40000002`/“ISAPI_ERR_LOW_PRIORITY” on failure, but is a **stub
  returning OK** in this build — **unverified** whether production
  enforces it.
- Session table: 32 slots, ~121 s idle expiry
  (`ISAPI_isapi_entry.c.c:268–358`).
- RTSP-over-HTTP tunnel: GET/POST pair with cookie-matched socket and
  base64 body decode (`ISAPI_stream_isapi_stream.c.c:2451–2498`).

## ONVIF specifics (server side)

- Device mgmt: `xml_get_device_capa` (`0x00279d2c`,
  `tds:GetCapabilitiesResponse`, XAddr table + category bitmask);
  `xml_network_interface` (`0x0027b82c`, full IPv4/IPv6 link config).
- Upgrade: `xml_mtom_upgrade` (`0x00284a24`, MTOM firmware upload).
- Zeroconf fallback: on probe/claim failure the firmware runs an
  IPv4 link-local `169.254.x` ARP claim/conflict loop
  (`zeroconf_claim_addr`, `send_arp_packet`, `gen_linklocal_addr`
  `0x0029f114+`).
- Events: pull-point subscription nodes (`0x00291024`), topic/boolean
  filter evaluator via shunting-yard stacks (`parseTopicExpression`,
  `match_topic_expression`, `eval_notify_filter`).
- Search/replay: `trc/tse/trp` XML response builders, refcounted
  search-session table, 0x6c-entry result ring, replay URIs
  `rtsp://…/Streaming/Tracks`.

## visNet (indoor pairing channel)

Accept loop `visNetServer` (`0x000b005c`); per-request crypto helpers
`visNet_gen_nonce`/`visNet_make_xor_key`/`visNet_calc_signature`/
`visNet_xor_buf` — XOR-scrambled JSON-ish requests parsed by
`visNet_parse_request`/`visNet_parse_uri_query`. Command dispatch goes
to the `netClient*`/`dvrNetParam` table (`verifyNetClientOperationV6`
gate `req`→op bitmask; `netClientKeepAlive` `0x0005c8f4` answers
`userKeepAlive`). This is the reverse direction of the indoor-side
visNet client documented in `../firmware-v2/doorbell-pairing.md` —
**the wire format should be identical**; the outdoor binary confirms the
server half (nonce → XOR key → signature) exists and is reachable on the
push port.

## SIP — YATE client dialect

The outdoor unit is the SIP *client* (calls the indoor station /
registrar): `ysipc_send_std_call_req` and `ysipc_send_heart_beat`
(`0x0020adb8`, XML body `assemble_heart_beat_xml_info` →
`voipSentMsgInfo`). Registration lines are stored in a `std::map` keyed
`pri_server_line`/`std_server_line` (`sipc_reg_manager.cpp`,
`get_reg_line_map_instance` `0x0020d180`). Call-parameter factories in
`talkback_protocol_talkback_sip` build protocol field variants 1/3/5/6
(`sip_call_req_param_init`, `call_req_param_init_ezviz_q`,
`semi_call_req_param_init`) choosing `ysipc_send_call_request` vs
`voipSendStdCallReq` — i.e. the private-vs-standard call-setup fork also
exists on the outdoor side. Whether the *dialect* matches the indoor
SIP2.0 fields (`../protocol.md`) is **unverified** — the outbound
message bodies were not diffed field-by-field.

## RS-485 sub-device protocol

`rs485_dev_*` (`talkback_control.cpp` `0x00229e10+`) serialises
`SemiCmdSend2RS485` frames posted via mqueue (`FUN_002486b0`); the
`talkback_rules` singleton (`0x98`-byte object) tracks 0x50-byte call
sessions and notifies listeners — this is the door-panel/sub-station
bus, not a network protocol.

## What is *not* in this binary

No eXosip, no sipsvrLib C++ tree (indoor V2 only), no `regXML` indoor
registration client — the outdoor unit registers *rooms to itself*
rather than registering *to* a station. The indoor-facing counterpart
endpoints (`/ISAPI/VideoIntercom/…` PUT/GET pairs) are the integration
points a controller would talk to.
