"""Classic pcap reader (as written by tcpdump -w): IPv4 UDP datagrams and TCP segments that
open a stream or carry data, with ns timestamps."""

import socket
import struct
from dataclasses import dataclass, field, replace
from pathlib import Path

_MAGIC = {
    b"\xd4\xc3\xb2\xa1": ("<", 1000),
    b"\x4d\x3c\xb2\xa1": ("<", 1),
    b"\xa1\xb2\xc3\xd4": (">", 1000),
    b"\xa1\xb2\x3c\x4d": (">", 1),
}
_ETHERNET, _RAW, _SLL, _SLL2 = 1, 101, 113, 276


@dataclass(frozen=True, slots=True)
class Datagram:
    t_ns: int
    src: str
    sport: int
    dst: str
    dport: int
    payload: bytes
    tcp: bool = False
    seq: int = 0  # TCP sequence number of the payload's first byte
    syn: bool = False  # opens its TCP stream, at `seq`
    conn: int = 0  # which TCP connection between its ports: they may be used again


def _ip_offset(link: int, frame: bytes) -> int | None:
    if link == _ETHERNET:
        off, ethertype = 14, struct.unpack_from("!H", frame, 12)[0]
        while ethertype == 0x8100:
            ethertype = struct.unpack_from("!H", frame, off + 2)[0]
            off += 4
        return off if ethertype == 0x0800 else None
    if link == _SLL:
        return 16 if struct.unpack_from("!H", frame, 14)[0] == 0x0800 else None
    if link == _SLL2:
        return 20 if struct.unpack_from("!H", frame, 0)[0] == 0x0800 else None
    return 0 if link == _RAW else None


def read(path: Path, partial: bool = False) -> list[Datagram]:
    """Its TCP segments that open a stream or carry data and its UDP datagrams; with `partial`,
    also a datagram the snaplen cut short, with what the capture kept of it."""
    data = path.read_bytes()
    if len(data) < 24 or data[:4] not in _MAGIC:
        raise ValueError(f"{path}: not a classic pcap file")
    order, scale = _MAGIC[data[:4]]
    link = struct.unpack_from(order + "I", data, 20)[0] & 0x0FFFFFFF
    record = struct.Struct(order + "IIII")
    out, pos = [], 24
    while pos + 16 <= len(data):
        sec, frac, incl, _ = record.unpack_from(data, pos)
        frame = data[pos + 16 : pos + 16 + incl]
        pos += 16 + incl
        try:
            ip = _ip_offset(link, frame)
        except struct.error:  # shorter than its link header says
            continue
        if ip is None or len(frame) < ip + 28 or frame[ip + 9] not in (6, 17):
            continue
        if struct.unpack_from("!H", frame, ip + 6)[0] & 0x3FFF:  # fragment
            continue
        t = sec * 1_000_000_000 + frac * scale
        src, dst = (
            socket.inet_ntoa(frame[ip + 12 : ip + 16]),
            socket.inet_ntoa(frame[ip + 16 : ip + 20]),
        )
        l4 = ip + 4 * (frame[ip] & 0x0F)
        if frame[ip + 9] == 6:
            end = ip + struct.unpack_from("!H", frame, ip + 2)[0]
            if len(frame) < l4 + 20 or len(frame) < end:
                continue
            sport, dport, seq = struct.unpack_from("!HHI", frame, l4)
            body = frame[l4 + 4 * (frame[l4 + 12] >> 4) : end]
            syn = bool(frame[l4 + 13] & 0x02)  # it takes a sequence number itself
            if body or syn:
                seq = (seq + syn) & 0xFFFFFFFF
                out.append(Datagram(t, src, sport, dst, dport, body, True, seq, syn))
            continue
        if len(frame) < l4 + 8:
            continue
        sport, dport, length = struct.unpack_from("!HHH", frame, l4)
        if length < 8 or (len(frame) < l4 + length and not partial):  # cut by the snaplen
            continue
        out.append(Datagram(t, src, sport, dst, dport, frame[l4 + 8 : l4 + length]))
    return out


def streams(grams: list[Datagram]) -> list[Datagram]:
    """The data of each TCP flow in `grams` in the order of its stream, in pieces, each at the
    capture time from which it could be read: its segment's, or that of the segment that filled
    the gap before it. A retransmission adds none. Bytes the capture never saw are skipped. Both
    directions of a connection have the same `conn`."""
    out: list[Datagram] = []
    flows: dict[tuple[str, int, str, int], _Flow] = {}
    for g in grams:
        if not g.tcp:
            continue
        key = (g.src, g.sport, g.dst, g.dport)
        flow = flows.get(key)
        if flow is None or (g.syn and g.seq != flow.first):  # a new connection, on the same ports
            conn = 0
            if flow:
                out += flow.rest()
                conn = flow.conn + 1
            if back := flows.get((g.dst, g.dport, g.src, g.sport)):
                conn = max(conn, back.conn)
            flow = flows[key] = _Flow(conn, g.seq, g.seq)
        out += flow.add(g)
    for flow in flows.values():
        out += flow.rest()
    return sorted(out, key=lambda g: g.t_ns)


@dataclass
class _Flow:
    conn: int
    first: int  # sequence number the stream opened at
    next: int  # and the one it is read up to
    held: list[Datagram] = field(default_factory=list)  # segments past a gap

    def add(self, g: Datagram) -> list[Datagram]:
        """What can be read once `g` is captured."""
        self.held.append(g)
        out, t = [], g.t_ns
        while ready := next((h for h in self.held if self._ahead(h) <= 0), None):
            self.held.remove(ready)
            t = max(t, ready.t_ns)
            if new := ready.payload[-self._ahead(ready) :]:
                out.append(replace(ready, t_ns=t, payload=new, seq=self.next, conn=self.conn))
                self.next = (self.next + len(new)) & 0xFFFFFFFF
        return out

    def rest(self) -> list[Datagram]:
        """What was held for bytes that never came."""
        out: list[Datagram] = []
        while self.held:
            first = min(self.held, key=self._ahead)
            self.next = first.seq
            self.held.remove(first)
            read = out[-1].t_ns if out else 0
            out += self.add(replace(first, t_ns=max(first.t_ns, read)))
        return out

    def _ahead(self, g: Datagram) -> int:
        """How far past what is read `g` starts; negative when it repeats some of it."""
        return ((g.seq - self.next + (1 << 31)) & 0xFFFFFFFF) - (1 << 31)
