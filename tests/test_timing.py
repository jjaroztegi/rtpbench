import pytest

from rtpbench import analyze, detect, g711
from rtpbench.agent import HANGOVER_NS, Responder
from rtpbench.analyze import Capture, Timed, latencies, stream_stats
from rtpbench.rtp import FRAME, PTIME_NS, SAMPLE_NS, Packet
from rtpbench.voice import GATE, voice

PT = g711.PCMU
SIL = bytes([g711.SILENCE[PT]]) * FRAME


def pay(out: object) -> bytes:
    """A source's payload (these sources never pause or set their own header fields)."""
    assert isinstance(out, bytes)
    return out


def stream(pcm: list[int], t0: int, ptime: int = PTIME_NS) -> Timed:
    audio = g711.encode(PT, pcm)
    frames = [audio[i : i + FRAME].ljust(FRAME, SIL[:1]) for i in range(0, len(audio), FRAME)]
    return [(t0 + n * ptime, Packet(PT, n, n * FRAME, 1, False, f)) for n, f in enumerate(frames)]


def call(caller_end: int, onset: int, net_ns: int) -> Capture:
    """Caller speaks samples [800, caller_end); agent speaks from sample `onset` of its stream.

    Both streams start at t=0; the agent's packets reach the caller `net_ns` late.
    """
    up = stream([0] * 800 + voice((caller_end - 800) / 8000, 140) + [0] * 30000, 0)
    down = stream([0] * onset + voice(0.5, 210) + [0] * 8000, net_ns)
    return Capture(up, down)


def last_active(pcm: list[int]) -> int:
    return max(i for i, s in enumerate(g711.encode(PT, pcm)) if abs(g711.ulaw_decode(s)) >= GATE)


def test_wire_is_sample_accurate() -> None:
    cap = call(caller_end=9_003, onset=17_777, net_ns=3_000_000)
    end = 800 + last_active(voice((9_003 - 800) / 8000, 140))
    want = (17_777 - end) * SAMPLE_NS + 3_000_000
    assert latencies(cap, PT, "wire") == [want]
    assert latencies(cap, PT, "rtp") == [want]
    assert latencies(cap, PT, "concat") == [want]
    # packet granularity: off by the onset/end offsets within their packets
    (got,) = latencies(cap, PT, "packet")
    assert got is not None
    assert abs(got - want) < PTIME_NS


def test_lost_packet_shifts_concat_but_not_wire() -> None:
    cap = call(caller_end=9_003, onset=17_777, net_ns=0)
    want = latencies(cap, PT, "wire")
    del cap.down[50]  # a silent packet before the onset (packet 111)
    assert latencies(cap, PT, "wire") == want
    assert latencies(cap, PT, "rtp") == want
    (got,), (ref,) = latencies(cap, PT, "concat"), want
    assert got is not None
    assert ref is not None
    assert got == ref - PTIME_NS


def test_late_first_packet_skews_rtp_timeline() -> None:
    cap = call(caller_end=9_003, onset=17_777, net_ns=0)
    want = latencies(cap, PT, "wire")
    t, p = cap.down[0]
    cap.down[0] = (t + 7_000_000, p)  # anchor packet delayed by jitter
    assert latencies(cap, PT, "wire") == want
    (got,), (ref,) = latencies(cap, PT, "rtp"), want
    assert got is not None
    assert ref is not None
    assert got == ref + 7_000_000


def test_first_packet_overtaken() -> None:
    cap = call(caller_end=9_003, onset=17_777, net_ns=0)
    want = latencies(cap, PT, "wire")
    (t0, p0), (t1, p1) = cap.down[:2]
    cap.down[:2] = [(t0, p1), (t1, p0)]  # seq 1 arrives before seq 0
    assert latencies(cap, PT, "wire") == want
    # rtp anchors at the first packet to arrive (seq 1 at t0), so seq 0 sits 20 ms before it
    times = analyze.stream(cap.down, PT, "rtp").times
    assert times[:2] == [t0 - PTIME_NS, t0]  # not ~6 days later
    n = len(cap.down)
    assert stream_stats(cap.down) == {"received": n, "expected": n, "reordered": 1}


@pytest.mark.parametrize("delay", [0.3, 0.4567891, 1.29])
def test_agent_places_onset_at_the_injected_delay(delay: float) -> None:
    r = Responder(PT, seq0=65530, delays=[delay])
    utterance = g711.encode(PT, voice(0.5, 140))
    pkts = [utterance[i : i + FRAME] for i in range(0, len(utterance), FRAME)]
    arrival = 1_000_000_000
    for i, payload in enumerate(pkts + [SIL] * 20):
        r.on_packet(arrival + i * PTIME_NS + 37_000, Packet(PT, i, i * FRAME, 9, False, payload))
    assert r.pending is not None
    end = r.pending["end_ns"]
    assert (
        end - arrival - 37_000
        == (len(pkts) - 1) * PTIME_NS + (last_active(voice(0.5, 140)) % FRAME) * SAMPLE_NS
    )
    assert r.pending["target_ns"] - end == round(delay * 1e9) > HANGOVER_NS

    tick0 = arrival + 3_123_456  # sender clock unrelated to arrivals
    sent = b"".join(pay(r.source(n, tick0 + n * PTIME_NS)) for n in range(100))
    gate = g711.gate(PT, GATE)
    m = gate.search(sent)
    assert m is not None
    onset = tick0 + m.start() * SAMPLE_NS
    assert abs(onset - end - round(delay * 1e9)) <= SAMPLE_NS // 2
    turn = r.turns[0]
    assert turn["onset_seq"] == (65530 + m.start() // FRAME) & 0xFFFF
    assert turn["onset_off"] == m.start() % FRAME


def test_reordered_onset_counts_from_the_onset_packet() -> None:
    cap = call(caller_end=9_003, onset=17_777, net_ns=0)
    want = latencies(cap, PT, "wire")
    i = 17_777 // FRAME  # packet carrying the onset; the next one overtakes it by 5 ms
    (t1, p1), (t2, p2) = cap.down[i], cap.down[i + 1]
    cap.down[i], cap.down[i + 1] = (t2 - 25_000_000, p2), (t1, p1)
    assert latencies(cap, PT, "wire") == want


def test_speech_after_a_pause_starts_at_its_first_packet() -> None:
    """An agent that sends RTP only while it speaks: a second of speech, 3 s of nothing, and its
    next answer on the next sequence number, the timestamps not advanced."""
    down = stream(voice(1, 210) + voice(1, 210), 0)
    down[50:] = [(t + 3_000_000_000, p) for t, p in down[50:]]
    wire = analyze.stream(down, PT)
    (_, end), (start, _) = wire.detect(detect.gate)
    assert end <= start == 50 * FRAME
    assert wire.time(start, True) == down[50][0]
    assert len(analyze.stream(down, PT, "rtp").detect(detect.gate)) == 1  # no pause by its clock


@pytest.mark.parametrize("seq", [1040, 9_000, 40_000, 65_500])
def test_a_new_source_goes_on_after_the_one_before(seq: int) -> None:
    """An agent that starts a new RTP source mid-call (SSRC, seq and timestamps of its own):
    speech at 1 s, then at 6 s on the new source, wherever its seq falls."""

    def source(at_s: int, seq0: int, ssrc: int) -> Timed:
        pcm = [0] * 8000 + voice(0.5, 210) + [0] * 28_000
        return [
            (t, Packet(PT, (seq0 + p.seq) & 0xFFFF, p.ts, ssrc, False, p.payload))
            for t, p in stream(pcm, at_s * 1_000_000_000)
        ]

    old, new = source(0, 1000, 1), source(5, seq, 2)
    # the old source's last packet comes late, after the new one's first two, themselves swapped
    old[-1] = (new[1][0] + 1_000_000, old[-1][1])
    new[0], new[1] = (new[1][0], new[0][1]), (new[0][0], new[1][1])
    down = sorted(old + new, key=lambda x: x[0])
    st = analyze.stream(down, PT)
    onsets = [st.time(a, True) for a, _ in st.detect(detect.gate)]
    assert [round((t or 0) / 1e9, 1) for t in onsets] == [1.0, 6.0]
    assert [p for _, p in analyze.by_seq(down)] == [p for _, p in old + new]
    assert stream_stats(down) == {"received": len(down), "expected": len(down), "reordered": 2}


@pytest.mark.parametrize("size", [80, 160, 240, 480])
def test_an_agents_packets_may_have_any_length(size: int) -> None:
    """Speech at 1 s and 3 s from an agent that sends `size` samples a packet and ends its first
    answer on a short one; a packet before the second is lost."""
    pcm = [0] * 8000 + voice(0.5, 210) + [0] * 12_050 + voice(0.5, 210) + [0] * 8000
    audio = g711.encode(PT, pcm)
    down: Timed = []
    at = 0
    while at < len(audio):
        n = min(size, 12_050 - at) if at < 12_050 else size
        jitter = 3_000_000 * (len(down) % 2)
        seq = len(down)
        down.append((at * SAMPLE_NS + jitter, Packet(PT, seq, at, 1, False, audio[at : at + n])))
        at += n
    gate = g711.gate(PT, GATE)
    onsets = []
    for start in (8000, 24_050):  # each on the wire, from its packet
        i = start + next(iter(gate.finditer(audio[start:]))).start()
        t, p = next(x for x in reversed(down) if x[1].ts <= i)
        onsets.append(t + (i - p.ts) * SAMPLE_NS)
    del down[next(k for k, (_, p) in enumerate(down) if p.ts > 20_000)]
    st = analyze.stream(down, PT)
    spans = [s for s in st.detect(detect.gate) if s[1] - s[0] > 800]
    assert [st.time(a, True) for a, _ in spans] == onsets
    assert len(st.pcm) == len(pcm)
    assert analyze.stream(down, PT, "concat").times[-1] == down[0][0] + SAMPLE_NS * sum(
        len(p.payload) for _, p in down[:-1]
    )


def test_onset_in_the_last_half_sample_goes_to_the_next_packet() -> None:
    r = Responder(PT, seq0=10, delays=[0.5])
    r.pending = {"turn": 0, "target_ns": 5 * PTIME_NS + FRAME * SAMPLE_NS - 30_000}
    sent = b"".join(pay(r.source(n, n * PTIME_NS)) for n in range(8))
    m = g711.gate(PT, GATE).search(sent)
    assert m is not None
    assert m.start() == 6 * FRAME
    assert (r.turns[0]["onset_seq"], r.turns[0]["onset_off"]) == (16, 0)


def test_pacing_buffer_covers_a_slip_but_not_an_early_burst() -> None:
    """A sender that stalls one packet without advancing its timestamps runs 20 ms late from
    then on; one that sends its last packets early, or starts a new source, does not."""
    sent = [(n * PTIME_NS, Packet(PT, n, n * FRAME, 1, False, SIL)) for n in range(400)]
    slipped = sent[:200] + [(t + PTIME_NS, p) for t, p in sent[200:397]]
    burst = [(sent[396][0] + PTIME_NS + k * 1000, p) for k, (_, p) in enumerate(sent[397:])]
    jitter, late = analyze.pacing(slipped + burst) or (0.0, 0.0)
    assert jitter < 0.1  # one stall in 400 packets
    assert late == pytest.approx(20)
    renumbered = [(t, Packet(PT, p.seq, p.ts, 2, False, SIL)) for t, p in slipped[200:]]
    assert analyze.pacing(sent[:200] + renumbered) == (0.0, 0.0)
    assert analyze.pacing(sent[:49]) is None


def test_pacing_starts_afresh_where_the_timestamps_jump() -> None:
    """A B2BUA's first packets on its own clock, then the bridged leg's timestamps on the same
    SSRC and sequence: an even stream, not one late by the jump."""
    own = [(n * PTIME_NS, Packet(PT, n, 160 * (n + 1), 1, False, SIL)) for n in range(2)]
    base = 1_234_567_890
    bridged = [
        (n * PTIME_NS, Packet(PT, n, base + (n - 2) * FRAME, 1, False, SIL)) for n in range(2, 300)
    ]
    assert analyze.pacing(own + bridged) == (0.0, 0.0)
