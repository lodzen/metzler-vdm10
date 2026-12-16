"""Incoming intercom/door call -> SIP provider bridge."""

import logging
import re
import threading
import time

from metzler.media.intercom import SipIntercomMedia
from metzler.media.rtp import RtpRelay
from metzler.provider import SipProvider
from metzler.sip.message import userpart
from metzler.sip.sdp import (
    media_addr,
    parse_sdp,
    sdp_answer_firmware,
    sdp_answer_talkback,
    sdp_session_version,
    telephone_event_pt,
)
from metzler.station.call import Call

log = logging.getLogger("indoor")


class ProviderBridgeMixin:
    """Incoming intercom/door call -> SIP provider bridge."""

    def on_invite(self, pkt, addr):
        sdp = parse_sdp(pkt.body)
        log.info(
            "INVITE from %s: From=%s Subject=%r sdp-ip=%s media-lines=%d",
            addr,
            pkt.get("From"),
            pkt.get("Subject"),
            sdp["ip"],
            len(sdp["media"]),
        )
        if "tag=" in (pkt.get("To") or ""):
            # a To tag means the dialog already exists - this is an in-dialog
            # re-INVITE, never a new call (and in particular never the looped-
            # back fork: that one is a copy of our original tagless INVITE)
            return self._reinvite(pkt, addr)
        if self._retransmitted_invite(pkt, addr):
            return
        if self._provider_loop_guard(pkt, addr):
            return
        self._log_incoming(pkt, addr)
        self.send(self.in_dialog_response(pkt, "100 Trying"), addr)

        call = Call(self, pkt, addr)
        self.calls[call.id] = call

        ringing = self.in_dialog_response(pkt, "180 Ringing", extra_to_tag=call.to_tag)
        ringing.set("Allow-Events", "talk, hold")
        self.reply(call, ringing)

        remote_sdp = parse_sdp(pkt.body)
        door_a = next((m for m in remote_sdp["media"] if m["type"] == "audio"), None)
        door_v = next((m for m in remote_sdp["media"] if m["type"] == "video"), None)
        if self._park_call(call, pkt, door_a, door_v, remote_sdp):
            return
        self._attach_bridge_media(call, remote_sdp, door_a, door_v)
        log.info("call classified: %s", "door (video to provider)" if call.door else "intercom (audio only)")
        if self.provider:
            call.trunk = self.provider  # prov_* describes the provider leg until the fritz leg wins
            self.provider.invite(call)
        if self.fritz and self.o.fritz_target:
            self.fritz.invite(call)  # --fritz: the fritzfon races every bridged call

    def _log_incoming(self, pkt, addr):
        """mode banner for an accepted INVITE: headset / ha_mode / provider bridging"""
        if self.local_mode:
            log.info("incoming call (headset mode, auto-answer=%s)", self.o.auto_answer)
        elif getattr(self.o, "ha_mode", False) and not (self.provider or self.fritz):
            log.info("incoming call (ha_mode - parking for explicit HA answer)")
        elif getattr(self.o, "ha_mode", False):
            log.info("incoming call (ha_mode + trunk race - first answer wins)")
        else:
            log.info(
                "incoming call INVITE from %s — bridging via %s:%d to %s", addr, *self.provider.proxy, self.o.sip_target
            )

    def _park_call(self, call, pkt, door_a, door_v, remote_sdp):
        """non-trunk paths: ha_mode parks the call ringing for an explicit
        answer_call/hangup_call (no provider leg, no local answer - note that
        auto_answer="off" alone only gates answer_locally inside local_mode,
        so without this branch the no-provider path would hit provider.invite);
        local_mode hands the call to answer_locally on a thread.
        Returns True when the call was handled and must NOT be bridged."""
        if getattr(self.o, "ha_mode", False):
            call.door = bool(door_a) or self._is_door_call(pkt)
            call.kind = "door" if door_a else "intercom"
            self._fire_event("ring", call)
            if not (self.provider or (self.fritz and self.o.fritz_target)):
                log.info(
                    "call %s parked ringing (ha_mode, %s) - awaiting explicit answer",
                    call.id,
                    "door" if call.door else "intercom",
                )
                return True
            # ha_mode + trunk(s): park for HA *and* ring the provider/fritz
            # legs - whichever side 200-OKs first wins, the loser is CANCELed
            # (provider win -> provider_answered; HA win -> answer_call +
            # _end_provider_leg). Fall through to the bridge path.
            log.info(
                "call %s parked ringing + racing trunk legs (ha_mode, %s)",
                call.id,
                "door" if call.door else "intercom",
            )
            return False
        if self.local_mode:
            threading.Thread(target=self.answer_locally, args=(call, door_a, door_v, remote_sdp), daemon=True).start()
            return True
        return False

    def _provider_loop_guard(self, pkt, addr):
        """True if this INVITE must not be bridged to the provider (handled here)"""
        if not (self.provider or self.fritz):
            return False
        # our own provider call forked back at us (the proxy rings every contact
        # on the account, including ours). Never a final response here: when
        # ours is the only branch up, a 486/603 ends the call before a pushed
        # mobile even wakes. But pure silence is worse - the proxy retransmits
        # the INVITE on a doubling timer for minutes and (per RFC 3261 9.1)
        # cannot CANCEL a branch that never sent a provisional response, so the
        # noise even outlives the call. A stateless 100 Trying stops the
        # retransmits and makes the branch cancellable while keeping it
        # "proceeding"; the transaction is ended with a 487 when the proxy's
        # CANCEL arrives (on_cancel)
        if self.provider and self.provider.owns(pkt.get("Call-ID")):
            self._answer_fork(pkt, addr, "provider")
            return True
        # same for a racing leg to the fritzfon: we registered as its SIP
        # account, so the box forks our own INVITE right back at us
        if self.fritz and self.fritz.owns(pkt.get("Call-ID")):
            self._answer_fork(pkt, addr, "fritz")
            return True
        # an inbound call from either SIP side (someone dialing the provider
        # account, or a fritz phone calling our extension) is bridged to
        # --inbound-target or declined (486 inside) - the trunk object is
        # remembered on the call so its SDP answers use that leg's identity
        for trunk in (self.provider, self.fritz):
            if trunk and trunk.is_provider_addr(addr):
                self.inbound_provider_call(pkt, addr, trunk)
                return True
        return False

    def _answer_fork(self, pkt, addr, kind):
        """100 Trying to our own forked-back INVITE (idempotent - every
        retransmit is answered anew); the INVITE is remembered so a later
        CANCEL can terminate the transaction with a 487. Entries expire with
        the INVITE client-transaction lifetime, like ended_invites"""
        log.debug("our own %s fork (Call-ID %s) - answering 100 Trying only", kind, pkt.get("Call-ID"))
        now = time.time()
        for old in [c for c, (_, _, ts) in self.fork_invites.items() if now - ts > 64]:
            del self.fork_invites[old]
        self.fork_invites[pkt.get("Call-ID")] = (pkt, addr, now)
        self.send(self.in_dialog_response(pkt, "100 Trying"), addr)

    # -- in-dialog re-INVITE ---------------------------------------------------
    # The mobile re-negotiates media this way: after a network switch (wifi
    # <-> LTE) linphone re-offers its new addresses/ports and fresh SRTP keys
    # on the SAME Call-ID it answered. Answering only 100 Trying (or nothing)
    # leaves the peer's transaction open - after a few seconds it must BYE.
    # That is exactly how the production call died ~40s in. The fork guard is
    # not fooled into this path: the fork copy carries no To tag.

    def _reinvite(self, pkt, addr):
        """in-dialog re-INVITE: update the leg's media from the new offer and
        answer 200 OK with our (unchanged) SDP. Idempotent - every retransmit
        re-applies the same update and re-sends the 200."""
        cid = pkt.get("Call-ID")
        trunk = next((t for t in (self.provider, self.fritz) if t and cid in t.calls), None)
        if trunk is not None:  # a leg we originated; the peer re-INVITEs back
            call = trunk.calls[cid]
            established = call.prov_established
        else:
            call = self.calls.get(cid)
            if call is not None and not call.inbound:
                return self._reinvite_door_side(pkt, addr, call)
            trunk = call.trunk if call else None
            established = bool(call and call.media)
        if call is None or trunk is None or not established:
            # re-INVITEs need a confirmed dialog - before the 200/ACK (or after
            # teardown) the correct answer is 481
            log.info("re-INVITE on unconfirmed/unknown dialog %s - 481", cid)
            return self.send(self.in_dialog_response(pkt, "481 Call/Transaction Does Not Exist"), addr)
        offer = parse_sdp(pkt.body)
        prov_a, prov_v, rekeys = self._reinvite_media(call, offer)
        log.info(
            "re-INVITE on %s leg of call %s: audio %s video %s%s - 200 OK",
            trunk.label,
            cid,
            prov_a,
            prov_v,
            f", rekeyed {'+'.join(rekeys)}" if rekeys else "",
        )
        audio, video = self._leg_media(call)
        ok = self.in_dialog_response(pkt, "200 OK", ctype="application/sdp")
        ok.body = trunk.answer_sdp(offer, audio, video=video)
        self.send(ok, addr)

    @staticmethod
    def _leg_media(call):
        """(audio, video) media objects of the call's SIP-facing leg"""
        if call.kind == "intercom":
            return call.media, call.media.video
        return call.audio, call.video

    def _reinvite_media(self, call, offer):
        """rebind the SIP-facing media peers + SRTP rx keys from the re-INVITE
        offer: network-switched RTP must flow to the new address, and the
        re-offered crypto keys replace the decrypt state. Returns the latched
        addresses and the streams whose keys rotated (for the log)."""
        prov_a, prov_v = media_addr(offer, "audio"), media_addr(offer, "video")
        audio, video = self._leg_media(call)
        if call.kind == "intercom":
            if prov_a:
                audio.set_provider(prov_a)
            if video and prov_v:
                video.peer = prov_v
        else:
            if prov_a:
                audio.set_peer(b=prov_a)
            if video and prov_v:
                video.set_peer(b=prov_v)
        rekeys = []
        for kind, media in (("audio", audio), ("video", video)):
            if media is None or media.srtp is None:
                continue
            mline = next((m for m in offer["media"] if m["type"] == kind and m["port"]), None)
            if mline is None:
                continue
            if media.srtp.accept_answer(mline):
                rekeys.append(kind)
            else:
                media.srtp.rx = None  # the re-offer dropped encryption on this stream
        return prov_a, prov_v, rekeys

    def _reinvite_door_side(self, pkt, addr, call):
        """re-INVITE on the intercom/door leg: the hikvision firmware never
        sends one, but answer with the established media state rather than
        dropping the transaction (a hanging INVITE transaction is how calls
        die - on either leg)"""
        log.info("re-INVITE on the intercom leg of call %s - re-answering established SDP", call.id)
        body = (
            sdp_answer_talkback(self.o.serial, self.o.local_ip, opts=self.o)
            if call.kind == "intercom"
            else sdp_answer_firmware(self.o.username, self.o.local_ip, call.audio.port_a, call.video.port_a)
        )
        ok = self.in_dialog_response(pkt, "200 OK", ctype="application/sdp")
        ok.body = body
        self.send(ok, addr)

    def _retransmitted_invite(self, pkt, addr):
        """True if this INVITE is a UDP retransmit of a transaction we already
        serve - resend the last response instead of leaking a second Call
        (and its media threads) on top of the first"""
        call = self.calls.get(pkt.get("Call-ID"))
        if call:
            self.send(call.last_resp or self.in_dialog_response(pkt, "100 Trying"), addr)
            return True
        resp = self.ended_resp(pkt.get("Call-ID"))
        if resp is not None:
            self.send(resp, addr)
            return True
        return False

    def _attach_bridge_media(self, call, remote_sdp, door_a, door_v):
        """door calls relay RTP on both legs; intercom calls pull the caller's
        RTSP PCMU and expose the SIP peer's audio on our :554. An outdoor
        caller (door call over the header-only dialect) additionally gets a
        video leg forwarding the door's pulled H264 to the provider."""
        call.door = bool(door_a) or self._is_door_call(call.invite)
        if door_a:
            call.kind = "door"
            call.audio = RtpRelay()
            call.video = RtpRelay()
            call.audio.start()
            call.video.start()
            call.audio.set_peer(a=(door_a["ip"] or remote_sdp["ip"], door_a["port"]))
            if door_v:
                call.video.set_peer(a=(door_v["ip"] or remote_sdp["ip"], door_v["port"]))
        else:
            call.kind = "intercom"
            call.media = SipIntercomMedia(self.o, self.rtsp, remote_sdp["ip"] or call.addr[0], video=call.door)
            call.media.on_dtmf = lambda d, c=call: self._dtmf_digit(c, d)

    @staticmethod
    def _caller_class(pkt):
        """caller number class, firmware FUN_000f9ce0: '1000000000N' -> 3
        (room/extension); else sscanf('%01d%03d%02d%03d%02d') -> f3!=0 && f4==0
        -> 1 (door/outdoor station). Other classes collapse to 0."""
        num = userpart(pkt.get("From") or "")
        if num.startswith("1000000000"):
            return 3
        if len(num) == 11 and num.isdigit() and int(num[4:6]) != 0 and int(num[6:9]) == 0:
            return 1
        return 0

    @classmethod
    def _is_door_call(cls, pkt):
        """call originated by an outdoor station. Firmware signals, any of:
        caller number class 1; Subject 'call to app' (vs 'call to extension');
        a=doorType:>0 in the header-only offer. A class-3 caller (room/
        extension unit) is NEVER a door - the main indoor stamps doorType:1
        on extension calls too, and those must stay audio-only."""
        cls_ = cls._caller_class(pkt)
        if cls_ == 3:
            return False
        if cls_ == 1:
            return True
        if "call to app" in (pkt.get("Subject") or "").lower():
            return True
        m = re.search(r"a=doorType:(\d+)", pkt.body)
        return bool(m and int(m.group(1)))

    def provider_answered(self, call, resp):
        """provider leg got 200 OK: answer the indoor caller in its own dialect,
        ACK the provider, then connect the media (already running if a 18x
        early-media response primed it)"""
        resp_sdp = parse_sdp(resp.body)
        prov_a = media_addr(resp_sdp, "audio")
        ok = self.in_dialog_response(call.invite, "200 OK", ctype="application/sdp", extra_to_tag=call.to_tag)
        ok.body = self._indoor_answer(call, resp_sdp, prov_a)
        self.reply(call, ok)
        (call.trunk or self.provider).ack(call, resp)  # the winning leg's trunk
        call.prov_established = True
        call.state = "established"
        self._fire_event("answered", call)
        self._bind_srtp(call, resp_sdp, final=True)
        self._connect_media(call, prov_a, media_addr(resp_sdp, "video"))

    def early_media(self, call, resp):
        """a 18x response carrying SDP (183 Session Progress or 180+SDP):
        the callee's media address is known — latch it and start streaming.
        Door video reaches the app while it still rings; the indoor leg keeps
        ringing until the provider's 200 OK."""
        if call.provider_media:
            return
        resp_sdp = parse_sdp(resp.body)
        prov_a, prov_v = media_addr(resp_sdp, "audio"), media_addr(resp_sdp, "video")
        log.info("early media on provider leg (%s): audio %s, video %s", resp.status_line, prov_a, prov_v)
        self._bind_srtp(call, resp_sdp)
        self._connect_media(call, prov_a, prov_v)

    def _bind_srtp(self, call, resp_sdp, final=False):
        if call.kind == "intercom":
            streams = [("audio", call.media)]
            if call.media.video:
                streams.append(("video", call.media.video))
        else:
            streams = [("audio", call.audio), ("video", call.video)]
        modes = {
            kind: SipProvider.bind_srtp(
                media, next((m for m in resp_sdp["media"] if m["type"] == kind and m["port"]), None)
            )
            for kind, media in streams
        }
        log.info("provider media protection: %s", ", ".join(f"{k}={v}" for k, v in modes.items()))
        if call.kind == "intercom":
            if final:
                call.media.srtp_strict = True
            pt = telephone_event_pt(resp_sdp)
            call.media.dtmf_pt = pt
            log.info("provider telephone-event: %s", f"PT {pt}" if pt is not None else "not negotiated")

    def _indoor_answer(self, call, resp_sdp, prov_a):
        """the caller's 200 OK body in its own dialect: header-only with the
        private attrs for intercom calls, firmware-style m= lines for door calls"""
        if call.kind == "intercom":
            return sdp_answer_talkback(
                self.o.serial, self.o.local_ip, opts=self.o, version=sdp_session_version(call.invite.body)
            )
        return sdp_answer_firmware(self.o.username, self.o.local_ip, call.audio.port_a, call.video.port_a)

    def _connect_media(self, call, prov_a, prov_v):
        """latch the provider media peers and start the media threads"""
        first = not call.provider_media
        call.provider_media = True
        if call.kind == "intercom":
            self._connect_intercom_media(call, prov_a, prov_v, first)
        else:
            self._connect_door_media(call, prov_a, prov_v, first)

    def _connect_intercom_media(self, call, prov_a, prov_v, first):
        # SipIntercomMedia feeds provider audio to rtsp.mic; the caller
        # pulls :554 and hears the SIP peer
        if prov_a:
            call.media.set_provider(prov_a)
        if call.media.video:
            call.media.video.peer = prov_v  # None kills the leg (fritz win)
        call.media.start()
        if first:
            log.info(
                "%s media streaming (rtsp :%d, peer audio %s video %s)",
                "door" if call.door else "intercom",
                self.o.rtsp_port,
                prov_a,
                prov_v,
            )

    def _connect_door_media(self, call, prov_a, prov_v, first):
        if prov_a:
            call.audio.set_peer(b=prov_a)
        if prov_v:
            call.video.set_peer(b=prov_v)
        if first:
            log.info(
                "call established: door <-> SIP %s (audio %d<->%s, video %d<->%s)",
                self.o.sip_domain,
                call.audio.port_a,
                call.audio.peer_b,
                call.video.port_a,
                call.video.peer_b,
            )
