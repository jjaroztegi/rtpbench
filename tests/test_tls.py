import contextlib
import itertools
import ssl
import struct
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from rtpbench import pcap, sip, tls

INVITE = sip.Message("INVITE sips:agent@agent SIP/2.0", [("Call-ID", "x")], b"v=0\r\n" * 300)
TRYING = sip.Message("SIP/2.0 100 Trying", [("Call-ID", "x")])
OK = sip.Message("SIP/2.0 200 OK", [("Call-ID", "x")], b"v=0\r\n")


def _session(tmp: Path, version: ssl.TLSVersion, ciphers: str | None) -> list[tuple[bool, bytes]]:
    """A TLS session between in-memory endpoints as the caller and the agent set it up: the INVITE,
    then the agent's 100 and 200 in one write. The bytes each side sent, in order (True: client)."""
    tls.certificates(tmp / "tls", ["agent"])
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server.load_cert_chain(tmp / "tls" / "server.crt", tmp / "tls" / "server.key")
    client = ssl.create_default_context(cafile=tmp / "tls" / "stack-ca.pem")
    client.keylog_filename = str(tmp / "keys.log")
    client.minimum_version = client.maximum_version = version
    client.set_ciphers(ciphers or tls.CIPHERS_12)
    bios = [ssl.MemoryBIO() for _ in range(4)]
    c = client.wrap_bio(bios[0], bios[1], server_hostname="agent")
    s = server.wrap_bio(bios[2], bios[3], server_side=True)
    wire: list[tuple[bool, bytes]] = []

    def move() -> None:
        for out, into, from_client in ((bios[1], bios[2], True), (bios[3], bios[0], False)):
            if data := out.read():
                wire.append((from_client, data))
                into.write(data)

    for _ in range(4):
        for end in (c, s):
            with contextlib.suppress(ssl.SSLWantReadError):
                end.do_handshake()
        move()
    c.write(INVITE.render())
    move()
    assert s.read(65535) == INVITE.render()
    s.write(TRYING.render() + OK.render())
    move()
    return wire


def _pcap(path: Path, wire: list[tuple[bool, bytes]]) -> list[int]:
    """The session as TCP segments of at most 500 bytes, 1 us apart; the time of each chunk's
    first segment."""
    a, b = ((10, 0, 0, 1), 40000), ((10, 0, 0, 2), 5061)
    data = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 65535, 101)
    seqs, times, firsts = {True: 1, False: 7}, list[int](), list[int]()
    for from_client, chunk in wire:
        firsts.append(1000 * (len(times) + 1))
        (src, sport), (dst, dport) = (a, b) if from_client else (b, a)
        for i in range(0, len(chunk), 500):
            seg, t = chunk[i : i + 500], 1000 * (len(times) + 1)
            tcp = struct.pack("!HHIIBBHHH", sport, dport, seqs[from_client], 0, 80, 24, 9, 0, 0)
            ip = struct.pack(
                "!BBHHHBBH4s4s", 69, 0, 40 + len(seg), 0, 0, 64, 6, 0, bytes(src), bytes(dst)
            )
            data += (
                struct.pack("<IIII", *divmod(t, 10**9), 40 + len(seg), 40 + len(seg))
                + ip
                + tcp
                + seg
            )
            seqs[from_client] += len(seg)
            times.append(t)
    path.write_bytes(data)
    return firsts


@pytest.mark.parametrize(
    ("version", "ciphers"),
    [
        (ssl.TLSVersion.TLSv1_3, None),
        (ssl.TLSVersion.TLSv1_2, "ECDHE+AESGCM"),
        (ssl.TLSVersion.TLSv1_2, "ECDHE+CHACHA20"),
    ],
)
def test_sip_read_back_from_a_tls_capture(
    tmp_path: Path, version: ssl.TLSVersion, ciphers: str | None
) -> None:
    """Each message in full at the time of the segment carrying its record's first byte, the
    100 and the 200 apart though one record carried both; nothing of the handshake."""
    wire = _session(tmp_path, version, ciphers)
    firsts = _pcap(tmp_path / "x.pcap", wire)
    grams = pcap.read(tmp_path / "x.pcap")
    got = sip.captured(grams, tmp_path / "keys.log")
    assert [(src, data) for _, src, data in got] == [
        ("10.0.0.1", INVITE.render()),
        ("10.0.0.2", TRYING.render()),
        ("10.0.0.2", OK.render()),
    ]
    invite_t, trying_t, ok_t = (t for t, _, _ in got)
    # the INVITE went in the client's last write, its record first in it (a segment starting with
    # an application-data record may also be the TLS 1.3 client's encrypted Finished)
    assert invite_t == firsts[max(i for i, (client, _) in enumerate(wire) if client)]
    assert trying_t == ok_t > invite_t
    (tmp_path / "keys.log").write_text("")
    with pytest.raises(ValueError, match="no keys"):
        sip.captured(grams, tmp_path / "keys.log")


def test_tls_segments_out_of_order_still_decrypt(tmp_path: Path) -> None:
    wire = _session(tmp_path, ssl.TLSVersion.TLSv1_3, None)
    _pcap(tmp_path / "x.pcap", wire)
    grams = pcap.read(tmp_path / "x.pcap")
    want = [INVITE.render(), TRYING.render(), OK.render()]
    first = {g.src: g for g in reversed(grams)}.values()
    opened = [replace(g, t_ns=0, payload=b"", syn=True) for g in first]
    overtaken = [i for i, (x, y) in enumerate(itertools.pairwise(grams)) if x.src == y.src]
    assert len(overtaken) > 2
    for i in overtaken:  # by the segment after it
        x, y = grams[i : i + 2]
        swapped = [replace(y, t_ns=x.t_ns), replace(x, t_ns=y.t_ns)]
        got = sip.captured([*opened, *grams[:i], *swapped, *grams[i + 2 :]], tmp_path / "keys.log")
        assert [data for _, _, data in got] == want


@pytest.mark.parametrize("isn", [1 << 30, 3 << 30])
def test_tls_connections_on_the_same_ports_each_decrypt(tmp_path: Path, isn: int) -> None:
    """A proxy that dials the agent again from the port it dialled from before."""
    grams: list[pcap.Datagram] = []
    keys = ""
    for n, name in enumerate(("a", "b")):
        d = tmp_path / name
        d.mkdir()
        _pcap(d / "x.pcap", _session(d, ssl.TLSVersion.TLSv1_3, None))
        got = [
            replace(g, t_ns=g.t_ns + n * 10**9, seq=g.seq + n * isn)
            for g in pcap.read(d / "x.pcap")
        ]
        client, server = got[0], next(g for g in got if g.src != got[0].src)
        syns = [replace(g, t_ns=got[0].t_ns - 1, payload=b"", syn=True) for g in (client, server)]
        # the first try at the second connection is refused: its SYN has no answer
        refused = [replace(syns[0], seq=syns[0].seq - 1000)] * n
        grams += [*refused, *syns, *got]
        keys += (d / "keys.log").read_text()
    (tmp_path / "keys.log").write_text(keys)
    got_back = sip.captured(grams, tmp_path / "keys.log")
    assert [data for _, _, data in got_back] == [INVITE.render(), TRYING.render(), OK.render()] * 2


def test_rfc8448_client_application_data() -> None:
    """RFC 8448 3: the client's application data record, TLS_AES_128_GCM_SHA256."""
    secret = bytes.fromhex("9e40646ce79a7f9dc05af8889bce6552875afa0b06df0087f792ebb7c17504a5")
    record = bytes.fromhex(
        "17030300 43a23f70 54b62c94 d0affafe 8228ba55 cbefacea 42f914aa 66bcab3f 2b9819a8"
        " a5b46b39 5bd54a9a 20441e2b 62974e1f 5a6292a2 977014bd 1e3deae6 3aeebb21 694915e4"
    )
    got = tls._open13([(0, 23, record[:5], record[5:])], 0x1301, b"\0" * 32, secret, "rfc")
    assert got == [(0, bytes(range(50)))]


def test_tls_transport_checks_the_name_and_answers_on_the_connection(tmp_path: Path) -> None:
    tls.certificates(tmp_path, ["agent"])
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_ctx.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")
    trusted = ssl.create_default_context(cafile=tmp_path / "stack-ca.pem")
    server = sip.Tls(server=server_ctx)
    server.settimeout(5)
    addr = ("127.0.0.1", server.getsockname()[1])
    got: list[tuple[bytes, tuple[str, int]]] = []
    accepting = threading.Thread(target=lambda: got.append(server.recvfrom()))
    accepting.start()  # the handshake needs the far end at once
    wrong = sip.Tls(client=trusted, hostname="carrier")
    with pytest.raises(ssl.SSLCertVerificationError):
        wrong.sendto(INVITE.render(), addr)
    client = sip.Tls(client=trusted, hostname="agent")
    client.settimeout(2)
    client.sendto(INVITE.render(), addr)
    accepting.join()
    assert client.negotiated()["version"] == "TLSv1.3"  # kept once the connection closes
    ((data, peer),) = got
    assert data == INVITE.render()
    server.sendto(TRYING.render() + OK.render(), peer)  # one record, two messages
    assert [client.recvfrom()[0] for _ in range(2)] == [TRYING.render(), OK.render()]
    assert client.negotiated()["version"] == "TLSv1.3"
    for t in (server, client, wrong):
        t.close()


def test_tls_uris_and_contacts() -> None:
    from rtpbench.caller import parse_uri

    assert sip.transport("sips:agent@host") == "TLS"
    assert sip.transport("sip:a@h:5070;transport=TLS") == "TLS"
    assert sip.transport("sip:agent@host;transport=tcp") == "TCP"
    assert sip.transport("sip:agent@host") == "UDP"
    assert parse_uri("sips:agent@host") == ("host", 5061)
    assert parse_uri("sip:proj@sip.example.com;transport=tls") == ("sip.example.com", 5061)
    assert parse_uri("sip:agent@host") == ("host", 5060)
    assert (
        sip.contact("rtpbench", "10.0.0.1", 4000, "TLS", sips=True)
        == "<sips:rtpbench@10.0.0.1:4000>"
    )
    assert (
        sip.contact("rtpbench", "10.0.0.1", 4000, "TLS")
        == "<sip:rtpbench@10.0.0.1:4000;transport=tls>"
    )
    assert sip.contact("rtpbench", "10.0.0.1", 4000, "UDP") == "<sip:rtpbench@10.0.0.1:4000>"


def test_a_refused_handshake_reads_as_no_messages(tmp_path: Path) -> None:
    """The server answers the ClientHello with an alert: nothing to decrypt, no error."""
    hello = _session(tmp_path, ssl.TLSVersion.TLSv1_3, None)[0]
    alert = (False, b"\x15\x03\x03\x00\x02\x02\x28")  # fatal handshake_failure
    _pcap(tmp_path / "x.pcap", [hello, alert])
    assert sip.captured(pcap.read(tmp_path / "x.pcap"), tmp_path / "keys.log") == []


def test_uri_schemes_ignore_case() -> None:
    from rtpbench.caller import parse_uri

    assert parse_uri("SIPS:agent.example.com") == ("agent.example.com", 5061)
    assert parse_uri("SIP:agent@host:5070") == ("host", 5070)


def test_large_invite_is_refused_over_tls() -> None:
    from rtpbench import cli

    with pytest.raises(SystemExit):
        cli.main(["cases", "--tls", "--only", "large-invite"])
    with pytest.raises(SystemExit):
        cli.main(["target", "sips:agent@host", "--only", "greeting,large-invite"])
