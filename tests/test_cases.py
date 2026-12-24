import json
import random
import socket
import struct
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from rtpbench import analyze, cases, g711, pcap, rtp, sip, srtp
from rtpbench.agent import BUSY, OPERATOR, Responder, operator
from rtpbench.caller import Session
from rtpbench.cases import FLOOR_PACKETS, Check, Result, Script, Wire, _floor, check_cancel
from rtpbench.clock import CLOCK


@pytest.fixture
def pair() -> Iterator[tuple[socket.socket, socket.socket]]:
    a, b = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2))
    for s in (a, b):
        s.bind(("127.0.0.1", 0))
        s.settimeout(1)
    yield a, b
    a.close()
    b.close()


def got(s: socket.socket) -> sip.Message:
    return sip.parse(s.recvfrom(65535)[0])


def test_dialog_from_both_sides(pair: tuple[socket.socket, socket.socket]) -> None:
    a, b = pair
    uac = sip.Dialog.uac(a, b.getsockname(), "sip:agent@127.0.0.1", "127.0.0.1")
    invite = uac.request("INVITE", b"v=0\r\n")
    uac.send(invite)
    received = got(b)
    assert received.get("cseq") == "1 INVITE"
    uas = sip.Dialog.uas(b, a.getsockname(), received, "127.0.0.1", "t2")
    ok = sip.response(received, 200, "OK", "t2", extra=[("Contact", uas.contact)])
    uac.answered(ok)
    assert not uac.pending
    uac.confirm(ok)
    ack = got(b)
    assert (ack.method, ack.get("cseq"), ack.first.split()[1]) == ("ACK", "1 ACK", uri(uas))
    bye = uas.request("BYE")
    assert bye.get("from") == ok.get("to")
    assert sip.tag(bye.get("from")) == "t2"
    assert bye.get("to") == invite.get("from")
    assert bye.first == f"BYE {uri(uac)} SIP/2.0"


def test_failure_ack_keeps_the_invite_branch(pair: tuple[socket.socket, socket.socket]) -> None:
    a, b = pair
    uac = sip.Dialog.uac(a, b.getsockname(), "sip:agent@127.0.0.1", "127.0.0.1")
    invite = uac.request("INVITE", b"v=0\r\n")
    uac.send(invite)
    busy = sip.response(got(b), 486, "Busy Here", "t2")
    uac.answered(busy)
    uac.ack_failure(invite, busy)
    ack = got(b)
    assert ack.branch == invite.branch
    assert ack.get("cseq") == "1 ACK"
    assert sip.tag(ack.get("to")) == "t2"
    assert not uac.pending


def test_requests_retransmit_until_answered(pair: tuple[socket.socket, socket.socket]) -> None:
    a, b = pair
    uac = sip.Dialog.uac(a, b.getsockname(), "sip:agent@127.0.0.1", "127.0.0.1")
    bye = uac.request("BYE")
    uac.send(bye)
    assert uac.recv(sip.T1 * 1.5) is None  # one retransmission due meanwhile
    assert [got(b).branch for _ in range(2)] == [bye.branch] * 2
    uac.answered(sip.response(bye, 200, "OK"))
    assert not uac.pending


def uri(d: sip.Dialog) -> str:
    return sip.uri_of(d.contact)


def test_answer_without_g711_hangs_up(pair: tuple[socket.socket, socket.socket]) -> None:
    _, b = pair
    seen: list[str] = []

    def uas() -> None:  # answers G.722 only, then takes the BYE
        while True:
            data, addr = b.recvfrom(65535)
            msg = sip.parse(data)
            seen.append(msg.method)
            if msg.method == "INVITE":
                body = b"v=0\r\nc=IN IP4 127.0.0.1\r\nm=audio 4000 RTP/AVP 9\r\n"
                contact = [("Contact", "<sip:agent@127.0.0.1>")]
                b.sendto(sip.response(msg, 200, "OK", "t2", body, contact).render(), addr)
            elif msg.method == "BYE":
                b.sendto(sip.response(msg, 200, "OK").render(), addr)
                return

    s = Session(f"sip:agent@127.0.0.1:{b.getsockname()[1]}", (g711.PCMU,))
    t = threading.Thread(target=uas)
    t.start()
    with pytest.raises(sip.SipError, match=r"no G\.711 format \(payload types 9\)"):
        s.answer(timeout=2)
    t.join()
    assert seen == ["INVITE", "ACK", "BYE"]


def test_verdict() -> None:
    declined = Check("d", False, declined=True)
    assert Result([Check("a", True), Check("b", None)]).verdict == "inconclusive"
    assert Result([Check("a", False), Check("b", None)]).verdict == "fail"
    assert Result([Check("a", True)]).verdict == "pass"
    assert Result([Check("a", True), declined]).verdict == "unsupported"
    assert Result([declined, Check("b", None)]).verdict == "inconclusive"
    assert Result([declined, Check("b", False)]).verdict == "fail"


def msg(first: str, cseq: str) -> sip.Message:
    return sip.Message(first, [("CSeq", cseq)])


@pytest.mark.parametrize(
    ("answered_at", "cancel", "verdict"),
    [
        (5, "200 OK", "inconclusive"),
        (5, "481 X", "inconclusive"),  # the 2xx had ended the INVITE's transaction
        (5, "500 X", "fail"),
        (3000, "200 OK", "fail"),
        (None, "200 OK", "pass"),
        (None, "481 X", "fail"),
    ],
)
def test_cancel_race_is_not_a_failure(answered_at: int | None, cancel: str, verdict: str) -> None:
    final = msg("SIP/2.0 200 OK", "1 INVITE") if answered_at else msg("SIP/2.0 487 X", "1 INVITE")
    msgs = [
        (0, True, msg("CANCEL sip:a SIP/2.0", "1 CANCEL")),
        (answered_at or 2, False, final),
        (10, False, msg(f"SIP/2.0 {cancel}", "1 CANCEL")),
    ]
    w = Wire({}, None, sorted(msgs, key=lambda m: m[0]), [], [])
    assert check_cancel(w).verdict == verdict


def test_sender_pause_keeps_seq_and_clock(pair: tuple[socket.socket, socket.socket]) -> None:
    a, b = pair
    paused = range(3, 7)
    send = rtp.Sender(
        a, b.getsockname(), 8, lambda n, _t: None if n in paused else bytes(160), 0, 65534, 9
    )
    send.start_ns = CLOCK.now()
    send.start()
    got = [rtp.parse(b.recvfrom(2048)[0]) for _ in range(6)]
    send.stop.set()
    send.join()
    assert [(p.seq, p.ts, p.marker) for p in got if p] == [
        (65534, 0, True),
        (65535, 160, False),
        (0, 320, False),
        (1, 7 * 160, True),  # next seq, timestamp kept time, marker after the pause
        (2, 8 * 160, False),
        (3, 9 * 160, False),
    ]


@pytest.mark.parametrize("clock", [True, False])
def test_agent_on_hold_sends_nothing(clock: bool) -> None:
    r = Responder(8, seq0=0, delays=[])
    r.clock = clock
    out = []
    for n in range(10):
        r.sending = not 3 <= n < 7
        out.append(r.source(n, n * rtp.PTIME_NS))
    assert [o is None for o in out] == [False] * 3 + [True] * 4 + [False] * 3
    if clock:  # the sender stamps it n * 160
        assert isinstance(out[7], bytes)
    else:  # timestamps resume where they stopped
        assert out[7] == rtp.Frame(8, r.silence, 3 * rtp.FRAME, True)


def test_rfc4733_digit_frames() -> None:
    m = Script(8, events=101)
    m.press("#")
    out = [m.source(n, 0) for n in range(3, 12)]
    events = [o for o in out if isinstance(o, rtp.Frame)]
    assert [(f.ts, f.marker) for f in events] == [(3 * 160, True)] + [(3 * 160, False)] * 6
    fields = [struct.unpack("!BBH", f.payload) for f in events]
    # event 11, volume 10; duration grows to 100 ms; the end packet three times
    assert fields == [(11, 10, d) for d in (160, 320, 480, 640)] + [(11, 0x8A, 800)] * 3
    assert out[7:] == [m.silence] * 2
    assert not m.busy()


@pytest.mark.parametrize(("clock", "want"), [(True, 0.0), (False, -3000.0)])
def test_clock_drift_across_a_pause_is_past_jitter(clock: bool, want: float) -> None:
    """3 s pause, 20 ms jitter (sd) on every packet: one packet each side is often 40 ms off,
    the transit floor over 25 packets is not."""
    rng = random.Random(1)

    def stream(n0: int, ts0: int) -> list[tuple[int, rtp.Packet]]:
        out = []
        for i in range(FLOOR_PACKETS):
            sent = (n0 + i) * 20_000_000
            ts = (ts0 + i * 160) & 0xFFFFFFFF
            out.append(
                (
                    sent + round(max(0.0, rng.gauss(60, 20)) * 1e6),
                    rtp.Packet(0, i, ts, 1, False, b""),
                )
            )
        return out

    ts0 = 0xFFFFFF00  # wraps across the pause
    before = stream(0, ts0)
    resumed = FLOOR_PACKETS + 150  # 3 s later
    after = stream(resumed, ts0 + (resumed if clock else FLOOR_PACKETS) * 160)
    drift = _floor(before, ts0) - _floor(after, ts0)
    assert abs(drift - want) < 15


def test_hold_resume_seq_by_sequence_not_arrival() -> None:
    """Packets reordered at both edges of the hold: still the next seq, nothing lost."""

    def sip_msg(first: str, branch: str, direction: str = "") -> sip.Message:
        cseq = "1 INVITE"
        body = sip.sdp("10.0.0.2", 4000, [0], direction) if direction else b""
        return sip.Message(first, [("Via", f"SIP/2.0/UDP x;branch={branch}"), ("CSeq", cseq)], body)

    s = 1_000_000_000
    msgs = [
        (0, True, sip_msg("INVITE sip:a SIP/2.0", "b0", "sendrecv")),
        (s, True, sip_msg("INVITE sip:a SIP/2.0", "b1", "sendonly")),
        (s + 10**7, False, sip_msg("SIP/2.0 200 OK", "b1", "recvonly")),
        (4 * s, True, sip_msg("INVITE sip:a SIP/2.0", "b2", "sendrecv")),
        (4 * s + 10**7, False, sip_msg("SIP/2.0 200 OK", "b2", "sendrecv")),
    ]

    def pkt(seq: int, at: int) -> tuple[int, rtp.Packet]:
        return at * 20_000_000 + 60_000_000, rtp.Packet(0, seq, at * 160, 7, False, b"")

    held = [pkt(n, n) for n in range(48)] + [pkt(n, n + 160) for n in range(48, 100)]
    for i in (46, 48):  # 47 arrives before 46, 49 before 48
        held[i], held[i + 1] = (held[i][0], held[i + 1][1]), (held[i + 1][0], held[i][1])
    w = Wire({"pt": 0}, None, msgs, [], held)
    same = next(c for c in cases.check_hold(w).checks if c.name.endswith("same RTP stream"))
    assert same.ok, same.detail
    assert "seq 47->48" in same.detail


def test_repeats_group_and_flips_are_reported() -> None:
    bar = list(cases.WIRE)

    def rec(repeat: int, verdict: str, ms: float, behaviour: str | None = "good") -> dict[str, Any]:
        ok = verdict == "pass"
        return {
            "profile": "lte",
            "repeat": repeat,
            "case": "greeting",
            "behaviour": behaviour,
            "run": f"lte/{repeat:02d}/greeting-good",
            "verdict": verdict,
            "checks": [{"name": "agent speaks within 2000 ms", "ok": ok, "detail": ""}],
            "timings": [{"name": "200 OK to agent speech", "ms": ms, "bar": bar, "truth_ms": None}],
        }

    steady = [rec(k, "pass", 1000.0 + k) for k in (1, 2, 3)]
    assert cases.verdicts(steady) == "pass 3/3"
    assert cases.timings(steady) == [
        ("200 OK to agent speech", "1002.0 [1001.0, 1003.0] ms (-0.4/+0.4) n=3")
    ]
    assert cases.proven(steady)
    flips = [*steady, rec(4, "fail", 2500.0)]
    assert cases.verdicts(flips) == "flips: pass 3, fail 1"
    assert cases.failures(flips) == ["agent speaks within 2000 ms (1/4)"]
    assert not cases.proven(flips)
    assert list(cases.groups(flips)) == [("lte", "greeting", "good")]
    assert cases.proven([rec(1, "fail", 2500.0, None)])  # a real target proves nothing


@pytest.mark.parametrize(("stops_at", "calm"), [(None, True), (1.02, False)])
def test_refresh_media_must_go_on(stops_at: float | None, calm: bool) -> None:
    """A stream that stops at the refresh leaves no gap between the packets it did send."""
    via = [("Via", "SIP/2.0/UDP x;branch=b1"), ("CSeq", "2 INVITE")]
    refresh = sip.Message("INVITE sip:a SIP/2.0", via, sip.sdp("10.0.0.1", 4000, [0]))
    ok = sip.Message("SIP/2.0 200 OK", via, sip.sdp("10.0.0.2", 5000, [0]))
    s = 1_000_000_000
    down = [
        (n * 20_000_000, rtp.Packet(0, n, n * 160, 7, False, b""))
        for n in range(250)
        if stops_at is None or n * 0.02 <= stops_at
    ]
    w = Wire({"pt": 0}, None, [(s, True, refresh), (s + 10**6, False, ok)], [], down)
    r = Result()
    assert cases._refreshed(w, r, (s, refresh)) == s + 10**6
    media = next(c for c in r.checks if c.name == "media undisturbed by the refresh")
    assert media.ok is calm, media.detail


def test_lost_packets_of_60_ms_do_not_disturb_the_media() -> None:
    via = [("Via", "SIP/2.0/UDP h;branch=b1"), ("CSeq", "2 INVITE")]
    refresh = sip.Message("INVITE sip:a SIP/2.0", via, sip.sdp("10.0.0.1", 4000, [0]))
    ok = sip.Message("SIP/2.0 200 OK", via, sip.sdp("10.0.0.2", 5000, [0]))
    s = 1_000_000_000
    down = [(n * 60_000_000, rtp.Packet(0, n, n * 480, 7, False, bytes(480))) for n in range(100)]
    del down[55:57]  # just after the refresh
    w = Wire({"pt": 0}, None, [(3 * s, True, refresh), (3 * s + 10**6, False, ok)], [], down)
    r = Result()
    cases._refreshed(w, r, (3 * s, refresh))
    media = next(c for c in r.checks if c.name == "media undisturbed by the refresh")
    assert media.ok, media.detail


@pytest.mark.parametrize(("speaks", "calm"), [(True, True), (False, False)])
def test_silent_refresh_is_judged_on_the_next_speech(speaks: bool, calm: bool) -> None:
    """An agent that sends RTP only while it speaks, silent around the refresh: its next RTP
    goes on with the stream (next seq, whatever its clock did). One whose stream never pauses
    and goes on has stopped."""
    via = [("Via", "SIP/2.0/UDP x;branch=b1"), ("CSeq", "2 INVITE")]
    refresh = sip.Message("INVITE sip:a SIP/2.0", via, sip.sdp("10.0.0.1", 4000, [0]))
    ok = sip.Message("SIP/2.0 200 OK", via, sip.sdp("10.0.0.2", 5000, [0]))
    s = 1_000_000_000
    greeting = [(n * 20_000_000, rtp.Packet(0, n, n * 160, 7, False, b"")) for n in range(100)]
    reply = [
        (6 * s + n * 20_000_000, rtp.Packet(0, 100 + n, (100 + n) * 160, 7, False, b""))
        for n in range(50)
    ]  # 4 s later by arrival, its clock 20 ms on
    down = greeting + (reply if speaks else [])
    w = Wire({"pt": 0}, None, [(3 * s, True, refresh), (3 * s + 10**6, False, ok)], [], down)
    r = Result()
    cases._refreshed(w, r, (3 * s, refresh))
    media = next(c for c in r.checks if c.name == "media undisturbed by the refresh")
    assert media.ok is calm, media.detail
    pauses = analyze.pauses(down, cases.SEQ_LOST_MAX)
    assert pauses == ([(4020.0, 4000.0, False)] if speaks else [])


def test_digit_whose_end_packets_were_all_lost() -> None:
    """RFC 4733 2.5.2.2: the event ends once its packets stop; one digit, taken once."""
    r = Responder(0, seq0=0, delays=[])
    r.events = 101
    ms = 1_000_000
    for i, dur in enumerate((160, 320, 480, 640)):  # the three end packets never arrive
        r.on_packet(
            i * 20 * ms, rtp.Packet(101, i, 8000, 1, i == 0, struct.pack("!BBH", 5, 10, dur))
        )
    r.source(0, 100 * ms)  # 40 ms after the last packet: not yet
    assert r.digits == []
    r.source(1, 121 * ms)
    assert r.digits == [{"digit": "5", "via": "rfc4733", "at_ns": 120 * ms}]
    end = rtp.Packet(101, 9, 8000, 1, False, struct.pack("!BBH", 5, 0x8A, 800))
    r.on_packet(130 * ms, end)  # a late end packet of the same event is not a second digit
    r.source(2, 200 * ms)
    assert len(r.digits) == 1


def test_operator_answers_or_is_busy(tmp_path: Path) -> None:
    """The transfer target answers after ringing, or is busy when the transferee asks; a call
    reaches it by proxy, over UDP, whatever host (and scheme) the Refer-To names."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    ready = tmp_path / "ready"
    threading.Thread(target=operator, args=(ready, port), daemon=True).start()
    while not ready.exists():
        time.sleep(0.01)
    proxy = f"127.0.0.1:{port}"
    busy = Session(OPERATOR, (g711.PCMU,), headers=[BUSY], proxy=proxy)
    busy.wait(lambda: busy.final is not None, 5)
    assert busy.final is not None
    assert busy.final.first == "SIP/2.0 486 Busy Here"
    call = Session(OPERATOR, (g711.PCMU,), proxy=proxy)
    assert call.answer(5).status == 200
    assert call.ringing
    call.hangup()
    secure = Session("sips:operator@operator.example", (g711.PCMU,), proxy=proxy)
    assert secure.answer(5).status == 200
    secure.hangup()


def test_a_sips_proxy_takes_tls() -> None:
    """A proxy given as sips: (as `--proxy sips:HOST`) gets the transfer's INVITE over TLS: the
    first bytes on its TCP port are a TLS handshake record; a bare HOST gets UDP (above)."""
    first: list[bytes] = []
    with socket.create_server(("127.0.0.1", 0)) as server:

        def accept() -> None:
            conn, _ = server.accept()
            with conn:
                first.append(conn.recv(1))

        server.settimeout(5)  # no connection at all: fail, not hang
        listener = threading.Thread(target=accept, daemon=True)
        listener.start()
        with pytest.raises(sip.SipError):  # the handshake goes no further
            Session(OPERATOR, (g711.PCMU,), proxy=f"sips:127.0.0.1:{server.getsockname()[1]}")
        listener.join(5)
    assert first == [b"\x16"]


def test_offer_in_a_reinvite_2xx_is_answered(pair: tuple[socket.socket, socket.socket]) -> None:
    """RFC 3261 14.1: a re-INVITE without SDP gets the offer in its 2xx; the caller answers it
    with the call's codec and sends to the address it gives. A 2xx without SDP gets no answer."""
    a, _ = pair
    s = Session(f"sip:agent@127.0.0.1:{a.getsockname()[1]}", (g711.PCMU, g711.PCMA))
    s.pt = g711.PCMA
    offer = sip.sdp("127.0.0.9", 4000, [g711.PCMU, g711.PCMA], "sendrecv")
    answer = sip.parse_sdp(s._answer(sip.Message("SIP/2.0 200 OK", body=offer)))
    assert (answer.pts, answer.direction, s.addr) == ([g711.PCMA], "sendrecv", ("127.0.0.9", 4000))
    assert s._answer(sip.Message("SIP/2.0 200 OK")) == b""
    held = sip.parse_sdp(sip.sdp("127.0.0.1", 4000, [0], "", conn="0.0.0.0"))
    assert (held.ip, held.direction) == ("0.0.0.0", "sendrecv")  # no attribute: sendrecv


def test_a_streams_first_speech_takes_the_first_onset_bar() -> None:
    w = Wire({"pt": g711.PCMA}, None, [], [], [], profile="lte")
    w.__dict__["speech"] = [(100, 200), (500, 600)]  # detected agent speech, capture times
    assert w.onset(100) == cases.ONSET_FIRST["lte", g711.PCMA]
    assert w.onset(500) == cases.ONSET["lte", g711.PCMA]


def test_no_media_names_the_offered_address() -> None:
    invite = sip.Message("INVITE sip:agent@x SIP/2.0", body=sip.sdp("172.20.0.3", 4000, [0]))
    ok = sip.Message("SIP/2.0 200 OK", [("CSeq", "1 INVITE")])
    pkt = rtp.Packet(0, 1, 160, 7, False, b"\xff" * 160)
    msgs = [(1, True, invite), (2, False, ok)]
    silent = cases.no_media(Wire({"pt": 0}, None, msgs, [(3, pkt)], []))
    assert silent is not None
    assert "c=IN IP4 172.20.0.3" in silent.detail
    called = [(1, False, invite), (2, True, sip.Message(ok.first, ok.headers, invite.body))]
    silent = cases.no_media(Wire({"pt": 0, "outbound": True}, None, called, [(3, pkt)], []))
    assert silent is not None
    assert "our answer gave c=IN IP4 172.20.0.3" in silent.detail
    assert cases.no_media(Wire({"pt": 0}, None, msgs, [(3, pkt)], [(4, pkt)])) is None
    assert cases.no_media(Wire({"pt": 0}, None, msgs[:1], [(3, pkt)], [])) is None  # unanswered
    assert cases.no_media(Wire({"pt": 0}, {}, msgs, [(3, pkt)], [])) is None  # reference agent


@pytest.mark.parametrize(
    ("error", "how"),
    [(ConnectionRefusedError, "connection refused"), (TimeoutError, "connection timed out")],
)
def test_no_tcp_listener_is_named(
    monkeypatch: pytest.MonkeyPatch, error: type[OSError], how: str
) -> None:
    def fail(self: sip.Tcp, addr: tuple[str, int]) -> socket.socket:
        raise error

    monkeypatch.setattr(sip.Tcp, "_open", fail)
    with pytest.raises(ConnectionError, match=rf"^no TCP listener on port 5999 \({how}\)$"):
        Session("sip:agent@127.0.0.1:5999", (g711.PCMU,), tcp=True)


@pytest.mark.parametrize(
    ("copies", "transport", "verdict"),
    [
        ([500], "UDP", "pass"),  # timer E
        ([1500], "UDP", "fail"),  # past 2*T1
        ([], "UDP", "fail"),  # sent once
        (None, "UDP", "inconclusive"),  # the agent never hung up
        ([], "TLS", "inconclusive"),  # a reliable transport loses nothing
    ],
)
def test_lost_bye_is_resent(copies: list[int] | None, transport: str, verdict: str) -> None:
    ms = 1_000_000
    bye = sip.Message("BYE sip:a@b SIP/2.0", [("Via", "SIP/2.0/UDP h;branch=z9hG4bKbye")])
    msgs = [(0, False, bye)] if copies is not None else []
    msgs += [(at * ms, False, bye) for at in copies or []]
    w = Wire({"transport": transport}, None, msgs, [], [])
    assert cases.check_bye_lost(w).verdict == verdict


def _on(first: str, to: str = "<sip:a@b>") -> sip.Message:
    via = ("Via", "SIP/2.0/UDP 10.0.0.1:5060;branch=z9hG4bKcall")
    return sip.Message(first, [via, ("To", to), ("CSeq", "1 INVITE")])


@pytest.mark.parametrize(
    ("answers", "verdict"),
    [
        ([(510, "180 Ringing", "t"), (2000, "200 OK", "t")], "pass"),  # the latest provisional
        ([(510, "503 Service Unavailable", ""), (2000, "200 OK", "t")], "fail"),
        ([(2000, "200 OK", "t")], "fail"),  # nothing until the 2xx, 1.5 s after the copy
        ([(100, "200 OK", "t"), (510, "200 OK", "t")], "pass"),  # after a 2xx, resent
        ([(100, "200 OK", "t")], "fail"),  # a lost 2xx never resent (RFC 3261 13.3.1.4)
        ([(100, "200 OK", "t"), (510, "200 OK", "u")], "fail"),  # the copy taken for a call
        ([(100, "200 OK", "t"), (510, "100 Trying", ""), (520, "200 OK", "t")], "fail"),  # likewise
        ([(100, "200 OK", "t"), (510, "200 OK", "t"), (520, "100 Trying", "")], "fail"),
        ([(600, "200 OK", "t"), (700, "180 Ringing", "t")], "fail"),  # 1xx after a 2xx in setup
    ],
)
def test_invite_copy(answers: list[tuple[int, str, str]], verdict: str) -> None:
    ms = 1_000_000
    invite = _on("INVITE sip:a@b SIP/2.0")
    msgs = [(0, True, invite), (5 * ms, False, _on("SIP/2.0 100 Trying")), (500 * ms, True, invite)]
    for at, status, to_tag in answers:
        to = "<sip:a@b>" + (f";tag={to_tag}" if to_tag else "")
        msgs.append((at * ms, False, _on(f"SIP/2.0 {status}", to)))
    w = Wire({"transport": "UDP"}, None, sorted(msgs, key=lambda m: m[0]), [], [])
    assert cases.check_invite_retransmit(w).verdict == verdict


def test_refer_to_in_its_compact_form() -> None:
    refer = sip.Message("REFER sip:caller@x SIP/2.0", [("r", "<sip:operator@y>")])
    r = cases.check_refer(Wire({"pt": 0, "ssrc": 0}, None, [(1, False, refer)], [], []))
    assert next(c for c in r.checks if c.name.startswith("Refer-To")).ok


@pytest.mark.parametrize(
    ("frag", "verdict"),
    [("200 OK", "pass"), ("408 Request Timeout", "inconclusive"), ("", "pass")],
)
def test_refer_whose_transfer_failed_is_inconclusive(frag: str, verdict: str) -> None:
    """The agent took the call back after a failed transfer, as `refer-fail` requires: `refer`
    cannot tell whether it would have hung up after a transfer that worked."""
    refer = sip.Message("REFER sip:caller@x SIP/2.0", [("Refer-To", "<sip:operator@y>")])

    def notify(n: int, body: str) -> sip.Message:
        via = [("Via", f"SIP/2.0/UDP x;branch=z9hG4bK{n}"), ("CSeq", f"{n} NOTIFY")]
        return sip.Message("NOTIFY sip:agent@x SIP/2.0", via, f"SIP/2.0 {body}\r\n".encode())

    trying, final = notify(2, "100 Trying"), notify(3, frag)
    msgs = [(1, False, refer), (2, True, trying), (3, False, sip.response(trying, 200, "OK"))]
    if frag:  # none: only the 100 went, the transfer still pending, judged as before
        msgs += [(4, True, final), (5, False, sip.response(final, 200, "OK"))]
    if verdict == "pass":
        msgs.append((10**9, False, sip.Message("BYE sip:caller@x SIP/2.0")))
    msgs.append((6, True, trying))  # a late copy of the 100 does not make it the final one
    w = Wire({"pt": 0, "ssrc": 0}, None, msgs, [], [])
    r = cases.check_refer(w)
    assert r.verdict == verdict
    assert r.checks[-1].detail == ("" if verdict == "pass" else "SIP/2.0 408 Request Timeout")
    # refer-lost: the same, and the copy of the lost REFER, resent 500 ms later
    w.msgs.insert(1, (500_000_000, False, refer))
    lost = cases.check_refer_lost(w)
    assert lost.verdict == verdict
    assert lost.checks[-1].name.startswith("REFER resent")
    assert lost.checks[-1].ok


def test_timer_without_the_extension_is_unsupported() -> None:
    invite = sip.Message("INVITE sip:agent@x SIP/2.0", [("CSeq", "1 INVITE"), *cases.TIMER])
    ok = sip.Message("SIP/2.0 200 OK", [("CSeq", "1 INVITE")])
    r = cases.check_timer(Wire({"pt": 0}, None, [(1, True, invite), (2, False, ok)], [], []))
    assert r.verdict == "unsupported"
    assert r.checks[0].detail == cases.NO_TIMER
    assert cases.check_timer(Wire({"pt": 0}, None, [(1, True, invite)], [], [])).verdict == "fail"
    ok.headers.append(("Require", "100rel, timer"))  # says it takes timers, gives no interval
    broken = cases.check_timer(Wire({"pt": 0}, None, [(1, True, invite), (2, False, ok)], [], []))
    assert broken.verdict == "fail"
    assert cases.expected("unsupported") == "unsupported"


@pytest.mark.parametrize(
    ("name", "refresher", "option"),
    [
        ("Session-Expires", "uac", "timer"),
        ("x", "uac", "timer"),
        ("Session-Expires", "UAC", "100rel, Timer"),
    ],
)
def test_a_timer_taken_in_any_spelling(name: str, refresher: str, option: str) -> None:
    invite = sip.Message("INVITE sip:agent@x SIP/2.0", [("CSeq", "1 INVITE"), *cases.TIMER])
    took = [(name, f"90;refresher={refresher}"), ("Require", option)]
    ok = sip.Message("SIP/2.0 200 OK", [("CSeq", "1 INVITE"), *took])
    r = cases.check_timer(Wire({"pt": 0}, None, [(1, True, invite), (2, False, ok)], [], []))
    assert [c.ok for c in r.checks[:2]] == [True, True]


def _info_call(status: str | None) -> Wire:
    """A dtmf-info call: the INFO, its response (`status`, or none), no agent speech after."""
    info = sip.Message(
        "INFO sip:agent@x SIP/2.0", [("Via", "SIP/2.0/UDP x;branch=z9hG4bK1"), ("CSeq", "2 INFO")]
    )
    msgs = [(1, True, info)]
    if status:
        msgs.append((2, False, sip.response(info, int(status.split()[0]), status.split(" ", 1)[1])))
    return Wire({"pt": 0}, None, msgs, [], [])


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        ("405 Method Not Allowed", "unsupported"),
        ("415 Unsupported Media Type", "unsupported"),
        ("469 Bad Info Package", "unsupported"),
        ("501 Not Implemented", "unsupported"),
        ("200 OK", "fail"),  # taken, and no reaction: the digit was lost
        ("487 Request Terminated", "fail"),
        (None, "fail"),
    ],
)
def test_dtmf_info_declined_or_lost(status: str | None, verdict: str) -> None:
    assert cases.check_dtmf_info(_info_call(status)).verdict == verdict


def test_dtmf_rfc4733_without_telephone_event_is_unsupported() -> None:
    sdp = sip.sdp("127.0.0.1", 4000, [0], "sendrecv", (1, 1), dtmf=False)
    ok = sip.Message("SIP/2.0 200 OK", [("CSeq", "1 INVITE")], sdp)
    r = cases.check_dtmf_rfc4733(Wire({"pt": 0}, None, [(1, False, ok)], [], []))
    assert r.verdict == "unsupported"
    ok.body = sip.sdp("127.0.0.1", 4000, [0], "sendrecv", (1, 1), dtmf=True)
    r = cases.check_dtmf_rfc4733(Wire({"pt": 0}, None, [(1, False, ok)], [], []))
    assert r.checks[0].ok
    assert not r.checks[0].declined


@pytest.mark.parametrize(
    ("status", "refused"), [("488 Not Acceptable Here", True), ("486 Busy Here", False)]
)
def test_a_refused_single_law_offer_keeps_the_cases_check_name(status: str, refused: bool) -> None:
    sdp = sip.sdp("127.0.0.1", 4000, [g711.PCMA])
    invite = sip.Message("INVITE sip:agent@x SIP/2.0", [("CSeq", "1 INVITE")], sdp)
    final = sip.Message(f"SIP/2.0 {status}", [("CSeq", "1 INVITE")])
    log = {"case": "codec-pcma", "error": f"SIP/2.0 {status}", "pt": 8}  # a failed call's log
    r = cases._refused(Wire(log, None, [(1, True, invite), (2, False, final)], [], []))
    if not refused:
        assert r is None
        return
    assert r is not None
    assert r.verdict == "unsupported"
    assert r.checks[0].name == "PCMA-only offer answered 2xx"  # as check_codec names it


def test_codec_change_refused_is_unsupported_only_while_the_call_goes_on() -> None:
    invite = sip.Message(
        "INVITE sip:agent@x SIP/2.0",
        [("Via", "SIP/2.0/UDP x;branch=z9hG4bK2"), ("CSeq", "2 INVITE")],
        b"v=0\r\nc=IN IP4 127.0.0.1\r\nm=audio 4000 RTP/AVP 8\r\n",
    )
    first = sip.Message("INVITE sip:agent@x SIP/2.0", [("Via", "SIP/2.0/UDP x;branch=z9hG4bK1")])
    msgs = [(0, True, first), (10**9, True, invite)]
    msgs.append((10**9 + 1, False, sip.response(invite, 488, "Not Acceptable Here")))
    pcmu = [
        (10**9 + k * 20_000_000, rtp.Packet(0, k, k * 160, 1, False, b"\xff" * 160))
        for k in range(50)
    ]

    def judged(down: analyze.Timed) -> Result:
        return cases.check_codec_change(Wire({"pt": 0, "ssrc": 0}, None, msgs, [], down))

    r = judged(pcmu)  # PCMU goes on; the question is never asked here, so inconclusive
    assert [c.ok for c in r.checks[:2]] == [False, True]
    assert r.checks[0].declined
    assert r.verdict == "inconclusive"
    assert judged([]).verdict == "fail"  # the session did not carry on


def test_untransferable_only_when_no_session_offered_a_callable_tool(tmp_path: Path) -> None:
    """The mock logs, per session update, the tool it would call to transfer: a target that
    never offered one gets its tools named; one that did in any session, or a log from before
    the mock recorded it, gets nothing (the REFER check stands)."""
    run = tmp_path / "clean" / "01" / "refer"
    run.mkdir(parents=True)
    log = tmp_path / "realtime.jsonl"

    def sessions(*rows: dict[str, Any]) -> str:
        log.write_text("".join(json.dumps({"event": "session"} | r) + "\n" for r in rows))
        return cases._untransferable(run)

    queue = {"tools": ["hangup", "transfer_to_agent"], "transfer": None}
    assert sessions(queue, queue) == "hangup, transfer_to_agent"
    assert (
        sessions(
            {"tools": [], "transfer": None},
            {"tools": ["transfer_call"], "transfer": "transfer_call"},
        )
        == ""
    )
    assert sessions({"tools": ["transfer_to_agent"]}) == ""  # logged before the key existed
    log.unlink()
    assert cases._untransferable(run) == ""


def test_srtp_after_a_codec_change_opens_with_the_answers_key() -> None:
    """The agent's packets after the 2xx count only with the key it gave, their rollover counter
    going on: not with its old key, though the call's SDP has that too, nor unopened."""
    suite = "AES_CM_128_HMAC_SHA1_80"
    old, new, ours = (srtp.master()[suite] for _ in range(3))

    def body(pt: int, key: bytes) -> bytes:
        return sip.sdp("10.0.0.1", 4000, [pt], crypto=[srtp.line(1, suite, key)])

    first, change = (
        sip.Message(
            "INVITE sip:agent@x SIP/2.0",
            [("Via", f"SIP/2.0/UDP x;branch=z9hG4bK{n}"), ("CSeq", f"{n} INVITE")],
            body(pt, ours),
        )
        for n, pt in ((1, g711.PCMU), (2, g711.PCMA))
    )
    msgs = [(0, True, first), (1, False, sip.response(first, 200, "OK", "t", body(0, old)))]
    msgs += [(10**9, True, change), (10**9 + 1, False, sip.response(change, 200, "OK", "t"))]
    msgs[-1][2].body = body(g711.PCMA, new)
    seq0 = 65536 - 25  # wraps before the change, at 1 s

    def judged(key: bytes, index: int) -> bool:
        grams = []
        for k in range(100):
            before = k < 50
            pt, master = (g711.PCMU, old) if before else (g711.PCMA, key)
            packet = rtp.pack(pt, (seq0 + k) & 0xFFFF, k * 160, 1, b"\xd5" * 160)
            data = srtp.Context(suite, master).protect(packet, seq0 + k - (0 if before else index))
            grams.append(pcap.Datagram(k * 20_000_000, "b", 1, "a", 4000, data))
        cap = analyze.split(grams, ("a", 4000), srtp.Negotiation([m[1:] for m in msgs]))
        log = {"pt": g711.PCMA, "ssrc": 0, "srtp": suite}
        w = Wire(log, None, msgs, cap.up, cap.down, down_auth=cap.down_auth)
        return not cases.srtp_faults(w)

    assert judged(new, 0)
    assert judged(old, 0) is False
    assert judged(new, 1 << 16) is False  # its rollover counter at 0 again


@pytest.mark.parametrize("status", [200, 488])
def test_a_new_srtp_key_is_kept_only_if_the_agent_takes_it(
    status: int, pair: tuple[socket.socket, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = "AES_CM_128_HMAC_SHA1_80"
    monkeypatch.setenv("RTPBENCH_SRTP", suite)
    a, _ = pair
    s = Session(f"sip:agent@127.0.0.1:{a.getsockname()[1]}", (g711.PCMU,))
    answer = sip.sdp("127.0.0.1", 4000, [0], crypto=[srtp.line(1, suite, srtp.master()[suite])])
    s._srtp(sip.parse_sdp(answer))
    assert s.tx is not None
    before, offered = s.tx.master, []

    def request(method: str, body: bytes, headers: object = None) -> sip.Message:
        offered.append(srtp.parse(sip.parse_sdp(body).crypto[0])[2])
        if status == 200:
            s._srtp(sip.parse_sdp(answer), answer=True)
        return sip.Message(f"SIP/2.0 {status} X")

    monkeypatch.setattr(s, "request", request)
    s.reinvite(pt=g711.PCMA, rekey=True)
    s.reinvite()
    assert offered[0] != before  # the new key; then the one in use
    assert offered[1] == s.tx.master == (offered[0] if status == 200 else before)


def test_srtp_after_a_codec_change_on_a_new_source_of_60_ms_packets() -> None:
    """An agent whose seq wrapped answers with a new key and goes on as a new source: a seq of
    its own, its rollover counter at 0, 60 ms packets and a short last one. Every packet opens,
    a late one of the old source with the old key, and the new audio is timed by its packets."""
    suite = "AES_CM_128_HMAC_SHA1_80"
    old, new = (srtp.master()[suite] for _ in range(2))
    crypto = [srtp.line(1, suite, key) for key in (old, new)]
    offer = sip.sdp("10.0.0.1", 4000, [0], crypto=[srtp.line(1, suite, srtp.master()[suite])])
    msgs = []
    for n, c in enumerate(crypto):
        invite = sip.Message("INVITE sip:agent@x SIP/2.0", [("CSeq", f"{n} INVITE")], offer)
        answer = sip.sdp("10.0.0.2", 4000, [0], crypto=[c])
        msgs += [(True, invite), (False, sip.response(invite, 200, "OK", "t", answer))]
    ms = 1_000_000

    def sent(t: int, key: bytes, ssrc: int, index: int, pt: int, size: int) -> pcap.Datagram:
        packet = rtp.pack(pt, index & 0xFFFF, index * size, ssrc, b"\xd5" * size)
        data = srtp.Context(suite, key).protect(packet, index)
        return pcap.Datagram(t * ms, "b", 1, "a", 4000, data)

    grams = [sent(20 * k, old, 1, 65536 - 25 + k, g711.PCMU, 160) for k in range(50)]
    late = grams.pop()
    sizes = [480] * 20 + [87]
    grams += [sent(1000 + 60 * k, new, 2, 40000 + k, g711.PCMA, n) for k, n in enumerate(sizes)]
    grams.insert(50, pcap.Datagram(1001 * ms, "b", 1, "a", 4000, late.payload))
    cap = analyze.split(grams, ("a", 4000), srtp.Negotiation(msgs))
    assert len(cap.down) == len(grams)
    assert [a.key and a.key[1] for a in cap.down_auth] == [old] * 49 + [new, old] + [new] * 20
    assert sorted(analyze.unwrap(cap.down)) == list(range(len(grams)))
    audio = Wire({"pt": g711.PCMA}, None, [], [], cap.down).audio
    assert audio is not None
    assert len(audio.pcm) == sum(sizes)
    assert audio.time(480 * 20 + 86, later=False) == (1000 + 60 * 20) * ms + 86 * analyze.S
