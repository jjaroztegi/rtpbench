"""Turn latency from a caller-side capture, by several methods, against ground truth.

Convention: sample k of a packet captured at time t sits at t + k/8000 s. Both ends use it, so
packetisation cancels and only network delay and method artefacts remain.

Methods (caller pcap only):
  wire    packets in RTP sequence order, each at its capture time, sample-accurate: the onset is
          the first voiced sample by sequence, when its packet arrived (the earliest an in-order
          player could play it)
  packet  as wire, but at packet granularity (first/last voiced packet)
  rtp     RTP timestamps anchored at the first packet to arrive, as a jitter-buffered recorder
  concat  payloads appended in arrival order, as a naive two-channel recorder does

Each hears a pause in the sender's RTP (silence suppression) as silence where its times show one
(`Stream.detect`): wire and packet every pause, rtp those the timestamps keep, concat none.

Truth uses event positions from the agent and caller logs (which packet and sample), times from
the caller pcap. The agent pcap splits truth - delay into agent scheduling error and network.
"""

import bisect
import itertools
import json
import math
import re
import statistics
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rtpbench import g711, pcap, rtp, sip, srtp
from rtpbench.voice import GATE

# wire timing's max abs error against the truth, clean, on the host the bars come from: the bar
# every wire timing in the cases carries (cases.WIRE)
WIRE_MS = 0.41

METHODS = ("wire", "packet", "rtp", "concat")
CALLER_GAP_NS = 1_000_000_000  # pauses inside one caller turn are shorter than this
AGENT_GAP_NS = 250_000_000
# a sender that stops this long and goes on with its stream has paused (silence suppression);
# lte-bad's jitter stops a stream for 0.18 s at most
PAUSE_NS = 1_000_000_000
S = rtp.SAMPLE_NS

Timed = list[tuple[int, rtp.Packet]]


@dataclass(frozen=True, slots=True)
class Auth:
    """What opened a captured SRTP packet."""

    t: int  # capture time
    head: rtp.Packet  # its header, authentic only if it opened
    key: tuple[str, bytes] | None = None  # the suite and master key that opened it, if any did
    counter: int = -1  # which of its side's rollover counters its index is of (`srtp.Opened`)
    index: int = -1  # its rollover counter and seq


@dataclass
class Capture:
    up: Timed  # caller -> agent
    down: Timed  # agent -> caller
    # SRTP: every packet of each, opened or not
    up_auth: list[Auth] = field(default_factory=list)
    down_auth: list[Auth] = field(default_factory=list)


def load(path: Path, port: int | None = None) -> Capture:
    """The G.711 RTP of a capture at the caller, whose RTP port is `port` (caller.json's
    rtp_port), or without one at the reference agent, whose answer's SDP gives its address."""
    grams = pcap.read(path)
    msgs = sip.captured(grams, path.with_name("keys.log"))
    caller = next(src for _, src, data in msgs if data.startswith(b"INVITE "))
    keys = srtp.Negotiation([(src == caller, sip.parse(data)) for _, src, data in msgs])
    if port is not None:
        me = (caller, port)
    else:
        # its first SDP (a 401 or a 183 may carry another body first)
        sdps = (sip.parse_sdp(sip.parse(d).body) for _, src, d in msgs if src != caller)
        sdp = next(s for s in sdps if s.port)
        me = (sdp.ip, sdp.port)
    cap = split(grams, me, keys, port is not None)
    up, down = ([x for x in s if x[1].pt in g711.NAMES] for s in (cap.up, cap.down))
    return Capture(up, down, cap.up_auth, cap.down_auth)


def split(
    grams: list[pcap.Datagram],
    me: tuple[str, int],
    keys: srtp.Negotiation,
    caller: bool = True,
) -> Capture:
    """The RTP the capturing side sent from its own address `me` (IP, RTP port) and received
    there, as up and down; it is the caller, or the agent if not `caller`. Both ends may use one
    port number, so the address, not the port, says which way a packet went. SRTP opens as
    `keys` says."""
    cap = Capture([], [])
    for g in grams:
        sent = (g.src, g.sport) == me
        if g.tcp or not (sent or (g.dst, g.dport) == me):
            continue
        from_caller = sent == caller
        data = g.payload
        if keys.offered:
            head = rtp.header(data)
            if head is None or (head.marker and 64 <= head.pt <= 95):
                continue  # not RTP, or RTCP on the RTP port (RFC 5761 4)
            got = keys.sides[from_caller].open(data, early=True)
            auth = cap.up_auth if from_caller else cap.down_auth
            if got is None:
                auth.append(Auth(g.t_ns, head))
                continue
            auth.append(Auth(g.t_ns, head, got.key, got.counter, got.index))
            data = got.packet
        if (p := rtp.parse(data)) is not None:
            (cap.up if from_caller else cap.down).append((g.t_ns, p))
    return cap


def signed(diff: int, bits: int) -> int:
    """A difference of wrapping counters (RTP seq, timestamp) as a signed number."""
    half = 1 << (bits - 1)
    return ((diff + half) & ((1 << bits) - 1)) - half


def unwrap(packets: Timed) -> list[int]:
    """Each packet's seq relative to the first to arrive, unwrapped in arrival order (negative
    for packets the first one overtook). A new source (SSRC) numbers its packets from a seq of
    its own (RFC 3550 5.1), so it goes on right after the one before it; the old one's packets
    that arrive late, within PAUSE_NS of its last, stay with it."""
    spans: list[list[int]] = []  # per source in turn, its lowest and highest seq from its first
    latest: dict[int, tuple[int, int, int, int]] = {}  # SSRC: its span, last seq, that seq
    placed = []  # from its first, and arrival
    for t, p in packets:
        k, last, ext, seen = latest.get(p.ssrc, (-1, 0, 0, 0))
        if k >= 0 and (k == len(spans) - 1 or t - seen < PAUSE_NS):
            ext += signed(p.seq - last, 16)
        else:
            k, ext = len(spans), 0
            spans.append([0, 0])
        latest[p.ssrc] = k, p.seq, ext, t
        spans[k] = [min(spans[k][0], ext), max(spans[k][1], ext)]
        placed.append((k, ext))
    base = [0]
    for (_, hi), (lo, _) in itertools.pairwise(spans):
        base.append(base[-1] + hi + 1 - lo)
    return [base[k] + ext for k, ext in placed]


def by_seq(packets: Timed) -> Timed:
    """Sequence order (first copy of duplicates)."""
    seen: dict[int, tuple[int, rtp.Packet]] = {}
    for k, tp in zip(unwrap(packets), packets, strict=True):
        seen.setdefault(k, tp)
    return [seen[k] for k in sorted(seen)]


@dataclass
class Stream:
    """Decoded audio as a method reads it, one slot per packet."""

    seq: int  # RTP seq of slot 0
    pcm: list[int]
    times: list[int | None]  # time of each slot's sample 0; None for a lost packet
    starts: list[int]  # each slot's sample 0 in `pcm`, and the end of the last

    def index(self, seq0: int, k: int) -> int:
        """Slot sample of sample k of a sender of 20 ms packets whose first had seq `seq0`."""
        return k + rtp.FRAME * (((seq0 - self.seq + 0x8000) & 0xFFFF) - 0x8000)

    def time(self, i: int, later: bool) -> int | None:
        """Time of sample i. In a lost packet: the next arrived sample if `later`, else the
        previous one (what a listener hears first / last)."""
        k = self.slot(i)
        if 0 <= k < len(self.times) and (t := self.times[k]) is not None:
            return t + (i - self.starts[k]) * S
        step = 1 if later else -1
        while 0 <= (k := k + step) < len(self.times):
            if (t := self.times[k]) is not None:
                return t + (0 if later else self.starts[k + 1] - self.starts[k] - 1) * S
        return None

    def slot(self, i: int) -> int:
        """The slot sample i is in; -1 or len(times) for one before or after them all."""
        return bisect.bisect_right(self.starts, i) - 1

    def detect(self, find: Callable[[list[int]], list[tuple[int, int]]]) -> list[tuple[int, int]]:
        """[start, end) samples of the speech `find` (a detector) hears here, each pause of the
        sender's heard as a second of silence: PAUSE_NS or more on this stream's clock between
        packets next by sequence (lost ones between at their length). Joined by sequence alone,
        speech after a pause runs on from the speech before it, and its onset may go unheard.
        Spans end at a pause. (Silence as long as the pause, which a clock that jumps can make
        hours, gave webrtcvad the same spans.)"""
        cuts, prev = [0], None  # samples where a pause ends
        for k, t in enumerate(self.times):
            if t is None:
                continue
            lost = 0 if prev is None else self.starts[k] - self.starts[prev[0] + 1]
            if prev is not None and t - prev[1] >= PAUSE_NS + lost * S:
                cuts.append(self.starts[k])
            prev = k, t
        ends = [*cuts[1:], len(self.pcm)]
        pcm: list[int] = []
        starts: list[int] = []  # where each stretch between pauses starts in `pcm`
        for a, b in zip(cuts, ends, strict=True):
            if starts:
                pcm += [0] * (PAUSE_NS // S)
            starts.append(len(pcm))
            pcm += self.pcm[a:b]

        def here(i: int) -> int:  # sample i of `pcm` here; in a pause, the end of the one before
            n = bisect.bisect_right(starts, i) - 1
            return min(cuts[n] + i - starts[n], ends[n])

        return [(a, b) for a, b in ((here(a), here(b)) for a, b in find(pcm)) if a < b]


def stream(packets: Timed, pt: int, method: str = "wire") -> Stream:
    """In sequence order (lost packets as silence, of the length most packets have) or, for
    concat, in arrival order."""
    t0, ts0 = packets[0][0], packets[0][1].ts
    if method == "concat":
        payloads = [p.payload for _, p in packets]
        before = itertools.accumulate(map(len, payloads[:-1]), initial=0)
        times: list[int | None] = [t0 + n * S for n in before]
        seq = packets[0][1].seq
    else:
        seen: dict[int, tuple[int, rtp.Packet]] = {}
        for k, tp in zip(unwrap(packets), packets, strict=True):
            seen.setdefault(k, tp)
        lo, hi = min(seen), max(seen)
        usual = statistics.mode(len(p.payload) for _, p in packets)
        silence = bytes([g711.SILENCE[pt]]) * usual
        slots = [seen.get(k) for k in range(lo, hi + 1)]
        payloads = [s[1].payload if s else silence for s in slots]
        times = [
            None if s is None else t0 + signed(s[1].ts - ts0, 32) * S if method == "rtp" else s[0]
            for s in slots
        ]
        seq = (packets[0][1].seq + lo) & 0xFFFF
    starts = list(itertools.accumulate(map(len, payloads), initial=0))
    return Stream(seq, g711.decode(pt, b"".join(payloads)), times, starts)


def view(packets: Timed, method: str) -> Iterable[tuple[int, bytes]]:
    """(time of sample 0, payload) per packet, in the order the method reads them."""
    if not packets:
        return
    t0, ts0 = packets[0][0], packets[0][1].ts
    if method == "concat":
        total = 0
        for _, p in packets:
            yield t0 + total * S, p.payload
            total += len(p.payload)
        return
    for t, p in by_seq(packets):
        yield (t0 + signed(p.ts - ts0, 32) * S if method == "rtp" else t), p.payload


def segments(
    timed: Iterable[tuple[int, bytes]], gate: re.Pattern[bytes], samples: bool, gap_ns: int
) -> list[list[int]]:
    """[onset, end] of each burst of activity: onset of its first voiced packet, latest end."""
    segs: list[list[int]] = []
    for t, payload in timed:
        if not (first := gate.search(payload)):
            continue
        on = end = t
        if samples:
            last = gate.search(payload[::-1])
            assert last is not None
            on, end = t + first.start() * S, t + (len(payload) - 1 - last.start()) * S
        if segs and on - segs[-1][1] <= gap_ns:
            segs[-1][1] = max(segs[-1][1], end)
        else:
            segs.append([on, end])
    return segs


def latencies(cap: Capture, pt: int, method: str) -> list[int | None]:
    """Per caller turn: first agent onset after the caller's end, minus that end (ns)."""
    gate, samples = g711.gate(pt, GATE), method != "packet"
    mode = "wire" if method == "packet" else method
    ends = [s[1] for s in segments(view(cap.up, mode), gate, samples, CALLER_GAP_NS)]
    onsets = [s[0] for s in segments(view(cap.down, mode), gate, samples, AGENT_GAP_NS)]
    out: list[int | None] = []
    for i, end in enumerate(ends):
        nxt = ends[i + 1] if i + 1 < len(ends) else None
        on = next((o for o in onsets if o > end and (nxt is None or o < nxt)), None)
        out.append(None if on is None else on - end)
    return out


def _at(packets: Timed, seq: int, off: int, later: bool = False) -> tuple[int, bool] | None:
    """Capture time of sample `off` of packet `seq`; if lost and `later`, of the next one by seq."""
    times = [t for t, p in packets if p.seq == seq]
    if times:
        return min(times) + off * S, False
    if later:
        after = [((p.seq - seq) & 0xFFFF, t) for t, p in packets if 0 < (p.seq - seq) & 0xFFFF < 50]
        if after:
            return min(after)[1], True
    return None


def turns(run: Path) -> list[dict[str, Any]]:
    """One record per caller turn: latency per method (ms) and, with an agent log, the truth."""
    caller_log = json.loads((run / "caller.json").read_text())
    caller = load(run / "caller.pcap")
    pt = caller_log["pt"]
    measured = {m: latencies(caller, pt, m) for m in METHODS}
    agent_turns: list[dict[str, Any]] = []
    if (run / "agent.json").exists():
        agent_turns = json.loads((run / "agent.json").read_text())["turns"]
        agent = load(run / "agent.pcap")
        if len(agent_turns) != len(caller_log["turns"]):
            raise ValueError(
                f"{run}: agent answered {len(agent_turns)} turns, "
                f"caller spoke {len(caller_log['turns'])}"
            )
    out = []
    for i, c in enumerate(caller_log["turns"]):
        rec: dict[str, Any] = {"turn": i}
        for m in METHODS:
            v = measured[m][i] if i < len(measured[m]) else None
            rec[m + "_ms"] = None if v is None else v / 1e6
        if agent_turns:
            a = agent_turns[i]
            rec["delay_ms"] = a["delay_ns"] / 1e6
            end = _at(caller.up, c["end_seq"], c["end_off"])
            onset = _at(caller.down, a["onset_seq"], a["onset_off"], later=True)
            agent_end = _at(agent.up, a["end_seq"], a["end_off"])
            agent_on = _at(agent.down, a["onset_seq"], a["onset_off"])
            if end and onset and agent_end and agent_on:
                rec |= {
                    "truth_ms": (onset[0] - end[0]) / 1e6,
                    "onset_lost": onset[1],
                    "sched_err_ms": (agent_on[0] - agent_end[0] - a["delay_ns"]) / 1e6,
                    "up_ms": (agent_end[0] - end[0]) / 1e6,
                    "down_ms": (onset[0] - agent_on[0]) / 1e6,
                    "stamp_ms": (agent_end[0] - a["end_ns"]) / 1e6,  # tcpdump vs SO_TIMESTAMPNS
                }
        out.append(rec)
    return out


def stream_stats(packets: Timed) -> dict[str, int]:
    """Distinct packets received, packets the sender sent over that span, and late arrivals."""
    if not packets:
        return {"received": 0, "expected": 0, "reordered": 0}
    ext = unwrap(packets)
    lo = min(ext)
    rel = [k - lo for k in ext]
    reordered, top = 0, -1
    for r in rel:
        reordered += r < top
        top = max(top, r)
    return {"received": len(set(rel)), "expected": max(rel) + 1, "reordered": reordered}


def pacing(packets: Timed) -> tuple[float, float] | None:
    """How evenly a sender's RTP arrived (one call, one direction, G.711): the median of the
    RFC 3550 interarrival jitter estimate (A.8) as it runs, and the p99 of how much later than its
    timestamp says each packet arrived, against the earliest before it (the jitter buffer a
    receiver needs to play 99% of them in time), ms. A new SSRC, a pause of over a second (a
    hold), or timestamps that jump a second or more away from the arrival times (a B2BUA such as
    FreeSWITCH sends a few packets on its own clock, then the bridged leg's on the same SSRC)
    starts afresh. None for fewer than 50 packets past the first of their stretch."""
    jitter: list[float] = []
    late: list[float] = []
    j, t0, ts, least, prev = 0.0, 0, 0, 0, None
    for t, p in packets:
        if p.pt not in g711.NAMES:
            continue
        step = 0 if prev is None else signed(p.ts - prev[1].ts, 32)
        if (
            prev is None
            or p.ssrc != prev[1].ssrc
            or t - prev[0] > 1e9
            or abs(t - prev[0] - step * S) > 1e9
        ):
            t0, ts, j, least = t, 0, 0.0, 0
        else:
            ts += step
            j += (abs(t - prev[0] - step * S) / 1e6 - j) / 16
            jitter.append(j)
        transit = t - t0 - ts * S  # against the stretch's first packet
        least = min(least, transit)
        late.append((transit - least) / 1e6)
        prev = t, p
    if len(jitter) < 50:
        return None
    return statistics.median(jitter), _pct(late, 0.99)


def path(pairs: list[tuple[int, int]]) -> tuple[float, float] | None:
    """What the path between two captures added to a sender's pacing, from each packet's (sent,
    arrived) ns, on two hosts' clocks: the p99 of how much later than the earliest each packet
    took, ms, measured against a line through the quickest packet of each second, so that the
    clocks' offset and rate difference drop out; and that line's slope, ppm. None for fewer
    than 50 packets or under 2 s."""
    if len(pairs) < 50:
        return None
    t0 = min(s for s, _ in pairs)
    quickest: dict[int, tuple[int, int]] = {}
    for s, a in pairs:
        second, took = (s - t0) // 1_000_000_000, a - s
        if second not in quickest or took < quickest[second][1]:
            quickest[second] = (s - t0, took)
    if len(quickest) < 2:
        return None
    xs, ys = [x for x, _ in quickest.values()], [y for _, y in quickest.values()]
    line = statistics.linear_regression(xs, ys)
    over = [a - s - line.slope * (s - t0) for s, a in pairs]
    least = min(over)
    return _pct([(v - least) / 1e6 for v in over], 0.99), line.slope * 1e6


def pauses(packets: Timed, lost_max: int) -> list[tuple[float, float, bool]]:
    """Where a sender stopped sending and went on with the same stream (silence suppression):
    a second or more between two packets of one SSRC that arrive in turn, at most `lost_max`
    sequence numbers apart. Per pause: its length, how far the RTP clock fell behind it (the
    pause less what the timestamps advanced; RFC 3551 4.1 has them advance by the pause, so
    about 0), ms; and whether the packet after it carries the marker bit, as 4.1 asks."""
    out = []
    for (t0, a), (t1, b) in itertools.pairwise(p for p in packets if p[1].pt in g711.NAMES):
        if (
            a.ssrc == b.ssrc
            and t1 - t0 >= PAUSE_NS
            and 1 <= signed(b.seq - a.seq, 16) <= lost_max + 1
        ):
            gap = (t1 - t0) / 1e6
            out.append((gap, gap - signed(b.ts - a.ts, 32) * S / 1e6, b.marker))
    return out


def _pct(values: list[float], q: float) -> float:
    """Nearest-rank percentile."""
    s = sorted(values)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def _stats(values: list[float]) -> list[str]:
    """Mean, p95 of magnitude, max magnitude."""
    if not values:
        return ["-"] * 3
    mags = [abs(v) for v in values]
    return [f"{sum(values) / len(values):+.2f}", f"{_pct(mags, 0.95):.2f}", f"{max(mags):.2f}"]


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(cells) + " |" for cells in lines) + "\n"


def transit(path: Path) -> dict[str, list[float]]:
    """RTP through a relay, from a capture of both its legs on one interface: each packet's time
    from arriving to leaving (ms), for the caller's stream ("up") and the agent's ("down")."""
    grams = pcap.read(path)
    msgs = sip.captured(grams, path.with_name("keys.log"))
    caller = next(src for _, src, data in msgs if data.startswith(b"INVITE "))
    seen: dict[tuple[int, int, int], tuple[int, str]] = {}
    out: dict[str, list[float]] = {"up": [], "down": []}
    for g in grams:
        if g.tcp or 5060 in (g.sport, g.dport) or (p := rtp.parse(g.payload)) is None:
            continue
        if (key := (p.ssrc, p.seq, p.ts)) in seen:
            t, src = seen.pop(key)
            out["up" if src == caller else "down"].append((g.t_ns - t) / 1e6)
        else:
            seen[key] = g.t_ns, g.src
    return out


def summarize(runs: dict[str, list[Path]]) -> str:
    """Latency per method; with an agent log, error per method and what truth - delay is made of;
    with a carrier capture, the carrier's own transit time. The runs under one name (one per
    seed) pool into one row."""
    latency, errors, budget, relay = [], [], [], []
    worst = (0.0, "")  # wire's largest miss of the truth where the onset packet arrived, and run
    for name, dirs in runs.items():
        ways: dict[str, list[float]] = {}
        recs = []
        for run in dirs:
            if (run / "carrier.pcap").exists():
                for way, ms in transit(run / "carrier.pcap").items():
                    ways.setdefault(way, []).extend(ms)
            part = turns(run)
            (run / "turns.jsonl").write_text("".join(json.dumps(r) + "\n" for r in part))
            recs += part
        for way, ms in ways.items():
            cells = (
                [f"{_pct(ms, q):.3f}" for q in (0.5, 0.95)] + [f"{max(ms):.3f}"]
                if ms
                else ["-"] * 3
            )
            relay.append([name, way, str(len(ms)), *cells])
        for m in METHODS:
            v = [r[m + "_ms"] for r in recs if r[m + "_ms"] is not None]
            cells = (
                [f"{_pct(v, 0.5):.1f}", f"{_pct(v, 0.95):.1f}", f"{max(v):.1f}"] if v else ["-"] * 3
            )
            latency.append([name, m, f"{len(v)}/{len(recs)}", *cells])
        ok = [r for r in recs if "truth_ms" in r]
        if not ok:
            continue
        for m in METHODS:
            got = [r for r in ok if r[m + "_ms"] is not None]
            vs_delay = _stats([r[m + "_ms"] - r["delay_ms"] for r in got])
            vs_truth = _stats([r[m + "_ms"] - r["truth_ms"] for r in got])
            errors.append([name, m, f"{len(got)}/{len(recs)}", *vs_delay, *vs_truth])
        for r in ok:
            if r["wire_ms"] is not None and not r["onset_lost"]:
                worst = max(worst, (abs(r["wire_ms"] - r["truth_ms"]), name))
        up, down = Counter[str](), Counter[str]()
        for run in dirs:
            up.update(stream_stats(load(run / "agent.pcap").up))
            down.update(stream_stats(load(run / "caller.pcap").down))
        budget.append(
            [
                name,
                *_stats([r["sched_err_ms"] for r in ok]),
                *_stats([r["up_ms"] + r["down_ms"] for r in ok]),
                f"{max(abs(r['stamp_ms']) for r in ok):.3f}",
                f"{up['expected'] - up['received']}/{up['expected']}, {up['reordered']}",
                f"{down['expected'] - down['received']}/{down['expected']}, {down['reordered']}",
                str(sum(r["onset_lost"] for r in ok)),
            ]
        )
    out = "Turn latency, ms\n\n" + _table(["run", "method", "n", "p50", "p95", "max"], latency)
    if relay:
        out += "\nCarrier transit (in to out on its interface), ms\n\n"
        out += _table(["run", "stream", "packets", "p50", "p95", "max"], relay)
    if not errors:
        return out
    stat = ["mean", "p95 abs", "max abs"]
    miss, where = worst
    warn = (
        f"\nWire timing read up to {miss:.2f} ms off the truth ({where}), outside the "
        f"±{WIRE_MS} ms bar the cases' wire timings carry: this host held packets on their way "
        "between containers (docs/calibration.md, how the truth is known).\n"
        if miss > WIRE_MS
        else ""
    )
    return (
        out
        + "\nError, ms: measured - injected delay | measured - truth\n\n"
        + _table(["run", "method", "n", *stat, *stat], errors)
        + "\nTruth - delay = agent scheduling error + network (up + down), ms\n\n"
        + _table(
            [
                "run",
                *(f"agent {s}" for s in stat),
                *(f"network {s}" for s in stat),
                "max pcap vs SO_TIMESTAMPNS",
                "uplink lost/sent, late",
                "downlink lost/sent, late",
                "onset pkt lost",
            ],
            budget,
        )
        + warn
    )
