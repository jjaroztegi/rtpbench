import json
import random
import socket
import struct
from pathlib import Path

import pytest

from rtpbench import analyze, cases, g711, pcap, rtp, sip
from rtpbench.clock import CLOCK


@pytest.mark.parametrize("pt", [g711.PCMU, g711.PCMA])
def test_g711_round_trip(pt: int) -> None:
    assert g711.encode(pt, [0]) == bytes([g711.SILENCE[pt]])
    for x in range(-32768, 32768, 7):
        y = g711.decode(pt, g711.encode(pt, [x]))[0]
        assert abs(y - x) <= max(16, abs(x) // 15), (x, y)


def test_rtp_round_trip_skips_csrc_and_extension() -> None:
    raw = rtp.pack(8, 65535, 2**32 - 1, 7, b"abc", marker=True)
    assert rtp.parse(raw) == rtp.Packet(8, 65535, 2**32 - 1, 7, True, b"abc")
    ext = bytes([0x91]) + raw[1:12] + b"CSRC" + b"\xbe\xde\x00\x01" + b"XXXX" + b"abc"
    assert rtp.parse(ext) == rtp.Packet(8, 65535, 2**32 - 1, 7, True, b"abc")
    assert rtp.parse(bytes([0x90]) + raw[1:12] + b"\xbe\xde") is None  # extension cut short


def test_sip_parse_render_and_response() -> None:
    raw = (
        b"INVITE sip:agent@10.0.0.2 SIP/2.0\r\nv: SIP/2.0/UDP 10.0.0.1:5060;branch=z9hG4bKx\r\n"
        b"f: <sip:a@10.0.0.1>;tag=1\r\nt: <sip:agent@10.0.0.2>\r\ni: abc\r\nCSeq: 1 INVITE\r\n"
        b"l: 4\r\n\r\nbody"
    )
    msg = sip.parse(raw)
    assert (msg.method, msg.get("call-id"), msg.get("Via"), msg.body) == (
        "INVITE",
        "abc",
        "SIP/2.0/UDP 10.0.0.1:5060;branch=z9hG4bKx",
        b"body",
    )
    ok = sip.parse(sip.response(msg, 200, "OK", "t2", b"sdp").render())
    assert ok.status == 200
    assert sip.tag(ok.get("to")) == "t2"
    assert ok.get("content-length") == "3"
    assert ok.cseq_method == "INVITE"
    assert ok.get("via") == msg.get("via")


def test_sdp_round_trip() -> None:
    got = sip.parse_sdp(sip.sdp("10.1.2.3", 4000, [0, 8], "sendonly", (7, 3)))
    assert got == sip.Sdp("10.1.2.3", 4000, [0, 8], "sendonly")


def test_sdp_skips_a_section_before_the_audio() -> None:
    body = (
        b"v=0\r\no=- 1 1 IN IP4 10.1.2.3\r\ns=-\r\nt=0 0\r\n"
        b"m=video 0 RTP/AVP 96\r\nc=IN IP4 10.9.9.9\r\na=inactive\r\n"
        b"m=audio 4000 RTP/AVP 8\r\nc=IN IP4 10.1.2.3\r\n"
    )
    assert sip.parse_sdp(body) == sip.Sdp("10.1.2.3", 4000, [8], "sendrecv")


def test_pcap_reads_nanosecond_ethernet_udp(tmp_path: Path) -> None:
    payload = b"hello"
    udp = struct.pack("!HHHH", 5004, 6000, 8 + len(payload), 0) + payload
    ip = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        20 + len(udp),
        0,
        0x4000,
        64,
        17,
        0,
        bytes([10, 0, 0, 1]),
        bytes([10, 0, 0, 2]),
    )
    frame = b"\x00" * 12 + b"\x08\x00" + ip + udp
    data = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 65535, 1)
    data += struct.pack("<IIII", 1_700_000_000, 123_456_789, len(frame), len(frame)) + frame
    cut = frame[:-2]  # snaplen: the datagram is not all there
    data += struct.pack("<IIII", 1_700_000_001, 0, len(cut), len(frame)) + cut
    data += struct.pack("<IIII", 1_700_000_002, 0, 1, 1) + b"\x00"  # shorter than Ethernet's
    (tmp_path / "x.pcap").write_bytes(data)
    (d,) = pcap.read(tmp_path / "x.pcap")
    assert d == pcap.Datagram(
        1_700_000_000_123_456_789, "10.0.0.1", 5004, "10.0.0.2", 6000, payload
    )


def _raw_pcap(path: Path, grams: list[tuple[int, str, int, str, int, bytes]]) -> None:
    """A nanosecond pcap of raw IPv4/UDP datagrams (link type 101)."""
    data = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 65535, 101)
    for t, src, sport, dst, dport, payload in grams:
        udp = struct.pack("!HHHH", sport, dport, 8 + len(payload), 0) + payload
        addrs = [bytes(map(int, a.split("."))) for a in (src, dst)]
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0, *addrs)
        data += struct.pack("<IIII", *divmod(t, 1_000_000_000), len(ip + udp), len(ip + udp))
        data += ip + udp
    path.write_bytes(data)


def test_carrier_transit_pairs_each_packet_in_and_out(tmp_path: Path) -> None:
    up, down = rtp.pack(0, 1, 160, 7, b"u" * 160), rtp.pack(0, 9, 320, 8, b"d" * 160)
    _raw_pcap(
        tmp_path / "carrier.pcap",
        [
            (0, "10.0.0.1", 5000, "10.0.0.9", 5060, b"INVITE sip:a@10.0.0.9 SIP/2.0\r\n\r\n"),
            (1_000_000, "10.0.0.1", 4000, "10.0.0.9", 30000, up),
            (1_050_000, "10.0.0.9", 30002, "10.0.0.2", 40000, up),
            (2_000_000, "10.0.0.2", 40000, "10.0.0.9", 30002, down),
            (2_200_000, "10.0.0.9", 30000, "10.0.0.1", 4000, down),
            (3_000_000, "10.0.0.1", 4000, "10.0.0.9", 30000, rtp.pack(0, 2, 320, 7, b"x")),
        ],
    )
    assert analyze.transit(tmp_path / "carrier.pcap") == {"up": [0.05], "down": [0.2]}


def test_sender_switch_starts_a_new_source() -> None:
    rx, tx = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2))
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(1)
    sender = rtp.Sender(tx, rx.getsockname(), 0, lambda n, t: b"\xff" * 160, CLOCK.now(), 10, 7)
    sender.start()
    got = [rtp.parse(rx.recv(2048)) for _ in range(3)]
    sender.switch(99, 500, 123456)
    got += [rtp.parse(rx.recv(2048)) for _ in range(4)]
    sender.stop.set()
    sender.join()
    tx.close()
    rx.close()
    pkts = [p for p in got if p is not None]
    k = next(i for i, p in enumerate(pkts) if p.ssrc == 99)
    old, new = pkts[k - 1], pkts[k]
    assert (old.ssrc, new.seq, new.ts, new.marker) == (7, 500, 123456, True)
    assert [(p.seq, p.ts, p.marker) for p in pkts[k + 1 : k + 3]] == [
        (501, 123616, False),
        (502, 123776, False),
    ]
    assert sender.switched == k


def _tcp_pcap(path: Path, segs: list[tuple[int, str, int, str, int, int, bytes]]) -> None:
    """A nanosecond pcap of raw IPv4/TCP segments (time, src, sport, dst, dport, seq, data); one
    without data is a SYN."""
    data = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 65535, 101)
    for t, src, sport, dst, dport, seq, payload in segs:
        flags = 0x18 if payload else 0x02
        tcp = struct.pack("!HHIIBBHHH", sport, dport, seq, 0, 5 << 4, flags, 65535, 0, 0) + payload
        addrs = [bytes(map(int, a.split("."))) for a in (src, dst)]
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(tcp), 0, 0, 64, 6, 0, *addrs)
        data += struct.pack("<IIII", *divmod(t, 1_000_000_000), len(ip + tcp), len(ip + tcp))
        data += ip + tcp
    path.write_bytes(data)


def test_sip_over_tcp_is_framed_from_the_stream(tmp_path: Path) -> None:
    """Two messages split across segments, one segment retransmitted: each message once, at the
    time of the segment that brought its first byte."""
    invite = sip.Message("INVITE sip:a@b SIP/2.0", [("Call-ID", "x")], b"v=0\r\n" * 300).render()
    trying = sip.Message("SIP/2.0 100 Trying", [("Call-ID", "x")]).render()
    a, b = ("10.0.0.1", 40000), ("10.0.0.2", 5060)
    _tcp_pcap(
        tmp_path / "x.pcap",
        [
            (1_000, *a, *b, 7, invite[:1000]),
            (2_000, *a, *b, 7, invite[:1000]),  # retransmitted
            (3_000, *a, *b, 1007, invite[1000:]),
            (4_000, *b, *a, 99, trying),
        ],
    )
    got = sip.captured(pcap.read(tmp_path / "x.pcap"))
    assert [(t, src, len(m)) for t, src, m in got] == [
        (1_000, "10.0.0.1", len(invite)),
        (4_000, "10.0.0.2", len(trying)),
    ]


def test_tcp_segments_out_of_order_are_put_back(tmp_path: Path) -> None:
    """A segment that overtakes another waits for it, as at the receiver; one the capture never
    saw does not hold up what follows for ever; a new connection may reuse the ports."""
    ok, bye, third = (
        sip.Message(first, [("Call-ID", "x")]).render()
        for first in ("SIP/2.0 200 OK", "BYE sip:a@b SIP/2.0", "SIP/2.0 202 Accepted")
    )

    def read(*segs: tuple[int, int, bytes]) -> list[tuple[int, bytes]]:
        flow = ("10.0.0.2", 5060, "10.0.0.1", 4000)
        _tcp_pcap(tmp_path / "x.pcap", [(t, *flow, seq, data) for t, seq, data in segs])
        return [(t, data) for t, _, data in sip.captured(pcap.read(tmp_path / "x.pcap"))]

    start = (1 << 32) - 10  # the sequence numbers wrap on the way
    syn, at_bye = (0, start - 1, b""), start + len(ok) - (1 << 32)
    cut = at_bye + 9
    # the BYE overtakes the 200, whose copy also brings the BYE's first bytes
    late = (3, start, ok + bye[:9])
    assert read(syn, (1, cut, bye[9:]), (2, at_bye, bye), late) == [(3, ok), (3, bye)]
    # the 200 never captured, the BYE split and swapped
    assert read(syn, (1, cut, bye[9:]), (2, at_bye, bye[:9])) == [(2, bye)]
    # a second connection on the same ports, its numbers just below the first's
    again = start - 1000
    segs = (syn, (1, start, ok), (2, again - 1, b""), (3, again, third))
    assert read(*segs) == [(1, ok), (3, third)]


def test_tcp_transport_frames_and_answers_on_the_same_connection() -> None:
    server, client = sip.Tcp(), sip.Tcp()
    server.settimeout(2)
    client.settimeout(2)
    addr = ("127.0.0.1", server.getsockname()[1])
    big = sip.Message("INVITE sip:a@b SIP/2.0", [("Call-ID", "y")], b"x" * 3000).render()
    client.sendto(big[:10], addr)  # a message may arrive in pieces
    client.sendto(big[10:], addr)
    data, peer = server.recvfrom()
    assert data == big
    assert peer[1] == client.getsockname()[1]  # from the port its Contact gives
    server.sendto(b"SIP/2.0 200 OK\r\nContent-Length: 0\r\n\r\n", peer)
    assert client.recvfrom() == (b"SIP/2.0 200 OK\r\nContent-Length: 0\r\n\r\n", addr)
    assert len(server.conns) == len(client.conns) == 1
    server.close()
    client.close()


def test_sender_survives_a_refused_packet() -> None:
    """A packet the host refuses (EPERM from a conntrack clash) is lost, not fatal: the next
    ticks go out with the seq they would have had."""

    class Refuses:
        def __init__(self) -> None:
            self.sent: list[bytes] = []

        def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
            if len(self.sent) + len(sender.send_errors) == 0:
                raise PermissionError(1, "Operation not permitted")
            self.sent.append(data)

    sock = Refuses()

    def source(n: int, _t: int) -> bytes:
        if n == 3:
            sender.stop.set()
        return bytes(160)

    sender = rtp.Sender(sock, ("x", 1), 0, source, CLOCK.now(), 100, 7)  # type: ignore[arg-type]
    sender.run()
    assert sender.send_errors == [(0, "PermissionError: [Errno 1] Operation not permitted")]
    assert [p.seq for p in map(rtp.parse, sock.sent) if p] == [101, 102, 103]


@pytest.mark.parametrize(
    ("algorithm", "response"),
    [  # RFC 7616 3.9.1
        ("MD5", "8ca523f5e9506fed4657c9700eebdbec"),
        ("SHA-256", "753927fa0e85d155564e2e272a28d1802ca10daf4496794697cf8db5856cb6c1"),
    ],
)
def test_digest_rfc7616_example(algorithm: str, response: str) -> None:
    nonce, opaque = (
        "7ypf/xlj9XXwfDPEoM4URrv/xwf94BcCAzFZH4GiTo0v",
        "FQhe/qaU925kfnzjCev0ciny7QMkPqMAFRtzCUYo5tdS",
    )
    challenge = (
        f'Digest realm="http-auth@example.org", qop="auth, auth-int", algorithm={algorithm},'
        f' nonce="{nonce}", opaque="{opaque}"'
    )
    cnonce = "f2/wE4q74E6zIJEtWaHKaf5wv/H5QzzpXusqGemxURZJ"
    got = sip.digest([challenge], "GET", "/dir/index.html", "Mufasa", "Circle of Life", cnonce)
    assert f'response="{response}"' in got
    assert f'opaque="{opaque}"' in got
    assert "qop=auth," in got


def test_digest_takes_the_strongest_it_supports() -> None:
    offered = [
        'Digest realm="r", nonce="n", algorithm=MD5',
        'Digest realm="r", nonce="n", algorithm=SHA-256',
    ]
    assert "algorithm=SHA-256" in sip.digest(offered, "INVITE", "sip:a@b", "u", "p")
    with pytest.raises(sip.SipError):
        sip.digest(
            ['Digest realm="r", nonce="n", algorithm=SHA-512-256'], "BYE", "sip:a@b", "u", "p"
        )


def test_digest_without_qop_sends_no_cnonce() -> None:
    with pytest.raises(sip.SipError):  # -sess hashes a cnonce in that could not be sent
        sip.digest(['Digest realm="r", nonce="n", algorithm=MD5-sess'], "BYE", "sip:a@b", "u", "p")
    legacy = sip.digest(['Digest realm="r", nonce="n", qop=""'], "BYE", "sip:a@b", "u", "p")
    assert "qop" not in legacy
    assert "cnonce" not in legacy


def test_rtp_direction_by_address_when_both_ends_use_one_port(tmp_path: Path) -> None:
    """The caller and the agent both send RTP from port 40000: the address says which is which,
    in the caller's capture and in the agent's."""
    from rtpbench import cases

    run = tmp_path / "run"
    run.mkdir()
    sdp = {ip: sip.sdp(ip, 40000, [0]) for ip in ("10.0.0.1", "10.0.0.2")}
    call = [("Call-ID", "c1"), ("CSeq", "1 INVITE")]
    invite = sip.Message("INVITE sip:agent@10.0.0.2 SIP/2.0", call, sdp["10.0.0.1"])
    ok = sip.Message("SIP/2.0 200 OK", call, sdp["10.0.0.2"])
    early = sip.Message("SIP/2.0 183 Session Progress", call, b"not an SDP body")
    up, down = rtp.pack(0, 1, 160, 7, b"u" * 160), rtp.pack(0, 9, 320, 8, b"d" * 160)
    stray = rtp.pack(0, 5, 160, 9, b"s" * 160)  # another call's, to another port of the caller
    _raw_pcap(
        run / "caller.pcap",
        [
            (0, "10.0.0.1", 5070, "10.0.0.2", 5060, invite.render()),
            (1, "10.0.0.2", 5060, "10.0.0.1", 5070, early.render()),
            (1, "10.0.0.2", 5060, "10.0.0.1", 5070, ok.render()),
            (2, "10.0.0.1", 40000, "10.0.0.2", 40000, up),
            (3, "10.0.0.2", 40000, "10.0.0.1", 40000, down),
            (4, "10.0.0.3", 40000, "10.0.0.1", 41000, stray),
        ],
    )
    (run / "caller.json").write_text(json.dumps({"call_id": "c1", "rtp_port": 40000, "pt": 0}))
    w = cases.load(run)
    assert ([p.ssrc for _, p in w.up], [p.ssrc for _, p in w.down]) == ([7], [8])
    for cap in analyze.load(run / "caller.pcap", 40000), analyze.load(run / "caller.pcap"):
        assert ([p.ssrc for _, p in cap.up], [p.ssrc for _, p in cap.down]) == ([7], [8])


def test_path_follows_the_clocks_rate_difference() -> None:
    """A caller's clock 1,700 ppm fast drifts 100 ms over a minute's call: against one
    minimum that would be the path's p99; against the line it is the path's own jitter."""
    rng = random.Random(1)
    pairs = []
    for n in range(3000):  # a minute, 20 ms apart
        sent = n * rtp.PTIME_NS
        spike = 50_000_000 if n % 200 == 0 else 0  # 0.5% of packets, past the p99
        pairs.append((sent, 5 * 10**9 + round(sent * 1.0017) + rng.randrange(2_000_000) + spike))
    late, ppm = analyze.path(pairs) or (0.0, 0.0)
    assert late == pytest.approx(2, abs=0.2)
    assert ppm == pytest.approx(1700, abs=5)
    assert analyze.path(pairs[:49]) is None
    assert analyze.path(pairs[:50]) is None  # one second: no rate to take


def _agent_side(path: Path, packets: list[tuple[int, bytes]]) -> cases.Sent:
    _raw_pcap(path, [(t, "10.0.0.2", 40000, "10.0.0.1", 4000, p) for t, p in packets])
    return cases._sent(path)


def test_agent_side_split_pairs_the_same_packets_only(tmp_path: Path) -> None:
    def packet(n: int, ts_step: int = rtp.FRAME) -> rtp.Packet:
        return rtp.Packet(g711.PCMU, n, n * ts_step, 7, False, bytes([n % 256]) * rtp.FRAME)

    sent = [(n * rtp.PTIME_NS, packet(n)) for n in range(200)]
    wire = [(t, rtp.pack(p.pt, p.seq, p.ts, p.ssrc, p.payload)) for t, p in sent]
    twice = sorted(wire + [(t + 10_000, b) for t, b in wire])  # on two interfaces at the agent
    side = _agent_side(tmp_path / "side.pcap", twice)
    down = [(t + 30_000_000, p) for t, p in sent]
    split = cases._split(down, side, False)
    assert split is not None
    assert [*split[0], *split[1]] == pytest.approx([0, 0, 0, 0], abs=1e-6)  # even, 30 ms
    # repacketized to 30 ms on the way (timestamps step 240): nothing pairs
    assert cases._split([(t, packet(n, 240)) for n, (t, _) in enumerate(down)], side, False) is None
    # the same headers with other audio: not the same packets, unless SRTP hides the payload
    other = [(t, rtp.Packet(p.pt, p.seq, p.ts, p.ssrc, False, b"x" * rtp.FRAME)) for t, p in down]
    assert cases._split(other, side, False) is None
    assert cases._split(other, side, True) is not None
    # headers sent again a second later: which copy arrived is unknown, so neither pairs
    reused = _agent_side(tmp_path / "reused.pcap", wire + [(t + 10**9, b) for t, b in wire])
    assert set(reused.values()) == {None}


def test_agent_side_split_takes_a_capture_cut_to_the_headers(tmp_path: Path) -> None:
    """tcpdump -s keeps the RTP header and a few bytes of audio: enough to pair, and those
    bytes must still match."""
    sent = [
        (
            n * rtp.PTIME_NS,
            rtp.Packet(g711.PCMU, n, n * rtp.FRAME, 7, False, bytes([n % 256]) * 160),
        )
        for n in range(200)
    ]
    path = tmp_path / "cut.pcap"
    data = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 64, 101)
    for t, p in sent:
        payload = rtp.pack(p.pt, p.seq, p.ts, p.ssrc, p.payload)
        udp = struct.pack("!HHHH", 40000, 4000, 8 + len(payload), 0) + payload
        addrs = [bytes([10, 0, 0, 2]), bytes([10, 0, 0, 1])]
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0, *addrs)
        cut = (ip + udp)[:44]  # the RTP header and 4 bytes of audio
        data += struct.pack("<IIII", *divmod(t, 1_000_000_000), len(cut), len(ip + udp)) + cut
    path.write_bytes(data)
    side = cases._sent(path)
    down = [(t + 30_000_000, p) for t, p in sent]
    assert cases._split(down, side, False) is not None
    other = [(t, rtp.Packet(p.pt, p.seq, p.ts, p.ssrc, False, b"x" * 160)) for t, p in down]
    assert cases._split(other, side, False) is None


@pytest.mark.parametrize("outbound", [False, True])
def test_the_caller_is_found_whoever_placed_the_call(outbound: bool, tmp_path: Path) -> None:
    """Both ends use one RTP port; a call the agent placed is logged as `outbound`."""
    us, them = ("10.0.0.1", 5060), ("10.0.0.2", 5060)
    far, near = (us, them) if not outbound else (them, us)
    invite = sip.Message("INVITE sip:x SIP/2.0", [("Call-ID", "c"), ("CSeq", "1 INVITE")])
    ok = sip.response(invite, 200, "OK", "t")
    _raw_pcap(
        tmp_path / "caller.pcap",
        [
            (0, *far, *near, invite.render()),
            (1, *near, *far, ok.render()),
            (2, us[0], 4000, them[0], 4000, rtp.pack(0, 1, 160, 7, b"u" * 160)),
            (3, them[0], 4000, us[0], 4000, rtp.pack(0, 9, 320, 8, b"d" * 160)),
        ],
    )
    log = {"rtp_port": 4000, "call_id": "c"} | ({"outbound": True} if outbound else {})
    (tmp_path / "caller.json").write_text(json.dumps(log))
    w = cases.load(tmp_path)
    assert [sent for _, sent, _ in w.msgs] == [not outbound, outbound]
    assert ([p.ssrc for _, p in w.up], [p.ssrc for _, p in w.down]) == ([7], [8])
