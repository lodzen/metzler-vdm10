# Extension pairing & provisioning — firmware internals (V2.2.100)

How `hicore` V2.2.100 provisions **indoor extensions** (Nebenstellen) on the
main indoor station: why a v1-style REGISTER is rejected, the credential
row that must exist first, and the three paths that create it — including
the wire format of the extension's self-push over the proprietary SDK
channel. Door-station pairing is covered in
[`doorbell-pairing.md`](doorbell-pairing.md); registration mechanics in
[`intercom-registration.md`](intercom-registration.md).

Sources: `VDM10_2.0/human_readable/net/usr_local_jenkins_workspace_avi_common_package_pipeline_188021_apps_net_sdk_client_sdk_client.c`
(the SDK client, cited as `sdk_client.c` below),
`VDM10_2.0/human_readable/isapi/isapi_system_isapi_system.c`,
`VDM10_2.0/human_readable/isapi/callbacks.c`,
`VDM10_2.0/human_readable/sip/server/credentials.c`,
`VDM10_2.0/human_readable/misc/datamanagement_database_db_api.c`,
`VDM10_2.0/human_readable/vendor/util_common_visutil_c.c`,
`VDM10_2.0/analysis/isapi-dispatch-table-v2.json`.

## 1. Why v1-style registration fails on v2

In authentication mode (SIP2.0) the registrar challenges every REGISTER
with Digest and looks the password up **per From-number**
(`sip_lookup_registration_password` @0x00119bb8,
`sip/server/credentials.c`):

```
username == own number (cfg+0x2d354)  →  station regPassword (cfg+0x35a14)
otherwise                             →  SQL where sip_num='<username>' in
                                         room_extension_net_info → row+0x98
```

No row (or a zero-length password at row+0x98) → the lookup returns 0 and
the REGISTER fails (401 re-challenge / 403). v1 had no such gate — any
regXML REGISTER inserted a dev_reg row. **Provisioning the extension row
is a hard prerequisite for registration**, before any SIP interop question.
(Additionally the strict TinyXML parse requires `regDevSerial` +
`regDevMacAddr`; malformed XML dies silently — see
`intercom-registration.md`.)

## 2. The credential row — `room_extension_net_info`

Table selector 27, row stride **0x1ac**
(`database/table_operations.c`, dedup loop in
`isapi_iot_channel_parse_json` @0x0030f9b8):

| Row offset | Content | Evidence |
|---|---|---|
| +0x04 | channel id (1..5 or 1..16 depending on numbering layout) | `local_30c = *(int*)(row+4)` after re-query; limits compared against 5/0x10 |
| +0x78 | `sip_num` — the extension's regNumber/devLongNum (strncmp len 0x20) | dedup `strncmp(row+0x78, regNumber, 0x20)` |
| +0x98 | **per-number SIP digest password** (`regPassword`) | read in `sip/server/credentials.c:55-59` |
| +0xb8 | extension IPv4 (strncmp len 0x10) | dedup |
| +0x11a | extension IPv6 (strncmp len 0x30) | dedup |

Insert wrapper: `dpi_register_roomextension_information` @0x0004183c
(`misc/datamanagement_database_db_api.c`) — delete-by-key then
`database_insert_room_extension_net_information`.
Free channel allocation: `db_find_free_extension_channel` @0x000415f8.

## 3. Path 1 — GUI pairing wizard (main indoor)

`gui/devicepairing.c` writes rows via
`database_insert_room_extension_net_information` directly; the wizard's
password source is the **main station's own regPassword** (`cfg+0x35a14`).
While the wizard runs, `gui_devicepairing_get_flag()` @0x004fd87c returns
true — and the ISAPI write path (both ADD and MODIFY) then **skips the DB
insert/update**, logging `if_device_pairing_indoorexten!!`
(`isapi_iot_channel_parse_json` tail). The two provisioning paths are
interlocked: active GUI pairing suppresses SDK/ISAPI self-provisioning.

## 4. Path 2 — extension self-push (fast_regist) over the SDK channel

**This path uses the proprietary Hikvision SDK binary protocol on TCP
8000 — not plain HTTP ISAPI.** The extension logs into the manager/main
indoor exactly like VDM config tool / iVMS would, then tunnels a virtual
HTTP request inside AES-128-encrypted command frames.

### 4.1 Trigger chain (extension side)

1. Role-2 REGISTER to the manager `:5065` → 401 → digest retry → **403**
   (no row yet).
2. `cli_reg_resp` @0x00133990 calls `fast_regist_msg_send_q` @0x00126018
   on 403 — re-arms provisioning (`sip/client/registration.c`; see
   `doorbell-pairing.md` §2).
3. `cli_fast_regist_task` @0x00126654 → `vis_add_iot_param_to_door`
   @0x00165178 / `vis_set_iot_param_manager` (`vendor/util_common_visutil_c.c`)
   build a ~0x28c-byte IOT param struct: own network fields, regNumber
   (devLongNum), unit type, serial — and a copy of the extension's own
   regPassword from `cfg+0x35a14`.
4. `sdk_client_set_iot_channel_manager` @0x00451800 (`sdk_client.c`):
   `sdk_dev_record_add` + `sdk_dev_insert_thunk` +
   `sdk_sess_cred_set_thunk(user, pass)` +
   `sdk_login_device_thunk` → `sdk_set_iot_channel_manager` → logout +
   erase. The credentials passed in are the extension's own cfg values
   `cfg+0x88f0` (user) / `cfg+0x8910` (password) — user-table slot 0,
   i.e. the installer admin account (**inferred**:
   `security_sys_passwd_set` hashes `cfg+0x8910` as the system password;
   GUI user records are stride-0xb8 starting at `cfg+0x88f0`). Pairing
   therefore assumes the installer activated all devices with the
   **same admin password**.
5. On success: `sip_client_send_unregister(2)` + re-registration — now
   the row exists and digest passes.

### 4.2 Wire format — netCmd `0x117002` on TCP 8000

`sdkc_SetIOT_channel_manager` @0x00435a2c (`sdk_client.c`):

- `sdk_tcp_connect(target_ip, port)` — port from the device record at
  `+0x34`, hard-coded default **8000** (`sdk_client.c` lines ~13752/17017:
  `*(u16*)(dev+0x34) = 8000`). Same service the
  `research/sdk-client/probe.py` login already implements against the
  outdoor unit.
- `sdkc_MakeXmlHeader` @0x0042f32c builds the standard **0x20-byte SDK
  command header** — identical layout to the volume commands documented
  in `research/sdk-client/README.md`:

  | Off | Field |
  |---|---|
  | +0x00 | total length (BE) — patched in after body build |
  | +0x04 | `0x5a` ('Z'); +0x05 flag (1 → IPv6 header variant, 0x30 body offset) |
  | +0x08 | checksum (`sdkc_MakeSdkCmdCheckSum`) |
  | +0x0c | netCmd, byte-swapped — **`0x117002`** |
  | +0x10 | client IP |
  | +0x14 | session id (from login, session struct `+0x7c`) |
  | +0x18 | client MAC (6 B) |

- The payload is a **virtual HTTP request**: the literal string
  `POST /ISAPI/System/IOT/channels?format=json\r\n` (45 bytes — exactly
  the `0x2d` byte-count in the frame builder) plus a length-framed JSON
  document. Sibling commands use the same tunnel with
  `PUT /ISAPI/System/IOT/channels/%d?format=json` (modify),
  `DELETE /ISAPI/System/IOT/channels/%d?format=json` and
  `POST /ISAPI/System/IOT/channels/status/searchTask?format=json&security=%1d&iv=%s`
  (search — note the `security`/`iv` params of the session-crypto variant);
  all four literals are visible in the raw decompile
  `VDM10_2.0/decompiled/_usr_local_jenkins_workspace_AVI-Common-Package-Pipeline_188021_APPS_net_sdk_client_sdk_client.cpp.c`
  lines 2047/3989/4188.
- Body crypto: `sdkc_sdk_srv_aes128_encrypted_data` @0x00458d08 — the
  whole payload block is padded to 16 and **AES-128-encrypted per block**
  under session key material at `session+0xa0` (key expand
  `sdkc_aes128_encrypt` @0x00458af0 → `sadp_fade8_b4`; per-block
  `sdkc_aes128_decrypt_blocks` @0x00458b58 → `sadp_fade8_e8`; response
  decrypt `sdkc_sdk_Get_Aes128_Decrypted_Data` @0x00459014 →
  `sdkc_sdkAes128Decrypt` @0x00458bd4 / `sadp_crypto_buf_set`). The
  decompiled naming is inverted (encrypt/decrypt swapped) — follow the
  call sites, not the names.
- Plaintext layout inside the encrypted region: 8 bytes copied from the
  XML header (+8), then three dwords `{0x39, 0x2d, flags}` (=
  method-string total len 45+12, method-string len 45, flag) + the
  method string, then `{json_total_len, json_len, 0}` (each payload+0xc)
  + the JSON bytes — all length dwords big-endian.
- Response: 0x10-byte header, length-prefixed AES-encrypted body; JSON
  `{"ChannelInfo": {"channel": N}}` (or top-level `channel` on the modify
  path). `N` is the allocated channel id, kept in cfg for later
  modify/delete.

### 4.3 JSON payload (client → server)

Built with cJSON in `sdkc_SetIOT_channel_manager`:

```json
{
  "IOTChannel": {
    "IOTProtocolType": "HIKVISION",
    "ipAddress": "<extension ipv4>",        // or "ipv6Address"
    "portNo": 5060,
    "userName": "<device web user>",
    "password": "<device web password>",
    "protocol": "<unresolved literal>",
    "deviceChannel": 0,
    "subnetMask": "<mask>",                  // or "bitMask" (v6)
    "DefaultGateway": {"ipAddress": "<gw>"},
    "regNumber": "<11-digit devLongNum>",
    "regPassword": "<extension regPassword>",
    "roomNumber": R, "periodNumber": T,
    "buildingNumber": FFF, "unitNumber": UU,
    "unitType": "indoor",
    "serialNumber": "<serial>"
  }
}
```

Number splitting client-side: layout 0 → `sscanf "%01d%03d%02d%05d"`;
layout 1 → `"%01d%03d%02d%01d%04d"` — i.e. `T FFF UU [I] RRRR(R)`.
The **server** additionally re-validates regNumber with its own
two-component sscanf (`DAT_00310a90`, must yield 2 fields) and through
`System_sendTskMsg`, whose response byte must be **3** (room/extension
class) — door-class numbers are rejected on this endpoint.

## 4.4 Server side — the tunnel is confirmed in the indoor firmware

The SDK service dispatcher `process_client_request` @0x000dc4fc
(`net/sdkService/dvrNet.c`, `vendor/net_sdkservice_dvrnet_c.c`) routes the
whole netCmd **range 0x117000–0x117003** to `sdk_srv_xml_proto_process`
@0x002dce9c (`vendor/xml_sdk_srv_xml_c.c`). There the command selects the
tunneled method + permission check (constants resolved from the binary):

| netCmd | permission | tunnel method |
|---|---|---|
| `0x117000` | `0x800000` (read) | GET |
| `0x117001` | `0x8000` (write) | PUT (modify — client-verified: `sdkc_MakeXmlHeader(…,0x117001)` precedes the `PUT …/channels/%d` literal) |
| **`0x117002`** | `0x8000` (write) | **POST** — exactly what the pairing client uses (client-verified) |
| `0x117003` | `0x8000` (write) | DELETE (client-verified: `sdkc_DeleteIOT_channel` uses 0x117003; matches the live session) |

`sdk_srv_v6_req_dispatch` enforces the permission against the session user
before the URL payload is even parsed — so the login account must carry the
write bit. The URL string inside the payload is then fed into the shared
ISAPI dispatch tree (§5).

**AES is a per-frame choice, not a requirement:**
`config_payload_uses_aes_encryption` @0x000d6f40 returns bit 0 of frame byte
**+0x07** — the server decrypts the payload only when the client sets that
flag. The firmware client always sets it for IOT writes; whether the server
accepts the same POST plaintext (flag clear) is a **live-test question** —
if yes, the AES layer of §4.2 is optional for reimplementations.

**Checksum:** server-side verification `netsdk_cmd_checksum_verify`
@0x002dc254 runs only when the session's `cred+0xcc` is non-zero —
**freshly logged-in sessions skip it** (same skip as the outdoor, different
struct offset). The client-side builder `sdkc_cmd_checksum_calc` (called by
`sdkc_MakeSdkCmdCheckSum` @0x0042f49c, both in `sdk_client.c`) is fully
recovered in the decompile — a Python port replaces the Unicorn emulation
that the outdoor probe needed.

**Login compatibility (probe.py ↔ v2):** the v2 login server
`handle_sdk_client_login` @0x000e271c + `nl_challenge_login` @0x000cf6c8
matches the outdoor probe byte-for-byte: sdkVersion gate `> 0x0300209c`
(same constant, verified in binary), 'Z' magic, MAC at +0x1c..+0x21,
RSA-1024 pubkey DER at abs +0x54 (v4 layout), challenge response 0x90,
user-HMAC at frame+0x24 / password-HMAC at frame+0x44,
`nl_hmac_md5` = HMAC-MD5(key=challenge, msg=username/password), login
result 0x10c with status @+8. **One v2 addition:** when
`config_sdk_password_protection_enabled` (cfg+0x327ea) is on and the client
does not set bit 0 of frame byte +0x17, the login is refused (status 5)
before the challenge — the secure scheme HMACs the stored 0x40-byte digest
hash instead of the plaintext password. Whether it is enabled on production
units is **unverified** — a live failure signature to watch for.

## 5. Path 3 — direct ISAPI write

`/ISAPI/System/IOT/channels` exists in the static ISAPI dispatch tree
(`analysis/isapi-dispatch-table-v2.json`: record 0x00bf787c, handler
**0x00311760** = `handle_isapi_system_iot_channels_request`,
`isapi/callbacks.c`). Method dispatch inside the handler:

| method enum | permission bit | action |
|---|---|---|
| 1 (GET) | `0x800000` (read) | `isapi_iot_channel_list_json` — list existing rows |
| 2 (POST/PUT) | `0x8000` (write) | `isapi_iot_channel_parse_json` — add/modify |

**Whether this tree is reachable over plain HTTP(S) on the indoor station
is unverified** — no embedded httpd was identified in the hicore decompile;
the SDK tunnel (§4) is the proven carrier. If a web server listens on the
unit (probe :80/:443 live), the same handler should serve it — Hikvision
ISAPI trees are transport-shared — but auth may then be HTTP digest or the
SHA256 session login (`handle_isapi_security_session_login_request`
@0x00304a58, see `architecture-v2.md` §2). Marked **unverified** until
live-tested.

### 5.1 Server-side validation chain (add path, param_3 == 0)

`isapi_iot_channel_parse_json` @0x0030f9b8
(`isapi/isapi_system_isapi_system.c`), in order:

1. Root object + `IOTProtocolType` — mandatory, **strlen must be exactly
   9** ("HIKVISION"), charset-checked by `isapi_checkstring_code`.
2. `ipAddress` (inet_pton v4) or `ipv6Address` mandatory and valid.
3. `portNo` mandatory, non-zero (else error `0x60000001`).
4. `subnetMask` valid v4 mask, not `0.0.0.0` (v6: `bitMask` prefix).
5. `userName` ≤ 0x20 chars; empty → default `"admin"`.
6. `password` (web password copy) — length window **8..16** and must pass
   `check_get_passwd_level` (weak passwords rejected).
7. `unitType` optional, but if present must strcmp-equal the indoor
   literal → dev-type byte 3.
8. `regPassword` mandatory, length **8..16**.
9. `regNumber` mandatory; `System_sendTskMsg` numbering validation must
   classify it as type 3 (room/extension).
10. Duplicate scan: `sip_num` (row+0x78) or matching IPv4 (+0xb8) /
    IPv6 (+0x11a) → rejected "dev is already exists!".
11. Table full (5 rows in layout 0, 16 in layout 1) → "device more than 5!".
12. `sscanf(regNumber, <two-component format>)` must yield 2 fields —
    malformed numbers rejected as "invaild unique_num".
13. Sensitive fields (`userName`/`password`/`regPassword`) are accepted
    either plaintext or session-encrypted — detected per request by
    `isapi_is_carry_dec_enc_information`; encrypted ones go through
    `isapi_dec_information` with the session sid.
14. Insert `dpi_register_roomextension_information` — **only when the GUI
    pairing wizard is inactive** (`gui_devicepairing_get_flag() == 0`);
    otherwise skipped with a log line (same gate on the modify path's
    `dpi_update_roomextension_information`).
15. Response JSON `{"ChannelInfo": {"channel": N}}` via
    `isapi_sadp_xml_printf`; `iot_update()` runs afterwards.

## 6. What this means for interop testing

- The per-number password is whatever the provisioning write put into
  `regPassword` — for self-paired real extensions it equals the
  extension's own regPassword. A test rig that writes the row itself can
  **choose** number and password freely (within the validation rules:
  number must classify type-3, password 8–16 chars, strong enough for the
  grade check).
- Reading the table needs only the GET variant (method 1, permission
  `0x800000`) — useful to enumerate existing extensions before picking a
  free channel/number.
- After a successful write, registration is plain SIP digest: the row
  password at +0x98 answers the registrar's 401. Then the visNet fan-out
  and heartbeat machinery behave as documented in
  `doorbell-pairing.md`/`intercom-registration.md`.
- Reproducing path 2 (the firmware-native one) requires implementing the
  SDK login (solved in `research/sdk-client/probe.py` for the outdoor —
  same service on TCP 8000) **plus** the AES-128 encrypted command layer
  of §4.2, which the volume-read probe never needed (read commands ride
  unencrypted frames with a skippable checksum on fresh sessions).

## 7. Open / unverified

- ~~Whether the server accepts the IOT POST plaintext~~ — **live-verified
  2026-11-30: YES** on the test unit (flag byte +0x07 clear, POST succeeded,
  row created). AES layer optional for reimplementations.
- ~~Whether password protection is on in production units~~ — **live-verified
  2026-11-30: OFF** on the test unit (plaintext-HMAC login, status 1).
  Still a per-unit config flag — re-check on each new unit.
- Exact bytes of the framing dwords and the meaning of flag bits in the
  encrypted envelope (offsets inferred from `sdkc_sdk_srv_aes128_encrypted_data`;
  the `0x39`/`0x2d` lengths are consistent but field semantics are
  inferred, not proven).
- Some JSON key strings server-side are double-pointer literals the
  resolver didn't recover (`DAT_00310a20/0x28…0x70`); key names above
  come from the client builder + validation order. Now resolvable: the
  extracted v2 `hicore` is at `fw2_extracted/trees/vistalk/hicore`.
- **Live addition (2026-11-30):** mandatory fields beyond the static read —
  `protocol: "tcp"`, `addressingFormatType: "ipaddress"` (missing → SDK
  status 33 / `MessageParametersLack`), `serialNumber` exactly 9 chars.
  The static mapping of `isapi_checkstring_code(...,9)` needs correction:
  it constrains the serial, not only IOTProtocolType.
- Whether plain HTTP(S) ISAPI is exposed on the indoor at all, and which
  auth it carries (digest vs. SHA256 session login).
- `protocol` field value (unresolved literal `DAT_00a9a350` client-side —
  resolvable from the extracted binary).
- Exact semantics of the local-IP field the server copies into the row
  (`srv_primaryIpText`/`srv_secondaryIpText` result) — likely the
  registrar/interface binding address; **inferred**.
- The `security=%1d&iv=%s` session-crypto URL parameters on the search
  endpoint — when mandatory.
