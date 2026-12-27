"""IndoorStation signalling against captured/derived firmware behaviour.
Outgoing packets are recorded (conftest.station_factory), never sent."""

import socket
import struct
import time
import xml.etree.ElementTree as ET

import pytest

from conftest import sip
from metzler.firmware import FirmwareGeneration, FirmwareInfo
from metzler.media.local import LocalMediaBridge
from metzler.media.srtp import SrtpSession, srtp_available
from metzler.sip.sdp import (
    media_addr,
    parse_sdp,
    sdp_answer_firmware,
    sdp_answer_talkback,
)
from metzler.station.core import StationCore
from metzler.station.registration import RegistrarProtocol, registrar_protocol
from test_digest import LINPHONE_CHALLENGE

CALLER = ("127.0.0.1", 5097)
PROXY = ("127.0.0.1", 5099)


def intercom_invite(call_id="extcall1"):
    """the main indoor (10000000000) calling us 'to extension' - shape of the
    real INVITE .38 sent: header-only SDP, private attrs, Subject"""
    p = sip(
        f"INVITE sip:10000000003@127.0.0.1:5060 SIP/2.0\n"
        f"Via: SIP/2.0/UDP 127.0.0.1:5097;branch=z9hG4bKext\n"
        f"From: <sip:10000000000@127.0.0.1>;tag=864837168\n"
        f"To: <sip:10000000003@127.0.0.1:5060>\nCall-ID: {call_id}\nCSeq: 20 INVITE\n"
        f"Contact: <sip:10000000000@127.0.0.1:5097>\n"
        f"Subject: This is a call to extension.\nContent-Type: application/sdp\n\n"
    )
    p.body = sdp_answer_talkback("Q12345678", "127.0.0.1")
    return p


def response(req, code, headers="", body=""):
    p = sip(
        f"SIP/2.0 {code}\nVia: {req.get('Via')}\nFrom: {req.get('From')}\n"
        f"To: {req.get('To')};tag=prov1\nCall-ID: {req.get('Call-ID')}\nCSeq: {req.get('CSeq')}\n"
        f"Contact: <sip:alice@10.9.9.9:41000>\n{headers}\n"
    )
    p.body = body
    return p


def provider_invites(st):
    return [p for p, a in st.sent if p.status_line.startswith("INVITE") and a == PROXY]


# ---------------------------------------------------------------- registration


def test_reg_xml_matches_firmware_field_order(station_factory):
    st = station_factory()
    assert st.reg_xml() == (
        "<regXML>\r\n<regDevSerial>Q12345678</regDevSerial>\r\n"
        "<regDevMacAddr>02:00:00:00:00:01</regDevMacAddr>\r\n"
        "<regDevName>Test-Room</regDevName>\r\n<floorNum>0</floorNum>\r\n</regXML>"
    )


def test_registration_xml_escapes_text(station_factory):
    st = station_factory()
    st.regs[0].name = "Küche & <Flur>"
    root = ET.fromstring(st.reg_xml())
    assert root.findtext("regDevName") == "Küche & <Flur>"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<regXML><version>V2.0.0</version><random>abc</random></regXML>", RegistrarProtocol.XML_KEY),
        ("<regXML><version>V2.0.0</version></regXML>", RegistrarProtocol.UNKNOWN),
        ("<regXML><version>V2.0.0</version><random>abc", RegistrarProtocol.UNKNOWN),
        ("", RegistrarProtocol.UNKNOWN),
    ],
)
def test_registration_protocol_is_not_a_hardware_fingerprint(body, expected):
    assert registrar_protocol(body) == expected


def test_register_records_protocol_from_success(station_factory):
    st = station_factory()
    reg = st.regs[0]
    reply = sip("SIP/2.0 200 OK\n\n<regXML><version>V2.0.0</version><random>abc</random></regXML>")
    st.send = lambda packet, addr: reg.reg_queue.put(reply)
    reg.register_once()
    assert reg.protocol is RegistrarProtocol.XML_KEY
    reply.body = ""
    reg.register_once()
    assert reg.protocol is RegistrarProtocol.UNKNOWN


def test_send_uses_utf8_body_byte_length(station_factory):
    st = station_factory()
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1)
        packet = st.build_register()
        packet.body = "Küche"
        StationCore.send(st, packet, receiver.getsockname())
        data, _ = receiver.recvfrom(65535)
        head, body = data.split(b"\r\n\r\n", 1)
        assert b"Content-Length: 6" in head
        assert body == "Küche".encode()
    finally:
        receiver.close()


def test_register_and_unregister(station_factory):
    st = station_factory()
    p = st.build_register()
    assert p.status_line == "REGISTER sip:127.0.0.1:5098 SIP/2.0"
    assert p.get("From").startswith('"Test-Room"<sip:10000000003@127.0.0.1>')
    assert p.get("To") == "<sip:10000000003@127.0.0.1:5098>"
    assert p.get("Content-Type") == "text/xml" and "<regXML>" in p.body
    assert p.get("User-Agent") == "eXosip/3.6.0"
    off = st.build_register(expires=0)
    assert off.get("Expires") == "0"
    # regXML stays on the unregister: the registrar's delete clause is
    # `serial_no='<s>' or dev_ip='<src>'` - the serial only matches via the body
    assert "<regDevSerial>Q12345678</regDevSerial>" in off.body


def test_in_dialog_response_echoes_vias_and_adds_to_tag(station_factory):
    st = station_factory()
    inv = intercom_invite()
    inv.set("Via", "SIP/2.0/UDP 10.0.0.1;branch=2")
    r = st.in_dialog_response(inv, "180 Ringing", extra_to_tag="abc")
    assert r.get_all("Via") == inv.get_all("Via")
    assert r.get("To").endswith(";tag=abc") and r.get("CSeq") == "20 INVITE"


# ---------------------------------------------------------------- outbound calls


def test_call_out_direct_to_a_peer_bypasses_the_registrar(station_factory):
    """sip_callLongNum netAltRoute path: direct :5060 to the peer IP; .47
    only rang once the offer was header-only + Subject (registrar dropped m=)"""
    st = station_factory()
    st.registered.set()
    st.call_out("10000000001@10.0.0.47")
    p, addr = st.sent[-1]
    assert addr == ("10.0.0.47", 5060)
    assert p.status_line == "INVITE sip:10000000001@10.0.0.47:5060 SIP/2.0"
    assert p.get("Subject") == "This is a call to extension."
    assert parse_sdp(p.body)["media"] == [] and len(p.body) == len(sdp_answer_talkback("Q12345678", "127.0.0.1"))


def test_call_out_via_registrar(station_factory):
    st = station_factory()
    st.registered.set()
    st.call_out("10000000001")
    assert st.sent[-1][1] == ("127.0.0.1", 5098)


def test_firmware_detection_applies_only_to_the_registrar(station_factory, monkeypatch):
    st = station_factory("--local-tone", "440", "--firmware", "auto", "--device-password", "admin-secret")
    monkeypatch.setattr(
        "metzler.station.registration.read_indoor_firmware",
        lambda host, user, password: FirmwareInfo("VDM10-IS-B-POE", "V2.1.54", FirmwareGeneration.V2),
    )
    st.regs[0].detect_firmware()
    st.registered.set()
    st.call_out("10000000000@127.0.0.1")
    attrs = [line for line in st.sent[-1][0].body.splitlines() if line.startswith("a=")]
    assert attrs[3] == "a=isSpecialType:2"
    assert attrs[-1] == "a=version:V2.0.0"
    st.call_out("10000000001@10.0.0.47")
    assert "a=version:" not in st.sent[-1][0].body
    st.call_out("10000000001")
    assert "a=version:" not in st.sent[-1][0].body


def test_firmware_detection_failure_keeps_unknown(station_factory, monkeypatch, caplog):
    st = station_factory("--local-tone", "440", "--device-password", "secret")

    def fail(*args):
        raise OSError("offline")

    monkeypatch.setattr("metzler.station.registration.read_indoor_firmware", fail)
    st.regs[0].detect_firmware()
    assert st.regs[0].firmware is FirmwareGeneration.UNKNOWN
    assert "firmware detection failed" in caplog.text


def test_explicit_firmware_profile_does_not_query_device(station_factory, monkeypatch):
    st = station_factory("--local-tone", "440", "--firmware", "v1", "--device-password", "secret")

    def fail(*args):
        pytest.fail("explicit profile must not query the device")

    monkeypatch.setattr("metzler.station.registration.read_indoor_firmware", fail)
    st.regs[0].detect_firmware()
    assert st.regs[0].firmware is FirmwareGeneration.V1


@pytest.mark.parametrize("configured_password", [None, "rtsp-secret"])
@pytest.mark.parametrize(
    ("generation", "target", "media_ip", "override", "enabled", "password"),
    [
        (FirmwareGeneration.V2, "10000000000@127.0.0.1", "127.0.0.1", None, True, "admin-secret"),
        (FirmwareGeneration.V1, "10000000000@127.0.0.1", "127.0.0.1", None, False, None),
        (FirmwareGeneration.UNKNOWN, "10000000000@127.0.0.1", "127.0.0.1", None, False, None),
        (FirmwareGeneration.V2, "10000000001", "127.0.0.1", None, False, None),
        (FirmwareGeneration.V2, "10000000000@127.0.0.1", "10.0.0.9", None, False, None),
        (FirmwareGeneration.V2, "10000000000@127.0.0.1", "127.0.0.1", False, False, None),
        (FirmwareGeneration.V2, "10000000000@127.0.0.1", "10.0.0.9", True, True, None),
    ],
)
def test_v2_rtsp_duplex_only_follows_identified_registrar(
    station_factory, monkeypatch, generation, target, media_ip, override, enabled, password, configured_password
):
    class Media(LocalMediaBridge):
        def __init__(self):
            self.rtsp = None

        def start(self):
            pass

        def enable_rtsp(self, server, peer_ip, password=None):
            self.rtsp = (peer_ip, password)

        def stop(self):
            pass

    st = station_factory("--local-tone", "440", "--device-password", "admin-secret")
    st.o.rtsp_duplex = override
    st.o.rtsp_password = configured_password
    st.regs[0].firmware = generation
    st.registered.set()
    st.call_out(target)
    out = next(iter(st.out_calls.values()))
    media = Media()
    monkeypatch.setattr(st, "_outbound_media", lambda *args: media)
    monkeypatch.setattr(st, "_ack_outbound", lambda *args: None)
    resp = response(out["invite"], "200 OK", body=f"v=0\r\nc=IN IP4 {media_ip}\r\nm=audio 9654 RTP/AVP 0\r\n")
    st.out_answered(out, resp, ("127.0.0.1", 5060))
    assert media.rtsp == ((media_ip, password if configured_password is None else None) if enabled else None)


def test_talkback_response_echoes_only_session_protocol_version(station_factory):
    st = station_factory()
    invite = intercom_invite()
    invite.body += "a=version:V2.0.0\r\n"
    call = type("Call", (), {"invite": invite})()
    answer = st._local_answer_sdp(call, True)
    attrs = [line for line in answer.splitlines() if line.startswith("a=")]
    assert attrs[3] == "a=isSpecialType:2"
    assert attrs[-1] == "a=version:V2.0.0"
    invite.body = intercom_invite().body + "m=audio 1234 RTP/AVP 0\r\na=version:V2.0.0\r\n"
    assert "a=version:" not in st._local_answer_sdp(call, True)


def test_outbound_cancel_echoes_the_invites_branch_and_cseq(station_factory):
    """same RFC 3261 9.1 rule as the provider CANCEL: a fresh Via branch
    gets a 481 from the registrar and the intercom keeps ringing"""
    st = station_factory()
    st.registered.set()
    st.call_out("10000000001")
    inv = st.sent[-1][0]
    st.bye_outbound(inv.get("Call-ID"))
    can = st.sent[-1][0]
    assert can.status_line.startswith("CANCEL")
    assert can.get("Via") == inv.get("Via")
    assert can.get("CSeq") == "1 CANCEL"


# ---------------------------------------------------------------- incoming -> provider


def test_intercom_call_is_bridged_to_the_provider(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    assert [p.status_line for p, a in st.sent if a == CALLER] == ["SIP/2.0 100 Trying", "SIP/2.0 180 Ringing"]
    inv = provider_invites(st)[0]
    assert inv.status_line == "INVITE sip:alice@sip.linphone.org SIP/2.0"
    assert inv.get("CSeq") == "1 INVITE"
    sdp = parse_sdp(inv.body)
    assert sdp["media"][0]["formats"][0] == "0"  # PCMU
    if srtp_available():
        assert "RTP/SAVP" in inv.body and "a=crypto:1 AES_CM_128_HMAC_SHA1_80" in inv.body


def test_door_call_with_media_lines_uses_the_rtp_relay(trunk_station):
    """door stations offer real m= lines (firmware template) -> RtpRelay for
    audio and video, both re-offered on the provider leg"""
    st = trunk_station
    inv = intercom_invite("doorbell1")
    inv.body = sdp_answer_firmware("10000000000", "127.0.0.1", 30000, 30002)
    st.on_invite(inv, CALLER)
    call = st.calls["doorbell1"]
    assert call.kind == "door"
    assert (call.audio.peer_a, call.video.peer_a) == (("127.0.0.1", 30000), ("127.0.0.1", 30002))
    offer = parse_sdp(provider_invites(st)[0].body)
    assert media_addr(offer, "audio")[1] == call.audio.port_b
    assert media_addr(offer, "video")[1] == call.video.port_b


def test_trunk_mode_uses_station_number_and_extension_target(trunk_station):
    st = trunk_station
    assert not st.provider.needs_register()
    st.on_invite(intercom_invite(), CALLER)
    inv = provider_invites(st)[0]
    assert inv.status_line == "INVITE sip:6000@127.0.0.1 SIP/2.0"
    assert "<sip:10000000003@127.0.0.1>" in inv.get("From")


def test_provisional_responses_keep_the_call_alive(linphone_station):
    """regression: 100 Trying / 110 Push sent used to be treated as failure
    -> 486 to the main indoor -> 'call ended' + Hik-Connect 'declined' push"""
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    inv = provider_invites(st)[0]
    for code in ("100 Trying", "110 Push sent", "180 Ringing"):
        st.on_response(response(inv, code), PROXY)
    assert not any(p.status_line.startswith("SIP/2.0 486") for p, _ in st.sent)
    assert "extcall1" in st.calls


def test_407_is_acked_and_retried_with_proxy_authorization(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    inv1 = provider_invites(st)[0]
    st.on_response(
        response(inv1, "407 Proxy Authentication Required", f"Proxy-Authenticate: {LINPHONE_CHALLENGE}"), PROXY
    )
    ack = st.sent.first("ACK")
    assert ack.get("CSeq") == "1 ACK"
    assert ack.get("Via").split("branch=")[1] == inv1.get("Via").split("branch=")[1]
    inv2 = provider_invites(st)[1]
    assert inv2.get("CSeq") == "2 INVITE" and inv2.get("Call-ID") == inv1.get("Call-ID")
    assert inv2.get("Proxy-Authorization").startswith('Digest username="alice"')
    assert "algorithm=SHA-256" in inv2.get("Proxy-Authorization")
    assert inv2.get("Authorization") is None


def test_cancel_echoes_the_live_invites_branch_and_cseq(linphone_station):
    """a CANCEL only matches the INVITE transaction with the same Via branch
    and CSeq number (RFC 3261 9.1) - a fresh branch/CSeq makes the proxy
    answer 481 and the callee keeps ringing"""
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    st.on_response(
        response(
            provider_invites(st)[0], "407 Proxy Authentication Required", f"Proxy-Authenticate: {LINPHONE_CHALLENGE}"
        ),
        PROXY,
    )
    inv = provider_invites(st)[-1]  # the live (authed) INVITE
    st.provider.cancel(st.calls["extcall1"])
    can = st.sent.first("CANCEL")
    assert can.get("Via") == inv.get("Via")
    assert can.get("CSeq") == inv.get("CSeq").replace("INVITE", "CANCEL")
    assert can.status_line.split()[1] == inv.status_line.split()[1]  # same RURI


def test_401_uses_authorization_header(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    st.on_response(
        response(provider_invites(st)[0], "401 Unauthorized", f"WWW-Authenticate: {LINPHONE_CHALLENGE}"), PROXY
    )
    assert provider_invites(st)[1].get("Authorization")


def test_endless_challenges_give_up_with_busy(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    for _ in range(3):
        st.on_response(
            response(
                provider_invites(st)[-1],
                "407 Proxy Authentication Required",
                f"Proxy-Authenticate: {LINPHONE_CHALLENGE}",
            ),
            PROXY,
        )
    assert any(p.status_line == "SIP/2.0 486 Busy Here" and a == CALLER for p, a in st.sent)
    assert "extcall1" not in st.calls


@pytest.mark.skipif(not srtp_available(), reason="cryptography not installed")
def test_488_to_srtp_retries_once_with_plain_rtp_then_fails(trunk_station):
    st = trunk_station
    st.on_invite(intercom_invite(), CALLER)
    st.on_response(response(provider_invites(st)[0], "488 Not Acceptable Here"), PROXY)
    retry = provider_invites(st)[1]
    assert "RTP/AVP" in retry.body and "crypto" not in retry.body and retry.get("CSeq") == "2 INVITE"
    st.on_response(response(retry, "488 Not Acceptable Here"), PROXY)
    assert len(provider_invites(st)) == 2
    assert any(p.status_line == "SIP/2.0 486 Busy Here" and a == CALLER for p, a in st.sent)


def test_answer_completes_both_legs(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    inv = provider_invites(st)[0]
    peer = SrtpSession() if srtp_available() else None
    body = (
        "v=0\r\no=- 1 1 IN IP4 10.9.9.9\r\ns=-\r\nc=IN IP4 10.9.9.9\r\nt=0 0\r\n"
        f"m=audio 41002 {'RTP/SAVP' if peer else 'RTP/AVP'} 0\r\n"
        + (peer.crypto_attr() if peer else "")
        + "a=rtpmap:0 PCMU/8000\r\n"
    )
    st.on_response(response(inv, "200 OK", "Content-Type: application/sdp", body), PROXY)
    ok = next(p for p, a in st.sent if a == CALLER and p.status_line.startswith("SIP/2.0 200"))
    assert "a=isSpecialType:2" in ok.body and parse_sdp(ok.body)["media"] == []
    ack = st.sent.first("ACK")
    assert ack.status_line == "ACK sip:alice@10.9.9.9:41000 SIP/2.0"  # remote Contact
    call = st.calls["extcall1"]
    assert call.state == "established" and call.media.peer == ("10.9.9.9", 41002)
    if peer:
        assert call.media.srtp.rx is not None


def test_200_ack_uses_the_authed_invites_cseq(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    st.on_response(
        response(
            provider_invites(st)[0],
            "407 Proxy Authentication Required",
            f"Proxy-Authenticate: {LINPHONE_CHALLENGE}",
        ),
        PROXY,
    )
    inv2 = provider_invites(st)[1]
    body = (
        "v=0\r\no=- 1 1 IN IP4 10.9.9.9\r\ns=-\r\nc=IN IP4 10.9.9.9\r\nt=0 0\r\n"
        "m=audio 41002 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n"
    )
    st.on_response(response(inv2, "200 OK", "Content-Type: application/sdp", body), PROXY)
    ack = [p for p, _ in st.sent if p.status_line.startswith("ACK sip:alice@")][-1]
    assert ack.get("CSeq") == "2 ACK"


@pytest.mark.skipif(not srtp_available(), reason="cryptography not installed")
def test_final_answer_rebinds_srtp_keys_after_early_media(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    inv = provider_invites(st)[0]
    early_peer, final_peer = SrtpSession(), SrtpSession()

    def body(peer):
        return (
            "v=0\r\no=- 1 1 IN IP4 10.9.9.9\r\ns=-\r\nc=IN IP4 10.9.9.9\r\nt=0 0\r\n"
            "m=audio 41002 RTP/SAVP 0\r\n" + peer.crypto_attr() + "a=rtpmap:0 PCMU/8000\r\n"
        )

    st.on_response(response(inv, "183 Session Progress", "Content-Type: application/sdp", body(early_peer)), PROXY)
    st.on_response(response(inv, "200 OK", "Content-Type: application/sdp", body(final_peer)), PROXY)
    pkt = struct.pack(">BBHII", 0x80, 0, 7, 160, 0x1234) + b"\x2a" * 160
    call = st.calls["extcall1"]
    assert call.media.srtp.rx.unprotect(final_peer.tx.protect(pkt)) == pkt
    assert call.media.srtp_strict


def test_final_answer_relatches_the_media_peer_after_early_media(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    inv = provider_invites(st)[0]

    def body(port):
        return (
            "v=0\r\no=- 1 1 IN IP4 10.9.9.9\r\ns=-\r\nc=IN IP4 10.9.9.9\r\nt=0 0\r\n"
            f"m=audio {port} RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n"
        )

    st.on_response(response(inv, "183 Session Progress", "Content-Type: application/sdp", body(41002)), PROXY)
    call = st.calls["extcall1"]
    puller = call.media.puller
    assert call.media.peer == ("10.9.9.9", 41002)
    st.on_response(response(inv, "200 OK", "Content-Type: application/sdp", body(42002)), PROXY)
    assert call.media.peer == ("10.9.9.9", 42002)
    assert call.media.puller is puller


def test_caller_hangup_cancels_or_byes_the_provider_leg(linphone_station):
    st = linphone_station
    inv = intercom_invite()
    st.on_invite(inv, CALLER)
    cancel = sip(
        f"CANCEL sip:10000000003@127.0.0.1 SIP/2.0\nVia: {inv.get('Via')}\n"
        f"From: {inv.get('From')}\nTo: {inv.get('To')}\nCall-ID: extcall1\nCSeq: 20 CANCEL\n\n"
    )
    st.on_cancel(cancel, CALLER)
    assert [p.status_line for p, a in st.sent if a == CALLER][-2:] == [
        "SIP/2.0 200 OK",
        "SIP/2.0 487 Request Terminated",
    ]
    assert st.sent.first("CANCEL").get("Call-ID") == provider_invites(st)[0].get("Call-ID")
    assert st.calls == {} and st.provider.calls == {}


def test_provider_bye_ends_the_intercom_leg(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    pcid = provider_invites(st)[0].get("Call-ID")
    st.on_bye(
        sip(
            f"BYE sip:alice@127.0.0.1 SIP/2.0\nVia: SIP/2.0/UDP 127.0.0.1:5099;branch=b\n"
            f"From: <sip:alice@sip.linphone.org>;tag=prov1\nTo: <sip:x@y>;tag=t\n"
            f"Call-ID: {pcid}\nCSeq: 3 BYE\n\n"
        ),
        PROXY,
    )
    bye = next(p for p, a in st.sent if a == CALLER and p.status_line.startswith("BYE"))
    assert bye.status_line == "BYE sip:10000000000@127.0.0.1:5097 SIP/2.0"
    assert bye.get("Call-ID") == "extcall1"
    assert st.calls == {}


# ---------------------------------------------------------------- loop guards


def test_own_fork_gets_only_a_100_trying_even_after_the_call(linphone_station):
    """the proxy forks our INVITE back to our own contact: answering 486 ended
    the call before the pushed phone woke, and pure silence made the proxy
    retransmit for minutes (the branch cannot be CANCELled without a 1xx).
    100 Trying stops the retransmits while the branch stays 'proceeding'"""
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    pcid = provider_invites(st)[0].get("Call-ID")
    st.provider.calls.clear()  # call already over
    n = len(st.sent)
    fork = intercom_invite(call_id=pcid)
    st.on_invite(fork, PROXY)
    assert [p.status_line for p, a in st.sent[n:] if a == PROXY] == ["SIP/2.0 100 Trying"]
    assert not provider_invites(st)[1:]  # the fork must not be bridged anywhere


def test_own_fork_retransmit_gets_the_100_trying_again(linphone_station):
    """the answer is stateless/idempotent: every retransmitted fork INVITE is
    answered anew, so a lost 100 Trying does not restart the proxy's timer"""
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    pcid = provider_invites(st)[0].get("Call-ID")
    fork = intercom_invite(call_id=pcid)
    st.on_invite(fork, PROXY)
    n = len(st.sent)
    st.on_invite(fork, PROXY)
    assert [p.status_line for p, a in st.sent[n:] if a == PROXY] == ["SIP/2.0 100 Trying"]


def test_cancelled_own_fork_is_terminated_with_487(linphone_station):
    """the race winner answered elsewhere -> the proxy CANCELs the forked-back
    branch (possible only thanks to the 100 Trying): the transaction must end
    with a 487 to the INVITE, or the proxy's branch state lingers"""
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    pcid = provider_invites(st)[0].get("Call-ID")
    fork = intercom_invite(call_id=pcid)
    st.on_invite(fork, PROXY)
    n = len(st.sent)
    cancel = sip(
        f"CANCEL sip:10000000003@127.0.0.1 SIP/2.0\nVia: {fork.get('Via')}\n"
        f"From: {fork.get('From')}\nTo: {fork.get('To')}\nCall-ID: {pcid}\n"
        "CSeq: 20 CANCEL\n\n"
    )
    st.on_cancel(cancel, PROXY)
    responses = [p.status_line for p, a in st.sent[n:] if a == PROXY]
    assert responses == ["SIP/2.0 200 OK", "SIP/2.0 487 Request Terminated"]
    # a retransmitted CANCEL re-sends the 487 (the entry expires lazily)
    n = len(st.sent)
    st.on_cancel(cancel, PROXY)
    responses = [p.status_line for p, a in st.sent[n:] if a == PROXY]
    assert responses == ["SIP/2.0 200 OK", "SIP/2.0 487 Request Terminated"]


# ---------------------------------------------------------------- re-INVITEs


def reinvite(inv, cseq=114, body="", to=None):
    """in-dialog re-INVITE from the peer that answered our trunk-leg INVITE:
    same Call-ID, higher CSeq, To = our original From (tag included) - the
    shape linphone sends after a wifi<->LTE network switch"""
    p = sip(
        f"INVITE sip:alice@127.0.0.1:5060 SIP/2.0\n"
        f"Via: SIP/2.0/UDP 127.0.0.1:5099;branch=z9hG4bKreinv{cseq}\n"
        f"From: <sip:alice@sip.linphone.org>;tag=prov1\n"
        f"To: {to or inv.get('From')}\n"
        f"Call-ID: {inv.get('Call-ID')}\nCSeq: {cseq} INVITE\n"
        f"Contact: <sip:alice@10.9.9.9:41000>\nContent-Type: application/sdp\n\n"
    )
    p.body = body
    return p


def av_body(ip, aport, vport=None, peer=None):
    proto = "RTP/SAVP" if peer else "RTP/AVP"
    crypto = peer.crypto_attr() if peer else ""
    body = (
        f"v=0\r\no=- 2 2 IN IP4 {ip}\r\ns=-\r\nc=IN IP4 {ip}\r\nt=0 0\r\n"
        f"m=audio {aport} {proto} 0 101\r\n{crypto}a=rtpmap:0 PCMU/8000\r\n"
    )
    if vport:
        body += f"m=video {vport} {proto} 96\r\n{crypto}a=rtpmap:96 H264/90000\r\na=recvonly\r\n"
    return body


def establish_intercom(st):
    """drive an intercom call to established; returns the live trunk INVITE"""
    st.on_invite(intercom_invite(), CALLER)
    inv = provider_invites(st)[0]
    peer = SrtpSession() if srtp_available() else None
    st.on_response(
        response(inv, "200 OK", "Content-Type: application/sdp", av_body("10.9.9.9", 41002, peer=peer)), PROXY
    )
    return inv


def test_reinvite_is_not_the_fork_and_gets_a_200_with_sdp(linphone_station):
    """the production call drop: ~40s in, linphone re-INVITEd its new network
    position on the SAME provider Call-ID - the fork guard answered only
    100 Trying, the peer waited in vain and BYEd 3s later. The fork copy is
    tagless; the re-INVITE carries the dialog's To tag and must be answered"""
    st = linphone_station
    inv = establish_intercom(st)
    pcid = inv.get("Call-ID")
    n = len(st.sent)
    st.on_invite(reinvite(inv, body=av_body("10.10.10.10", 51002)), PROXY)
    sent = [(p.status_line, a) for p, a in st.sent[n:] if a == PROXY]
    assert sent == [("SIP/2.0 200 OK", PROXY)]
    assert pcid not in st.fork_invites  # never classified as the looped-back fork


def test_reinvite_relatches_the_media_peer(linphone_station):
    """the point of the re-INVITE: RTP must flow to the peer's NEW address"""
    st = linphone_station
    inv = establish_intercom(st)
    call = st.calls["extcall1"]
    assert call.media.peer == ("10.9.9.9", 41002)
    st.on_invite(reinvite(inv, body=av_body("10.10.10.10", 51002)), PROXY)
    assert call.media.peer == ("10.10.10.10", 51002)


def test_reinvite_answer_mirrors_our_media_and_echoes_cseq(linphone_station):
    st = linphone_station
    inv = establish_intercom(st)
    call = st.calls["extcall1"]
    st.on_invite(reinvite(inv, body=av_body("10.10.10.10", 51002)), PROXY)
    ok = [p for p, a in st.sent if a == PROXY and p.status_line == "SIP/2.0 200 OK"][-1]
    assert ok.get("CSeq") == "114 INVITE"
    answer = parse_sdp(ok.body)
    assert media_addr(answer, "audio") == ("127.0.0.1", call.media.rtp_port)
    assert answer["media"][0]["formats"][0] == "0"  # PCMU as originally negotiated


@pytest.mark.skipif(not srtp_available(), reason="cryptography not installed")
def test_reinvite_rekeys_the_srtp_stream(linphone_station):
    """the network-switched offer carries fresh crypto keys: the decrypt state
    must follow or every post-switch packet dies on the auth tag"""
    st = linphone_station
    inv = establish_intercom(st)
    call = st.calls["extcall1"]
    assert call.media.srtp and call.media.srtp.rx is not None
    new_peer = SrtpSession()
    st.on_invite(reinvite(inv, body=av_body("10.10.10.10", 51002, peer=new_peer)), PROXY)
    pkt = struct.pack(">BBHII", 0x80, 0, 7, 160, 0x1234) + b"\x2a" * 160
    assert call.media.srtp.rx.unprotect(new_peer.tx.protect(pkt)) == pkt
    # our answer keeps encrypting with our own key - and says so
    ok = [p for p, a in st.sent if a == PROXY and p.status_line == "SIP/2.0 200 OK"][-1]
    assert "a=crypto:1 AES_CM_128_HMAC_SHA1_80" in ok.body


def test_reinvite_retransmit_reanswers_the_same_200(linphone_station):
    """UDP retransmits of the re-INVITE (our 200 can be lost) are idempotent:
    same media update, fresh 200 every time"""
    st = linphone_station
    inv = establish_intercom(st)
    call = st.calls["extcall1"]
    ri = reinvite(inv, body=av_body("10.10.10.10", 51002))
    st.on_invite(ri, PROXY)
    n = len(st.sent)
    st.on_invite(ri, PROXY)
    assert [p.status_line for p, a in st.sent[n:] if a == PROXY] == ["SIP/2.0 200 OK"]
    assert call.media.peer == ("10.10.10.10", 51002)


def test_reinvite_before_the_answer_gets_a_481(linphone_station):
    """re-INVITEs need a confirmed dialog (RFC 3261 14.1): one arriving while
    the leg still rings is bogus - 481, and the ringing call is untouched"""
    st = linphone_station
    st.on_invite(intercom_invite(), CALLER)
    inv = provider_invites(st)[0]
    n = len(st.sent)
    st.on_invite(reinvite(inv, body=av_body("10.10.10.10", 51002)), PROXY)
    assert [p.status_line for p, a in st.sent[n:] if a == PROXY] == ["SIP/2.0 481 Call/Transaction Does Not Exist"]
    assert "extcall1" in st.calls


def test_reinvite_on_an_unknown_dialog_gets_a_481(linphone_station):
    st = linphone_station
    inv = intercom_invite(call_id="ghost1")
    n = len(st.sent)
    st.on_invite(reinvite(inv, body=av_body("10.10.10.10", 51002)), PROXY)
    assert [p.status_line for p, a in st.sent[n:] if a == PROXY] == ["SIP/2.0 481 Call/Transaction Does Not Exist"]
    assert st.calls == {}


def test_door_side_reinvite_is_answered_with_the_established_sdp(linphone_station):
    """the hikvision firmware never re-INVITEs - but a stray one on the
    intercom leg must not hang either: answer the established media state"""
    st = linphone_station
    establish_intercom(st)
    call = st.calls["extcall1"]
    inv = call.invite
    ri = sip(
        f"INVITE sip:10000000003@127.0.0.1:5060 SIP/2.0\n"
        f"Via: SIP/2.0/UDP 127.0.0.1:5097;branch=z9hG4bKdoorreinv\n"
        f"From: {inv.get('From')}\nTo: {inv.get('To')};tag={call.to_tag}\n"
        f"Call-ID: extcall1\nCSeq: 21 INVITE\nContent-Type: application/sdp\n\n"
    )
    ri.body = av_body("10.8.8.8", 30000)
    n = len(st.sent)
    st.on_invite(ri, CALLER)
    oks = [p for p, a in st.sent[n:] if a == CALLER and p.status_line == "SIP/2.0 200 OK"]
    assert len(oks) == 1 and "a=isSpecialType:2" in oks[0].body  # the talkback answer template


def test_door_call_reinvite_relatches_both_relays(trunk_station):
    """door calls relay raw RTP on two legs: the re-INVITE rebinds both
    provider-side peers, and the answer keeps the video m= line alive"""
    st = trunk_station
    inv0 = intercom_invite("doorbell1")
    inv0.body = sdp_answer_firmware("10000000000", "127.0.0.1", 30000, 30002)
    st.on_invite(inv0, CALLER)
    inv = provider_invites(st)[0]
    st.on_response(
        response(inv, "200 OK", "Content-Type: application/sdp", av_body("10.9.9.9", 41002, vport=41004)), PROXY
    )
    call = st.calls["doorbell1"]
    assert call.audio.peer_b == ("10.9.9.9", 41002) and call.video.peer_b == ("10.9.9.9", 41004)
    st.on_invite(reinvite(inv, body=av_body("10.10.10.10", 51002, vport=51004)), PROXY)
    assert call.audio.peer_b == ("10.10.10.10", 51002)
    assert call.video.peer_b == ("10.10.10.10", 51004)
    ok = [p for p, a in st.sent if a == PROXY and p.status_line == "SIP/2.0 200 OK"][-1]
    answer = parse_sdp(ok.body)
    assert media_addr(answer, "audio") == ("127.0.0.1", call.audio.port_b)
    assert media_addr(answer, "video") == ("127.0.0.1", call.video.port_b)  # not rejected with port 0


def test_inbound_provider_call_is_declined_not_bridged_back(linphone_station):
    st = linphone_station
    st.on_invite(intercom_invite(call_id="from-linphone"), PROXY)
    assert [p.status_line for p, _ in st.sent] == ["SIP/2.0 486 Busy Here"]
    assert not provider_invites(st)


def test_provider_address_match_includes_the_port(trunk_station):
    """a PBX on the same host as an intercom station must not swallow its calls"""
    assert trunk_station.provider.is_provider_addr(PROXY)
    assert not trunk_station.provider.is_provider_addr(("127.0.0.1", 5060))


def test_nat_identity_is_learned_from_the_echoed_via(linphone_station):
    p = linphone_station.provider
    p._learn_public(
        sip("SIP/2.0 401 Unauthorized\nVia: SIP/2.0/UDP 10.0.0.96:5060;rport=57474;branch=z9;received=198.51.100.7\n\n")
    )
    assert (p.sdp_ip(), p.sdp_port()) == ("198.51.100.7", 57474)


# ---------------------------------------------------------------- retransmits


def test_retransmitted_invite_resends_the_last_response(linphone_station):
    """a UDP retransmit of an INVITE in progress must not spawn a second Call:
    the last response sent for that transaction is resent instead"""
    st = linphone_station
    inv = intercom_invite()
    st.on_invite(inv, CALLER)
    n = len(st.sent)
    st.on_invite(inv, CALLER)
    assert len(st.calls) == 1 and len(provider_invites(st)) == 1
    assert [p.status_line for p, a in st.sent[n:] if a == CALLER] == ["SIP/2.0 180 Ringing"]


def test_retransmitted_invite_after_the_call_gets_the_final_response(linphone_station):
    st = linphone_station
    inv = intercom_invite()
    st.on_invite(inv, CALLER)
    cancel = sip(
        f"CANCEL sip:10000000003@127.0.0.1 SIP/2.0\nVia: {inv.get('Via')}\n"
        f"From: {inv.get('From')}\nTo: {inv.get('To')}\nCall-ID: extcall1\n"
        "CSeq: 20 CANCEL\n\n"
    )
    st.on_cancel(cancel, CALLER)
    assert st.calls == {}
    n = len(st.sent)
    st.on_invite(inv, CALLER)
    assert [p.status_line for p, a in st.sent[n:] if a == CALLER] == ["SIP/2.0 487 Request Terminated"]
    assert st.calls == {} and not provider_invites(st)[1:]


def test_own_ids_expire_so_the_loop_guard_cannot_grow_forever(linphone_station):
    p = linphone_station.provider
    p.own_ids["stale"] = time.time() - p.FORK_TTL - 1
    p.own_ids["fresh"] = time.time()
    assert not p.owns("stale") and "stale" not in p.own_ids
    assert p.owns("fresh")


def test_sip_from_sets_the_display_name_not_the_uri(station_factory):
    """providers (linphone.org) 403 a foreign From URI: --sip-from changes
    the display name only; a full 'u@h'/'Name <sip:u@h>' spec is verbatim"""
    st = station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
        "--sip-from",
        "klingel",
    )
    st.on_invite(intercom_invite(), CALLER)
    assert provider_invites(st)[0].get("From").startswith('"klingel" <sip:alice@sip.linphone.org>;tag=')
    st = station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
        "--sip-from",
        "Klingel <sip:klingel@sip.linphone.org>",
    )
    st.on_invite(intercom_invite(), CALLER)
    assert provider_invites(st)[0].get("From").startswith("Klingel <sip:klingel@sip.linphone.org>;tag=")


def test_sip_from_num_gives_each_station_its_own_caller_id(station_factory):
    """--sip-from {num}: the display name carries the calling station's
    intercom number, so the app can tell stations apart"""
    st = station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
        "--sip-from",
        "{num}",
    )
    st.on_invite(intercom_invite(), CALLER)  # From: sip:10000000000@127.0.0.1
    inv = provider_invites(st)[0]
    assert inv.get("From").startswith('"10000000000" <sip:alice@sip.linphone.org>;tag=')
    assert inv.get("Subject") == "10000000000"


def test_sip_names_maps_station_numbers_to_display_names(station_factory):
    """--sip-from {name}: --sip-names gives each station its contact name"""
    st = station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
        "--sip-from",
        "{name}",
        "--sip-names",
        "10000000000=Oben",
    )
    st.on_invite(intercom_invite(), CALLER)
    inv = provider_invites(st)[0]
    assert inv.get("From").startswith('"Oben" <sip:alice@sip.linphone.org>;tag=')
    assert inv.get("Subject") == "Oben"


# ---------------------------------------------------------------- inbound calls


def inbound_invite(call_id="appcall1"):
    """the Linphone app dialing our registered account: real SDP offer"""
    return sip(
        f"INVITE sip:alice@sip.linphone.org SIP/2.0\n"
        f"Via: SIP/2.0/UDP 127.0.0.1:5099;branch=z9app\n"
        f"From: <sip:alice@sip.linphone.org>;tag=app1\n"
        f"To: <sip:alice@sip.linphone.org>\nCall-ID: {call_id}\nCSeq: 1 INVITE\n"
        f"Contact: <sip:alice@10.9.9.9:41000>\nContent-Type: application/sdp\n\n"
        "v=0\r\no=- 1 1 IN IP4 10.9.9.9\r\ns=-\r\nc=IN IP4 10.9.9.9\r\nt=0 0\r\n"
        "m=audio 41002 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n"
        "m=video 41004 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
    )


def inbound_station(station_factory):
    return station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
        "--inbound-target",
        "10000000001",
    )


def test_inbound_provider_call_rings_the_intercom_target(station_factory):
    st = inbound_station(station_factory)
    st.registered.set()
    st.on_invite(inbound_invite(), PROXY)
    assert [p.status_line for p, a in st.sent if a == PROXY] == ["SIP/2.0 100 Trying", "SIP/2.0 180 Ringing"]
    out_inv = st.sent.first("INVITE sip:10000000001")
    assert out_inv and st.calls["appcall1"].out_cid == out_inv.get("Call-ID")
    # intercom 18x -> the app hears ringing
    st.on_response(response(out_inv, "180 Ringing"), ("127.0.0.1", 5098))
    assert [p.status_line for p, a in st.sent if a == PROXY][-1] == "SIP/2.0 180 Ringing"


def test_inbound_call_answered_bridges_both_legs(station_factory):
    st = inbound_station(station_factory)
    st.registered.set()
    st.on_invite(inbound_invite(), PROXY)
    out_inv = st.sent.first("INVITE sip:10000000001")
    st.on_response(response(out_inv, "200 OK"), ("127.0.0.1", 5098))
    ok = next(p for p, a in st.sent if a == PROXY and p.status_line == "SIP/2.0 200 OK")
    sdp = parse_sdp(ok.body)
    assert sdp["media"][0]["port"] > 0  # audio accepted
    assert sdp["media"][1]["port"] == 0  # video rejected
    assert st.calls["appcall1"].state == "established"


def test_app_bye_ends_the_intercom_leg(station_factory):
    st = inbound_station(station_factory)
    st.registered.set()
    st.on_invite(inbound_invite(), PROXY)
    out_inv = st.sent.first("INVITE sip:10000000001")
    st.on_response(response(out_inv, "200 OK"), ("127.0.0.1", 5098))
    st.on_bye(
        sip(
            "BYE sip:alice@127.0.0.1 SIP/2.0\nVia: SIP/2.0/UDP 127.0.0.1:5099;branch=b\n"
            "From: <sip:alice@sip.linphone.org>;tag=app1\nTo: <sip:x@y>;tag=t\n"
            "Call-ID: appcall1\nCSeq: 2 BYE\n\n"
        ),
        PROXY,
    )
    bye = next(p for p, a in st.sent if a == ("127.0.0.1", 5098) and p.status_line.startswith("BYE"))
    assert bye.get("Call-ID") == out_inv.get("Call-ID")
    assert "appcall1" not in st.calls and st.out_calls == {}


def test_intercom_bye_ends_the_app_leg(station_factory):
    st = inbound_station(station_factory)
    st.registered.set()
    st.on_invite(inbound_invite(), PROXY)
    out_inv = st.sent.first("INVITE sip:10000000001")
    st.on_response(response(out_inv, "200 OK"), ("127.0.0.1", 5098))
    st.on_bye(
        sip(
            f"BYE sip:10000000003@127.0.0.1 SIP/2.0\nVia: SIP/2.0/UDP 127.0.0.1:5098;branch=b\n"
            f"From: <sip:10000000001@127.0.0.1>;tag=in1\nTo: <sip:x@y>;tag=t\n"
            f"Call-ID: {out_inv.get('Call-ID')}\nCSeq: 2 BYE\n\n"
        ),
        ("127.0.0.1", 5098),
    )
    bye = next(p for p, a in st.sent if a == PROXY and p.status_line.startswith("BYE"))
    assert bye.get("Call-ID") == "appcall1"
    assert "appcall1" not in st.calls


def test_busy_intercom_486es_the_app(station_factory):
    st = inbound_station(station_factory)
    st.registered.set()
    st.on_invite(inbound_invite(), PROXY)
    st.on_response(response(st.sent.first("INVITE sip:10000000001"), "486 Busy Here"), ("127.0.0.1", 5098))
    assert [p.status_line for p, a in st.sent if a == PROXY][-1] == "SIP/2.0 486 Busy Here"
    assert "appcall1" not in st.calls


# ---------------------------------------------------------------- fritz trunk

FRITZ = ("127.0.0.1", 5077)


def fritz_station(station_factory):
    """provider mode + a Fritz!Box as second (inbound-only) trunk"""
    return station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
        "--inbound-target",
        "10000000001",
        "--fritz",
        "--fritz-host",
        "127.0.0.1",
        "--fritz-port",
        "5077",
        "--fritz-user",
        "620",
        "--fritz-pass",
        "pw",
    )


def test_fritz_registers_as_its_own_account(station_factory):
    st = fritz_station(station_factory)
    p = st.fritz._register_pkt()
    assert p.status_line == "REGISTER sip:fritz.box SIP/2.0"
    assert p.get("From").startswith("<sip:620@fritz.box>")
    assert p.get("Contact").startswith("<sip:620@127.0.0.1:")
    assert st.fritz.label == "fritz" and st.provider.label == "provider"


def test_fritz_reg_response_routes_to_its_own_queue(station_factory):
    """two REGISTER loops share the socket; replies go to their own Call-ID"""
    st = fritz_station(station_factory)
    st.handle_datagram(f"SIP/2.0 200 OK\nCall-ID: {st.fritz.reg_call_id}\n\n".encode(), FRITZ)
    assert st.fritz.reg_queue.get_nowait().status_line.startswith("SIP/2.0 200")
    assert st.provider.reg_queue.empty()


def test_fritz_call_bridges_to_the_intercom_target(station_factory):
    """an INVITE from the fritz addr is an inbound SIP call: 100/180 + the
    intercom target rings; the call remembers its trunk"""
    st = fritz_station(station_factory)
    st.registered.set()
    st.on_invite(inbound_invite(), FRITZ)
    assert [p.status_line for p, a in st.sent if a == FRITZ] == ["SIP/2.0 100 Trying", "SIP/2.0 180 Ringing"]
    assert st.sent.first("INVITE sip:10000000001")
    assert st.calls["appcall1"].trunk is st.fritz
    # ... while a call from the provider addr still uses the provider trunk
    st.on_invite(inbound_invite("appcall2"), PROXY)
    assert st.calls["appcall2"].trunk is st.provider


def test_fritz_leg_answers_with_the_fritz_identity(station_factory):
    """the 200 OK SDP must carry this trunk's address - not the provider's
    learned NAT identity"""
    st = fritz_station(station_factory)
    st.registered.set()
    st.provider.public_ip, st.provider.public_port = "198.51.100.7", 57474
    st.on_invite(inbound_invite(), FRITZ)
    out_inv = st.sent.first("INVITE sip:10000000001")
    st.on_response(response(out_inv, "200 OK"), ("127.0.0.1", 5098))
    ok = next(p for p, a in st.sent if a == FRITZ and p.status_line == "SIP/2.0 200 OK")
    assert "c=IN IP4 127.0.0.1" in ok.body and "198.51.100.7" not in ok.body


# ----------------------------------------------------- door race to the fritzfon

FRITZ_SDP = (
    "v=0\r\no=- 1 1 IN IP4 10.0.0.30\r\ns=-\r\nc=IN IP4 10.0.0.30\r\n"
    "t=0 0\r\nm=audio 40000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n"
)


def fritz_door_station(station_factory):
    """provider + fritz trunk: the fritzfon races every bridged call"""
    return station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
        "--fritz",
        "--fritz-host",
        "127.0.0.1",
        "--fritz-port",
        "5077",
        "--fritz-user",
        "12345678",
        "--fritz-pass",
        "pw",
        "--fritz-call-button",
        "1",
    )


def fritz_invites(st):
    return [p for p, a in st.sent if a == FRITZ and p.status_line.startswith("INVITE")]


def test_door_call_rings_the_fritzfon_in_parallel(station_factory):
    from test_door_video import door_invite

    st = fritz_door_station(station_factory)
    st.on_invite(door_invite(), CALLER)
    call = st.calls["doorcall1"]
    inv = fritz_invites(st)[0]
    assert inv.status_line == "INVITE sip:1@fritz.box SIP/2.0"  # the Klingeltaste
    assert "m=video" not in inv.body and "m=audio" in inv.body
    assert "RTP/AVP" in inv.body  # no SRTP on the fritz leg
    assert call.fritz_leg["cid"] == inv.get("Call-ID") in st.fritz.own_ids
    assert call.trunk is st.provider  # prov_* still = provider leg


def test_fritz_own_door_fork_is_ignored(station_factory):
    """we registered as the fritzfon's account - the box forks our own
    INVITE right back at us; that copy must not reach the inbound bridge -
    it only gets the stateless 100 Trying, nothing else"""
    from test_door_video import door_invite

    st = fritz_door_station(station_factory)
    st.on_invite(door_invite(), CALLER)
    cid = st.calls["doorcall1"].fritz_leg["cid"]
    n = len(st.sent)
    fork = sip(
        f"INVITE sip:12345678@127.0.0.1 SIP/2.0\n"
        f"Via: SIP/2.0/UDP 127.0.0.1:5077;branch=fork\nFrom: <sip:a@b>;tag=1\n"
        f"To: <sip:x@y>\nCall-ID: {cid}\nCSeq: 1 INVITE\n\n"
    )
    st.on_invite(fork, FRITZ)
    sent = [p.status_line for p, a in st.sent[n:] if a == FRITZ]
    assert sent == ["SIP/2.0 100 Trying"] and "doorcall1" in st.calls


def test_fritz_wins_the_door_race(station_factory):
    """fritzfon answers first: provider leg is CANCELLed, the fritz leg is
    promoted into prov_* (ACK/teardown via call.trunk=fritz)"""
    from test_door_video import door_invite

    st = fritz_door_station(station_factory)
    st.on_invite(door_invite(), CALLER)
    call = st.calls["doorcall1"]
    prov_via = provider_invites(st)[-1].get("Via")
    finv = fritz_invites(st)[0]
    st.on_response(response(finv, "200 OK", body=FRITZ_SDP), FRITZ)
    can = next(p for p, a in st.sent if a == PROXY and p.status_line.startswith("CANCEL"))
    assert can.get("Via") == prov_via  # killed the racing leg
    assert next(p for p, a in st.sent if a == FRITZ and p.status_line.startswith("ACK"))
    assert call.trunk is st.fritz and call.state == "established"
    assert call.fritz_leg is None and call.prov_call_id == finv.get("Call-ID")
    assert any(p.status_line == "SIP/2.0 200 OK" and a == CALLER for p, a in st.sent)


def test_provider_wins_the_door_race(station_factory):
    """app answers first: the fritz leg is CANCELLed with its own branch/CSeq"""
    from test_door_video import door_invite, provider_sdp

    st = fritz_door_station(station_factory)
    st.on_invite(door_invite(), CALLER)
    call = st.calls["doorcall1"]
    finv = fritz_invites(st)[0]
    st.on_response(response(provider_invites(st)[0], "200 OK", body=provider_sdp()), PROXY)
    can = next(p for p, a in st.sent if a == FRITZ and p.status_line.startswith("CANCEL"))
    assert can.get("Via") == finv.get("Via")
    assert can.get("CSeq") == finv.get("CSeq").replace("INVITE", "CANCEL")
    assert call.fritz_leg is None and call.trunk is st.provider


def test_fritz_win_after_provider_early_media_rebinds_media_once(station_factory):
    """provider 183 already started media (RTSP puller running); when the
    fritz leg then wins, peers rebind to the fritz box - but start() must
    not spawn a second puller (the old one used to keep pulling the camera
    forever) and the stale provider video peer must die"""
    from test_door_video import door_invite, provider_sdp

    st = fritz_door_station(station_factory)
    st.on_invite(door_invite(), CALLER)
    call = st.calls["doorcall1"]
    st.on_response(response(provider_invites(st)[0], "183 Session Progress", body=provider_sdp()), PROXY)
    assert call.provider_media and call.media.puller
    puller = call.media.puller
    st.on_response(response(fritz_invites(st)[0], "200 OK", body=FRITZ_SDP), FRITZ)
    assert call.trunk is st.fritz and call.state == "established"
    assert call.media.puller is puller  # not replaced/leaked
    assert call.media.peer == ("10.0.0.30", 40000)  # audio rebound to fritz
    assert call.media.video.peer is None  # dead leg's video peer cleared


def test_fritz_leg_bye_ends_the_intercom_call(station_factory):
    """fritzfon won the race and hangs up: its BYE arrives on the fritz
    Call-ID (which lives in fritz.calls, not provider.calls) and must
    tear down the intercom leg too"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    call = st.calls["extcall1"]
    finv = fritz_invites(st)[0]
    st.on_response(response(finv, "200 OK", body=FRITZ_SDP), FRITZ)
    assert call.trunk is st.fritz
    st.on_bye(
        sip(
            f"BYE sip:x@127.0.0.1 SIP/2.0\nVia: SIP/2.0/UDP 127.0.0.1:5077;branch=b\n"
            f"From: <sip:a@b>;tag=1\nTo: <sip:x@y>;tag=t\n"
            f"Call-ID: {finv.get('Call-ID')}\nCSeq: 2 BYE\n\n"
        ),
        FRITZ,
    )
    bye = next(p for p, a in st.sent if a == CALLER and p.status_line.startswith("BYE"))
    assert bye.get("Call-ID") == "extcall1"
    assert "extcall1" not in st.calls


def test_provider_bye_while_the_fritz_leg_races_cancels_it(station_factory):
    """app-side BYE on a still-racing call must CANCEL the fritz leg too -
    otherwise the fritzfon keeps ringing an orphaned INVITE"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    pcid = provider_invites(st)[0].get("Call-ID")
    st.on_bye(
        sip(
            f"BYE sip:x@127.0.0.1 SIP/2.0\nVia: SIP/2.0/UDP 127.0.0.1:5099;branch=b\n"
            f"From: <sip:a@b>;tag=1\nTo: <sip:x@y>;tag=t\n"
            f"Call-ID: {pcid}\nCSeq: 3 BYE\n\n"
        ),
        PROXY,
    )
    assert any(p.status_line.startswith("CANCEL") and a == FRITZ for p, a in st.sent)
    assert "extcall1" not in st.calls


def test_fritz_leg_loss_is_not_fatal_while_the_app_rings(station_factory):
    """a transport-ish leg failure (timeout, error) drops only that leg -
    the remaining racing leg keeps ringing"""
    from test_door_video import door_invite, provider_sdp

    st = fritz_door_station(station_factory)
    st.on_invite(door_invite(), CALLER)
    call = st.calls["doorcall1"]
    st.on_response(response(fritz_invites(st)[0], "408 Request Timeout"), FRITZ)
    assert call.fritz_leg is None and "doorcall1" in st.calls  # app still rings
    assert not any(p.status_line.startswith("SIP/2.0 486") for p, _ in st.sent)
    st.on_response(response(provider_invites(st)[0], "200 OK", body=provider_sdp()), PROXY)
    assert call.state == "established"


def test_linphone_decline_ends_the_whole_race(station_factory):
    """an explicit decline on the app is a user rejection, not a device
    failure: the fritz leg is CANCELLed and the indoor sees the decline"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    st.on_response(response(provider_invites(st)[0], "603 Decline"), PROXY)
    assert any(p.status_line.startswith("CANCEL") and a == FRITZ for p, a in st.sent)
    assert any(p.status_line == "SIP/2.0 603 Decline" and a == CALLER for p, a in st.sent)
    assert "extcall1" not in st.calls


def test_fritz_decline_ends_the_whole_race(station_factory):
    """same on the fritz leg: an explicit decline there cancels the still
    ringing provider leg instead of leaving it orphaned"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    st.on_response(response(fritz_invites(st)[0], "603 Decline"), FRITZ)
    assert any(p.status_line.startswith("CANCEL") and a == PROXY for p, a in st.sent)
    assert any(p.status_line == "SIP/2.0 603 Decline" and a == CALLER for p, a in st.sent)
    assert "extcall1" not in st.calls


def test_dead_leg_final_response_still_gets_acked(station_factory):
    """after a leg is torn down its peer keeps retransmitting the final
    response until it sees the transaction ACK - which we must still send
    (the branch sits in the response's bottom Via)"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    finv = fritz_invites(st)[0]
    st.on_response(response(fritz_invites(st)[0], "603 Decline"), FRITZ)
    st.sent.clear()
    st.on_response(response(finv, "487 Request Terminated"), FRITZ)  # retransmit
    ack = next(p for p, a in st.sent if a == FRITZ and p.status_line.startswith("ACK"))
    assert ack.get("Call-ID") == finv.get("Call-ID")
    assert ack.get("CSeq") == finv.get("CSeq").replace("INVITE", "ACK")
    assert finv.get("Via").split("branch=")[1] in ack.get("Via")


def test_dead_provider_leg_is_not_cancelled_again(station_factory):
    """indoor hangs up after the provider leg already failed: CANCEL goes to
    the still-live fritz leg but NOT to the dead provider transaction (481)"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    st.on_response(response(provider_invites(st)[0], "408 Request Timeout"), PROXY)
    st.sent.clear()
    st.on_bye(
        sip(
            "BYE sip:x@127.0.0.1 SIP/2.0\nVia: SIP/2.0/UDP 127.0.0.1:5097;branch=b\n"
            "From: <sip:a@b>;tag=1\nTo: <sip:x@y>;tag=t\n"
            "Call-ID: extcall1\nCSeq: 21 BYE\n\n"
        ),
        CALLER,
    )
    assert any(p.status_line.startswith("CANCEL") and a == FRITZ for p, a in st.sent)
    assert not any(p.status_line.startswith("CANCEL") and a == PROXY for p, a in st.sent)


def test_outbound_leg_failure_is_acked(station_factory):
    """the registrar retransmits a non-2xx final on our outbound INVITE until
    it sees the transaction ACK - ~30s of 603/487 noise otherwise"""
    st = station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
    )
    st.registered.set()
    st.call_out("10000000000")
    inv = next(p for p, a in st.sent if a == st.server and p.status_line.startswith("INVITE"))
    st.on_response(response(inv, "603 Decline"), st.server)
    ack = next(p for p, a in st.sent if a == st.server and p.status_line.startswith("ACK"))
    assert ack.get("Call-ID") == inv.get("Call-ID") and ack.get("CSeq") == "1 ACK"


def test_stale_call_is_reaped_with_a_408(station_factory):
    """caller crashed/vanished mid-ring (no CANCEL, no final response on any
    leg): the janitor ends the call - 408 clears the registrar's busy flag,
    live legs get CANCELLed, media stops"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    call = st.calls["extcall1"]
    call.created = time.time() - st.RING_TIMEOUT - 1
    st._reap_once(time.time())
    assert "extcall1" not in st.calls
    assert any(p.status_line == "SIP/2.0 408 Request Timeout" and a == CALLER for p, a in st.sent)
    assert any(p.status_line.startswith("CANCEL") and a == PROXY for p, a in st.sent)
    assert any(p.status_line.startswith("CANCEL") and a == FRITZ for p, a in st.sent)


def test_established_and_fresh_calls_survive_the_reaper(station_factory):
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    call = st.calls["extcall1"]
    call.state = "established"
    call.created = time.time() - 9999  # a 3-hour call is legal
    st.on_invite(intercom_invite("extcall2"), CALLER)  # fresh, still ringing
    st._reap_once(time.time())
    assert "extcall1" in st.calls and "extcall2" in st.calls


def test_stale_outbound_call_is_reaped(station_factory):
    st = station_factory(
        "--sip-host",
        "127.0.0.1",
        "--sip-port",
        "5099",
        "--sip-domain",
        "sip.linphone.org",
        "--sip-user",
        "alice",
        "--sip-pass",
        "secret",
    )
    st.registered.set()
    st.call_out("10000000000")
    cid = next(iter(st.out_calls))
    st.out_calls[cid]["ts"] = time.time() - st.RING_TIMEOUT - 1
    st._reap_once(time.time())
    assert not st.out_calls
    assert any(p.status_line.startswith("CANCEL") and a == st.server for p, a in st.sent)


def test_intercom_call_also_rings_the_fritzfon(station_factory):
    """--fritz makes the ONE registered extension behave like a trunk:
    every bridged call races Linphone and the fritzfon - not just door
    calls (no separate intercom contact; the registrar keys devices by
    source IP so a second extension can never coexist anyway)"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    inv = fritz_invites(st)[0]
    assert inv.status_line == "INVITE sip:1@fritz.box SIP/2.0"
    assert "m=video" not in inv.body
    call = st.calls["extcall1"]
    assert call.trunk is st.provider and call.fritz_leg is not None


def _info_pkt(cid, cseq, digit, addr_ip="127.0.0.1", port=5099):
    """SIP INFO dtmf-relay from a trunk peer"""
    p = sip(
        f"INFO sip:x@127.0.0.1 SIP/2.0\n"
        f"Via: SIP/2.0/UDP {addr_ip}:{port};branch=b{cseq}\n"
        f"From: <sip:a@b>;tag=1\nTo: <sip:x@y>;tag=t\n"
        f"Call-ID: {cid}\nCSeq: {cseq} INFO\n"
        f"Content-Type: application/dtmf-relay\n\n"
    )
    p.body = f"Signal={digit}\r\nDuration=160"
    return p


@pytest.fixture
def unlocks(monkeypatch):
    """records ISAPI unlock calls (host, user, password, door) - never a real door"""
    calls = []
    monkeypatch.setattr("metzler.station.core.isapi_open_door", lambda *a, **k: calls.append(a) or True)
    return calls


def _established_door_call(st):
    """established door call with the unlock worker running inline"""
    from test_door_video import door_invite, provider_sdp

    st._spawn = lambda fn, *a: fn(*a)
    st.o.password = "pw"
    st.on_invite(door_invite(), CALLER)
    st.on_response(response(provider_invites(st)[0], "200 OK", body=provider_sdp()), PROXY)
    call = st.calls["doorcall1"]
    assert call.state == "established"
    return call


def _press(st, call, keys):
    for i, k in enumerate(keys):
        st.on_info(_info_pkt(call.prov_call_id, 3 + i, k), PROXY)


def test_dtmf_sequence_unlocks_door_1_via_isapi(station_factory, unlocks):
    """app presses '#1' (SIP INFO dtmf-relay) -> ISAPI open on the door's SDP address"""
    st = fritz_door_station(station_factory)
    call = _established_door_call(st)
    _press(st, call, "#")
    assert unlocks == []
    _press(st, call, "1")
    assert unlocks == [("10.0.0.48", "admin", "pw", 1)]
    assert not any(p.status_line.startswith("INFO") for p, a in st.sent)  # ISAPI only


def test_dtmf_door_2_unlocks_door_2_only(station_factory, unlocks):
    st = fritz_door_station(station_factory)
    call = _established_door_call(st)
    for d in "#2":
        st._dtmf_digit(call, d)
    assert [u[3] for u in unlocks] == [2]


def test_dtmf_other_sequences_do_not_unlock(station_factory, unlocks):
    st = fritz_door_station(station_factory)
    call = _established_door_call(st)
    for d in "5#9#31#":
        st._dtmf_digit(call, d)
    assert unlocks == []


def test_dtmf_duplicate_transports_unlock_once(station_factory, unlocks):
    """Linphone with RFC2833 + SIP INFO both on sends every key twice"""
    st = fritz_door_station(station_factory)
    call = _established_door_call(st)
    for d in "#1#1":
        st._dtmf_digit(call, d)
    assert len(unlocks) == 1


def test_dtmf_unlock_needs_a_password(station_factory, unlocks):
    st = fritz_door_station(station_factory)
    call = _established_door_call(st)
    st.o.password = st.o.door_isapi_pass = ""
    for d in "#1":
        st._dtmf_digit(call, d)
    assert unlocks == []


def test_isapi_open_door_does_http_digest_put():
    """isapi_open_door against the digest-protected fake outdoor station"""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    from simulate_call import ISAPI_PASS, ISAPI_USER, FakeOutdoorStation

    from metzler.station.door_unlock import isapi_open_door

    srv = FakeOutdoorStation()
    try:
        assert isapi_open_door("127.0.0.1", ISAPI_USER, ISAPI_PASS, 2, port=srv.port)
        assert not isapi_open_door("127.0.0.1", ISAPI_USER, ISAPI_PASS, 2, port=1)  # nothing listens
    finally:
        srv.shutdown()
    [(door, body, good)] = srv.unlocks
    assert door == 2 and good and "<cmd>open</cmd>" in body


def test_rfc4733_digit_reaches_unlock(station_factory, unlocks):
    """telephone-event on the media socket feeds the same sequence detector -
    the end-bit packet fires once, retransmits are deduped. The PT comes from
    the answer's rtpmap (may differ from our offered 101)."""
    import struct as st_

    st = fritz_door_station(station_factory)
    call = _established_door_call(st)
    media = call.media
    media.dtmf_pt = 96  # answer remapped it

    def ev(digit, end=True, pt=96):
        code = "0123456789*#".index(digit)
        hdr = st_.pack(">BBHII", 0x80, pt, 1, 0, 0x1234)
        return hdr + bytes([code, (0x80 if end else 0) | 10, 0, 200])  # E bit = 0x80

    assert media._pcmu_payload(ev("#", pt=101)) is None  # wrong PT: ignored
    assert call.dtmf == ""
    assert media._pcmu_payload(ev("#", end=False)) is None  # mid-event: not yet a digit
    assert call.dtmf == ""
    assert media._pcmu_payload(ev("#")) is None  # tapped, not audio
    assert call.dtmf == "#"
    media._pcmu_payload(ev("#"))
    media._pcmu_payload(ev("#"))  # end retransmits
    assert call.dtmf == "#"  # deduped to one
    media._pcmu_payload(ev("1"))
    assert [u[3] for u in unlocks] == [1]


def test_pre_key_plain_rtp_accepted_until_first_srtp_packet():
    """Linphone streams ~400ms of early media before its SRTP engine arms;
    those packets fail unprotect - accept them as plain until the first
    authenticated packet, then strict SRTP only (no audio gap, no log spam)"""
    import struct as st_
    from types import SimpleNamespace

    from metzler.media.intercom import SipIntercomMedia

    media = SipIntercomMedia.__new__(SipIntercomMedia)
    media.srtp = SimpleNamespace(
        rx=SimpleNamespace(unprotect=lambda p: p[:-4] if p.endswith(b"TAG!") else None)
    )  # SRTP keeps the RTP header and appends an auth tag
    media.dtmf_pt = media.on_dtmf = None
    media._dropped = media._plain = 0
    media._srtp_ok = False
    media.srtp_strict = False

    rtp = lambda: st_.pack(">BBHII", 0x80, 0, 1, 0, 0x1234) + b"\x2a" * 160
    assert media._pcmu_payload(rtp()) == b"\x2a" * 160  # pre-key plain: accepted
    assert media._pcmu_payload(rtp() + b"TAG!") == b"\x2a" * 160  # auth ok
    assert media._srtp_ok and media._plain == 1
    assert media._pcmu_payload(rtp()) is None  # post-auth plain: dropped


def test_failed_srtp_is_not_forwarded_as_plain_audio():
    import struct as st_
    from types import SimpleNamespace

    from metzler.media.intercom import SipIntercomMedia

    media = SipIntercomMedia.__new__(SipIntercomMedia)
    media.srtp = SimpleNamespace(rx=SimpleNamespace(unprotect=lambda p: None))
    media.dtmf_pt = media.on_dtmf = None
    media._dropped = media._plain = 0
    media._srtp_ok = False
    media.srtp_strict = False

    rtp = st_.pack(">BBHII", 0x80, 0, 1, 0, 0x1234) + b"\x2a" * 160
    assert media._pcmu_payload(rtp) == b"\x2a" * 160
    assert media._pcmu_payload(rtp + b"\0" * 10) is None
    media.srtp_strict = True
    assert media._pcmu_payload(rtp) is None


def test_dtmf_ignored_before_established(station_factory, unlocks):
    """digits while still ringing must not unlock"""
    st = fritz_door_station(station_factory)
    from test_door_video import door_invite

    st._spawn = lambda fn, *a: fn(*a)
    st.on_invite(door_invite(), CALLER)
    call = st.calls["doorcall1"]
    _press(st, call, "#1")
    assert unlocks == []


def test_fritz_wins_an_intercom_call(station_factory):
    """fritzfon answers an extension call first: the provider leg is
    cancelled and the promoted fritz leg takes ACK/teardown"""
    st = fritz_door_station(station_factory)
    st.on_invite(intercom_invite(), CALLER)
    call = st.calls["extcall1"]
    prov_via = provider_invites(st)[-1].get("Via")
    finv = fritz_invites(st)[0]
    st.on_response(response(finv, "200 OK", body=FRITZ_SDP), FRITZ)
    can = next(p for p, a in st.sent if a == PROXY and p.status_line.startswith("CANCEL"))
    assert can.get("Via") == prov_via
    assert call.trunk is st.fritz and call.state == "established"
    assert call.fritz_leg is None and call.prov_call_id == finv.get("Call-ID")
    assert call.media.peer == ("10.0.0.30", 40000)  # fritz audio peer


def test_fritz_register_cseq_strictly_increases(station_factory):
    """RFC 3261: every REGISTER within the Call-ID gets a fresh CSeq - reusing
    the last successful one on refresh rounds is what made the box answer 500."""
    st = fritz_station(station_factory)
    assert st.fritz._register_pkt().get("CSeq") == "1 REGISTER"
    assert st.fritz._register_pkt().get("CSeq") == "2 REGISTER"


def test_fritz_500_while_still_registered_is_benign(station_factory, caplog):
    """Fritz!Box quirk: an unauthenticated re-REGISTER during the still-valid
    Expires window gets a 500 instead of a 401. Not a real rejection - the
    registration is still live and the next round renews normally."""
    import logging
    import threading

    st = fritz_station(station_factory)
    st.fritz.registered.set()
    resp = sip("SIP/2.0 500 Internal Server Error\n\n")
    threading.Timer(0.05, lambda: st.fritz.reg_queue.put(resp)).start()
    with caplog.at_level(logging.WARNING, "indoor"):
        st.fritz._register_once()
    assert st.fritz.registered.is_set()
    assert not any("rejected" in r.getMessage() for r in caplog.records)
    regs = [p for p, a in st.sent if a == FRITZ and p.status_line.startswith("REGISTER")]
    assert len(regs) == 1  # no retry storm inside the round


def test_fritz_500_without_registration_warns(station_factory, caplog):
    import logging
    import threading

    st = fritz_station(station_factory)
    resp = sip("SIP/2.0 500 Internal Server Error\n\n")
    threading.Timer(0.05, lambda: st.fritz.reg_queue.put(resp)).start()
    with caplog.at_level(logging.WARNING, "indoor"):
        st.fritz._register_once()
    assert not st.fritz.registered.is_set()
    assert any("rejected" in r.getMessage() for r in caplog.records)


def test_fritz_digest_round_gets_fresh_cseqs(station_factory):
    """a normal renew round (unauthed -> 401 -> digest -> 200) also uses
    strictly increasing CSeq numbers now"""
    import threading

    st = fritz_station(station_factory)
    threading.Timer(
        0.05,
        lambda: st.fritz.reg_queue.put(sip(f"SIP/2.0 401 Unauthorized\nWWW-Authenticate: {LINPHONE_CHALLENGE}\n\n")),
    ).start()
    threading.Timer(0.1, lambda: st.fritz.reg_queue.put(sip("SIP/2.0 200 OK\n\n"))).start()
    st.fritz._register_once()
    assert st.fritz.registered.is_set()
    regs = [p for p, a in st.sent if a == FRITZ and p.status_line.startswith("REGISTER")]
    assert [p.get("CSeq") for p in regs] == ["1 REGISTER", "2 REGISTER"]
    assert regs[1].get("Authorization")
