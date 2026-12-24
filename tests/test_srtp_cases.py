"""What the SRTP codec-change cases judge, from packets built here: which key, suite and rollover
counter each side used, and what a packet that proves nothing does to the verdict."""

import array
import socket
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import product
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

import pytest

from rtpbench import ROOT, analyze, caller, cases, g711, pcap, rtp, sip, srtp
from rtpbench.agent import serve
from rtpbench.caller import Session
from rtpbench.cases import Result, Wire

S, T = list(srtp.SUITES)[:2]
MS = 1_000_000
CHANGE = 50  # packets each side sends before the 2xx to the re-INVITE, at 1 s
with wave.open(str(ROOT / "corpus" / "human-en-dr-0.wav")) as f:
    SPEECH = g711.encode(g711.PCMA, list(array.array("h", f.readframes(8000))))


def body(
    pt: int,
    key: bytes,
    suite: str = S,
    tag: int = 1,
    port: int = 4000,
    ip: str = "10.0.0.1",
    more: tuple[str, ...] = (),
) -> bytes:
    return sip.sdp(ip, port, [pt], crypto=[srtp.line(tag, suite, key), *more])


@dataclass(frozen=True)
class Sent:
    """One packet as its side sends it, tick n of the call."""

    up: bool
    n: int
    key: bytes
    index: int
    ssrc: int
    suite: str = S
    late_ms: int = 0
    ts: int | None = None  # else its tick's
    pad: int = 0
    corrupt: bool = False
    rtcp: bool = False

    def gram(self) -> pcap.Datagram:
        start, words = (100, 10) if self.up else (150, 50)  # the question, then the reply
        pt = g711.PCMU if self.n < CHANGE else g711.PCMA
        at = self.n - start
        said = SPEECH[at * 160 : (at + 1) * 160] if 0 <= at < words else b""
        payload = said or bytes([g711.SILENCE[pt]]) * 160
        ts = self.n * 160 if self.ts is None else self.ts
        packet = rtp.pack(pt, self.index & 0xFFFF, ts, self.ssrc, payload)
        if self.pad:
            packet = bytes([packet[0] | 0x20]) + packet[1:] + bytes(self.pad - 1)
            packet += bytes([self.pad])
        data = srtp.Context(self.suite, self.key).protect(packet, self.index)
        if self.rtcp:
            data = data[:1] + bytes([200]) + data[2:]
        if self.corrupt:
            data = data[:-1] + bytes([data[-1] ^ 1])
        ends = ("a", 4000, "b", 1) if self.up else ("b", 1, "a", 4000)
        return pcap.Datagram((self.n * 20 + self.late_ms) * MS, *ends, data)


@dataclass
class Call:
    """A call whose codec changes at 1 s: the caller's key goes from A to B, the agent's from C
    to D; `edit` changes what is sent."""

    a: bytes = field(default_factory=lambda: srtp.master()[S])
    b: bytes = field(default_factory=lambda: srtp.master()[S])
    c: bytes = field(default_factory=lambda: srtp.master()[S])
    d: bytes = field(default_factory=lambda: srtp.master()[S])
    up0: int = 100
    down0: int = 100
    answer: dict[str, Any] = field(default_factory=dict)  # `body` of the answer to the re-INVITE
    offer: dict[str, Any] = field(default_factory=dict)  # and of the re-INVITE
    outbound: ClassVar[bool] = False  # the agent placed it; each side counts its own CSeq from 1

    def messages(self) -> list[tuple[int, bool, sip.Message]]:
        offer, answer = body(0, self.a), body(0, self.c)
        if self.outbound:
            offer, answer = answer, offer
        first, change = (
            sip.Message(
                "INVITE sip:agent@x SIP/2.0",
                [("Via", f"SIP/2.0/UDP x;branch=z9hG4bK{n}"), ("CSeq", f"{cseq} INVITE")],
                sdp,
            )
            for n, cseq, sdp in (
                (1, 1, offer),
                (2, 1 if self.outbound else 2, body(8, self.b, **self.offer)),
            )
        )
        ok = sip.response(first, 200, "OK", "t", answer)
        taken = sip.response(change, 200, "OK", "t", body(8, self.d, **self.answer))
        ours = not self.outbound
        msgs = [(0, ours, first), (1, not ours, ok), (999 * MS, True, change)]
        return [*msgs, (1000 * MS - 1, False, taken)]

    def wire(
        self,
        edit: Callable[[Sent], Sent | None] = lambda s: s,
        more: tuple[tuple[int, bool, sip.Message], ...] = (),
    ) -> Wire:
        """`more`: messages after the re-INVITE."""
        msgs = sorted([*self.messages(), *more], key=lambda m: m[0])
        sent = []
        for n in range(200):
            old = n < CHANGE
            sent.append(Sent(True, n, self.a if old else self.b, self.up0 + n, 1))
            sent.append(Sent(False, n, self.c if old else self.d, self.down0 + n, 2))
        grams = sorted((x.gram() for s in sent if (x := edit(s))), key=lambda g: g.t_ns)
        cap = analyze.split(grams, ("a", 4000), srtp.Negotiation([m[1:] for m in msgs]))
        said = [{"speech": [(100 * 160, 110 * 160)]}]
        log = {"pt": 8, "ssrc": 1, "srtp": S, "seq0": self.up0 & 0xFFFF, "said": said}
        log["outbound"] = self.outbound
        return Wire(log, None, msgs, cap.up, cap.down, up_auth=cap.up_auth, down_auth=cap.down_auth)

    def judged(self, edit: Callable[[Sent], Sent | None] = lambda s: s) -> Result:
        return judge(self.wire(edit))


@pytest.fixture(params=[False, True], ids=["inbound", "outbound"])
def either_way(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every `Call`, placed by the caller and by the agent."""
    monkeypatch.setattr(Call, "outbound", request.param)


def judge(w: Wire, case: str = "codec-change-key") -> Result:
    w.log["case"] = case
    with mock.patch.object(cases, "load", return_value=w):
        return cases.judge.__wrapped__(Path())


def notes(r: Result) -> list[str]:
    return [c.name for c in r.checks if not c.ok]


@pytest.mark.usefixtures("either_way")
def test_both_sides_on_their_new_keys_pass() -> None:
    r = Call().judged()
    assert (r.verdict, notes(r)) == ("pass", [])


@pytest.mark.usefixtures("either_way")
def test_a_caller_still_on_its_old_key_proves_nothing() -> None:
    """The agent may have heard the question because the key never changed."""
    call = Call()
    r = call.judged(lambda s: replace(s, key=call.a) if s.up else s)
    assert r.verdict == "inconclusive"
    assert notes(r) == [
        "caller's SRTP is under the key in force",
        "caller's question went out under its accepted key",
    ]


def test_a_caller_packet_that_does_not_authenticate_proves_nothing() -> None:
    assert Call().judged(lambda s: replace(s, corrupt=s.up and s.n == 95)).verdict == "inconclusive"


@pytest.mark.usefixtures("either_way")
def test_a_new_salt_is_no_new_master_key() -> None:
    call = Call()
    call.b = call.a[: srtp.KEY] + call.b[srtp.KEY :]
    r = call.judged()
    assert (r.verdict, notes(r)) == ("inconclusive", ["re-INVITE offers a new master key"])


@pytest.mark.usefixtures("either_way")
def test_a_key_used_before_it_was_offered_fails() -> None:
    call = Call()
    r = call.judged(lambda s: replace(s, key=call.d) if not s.up and s.n == 10 else s)
    assert (r.verdict, notes(r)) == ("fail", ["agent's SRTP is under the key in force"])
    assert r.checks[0].detail.startswith("1 of 200 ")  # and it is no switch to that key


@pytest.mark.usefixtures("either_way")
def test_an_agent_on_its_old_key_fails_even_once_and_padded() -> None:
    """Padding is read after decrypting: before, its length byte is ciphertext, and a packet
    whose byte happened to be too large was in no count at all."""
    call = Call()

    def stale(s: Sent) -> Sent:
        return s if s.up or s.n != 95 else replace(s, key=call.c, pad=hidden)

    one = Sent(False, 95, call.c, call.down0 + 95, 2)
    hidden = next(n for n in range(1, 80) if not rtp.parse(replace(one, pad=n).gram().payload))
    r = call.judged(stale)
    assert notes(r) == ["agent's SRTP is under the key in force"]
    assert r.verdict == "fail"


def test_an_agent_packet_that_does_not_authenticate_fails_but_not_its_rtcp() -> None:
    assert Call().judged(lambda s: replace(s, corrupt=not s.up and s.n == 95)).verdict == "fail"
    w = Call().wire(lambda s: replace(s, rtcp=not s.up and s.n == 95))
    assert (judge(w).verdict, w.unopened) == ("pass", 0)


def test_authentication_failures_reach_every_cases_verdict() -> None:
    r = judge(Call().wire(lambda s: replace(s, corrupt=s.n == 3)), "seq-wrap")
    assert [(c.name, c.ok, c.detail) for c in r.checks if "authenticates" in c.name] == [
        ("agent's SRTP authenticates", False, "1 of 200 packets do not"),
        ("caller's SRTP authenticates", None, "1 of 200 packets do not"),
    ]


@pytest.mark.parametrize("answer", [{"tag": 7}, {"suite": T}])
def test_an_answer_that_takes_no_offered_line_fails(answer: dict[str, Any]) -> None:
    """RFC 4568 5.1.3: the answer echoes the tag and suite of a line of the offer."""
    call = Call(answer=answer)
    if "suite" in answer:
        call.d = srtp.master()[T]
    suite = answer.get("suite", S)
    r = call.judged(lambda s: s if s.up or s.n < CHANGE else replace(s, suite=suite))
    assert r.verdict == "fail"
    assert notes(r)[0] == "agent's SDP answer takes an SRTP line of the offer"


@pytest.mark.parametrize("ssrc", [2, 3])
def test_a_late_packet_from_before_the_change_is_not_judged(ssrc: int) -> None:
    """Its sequence and timestamp, not when it came, say it was sent before; one sent long after
    the change on the old key is no late packet, though it comes no later."""
    call = Call()

    def late(s: Sent) -> Sent:
        if not s.up and s.n >= CHANGE:
            return replace(s, ssrc=ssrc)
        return replace(s, late_ms=600) if not s.up and s.n == CHANGE - 1 else s

    assert call.judged(late).verdict == "pass"

    def stale(s: Sent) -> Sent:
        return s if s.up or not 80 <= s.n < 90 else replace(s, key=call.c)

    assert call.judged(stale).verdict == "fail"


def test_an_agent_switches_keys_once_and_soon() -> None:
    """Its first packets after the answer may still be under the old key, none after one under
    the new; and a clock that stood still in a silence does not make the next ones old."""
    call = Call()

    def old(first: int, last: int, stopped: int = 0) -> str:
        def edit(s: Sent) -> Sent | None:
            if s.up or s.n < CHANGE:
                return s
            if s.n < CHANGE + stopped:
                return None
            s = replace(s, index=s.index - stopped, ts=(s.n - stopped) * 160)
            return replace(s, key=call.c) if first <= s.n <= last else s

        return call.judged(edit).verdict

    assert old(50, 53) == "pass"
    assert old(52, 54) == "fail"
    assert old(90, 90, stopped=60) == "pass"  # not sent
    assert old(110, 110, stopped=60) == "fail"
    assert old(90, 90, stopped=40) == "inconclusive"  # or lost packets after it, and it was late
    assert old(90, 149, stopped=40) == "fail"


@pytest.mark.parametrize(("moved", "verdict"), [(True, "pass"), (False, "fail")])
def test_a_new_key_at_a_new_address_starts_a_new_rollover_counter(
    moved: bool, verdict: str
) -> None:
    """RFC 4568 7.1.4; at the same address it goes on (RFC 3711 3.3.1)."""
    call = Call(down0=65536 - 25, answer={"port": 4002} if moved else {})
    r = call.judged(
        lambda s: s if s.up or s.n < CHANGE else replace(s, index=(call.down0 + s.n) & 0xFFFF)
    )
    assert r.verdict == verdict
    assert ("agent's SRTP authenticates" in notes(r)) != moved


def wrap_verdicts(w: Wire) -> tuple[str, str]:
    return judge(w, "codec-change-wrap").verdict, judge(w, "seq-wrap").verdict


def wrapping(**options: Any) -> Call:
    """A call whose caller wraps before the change, unless `up0` says else, and keeps its key."""
    key = srtp.master()[S]
    options = {"up0": 65536 - 25} | options
    return Call(a=key, b=key, **options)


@pytest.mark.usefixtures("either_way")
def test_a_wrap_is_a_high_seq_then_a_low_one_of_one_source() -> None:
    assert wrap_verdicts(wrapping(up0=100).wire()) == ("inconclusive", "inconclusive")
    assert wrap_verdicts(wrapping().wire()) == ("pass", "pass")

    def lossy(s: Sent) -> Sent | None:
        if s.up and s.n in (24, 25):  # either side of it
            return None
        return replace(s, late_ms=80) if s.up and s.n == 23 else s

    assert wrap_verdicts(wrapping().wire(lossy)) == ("pass", "pass")

    def another(s: Sent) -> Sent:  # high on one source, then low on the next: neither wrapped
        return replace(s, ssrc=1 if s.n >= 25 else 9, index=s.index & 0xFFFF) if s.up else s

    assert wrap_verdicts(wrapping().wire(another)) == ("inconclusive", "inconclusive")

    def wrapped(s: Sent) -> Sent:  # and here only the first did
        if not s.up:
            return s
        return replace(s, ssrc=9) if s.n < 45 else replace(s, index=100 + s.n)

    w = wrapping(up0=65536 - 25).wire(wrapped)
    w.log["seq0"] = 100
    assert wrap_verdicts(w) == ("inconclusive", "inconclusive")

    plain = wrapping().wire(another)
    del plain.log["srtp"]
    assert cases.check_seq_wrap(plain).verdict == "inconclusive"
    plain = wrapping().wire()
    del plain.log["srtp"]
    assert cases.check_seq_wrap(plain).verdict == "pass"
    plain.up = [(t, replace(p, seq=p.seq & 0xFF)) for t, p in plain.up]
    assert not cases._wrapped(plain, 2000 * MS, "the question").ok


def test_a_wrap_not_sent_at_rollover_counter_1_is_not_one() -> None:
    call = wrapping()
    w = call.wire(lambda s: replace(s, index=s.index & 0xFFFF) if s.up else s)
    assert "fail" not in wrap_verdicts(w)
    assert "pass" not in wrap_verdicts(w)


WRAPS = {"before": 65536 - 25, "after": 65536 - 75, "none": 100}  # the seq a side starts at


@pytest.mark.usefixtures("either_way")
@pytest.mark.parametrize(
    ("key", "moved", "lines", "wrap", "late", "missing"),
    list(
        product(
            (  # the agent's in its answer; a salt of its own makes no new master key
                "new",
                "kept",
                "kept, new salt",
                "the caller's",
                "the caller's, new salt",
                "the caller's old",
            ),
            (False, True),  # its media address
            (1, 2),  # a=crypto lines in the answer
            WRAPS,  # when the agent's seq wraps, of the change
            ("none", "before", "after"),  # one old-key packet that comes late, or is sent late
            (False, True),  # the start of the agent's stream, up to its wrap, from the capture
        )
    ),
)
def test_every_answer_by_what_was_really_sent(
    key: str, moved: bool, lines: int, wrap: str, late: str, missing: bool
) -> None:
    call = Call(down0=WRAPS[wrap])
    whose = {"new": call.d, "kept": call.c, "the caller's": call.b, "the caller's old": call.a}
    call.d = whose[key.removesuffix(", new salt")][: srtp.KEY] + call.d[srtp.KEY :]
    if key in whose:
        call.d = whose[key]
    call.answer = {"port": 4002} if moved else {}
    if lines == 2:
        call.answer["more"] = (srtp.line(2, S, srtp.master()[S]),)
    dropped = {"before": 25, "after": 75, "none": 10}[wrap] if missing else 0
    lowest: dict[bool, int] = {}  # of the agent's captured packets, by endpoint: the new one?

    def edit(s: Sent) -> Sent | None:
        if s.up:
            return s
        new = moved and s.n >= CHANGE
        if late == "after" and s.n == 80:
            s, new = replace(s, key=call.c), False
        elif late == "before" and s.n == CHANGE - 1:
            s = replace(s, late_ms=600)
        elif s.n < dropped:
            return None
        if new and wrap == "before":  # its counter starts at 0 again
            s = replace(s, index=s.index & 0xFFFF)
        lowest[new] = min(s.index, lowest.get(new, s.index))
        return s

    r = call.judged(edit)
    broken = []
    if lines == 2:
        broken.append("agent's SDP answer accepts one SRTP line")
    if "caller" in key:
        broken.append("agent's SRTP master key is not the other side's")
    if moved and "kept" in key:
        broken.append("agent's new media address has a new SRTP master key")
    assert [n for n in notes(r) if "SDP" in n or "master key" in n] == broken
    undated = moved and wrap == "after" and missing  # nothing else is left of the old endpoint
    if broken or (late == "after" and key != "kept" and not undated):
        expected = "fail"
    elif max(lowest.values()) >= 65536 or (late == "after" and key != "kept"):
        expected = "inconclusive"
    else:
        expected = "pass"
    assert r.verdict == expected, notes(r)


@pytest.mark.usefixtures("either_way")
@pytest.mark.parametrize(
    ("key", "ssrc", "wrap", "reordered", "missing"),
    list(
        product(
            ("kept", "new", "of another suite"),  # the caller's, with the change
            ("kept", "new"),
            WRAPS,
            (False, True),  # the last packet before the wrap comes just before the re-INVITE
            (False, True),  # the caller's packets before the wrap, from the capture
        )
    ),
)
def test_every_wrap_by_what_was_really_sent(
    key: str, ssrc: str, wrap: str, reordered: bool, missing: bool
) -> None:
    call = wrapping(up0=WRAPS[wrap])
    if key == "new":
        call.b = srtp.master()[S]
    elif key == "of another suite":  # with as long a key, and the same
        call.offer = call.answer = {"suite": T}
    last = 65535 - call.up0
    seen = set()

    def edit(s: Sent) -> Sent | None:
        if s.n >= CHANGE and key == "of another suite":
            s = replace(s, suite=T)
        if not s.up:
            return s
        if reordered and s.n == last < CHANGE:
            s = replace(s, late_ms=998 - 20 * s.n)
        elif missing and s.n <= last < 100:
            return None
        if s.n >= CHANGE and ssrc == "new":
            s = replace(s, ssrc=9, index=500 + s.n)
        if s.n < CHANGE:
            seen.add(s.index >> 16)
        return s

    w = call.wire(edit)
    if ssrc == "new":
        w.log |= {"ssrc": 9, "seq0": 500}
    r = judge(w, "codec-change-wrap")
    proven = key == ssrc == "kept" and seen == {0, 1}
    assert r.verdict == ("pass" if proven else "inconclusive"), notes(r)
    kept = "caller kept its SSRC, SRTP suite and key" not in notes(r)
    assert kept == (key == ssrc == "kept" and bool(seen))


def exchange(
    n: int, t: int, sent: bool, offer: bytes, status: int, answer: bytes, early: bytes = b""
) -> tuple[tuple[int, bool, sip.Message], ...]:
    """A re-INVITE at `t` ms by the caller (`sent`) or the agent, answered 5 ms later."""
    via, cseq = ("Via", f"SIP/2.0/UDP x;branch=z9hG4bK{n}"), ("CSeq", f"{n} INVITE")
    req = sip.Message("INVITE sip:x SIP/2.0", [via, cseq], offer)
    msgs = [(t * MS, sent, req)]
    if early:
        msgs.append(((t + 2) * MS, not sent, sip.response(req, 183, "Progress", "t", early)))
    msgs.append(((t + 5) * MS, not sent, sip.response(req, status, "X", "t", answer)))
    return tuple(msgs)


@pytest.mark.usefixtures("either_way")
@pytest.mark.parametrize(
    ("second", "key", "uses", "copy", "early"),
    list(
        product(
            ("the agent's", "the caller's", "resume", "refused"),
            ("new", "kept", "first", "salt"),  # the agent's in it
            ("agreed", "superseded", "proposed"),  # what the agent then sends under
            (False, True),  # both 200s before come again after it
            (False, True),  # the agent answers in a 183 first
        )
    ),
)
def test_every_second_negotiation_by_the_key_in_force(
    second: str, key: str, uses: str, copy: bool, early: bool
) -> None:
    """RFC 3264 8: the latest answer holds; RFC 3261 14.1: a refused offer, 183 or not, leaves
    the session as it was. A key answered before still opens nothing new."""
    call = Call()
    fresh = srtp.master()[S]
    e = {
        "new": fresh,
        "kept": call.d,
        "first": call.c,
        "salt": call.d[: srtp.KEY] + fresh[srtp.KEY :],
    }
    theirs, ours = body(8, e[key]), body(8, call.b)
    if second == "resume":
        held = [sdp.replace(b"sendrecv", b"inactive") for sdp in (body(8, call.d), ours)]
        more = exchange(3, 2200, False, held[0], 200, held[1])
        more += exchange(4, 2400, False, theirs, 200, ours)
    elif second == "the agent's":
        more = exchange(3, 2400, False, theirs, 200, ours)
    else:
        status, final = (491, b"") if second == "refused" else (200, theirs)
        more = exchange(3, 2400, True, ours, status, final, theirs if early else b"")
    if copy:
        first, taken = call.messages()[1][1:], call.messages()[3][1:]
        more += ((2500 * MS, *first), (2510 * MS, *taken))
    agreed = call.d if second == "refused" else e[key]
    used = {"agreed": agreed, "superseded": call.d, "proposed": e[key]}[uses]

    def edit(s: Sent) -> Sent | None:
        if second == "resume" and 111 <= s.n <= 120:
            return None
        return replace(s, key=used) if not s.up and s.n > 120 else s

    r = judge(call.wire(edit, more))
    assert r.verdict == ("pass" if used == agreed else "fail"), notes(r)


def test_a_key_answered_in_a_183_holds_until_the_final_response() -> None:
    call, new = Call(), srtp.master()[S]

    def judged(first: int, last: int, status: int) -> str:
        final = body(8, call.d) if status == 200 else b""
        more = [*exchange(3, 2400, True, body(8, call.b), status, final, body(8, new))]
        more[2] = (3400 * MS, *more[2][1:])
        ring = lambda s: replace(s, key=new) if not s.up and first <= s.n <= last else s  # noqa: E731
        return judge(call.wire(ring, tuple(more))).verdict

    for status in (200, 488):  # with another key in the 200
        assert judged(125, 165, status) == "pass"
        assert judged(125, 199, status) == "fail"
        assert judged(60, 80, status) == "fail"  # before it was offered


def test_a_refused_offer_leaves_no_key_behind() -> None:
    """Not to open packets with, nor as one that its side has used."""
    call, new, ours = Call(), srtp.master()[S], srtp.master()[S]
    more = exchange(3, 2400, True, body(8, ours), 488, b"", body(8, new, port=4002))
    again = exchange(4, 2600, True, body(8, call.b), 200, body(8, new, port=4004))
    n = srtp.Negotiation([m[1:] for m in [*call.messages(), *more]])
    assert (True, "3") not in n.lines
    for up, key in ((True, ours), (False, new)):
        data = Sent(up, 160, key, 260, 1).gram().payload
        assert n.sides[up].open(data) is None
        assert n.sides[up].open(data, early=True) is not None
    assert srtp.Negotiation([m[1:] for m in [*call.messages(), *more, *again]]).faults == []
    # nor its rollover counters, for the same address agreed on later
    again = exchange(4, 2600, True, body(8, call.b), 200, body(8, new, port=4002))
    n = srtp.Negotiation([m[1:] for m in [*call.messages(), *more, *again]])
    states = [c.state for c in (*n.sides[False].early.values(), *n.sides[False].contexts.values())]
    assert len({id(state) for state in states}) == 3


def test_a_200_after_a_refusal_still_counts() -> None:
    """The agent may not send it (RFC 3261 17.2.1), but the caller goes by it; a 183 or another
    refusal that comes late is a copy."""
    call, new = Call(), srtp.master()[S]
    more = list(exchange(3, 2400, True, body(8, call.b), 503, b"", body(8, new)))
    copies = [m[1:] for m in more[1:]]
    msgs = [m[1:] for m in [*call.messages(), *more]] + copies
    n = srtp.Negotiation(msgs)
    assert [(x.agreed, x.ended) for x in n.terms[False][2:]] == [(None, 6)]
    msgs.append((False, sip.response(more[0][2], 200, "OK", "t", body(8, new))))
    n = srtp.Negotiation(msgs)
    assert n.lines[True, "3"][False] == (1, S, new)
    assert n.terms[False][-1].agreed == len(msgs) - 1


@pytest.mark.parametrize("secured", [True, False])
@pytest.mark.parametrize(("lost", "verdict"), [(0, "pass"), (32, "inconclusive")])
def test_late_packets_before_a_gap_may_be_old(secured: bool, lost: int, verdict: str) -> None:
    def edit(s: Sent) -> Sent | None:
        if s.up or s.n not in range(CHANGE - 2, CHANGE + lost):
            return s
        return replace(s, late_ms=600) if s.n < CHANGE else None

    w = Call().wire(edit)
    if not secured:
        del w.log["srtp"]
        w.up_auth, w.down_auth = [], []
        for t, _, m in w.msgs:
            m.body = sip.sdp("10.0.0.1", 4000, [g711.PCMU if t < 900 * MS else g711.PCMA])
    assert judge(w, "codec-change").verdict == verdict


def test_media_under_a_second_line_of_the_answer_fails() -> None:
    call = Call()
    other = srtp.master()[S]
    call.answer = {"more": (srtp.line(7, S, other),)}
    r = call.judged(lambda s: s if s.up or s.n < CHANGE else replace(s, key=other))
    assert r.verdict == "fail"
    assert notes(r)[:2] == [
        "agent's SDP answer accepts one SRTP line",
        "agent's SRTP authenticates",
    ]


def test_an_old_key_after_two_changes_is_not_new_at_a_new_address() -> None:
    """RFC 4568 7.1.4, for the port and the IP address; a hold (0.0.0.0) is no move, and a copy
    of an answer, or the answer again in a 200 after a 183, no answer of its own."""
    ours, one, two = (srtp.master()[S] for _ in range(3))

    def faults(*answers: bytes) -> list[str]:
        msgs: list[tuple[bool, sip.Message]] = []
        for n, answer in enumerate(answers):
            invite = sip.Message("INVITE x SIP/2.0", [("CSeq", f"{n} INVITE")], body(0, ours))
            replies = [sip.response(invite, k, "X", "t", answer) for k in (183, 200, 200)]
            msgs += [(True, invite), *((False, m) for m in replies)]
        msgs.append(msgs[3])  # a late copy of the first 200
        return [f.name for f in srtp.Negotiation(msgs).faults]

    first, second = body(0, one), body(0, two)
    assert faults(first, second, body(0, one)) == []
    assert faults(first, second, body(0, srtp.master()[S], port=4002)) == []
    broken = ["agent's new media address has a new SRTP master key"]
    assert faults(first, second, body(0, one, port=4002)) == broken
    assert faults(first, second, body(0, two, ip="10.0.0.9")) == broken
    assert faults(first, body(0, one, ip="0.0.0.0"), first) == []


def test_an_offer_in_a_2xx_is_answered_in_the_ack() -> None:
    """A re-INVITE without SDP (RFC 3261 14.1): the agent moves, and the caller answers."""
    ours, theirs, moved = (srtp.master()[S] for _ in range(3))
    invites = [sip.Message("INVITE x SIP/2.0", [("CSeq", f"{n} INVITE")]) for n in (1, 2, 3)]
    invites[0].body = body(0, ours)
    ack = sip.Message("ACK x SIP/2.0", [("CSeq", "3 ACK")], body(0, ours, tag=4))
    offer = body(0, moved, tag=4, port=4002)
    refused = sip.response(invites[1], 488, "No", "t", body(0, ours, port=4006))
    msgs = [
        (True, invites[0]),
        (False, sip.response(invites[0], 200, "OK", "t", body(0, theirs))),
        (True, invites[1]),
        (False, refused),  # what it could take, no answer
        (True, invites[2]),
        (False, sip.response(invites[2], 200, "OK", "t", offer)),
        (False, sip.response(invites[2], 200, "OK", "t", offer)),
        (True, ack),
    ]
    n = srtp.Negotiation(msgs)
    assert n.faults == []
    assert n.lines[True, "3"] == {True: (4, S, ours), False: (4, S, moved)}
    assert [len(n.sides[k].contexts) for k in (True, False)] == [1, 2]


def test_a_counter_that_goes_on_at_a_new_address_fails_by_name() -> None:
    r = Call(down0=65536 - 25, answer={"port": 4002}).judged()
    assert r.verdict == "fail"
    assert notes(r) == ["agent's rollover counter is 0 at its new media address"]


@pytest.mark.parametrize("name", ["seq-wrap", "codec-change-wrap"])
def test_the_wrap_cases_dial_near_the_wrap(name: str) -> None:
    dialled = []

    def dial(**options: Any) -> Session:
        dialled.append(options)
        raise sip.SipError("enough")

    with pytest.raises(sip.SipError):
        cases.CASES[name].script(dial, 1, {})
    assert 0 < 65536 - dialled[0]["seq0"] <= 500  # within 10 s


@pytest.fixture
def secure(monkeypatch: pytest.MonkeyPatch) -> tuple[Session, bytes, socket.socket]:
    """A session on SRTP whose agent is a socket, sending media to it; the agent's key."""
    monkeypatch.setenv("RTPBENCH_SRTP", S)
    far = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    far.bind(("127.0.0.1", 0))
    far.settimeout(2)
    s = Session(f"sip:agent@127.0.0.1:{far.getsockname()[1]}", (g711.PCMU,))
    far.recv(65535)  # the INVITE
    key = srtp.master()[S]
    s.addr = far.getsockname()
    s._srtp(sip.parse_sdp(sip.sdp(*s.addr, [0], crypto=[srtp.line(1, S, key)])), answer=True)
    return s, key, far


def answering(s: Session, monkeypatch: pytest.MonkeyPatch, sdp: Callable[[], bytes]) -> None:
    """The agent takes the next re-INVITE with `sdp`."""

    def send(req: sip.Message) -> None:
        if req.method == "INVITE":
            ok = sip.response(req, 200, "OK", "t", sdp())
            ok.headers.append(("Contact", "<sip:agent@127.0.0.1>"))
            monkeypatch.setattr(s.dialog, "recv", lambda _: replies.pop() if replies else None)
            replies.append(ok)

    replies: list[sip.Message] = []
    monkeypatch.setattr(s.dialog, "send", send)


@pytest.mark.parametrize("moves", [True, False])
def test_media_goes_on_under_the_new_key_to_the_answers_address(
    moves: bool,
    secure: tuple[Session, bytes, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent's rollover counters start again only if it moved."""
    s, _, far = secure
    there = far
    if moves:
        there = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        there.bind(("127.0.0.1", 0))
        there.settimeout(2)
    theirs = srtp.master()[S]
    line = [srtp.line(1, S, theirs)]
    ip, port = there.getsockname()
    answering(s, monkeypatch, lambda: sip.sdp(ip, port, [8], crypto=line))
    assert s.tx is not None
    assert s.rx is not None
    s.rx.state[7] = (1, 5)
    old = s.tx.master
    s.start(lambda n, t: bytes(160), lambda t, p: None)
    try:
        far.recv(2048)
        s.reinvite(pt=g711.PCMA, rekey=True)
        got = [there.recv(2048) for _ in range(8)]
    finally:
        assert s.media is not None
        for t in s.media:
            t.stop.set()
            t.join()
    assert s.tx.master != old
    new = srtp.Context(S, s.tx.master)
    opened = [new.open(data) is not None for data in got]
    assert opened[-1]
    assert opened == sorted(opened)  # at the same address, those from before the 2xx come first
    assert all(opened) or not moves
    assert (s.rx.master, s.rx.state) == (theirs, {} if moves else {7: (1, 5)})


@pytest.mark.parametrize("secured", [True, False])
def test_a_copy_of_a_200_or_of_a_request_changes_nothing(
    secured: bool, secure: tuple[Session, bytes, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old one, after the agent has moved on: it is answered as before, and that is all."""
    s, _, _ = secure
    if not secured:
        s.offered, s.suite, s.tx, s.rx = [], None, None, None
    sent: list[sip.Message] = []
    monkeypatch.setattr(s.dialog, "send", sent.append)

    def reply(req: sip.Message, status: int, reason: str, content: bytes) -> None:
        sent.append(sip.response(req, status, reason, "t", content))

    monkeypatch.setattr(s.dialog, "reply", reply)
    call_id = ("Call-ID", s.dialog.call_id)

    def sdp(port: int) -> bytes:
        key = [srtp.line(1, S, srtp.master()[S])] if secured else None
        return sip.sdp("127.0.0.1", port, [0], crypto=key)

    def comes(m: sip.Message) -> None:
        monkeypatch.setattr(s.dialog, "recv", lambda _: m)
        s.pump(0)

    def request(line: str, n: int, content: bytes) -> sip.Message:
        via = ("Via", f"SIP/2.0/UDP x;branch=z9hG4bKagent{line}{n}")
        cseq = ("CSeq", f"{n} {line}")
        return sip.Message(f"{line} sip:x SIP/2.0", [via, cseq, call_id], content)

    old = []
    for n, offer in enumerate((sdp(9), b"")):  # ours, and one that asks the agent to offer
        req = s.dialog.request("INVITE", offer)
        s.invites[req.branch] = req
        old.append(sip.response(req, 200, "OK", "t", sdp(5000 + n)))
        comes(old[-1])
        assert s.addr[1] == 5000 + n
    old.append(request("INVITE", 7, sdp(5002)))  # the agent's own, and its answer to ours
    comes(old[-1])
    comes(request("INVITE", 8, b""))
    old.append(request("ACK", 8, sdp(5003)))
    comes(old[-1])
    assert s.addr[1] == 5003
    comes(request("INVITE", 9, sdp(5004)))
    now = s.addr, s.rx and s.rx.master, s.tx and s.tx.master
    assert s.addr[1] == 5004
    before, sent[:] = [m.body for m in sent], []
    for m in old:
        comes(m)
    assert (s.addr, s.rx and s.rx.master, s.tx and s.tx.master) == now
    assert [(m.method or m.status, m.body) for m in sent] == [
        ("ACK", b""),
        ("ACK", before[1]),
        (200, before[2]),
    ]
    assert before[1]


def test_a_packet_built_ahead_goes_out_under_the_key_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new = (srtp.Context(S, srtp.master()[S]) for _ in range(2))
    sent: list[bytes] = []

    class Sock:
        def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
            sent.append(data)
            sender.stop.set()

    class Clock:
        def sleep_until(self, t: int) -> None:
            sender.srtp = new  # the 2xx comes while the packet waits for its tick

    sender = rtp.Sender(
        Sock(),  # type: ignore[arg-type]
        ("x", 1),
        0,
        lambda n, t: bytes(160),
        0,
        5,
        7,
        clock=Clock(),  # type: ignore[arg-type]
        srtp=old,
    )
    sender.run()
    assert new.open(sent[0]) is not None


@pytest.mark.parametrize("line", ["7 " + S, "1 " + T])
def test_the_caller_refuses_an_answer_to_no_offered_line_without_its_key(
    line: str, secure: tuple[Session, bytes, socket.socket]
) -> None:
    s, _, _ = secure
    tag, suite = line.split()
    key = srtp.master()[suite]
    value = srtp.line(int(tag), suite, key)
    with pytest.raises(sip.SipError) as e:
        s._srtp(sip.parse_sdp(sip.sdp("127.0.0.1", 9, [0], crypto=[value])), answer=True)
    assert value.split("inline:")[1] not in str(e.value)
    assert line in str(e.value)


def test_no_part_of_a_malformed_line_is_shown() -> None:
    """Whatever is out of place may be the key: only a valid tag and a known suite are."""
    call = Call()
    key = srtp.line(1, S, call.d).split("inline:")[1]
    for value, known in {
        f"1 {S} {key}": f"1 {S}",
        f"1 {S} inlin:{key}": f"1 {S}",
        f"1 {S} inline: {key}": f"1 {S}",
        f"1 {S}inline:{key}": "1 no known suite",
        f"1 {key}": "1 no known suite",
        key: "no tag no known suite",
        f"inline:{key} {S}": f"no tag {S}",
        "1234567890 X": "no tag no known suite",
        "": "no tag no known suite",
    }.items():
        assert srtp.named(value) == known
        sdp = body(8, call.d).replace(srtp.line(1, S, call.d).encode(), value.encode())
        s = mock.Mock(_lines=lambda: [(1, S)])
        for answer in (True, False):
            with pytest.raises(sip.SipError) as e:
                Session._srtp(s, sip.parse_sdp(sdp), answer=answer)
            assert key not in str(e.value)
        w = call.wire()
        w.msgs[3][2].body = sdp
        r = judge(w)
        assert r.verdict == "fail"
        assert key not in str(r)


def test_no_key_in_the_error_for_a_line_that_cannot_be_used() -> None:
    key = srtp.master()[S]
    lines = [srtp.line(1, S, key), srtp.line(1, "F8", key), srtp.line(1, S, b"x")]
    for value in (lines[0] + "|2^31|1:4", *lines[1:]):
        with pytest.raises(ValueError, match="a=crypto") as e:
            srtp.parse(value)
        assert value.split("inline:")[1].split("|")[0] not in str(e.value)


@pytest.fixture
def near(monkeypatch: pytest.MonkeyPatch) -> tuple[str, int]:
    """Where the next incoming session listens, already bound."""
    sock = caller._udp(0)
    monkeypatch.setattr(caller, "_udp", lambda port: sock if port == 5060 else caller_udp(port))
    monkeypatch.setattr(sip, "T1", 0.05)
    return "127.0.0.1", sock.getsockname()[1]


caller_udp = caller._udp


def placed(near: tuple[str, int], offer: bytes, ack: bool) -> tuple[Session, socket.socket]:
    """A session that took a call from an agent (a socket, its SIP and its media in one), which
    has sent its ACK already."""
    far = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    far.bind(("127.0.0.1", 0))
    far.settimeout(2)
    dialog = sip.Dialog.uac(far, near, f"sip:rtpbench@127.0.0.1:{near[1]}", "127.0.0.1")
    invite = dialog.request("INVITE", offer)
    far.sendto(b"OPTIONS sip:rtpbench@127.0.0.1 SIP/2.0\r\nCSeq: 1 OPTIONS\r\n\r\n", near)
    for _ in range(2):  # and a copy of the INVITE
        far.sendto(invite.render(), near)
    if ack:
        dialog.ack(sip.response(invite, 200, "OK", "t"))
    return Session("sip:agent@127.0.0.1", (g711.PCMU, g711.PCMA), incoming=True), far


def test_an_agents_call_is_answered_in_its_format_and_suite(
    near: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In its first G.711 law, on its first line of a suite we take, under a key of our own; a
    copy of its INVITE gets the same, and a re-INVITE of ours goes to its Contact."""
    monkeypatch.setenv("RTPBENCH_SRTP", T)
    key = srtp.master()[T]
    lines = [srtp.line(1, S, srtp.master()[S]), srtp.line(7, T, key)]
    s, far = placed(near, sip.sdp("127.0.0.1", 4000, [8, 0], crypto=lines), ack=True)
    s.answer()
    s.wait(lambda: False, 0.05)
    first, copy = far.recv(65535), far.recv(65535)
    assert first == copy
    ok = sip.parse(first)
    answer = sip.parse_sdp(ok.body)
    assert s.tx is not None
    assert s.rx is not None
    assert (ok.status, answer.pts, srtp.usable(answer)) == (200, [8], [(7, T, s.tx.master)])
    assert (s.pt, s.addr, s.rx.master) == (8, ("127.0.0.1", 4000), key)
    assert s.reinvite(pt=g711.PCMU) is None  # never answered
    change = sip.parse(far.recv(65535))
    assert change.first == f"INVITE sip:rtpbench@127.0.0.1:{far.getsockname()[1]} SIP/2.0"
    assert (sip.tag(change.get("from")), change.get("to")) == (
        sip.tag(ok.get("to")),
        ok.get("from"),
    )
    assert s.origin[1] == 1


def test_the_200_to_an_agents_call_is_resent_until_its_ack(near: tuple[str, int]) -> None:
    s, far = placed(near, sip.sdp("127.0.0.1", 4000, [0]), ack=False)
    with pytest.raises(sip.SipError, match="no ACK"):
        s.answer()
    far.settimeout(0)
    got = [sip.parse(far.recv(65535)) for _ in range(6)]
    assert [m.status for m in got] == [200] * 6
    assert len({m.render() for m in got}) == 1


@pytest.mark.parametrize(
    ("pts", "suite", "says"),
    [([9], S, "no G.711 format .payload types 9"), ([0], T, "no SRTP suite")],
)
def test_an_agents_offer_without_our_format_or_suite_is_refused(
    pts: list[int], suite: str, says: str, near: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RTPBENCH_SRTP", S)
    line = srtp.line(1, suite, srtp.master()[suite])
    offer = sip.sdp("127.0.0.1", 4000, [0], crypto=[line]).replace(
        b"SAVP 0", f"SAVP {pts[0]}".encode()
    )
    s, far = placed(near, offer, ack=True)
    with pytest.raises(sip.SipError, match=says):
        s.answer()
    assert sip.parse(far.recv(65535)).status == 488


def test_no_call_from_the_agent_is_an_error(
    near: tuple[str, int], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(caller, "INCOMING_S", 0.05)
    log = cases.run("codec-change", "sip:agent@127.0.0.1", 1, outbound=True)
    assert log == {
        "case": "codec-change",
        "outbound": True,
        "error": "no INVITE from the agent in 0 s",
        "seed": 1,
    }
    assert capsys.readouterr().out == "listening on sip:rtpbench@127.0.0.1\n"


@pytest.mark.parametrize("suites", [None, [S]])
def test_the_reference_agent_places_a_call(
    suites: list[str] | None, near: tuple[str, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if suites:
        monkeypatch.setenv("RTPBENCH_SRTP", S)
    logs: list[dict[str, Any]] = []
    uri = f"sip:rtpbench@{near[0]}:{near[1]}"

    def agent() -> None:
        logs.append(serve(tmp_path / "ready", 0, 0, call_uri=uri, suites=suites))

    thread = threading.Thread(target=agent, daemon=True)
    thread.start()
    s = Session("sip:agent@127.0.0.1", (g711.PCMU,), incoming=True)
    s.answer()
    heard: list[rtp.Packet] = []
    s.start(lambda n, t: bytes(160), lambda t, p: heard.append(p))
    assert s.wait(lambda: len(heard) > 3, 5)
    s.hangup()
    thread.join(5)
    assert not thread.is_alive()
    assert {p.ssrc for p in heard} == {logs[0]["ssrc"]}
    assert logs[0]["srtp"] == s.suite == (suites and S)
