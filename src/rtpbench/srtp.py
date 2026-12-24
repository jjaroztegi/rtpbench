"""SRTP (RFC 3711) keyed in the SDP (SDES, RFC 4568): protecting and opening RTP packets for the
caller and the reference agent, and for judging, which opens the captured packets with the keys
in the captured SDP. AES counter mode with HMAC-SHA1, and AES-GCM (RFC 7714); no MKI, no
session parameters, key derivation rate 0."""

import base64
import contextlib
import hmac
import re
import secrets
import struct
from dataclasses import dataclass
from typing import NamedTuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from rtpbench import sip


@dataclass(frozen=True)
class Suite:
    salt: int  # master and session salt, bytes
    tag: int  # authentication tag, bytes
    gcm: bool


KEY = 16  # master and session key, bytes
SUITES = {  # in the order the caller offers them
    "AES_CM_128_HMAC_SHA1_80": Suite(14, 10, False),
    "AES_CM_128_HMAC_SHA1_32": Suite(14, 4, False),
    "AEAD_AES_128_GCM": Suite(12, 16, True),
}
_ENCRYPTION, _AUTHENTICATION, _SALT = 0, 1, 2  # key derivation labels (RFC 3711 4.3.2)


def _prf(key: bytes, salt: bytes, label: int, length: int) -> bytes:
    """AES-CM key derivation (RFC 3711 4.3.1) at index 0; a 12-byte salt (AES-GCM, RFC 7714 11)
    padded with zeros, as libsrtp and pion do."""
    x = bytearray(salt.ljust(14, b"\0") + b"\0\0")
    x[7] ^= label
    enc = Cipher(algorithms.AES(key), modes.CTR(bytes(x))).encryptor()
    return enc.update(b"\0" * length) + enc.finalize()


def _header(data: bytes) -> int:
    """Length of the RTP header, CSRCs and extension included."""
    n = 12 + 4 * (data[0] & 0x0F)
    if data[0] & 0x10 and len(data) >= n + 4:
        n += 4 + 4 * struct.unpack_from("!H", data, n + 2)[0]
    return n


class Context:
    """One direction's crypto context (RFC 3711 3.2) from its master key and salt, for every SSRC
    it carries: `protect` for the sender, which knows each packet's index; `open` for whoever
    receives (a peer, or judging), which estimates the index with a rollover counter per SSRC
    (3.3.1). `state` carries those counters over from the context a new key replaces: a rekey
    does not reset them (RFC 3711 3.3.1)."""

    def __init__(
        self, suite: str, master: bytes, state: dict[int, tuple[int, int]] | None = None
    ) -> None:
        spec = SUITES[suite]
        key, salt = master[:KEY], master[KEY:]
        self.suite, self.master, self.spec = suite, master, spec
        self.key = _prf(key, salt, _ENCRYPTION, KEY)
        self.salt = _prf(key, salt, _SALT, spec.salt)
        self.auth = b"" if spec.gcm else _prf(key, salt, _AUTHENTICATION, 20)
        # SSRC: rollover counter, highest seq
        self.state: dict[int, tuple[int, int]] = {} if state is None else state

    def _iv(self, ssrc: int, index: int) -> bytes:
        if self.spec.gcm:  # RFC 7714 8.1
            block = struct.pack("!xxIIH", ssrc, index >> 16, index & 0xFFFF)
            return bytes(a ^ b for a, b in zip(block, self.salt, strict=True))
        iv = int.from_bytes(self.salt) << 16 ^ ssrc << 64 ^ index << 16  # RFC 3711 4.1.1
        return iv.to_bytes(16)

    def _ctr(self, ssrc: int, index: int, data: bytes) -> bytes:
        return (
            Cipher(algorithms.AES(self.key), modes.CTR(self._iv(ssrc, index)))
            .encryptor()
            .update(data)
        )

    def _tag(self, packet: bytes, roc: int) -> bytes:
        return hmac.digest(self.auth, packet + struct.pack("!I", roc), "sha1")[: self.spec.tag]

    def protect(self, packet: bytes, index: int) -> bytes:
        """`packet` (RTP) as SRTP; `index`: its 48-bit packet index, rollover counter and seq."""
        n, ssrc = _header(packet), struct.unpack_from("!I", packet, 8)[0]
        head, body = packet[:n], packet[n:]
        if self.spec.gcm:
            return head + AESGCM(self.key).encrypt(self._iv(ssrc, index), body, head)
        out = head + self._ctr(ssrc, index, body)
        return out + self._tag(out, index >> 16)

    def open(self, data: bytes) -> bytes | None:
        """The RTP packet in `data` (SRTP), or None if it does not authenticate."""
        got = self.authenticate(data)
        return got and got[0]

    def authenticate(self, data: bytes, roc: int = 0) -> tuple[bytes, int] | None:
        """As `open`, with the packet's index: rollover counter (`roc` for the first packet of a
        source) and seq."""
        if len(data) < 12 + self.spec.tag or len(data) < _header(data) + self.spec.tag:
            return None
        n = _header(data)
        ssrc, seq = struct.unpack_from("!I", data, 8)[0], struct.unpack_from("!H", data, 2)[0]
        roc, high = self.state.get(ssrc, (roc, seq))
        if high < 32768:  # the guess of RFC 3711 3.3.1: the closest index to the highest yet
            v = roc - 1 if seq - high > 32768 else roc
        else:
            v = roc + 1 if high - 32768 > seq else roc
        if v < 0:
            return None
        index = v << 16 | seq
        if self.spec.gcm:
            try:
                body = AESGCM(self.key).decrypt(self._iv(ssrc, index), data[n:], data[:n])
            except InvalidTag:
                return None
        else:
            packet, tag = data[: -self.spec.tag], data[-self.spec.tag :]
            if not hmac.compare_digest(self._tag(packet, v), tag):
                return None
            body = self._ctr(ssrc, index, packet[n:])
        if v > roc:
            roc, high = v, seq
        elif v == roc and seq > high:
            high = seq
        self.state[ssrc] = (roc, high)
        return data[:n] + body, index


def master() -> dict[str, bytes]:
    """A fresh master key and salt for each suite."""
    return {name: secrets.token_bytes(KEY + s.salt) for name, s in SUITES.items()}


def line(tag: int, suite: str, key: bytes) -> str:
    """An `a=crypto` value (RFC 4568 9.1)."""
    return f"{tag} {suite} inline:{base64.b64encode(key).decode()}"


def named(value: str) -> str:
    """The tag and suite of an `a=crypto` value, for errors and logs: only what is known to be
    one, as anything else in a malformed line may be the key."""
    tag, suite = [*value.split(), "", ""][:2]
    known = tag if re.fullmatch("[0-9]{1,9}", tag) else "no tag"
    return f"{known} {suite if suite in SUITES else 'no known suite'}"


def parse(value: str) -> tuple[int, str, bytes]:
    """Tag, suite and master key and salt of an `a=crypto` value; ValueError if this cannot
    use it (an unknown suite, MKI, session parameters, a key of the wrong length)."""
    name = f"a=crypto:{named(value)}"
    fields = value.split()
    if len(fields) != 3 or not re.fullmatch("[0-9]{1,9}", fields[0]) or fields[1] not in SUITES:
        raise ValueError(f"{name}: not supported (one known suite, no session parameters)")
    params = fields[2].removeprefix("inline:").split("|")
    if not fields[2].startswith("inline:") or len(params) > 2 or ":" in params[-1]:
        raise ValueError(f"{name}: not supported (one inline key, no MKI)")
    key = base64.b64decode(params[0] + "=" * (-len(params[0]) % 4))
    if len(key) != KEY + SUITES[fields[1]].salt:
        raise ValueError(f"{name}: the key and salt are {len(key)} bytes")
    return int(fields[0]), fields[1], key


def usable(sdp: sip.Sdp) -> list[tuple[int, str, bytes]]:
    """The `a=crypto` lines of an SDP that `parse` takes."""
    out = []
    for value in sdp.crypto:
        with contextlib.suppress(ValueError):
            out.append(parse(value))
    return out


def moved(sdp: sip.Sdp, address: tuple[str, int]) -> bool:
    """Whether an SDP takes its side's media from `address` to another (0.0.0.0 holds it, port 0
    ends it). The new key it then brings starts a crypto context of its own, its rollover
    counter at 0; at the same address the counter goes on (RFC 4568 7.1.4, RFC 3711 3.3.1)."""
    return bool(sdp.port) and sdp.ip != "0.0.0.0" and (sdp.ip, sdp.port) != address


def accepted(offered: list[tuple[int, str]], answer: sip.Sdp) -> tuple[int, str, bytes] | None:
    """The answer's line that accepts one of the `offered` tags and suites (RFC 4568 5.1.3): the
    first, if it breaks the rule that it has one only."""
    return next((c for c in usable(answer) if c[:2] in offered), None)


@dataclass(frozen=True, slots=True)
class Opened:
    """An SRTP packet that authenticated."""

    packet: bytes  # as RTP
    key: tuple[str, bytes]  # the suite and master key it opened with
    counter: int  # which of its side's media addresses, in turn, its rollover counter is for
    index: int  # rollover counter and seq


class Keyring:
    """What one side's packets open with: each key it negotiated, at the media address it gave it
    for. Keys at one address share a rollover counter per SSRC, as a rekey does not reset it (RFC
    3711 3.3.1); a new address starts another at 0 (RFC 4568 7.1.4)."""

    def __init__(self) -> None:
        self.address = ("", 0)
        self.used: set[bytes] = set()  # master keys, without their salt (RFC 4568 6.1)
        # its media addresses in turn: number, rollover counters; and the next, until agreed
        self.here: tuple[int, dict[int, tuple[int, int]]] = (0, {})
        self.next: tuple[tuple[str, int], tuple[int, dict[int, tuple[int, int]]]] | None = None
        self.last = 0
        self.contexts: dict[tuple[str, bytes, int], Context] = {}
        self.early: dict[tuple[str, bytes, int], Context] = {}  # of answers not final
        self.bound: dict[int, tuple[str, bytes, int]] = {}  # SSRC: what opened its last packet

    def propose(self, sdp: sip.Sdp, suite: str, key: bytes) -> None:
        """The side's packets may be under `key`, from the endpoint in `sdp`, until the offer is
        finally answered."""
        n, state = self._endpoint(sdp)
        self.early.setdefault((suite, key, n), Context(suite, key, state))

    def take(self, sdp: sip.Sdp, suite: str, key: bytes) -> bool:
        """The side's packets are under `key` from now on, sent from the endpoint in `sdp`;
        whether that is a new endpoint with a master key it used before."""
        new = moved(sdp, self.address)
        kept = new and bool(self.address[1]) and key[:KEY] in self.used
        self.here = self._endpoint(sdp)
        self.next = None
        if new:
            self.address = sdp.ip, sdp.port
        self.used.add(key[:KEY])
        n, state = self.here
        self.contexts.setdefault((suite, key, n), Context(suite, key, state))
        return kept

    def _endpoint(self, sdp: sip.Sdp) -> tuple[int, dict[int, tuple[int, int]]]:
        if not self.address[1] or not moved(sdp, self.address):
            return self.here
        if self.next is None or self.next[0] != (sdp.ip, sdp.port):
            self.last += 1
            self.next = (sdp.ip, sdp.port), (self.last, {})
        return self.next[1]

    def open(self, data: bytes, early: bool = False) -> Opened | None:
        """The packet in `data`; None if no key agreed for the side, or only proposed (`early`),
        opens it. The first captured of a source may come after its seq wrapped, so it may open
        at rollover counter 1 too."""
        ssrc = struct.unpack_from("!I", data, 8)[0] if len(data) >= 12 else 0
        contexts = self.early | self.contexts if early else self.contexts
        for k in sorted(contexts, key=lambda k: k != self.bound.get(ssrc)):
            ctx = contexts[k]
            got = ctx.authenticate(data)
            if got is None and ssrc not in ctx.state:
                got = ctx.authenticate(data, roc=1)
            if got is not None:
                self.bound[ssrc] = k
                return Opened(got[0], k[:2], k[2], got[1])
        return None


@dataclass(slots=True)
class Term:
    """When a side's key holds, as positions in the call's messages."""

    key: tuple[str, bytes]  # suite, master key and salt
    offered: int  # the offer
    agreed: int | None = None  # the 2xx, or the ACK that answers one; None: a 1xx's answer only
    ended: int | None = None  # then, the final response to that offer


class Fault(NamedTuple):
    """A MUST of RFC 4568 that a side's SDP broke."""

    caller: bool  # the caller's SDP
    name: str  # the rule, as a check
    detail: str


class Negotiation:
    """The SRTP that a call's SIP messages (whether the caller sent it, message) negotiated: the
    one place that says which key and rollover counter each side's packets are under, and when.
    An answer holds from the 2xx on; one in a 1xx until the final response, which, if it is no
    2xx, leaves the session as it was (RFC 3261 14.1, RFC 4568 7.1.4)."""

    def __init__(self, msgs: list[tuple[bool, sip.Message]]) -> None:
        self.offered = False  # whether any SDP had SRTP
        self.sides = {True: Keyring(), False: Keyring()}  # the caller's, the agent's
        self.terms: dict[bool, list[Term]] = {True: [], False: []}
        # agreed, by transaction (whether the caller's, CSeq number): the line each side sends under
        self.lines: dict[tuple[bool, str], dict[bool, tuple[int, str, bytes]]] = {}
        self.faults: list[Fault] = []
        offers: dict[tuple[bool, str], tuple[bool, sip.Sdp, int]] = {}
        early: dict[tuple[bool, str], tuple[sip.Sdp, list[Term]]] = {}
        done: set[tuple[bool, str]] = set()  # what comes for these is a copy
        refused: set[tuple[bool, str]] = set()  # and a 1xx for these; a 2xx still counts
        for i, (sent, m) in enumerate(msgs):
            sdp = sip.parse_sdp(m.body)
            self.offered |= bool(sdp.crypto)
            # an ACK has its INVITE's number; a 2xx to one without SDP offers, its ACK answers
            tx = sent != bool(m.status), m.get("cseq").split()[0]
            if m.cseq_method not in ("INVITE", "ACK", "UPDATE") or tx in done:
                continue
            if tx not in offers and m.status < 300:
                if sdp.pts and not 100 <= m.status < 200:
                    offers[tx] = sent, sdp, i
                continue
            by, offer, at = offers.get(tx, (sent, sdp, i))
            if m.status >= 300 or by != sent:
                if 100 <= m.status < 200:
                    _, terms = early.get(tx, (sdp, []))
                    if sdp.pts and tx not in refused:
                        early[tx] = sdp, [*terms, *self._propose(by, offer, at, sdp)]
                    continue
                (refused if m.status >= 300 else done).add(tx)
                answer, terms = early.pop(tx, (sip.Sdp(), []))
                for term in terms:
                    term.ended = i
                answer = sdp if sdp.pts else answer
                if m.status < 300 and answer.port and offer.crypto:
                    self._agree(tx, by, offer, at, answer, i)
                for side in self.sides.values():
                    side.next = None

    def _propose(self, by: bool, offer: sip.Sdp, at: int, answer: sip.Sdp) -> list[Term]:
        lines = _agreed(offer, answer)
        if lines is None:
            return []
        terms = []
        for side, sdp, (_, suite, key) in ((by, offer, lines[0]), (not by, answer, lines[1])):
            self.sides[side].propose(sdp, suite, key)
            terms.append(Term((suite, key), at))
            self.terms[side].append(terms[-1])
        return terms

    def _agree(
        self, tx: tuple[bool, str], by: bool, offer: sip.Sdp, at: int, answer: sip.Sdp, i: int
    ) -> None:
        """Take the `answer`, message `i`, to the `offer`, message `at`, that the caller made, or
        the agent if not `by`."""
        given = ", ".join(map(named, answer.crypto)) or "no a=crypto"
        if len(answer.crypto) > 1:
            self._fault(
                not by, "SDP answer accepts one SRTP line", f'{given}; 7.1.2: "one (and only one)"'
            )
        lines = _agreed(offer, answer)
        if lines is None:
            rule = 'MUST contain "the tag and crypto-suite from the accepted crypto attribute"'
            name = "SDP answer takes an SRTP line of the offer"
            self._fault(not by, name, f"{given}; 5.1.2: {rule}")
            return
        ours, theirs = lines
        # each side's SDP, line, and the master keys that are the other's
        taken = (
            (by, offer, ours, set(self.sides[not by].used)),
            (not by, answer, theirs, self.sides[by].used | {c[2][:KEY] for c in usable(offer)}),
        )
        for side, sdp, (_, suite, key), others in taken:
            if key[:KEY] in others:
                rule = '7.1.2: "MUST be different from those in the offer"'
                self._fault(side, "SRTP master key is not the other side's", rule)
            if self.sides[side].take(sdp, suite, key):
                rule = f'{sdp.ip}:{sdp.port}; 7.1.4: "MUST include a new master key"'
                self._fault(side, "new media address has a new SRTP master key", rule)
            self.terms[side].append(Term((suite, key), at, i))
        self.lines[tx] = {by: ours, not by: theirs}

    def _fault(self, caller: bool, rule: str, detail: str) -> None:
        fault = Fault(caller, f"{'caller' if caller else 'agent'}'s {rule}", f"RFC 4568, {detail}")
        if fault not in self.faults:
            self.faults.append(fault)


def _agreed(
    offer: sip.Sdp, answer: sip.Sdp
) -> tuple[tuple[int, str, bytes], tuple[int, str, bytes]] | None:
    """The offerer's line and the answerer's that an answer agrees on, if it does."""
    lines = usable(offer)
    theirs = accepted([c[:2] for c in lines], answer)
    if theirs is None:
        return None
    return next(c for c in lines if c[:2] == theirs[:2]), theirs
