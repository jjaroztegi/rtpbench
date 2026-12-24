# Conformance cases

```sh
uv run --extra vad rtpbench cases                      # prove every case against the reference agent
uv run --extra vad rtpbench cases --profiles clean,lte,lte-bad --runs 10
```

Each case ([`cases.py`](../src/rtpbench/cases.py)) is a scripted call with a verdict (pass, fail,
inconclusive or unsupported) and timings, each timing with its
[error bar](calibration.md#error-bars). `rtpbench cases` runs every case against the reference
agent once with a behaviour that should pass it and once with each behaviour that should fail or
decline it, so the case itself is proven; the command fails on any unexpected verdict.
`rtpbench target` runs them against an agent ([targets](targets.md)).

Unsupported is a clean decline of an optional feature, where the RFC makes declining a correct
answer, and fails nothing else: a single-law offer refused 488 or 606 (RFC 3261 21.4.26,
21.6.4); a DTMF INFO refused 405, 415, 469 or 501 (legacy INFO, RFC 6086); an answer without
telephone-event (RFC 4733); a 2xx without Session-Expires or `Require: timer` (RFC 4028 9); a
codec-change re-INVITE refused 488 while the call goes on in its law (RFC 3261 14.2).
Inconclusive is a case that could not get far enough to tell, and wins over unsupported; any
failed check makes the case fail.

With `--runs N`, repeat k uses seed + k − 1. Verdicts are counted ("pass 10/10"); a case whose
verdict changes between repeats reads "flips: pass 7, fail 3", and fails the reference run.
Timings read median [min, max]. `report.html` draws, per call, the SIP messages, speech and RTP
of both sides on one time axis; `rtpbench report DIR` judges a finished run again.

Against the reference agent the caller says a corpus utterance; against a target, `prompt.wav`
(a question) and `transfer.wav` (asking for a person) from [`corpus/lines`](../corpus/README.md).
Transfers go to the operator, a service on the agent's side of the router that rings for a
second and answers, or answers 486 for `refer-fail`. Bundled targets refer to
`sip:operator@operator`; against a URI the transferee calls the operator whatever the Refer-To
names.

| case | what passes |
| --- | --- |
| `greeting` | the agent speaks first, within 2 s of its 200 OK |
| `bye` | caller hangs up at least a second into the agent's speech: 2xx to BYE, agent RTP stops within 500 ms |
| `cancel` | caller cancels a ringing INVITE: 2xx to CANCEL, 487 to the INVITE, no RTP after |
| `hold` | hold (sendonly, then inactive) and resume by re-INVITE: answers honour the offer, no agent RTP while held, RTP back within 1 s as the same stream (SSRC, next seq, timestamps kept time) |
| `dtmf-rfc4733` | once the greeting is over the caller presses 5 (RFC 4733): telephone-event negotiated, the agent says something within 5 s |
| `dtmf-info` | the same by SIP INFO (`application/dtmf-relay`): 2xx, the agent says something within 5 s |
| `refer` | the caller asks for a person: REFER with a SIP or tel Refer-To, 202, NOTIFY sipfrag 100, a real call to the target, NOTIFY with its final response, both NOTIFYs answered 2xx, the agent hangs up within 10 s. If the target does not answer 2xx, inconclusive, with its status: the agent should then take the call back, as `refer-fail` checks |
| `refer-fail` | as `refer`, but the target is busy (`486 Busy Here`): the agent takes the call back (RFC 5589 6.3): no BYE for 10 s, and it speaks within 5 s of the failure NOTIFY |
| `codec-pcmu` | the caller offers PCMU alone: the answer has PCMU (RFC 3264 6.1; it may list formats the offer lacked, which the agent cannot send) and the agent's RTP is PCMU |
| `codec-pcma` | the same with PCMA |
| `timer` | session timers offered (90 s, caller refreshes), refreshed once at half time, then not again: the 2xx takes them (RFC 4028), the refresh gets 2xx with media undisturbed, the agent ends the session by BYE 45-90 s after the refresh. The offer says `Supported: timer`, not `Require`, so an agent without timers (a 2xx without Session-Expires) is unsupported |
| `ssrc-change` | after the greeting the caller's audio becomes a new RTP source (RFC 3550 8): the agent replies to a question within 10 s |
| `reinvite` | after the greeting, a session refresh by re-INVITE with the same SDP: 2xx `sendrecv`, media undisturbed, a reply within 10 s |
| `reinvite-nosdp` | a re-INVITE without SDP, as PBXs send to move or audit media (RFC 3261 14.1): the 2xx offers the call's codec, the caller answers in the ACK, media undisturbed, a reply within 10 s |
| `hold-zero` | hold the RFC 2543 way, `c=0.0.0.0` and no direction attribute, then resume (RFC 3264 8.4): 2xx, no agent RTP while held, RTP back within 1 s as the same stream |
| `codec-change` | a re-INVITE offers the other G.711 law alone and the caller switches on the 2xx: the answer has that law, the agent's RTP switches, a reply within 10 s. Over SRTP its packets must also open with the key in that answer |
| `codec-change-key` | as `codec-change`, the re-INVITE offering a new SRTP key too, which the caller sends with from the 2xx on. Only with `--srtp` |
| `codec-change-wrap` | as `codec-change`, once the caller's RTP sequence number has wrapped (below). Only with `--srtp` |
| `seq-wrap` | the caller's RTP sequence number wraps, as every call's does within 22 minutes; it starts at 65386, so it wraps 3 s in: a reply within 10 s |
| `large-invite` | an INVITE over 1300 bytes goes over TCP (RFC 3261 18.1.1 MUST): answered 2xx over TCP and a reply within 10 s; a refused connection is retried over UDP, for the record. Not over TCP or TLS |
| `refer-lost` | as `refer`, but the caller leaves the agent's first REFER unanswered, as if lost: a copy within 1 s (2*T1; over UDP timer E fires at T1, RFC 3261 17.1.2.2), then the transfer as in `refer`. Without a copy, the caller waits for the agent's timer F (32 s) and notes whether it spoke again. Not over TCP or TLS |
| `bye-lost` | as `refer`, but the caller leaves the agent's BYE after the transfer unanswered: a copy within 1 s. Inconclusive if the agent never hangs up. Not over TCP or TLS |
| `invite-retransmit` | the caller loses every response for T1 (500 ms), so it sends the INVITE again then, as timer A does: before a final response, the copy gets a provisional or final one within 1 s (RFC 3261 17.2.1); after a 2xx, the agent resends it until ACKed (13.3.1.4) and absorbs the copy or answers it with that 2xx (RFC 6026 7.1). Every final response is the same (status and To-tag). `INVITE to the 2xx` under T1 means the agent had already answered. Not over TCP or TLS |

An SRTP packet is authenticated with a rollover counter, how often the sequence number has
wrapped, that no packet carries: each side counts for itself. An agent that sets its SRTP session
up afresh for a new codec starts the caller's counter at 0 again, and after a wrap hears nothing
more: the caller's SSRC and key stay, and even a new key does not reset the counter (RFC 3711
3.3.1). `codec-change-wrap` finds it; `seq-wrap` shows that the wrap alone is not what fails. Only
a side that moves its media to another address or port starts at 0, with the new key it must then
give (RFC 4568 7.1.4).

SRTP senders SHOULD start in the lower half of the sequence numbers (RFC 4568 6.4), so that lost
first packets cannot hide a wrap. The caller does, except in `seq-wrap` and `codec-change-wrap`,
which start near the wrap on purpose.

In every case over SRTP, these fail the agent, by name:

- an answer that takes no line of the offer (its tag and suite), or has more than one line
  (RFC 4568 5.1.2, 7.1.2)
- an answer whose master key is one of the caller's (7.1.2); the salt is no part of it (6.1)
- a new media address or port without a new master key, or whose rollover counter does not start
  at 0 (7.1.4)
- a packet that the negotiated keys do not open, or under a key not in force when it was sent

A key is in force from the 2xx that agrees on it, or the ACK when the 2xx made the offer, until the
next. The one before may still be used for 500 ms, but not once the stream has gone on to the new
one. An answer in a 1xx holds only until the final response, and a refused offer changes nothing
(RFC 3261 14.1).

The captured packets must also show that the case tested what it says, or it is inconclusive: a
wrap counts once the caller's packets have opened at rollover counters 0 and 1, `codec-change-wrap`
needs the caller's SSRC, suite and key to stay, and `codec-change-key` its question under the new
key. A source whose first captured packet is already at rollover counter 1 is inconclusive too:
what came before was lost, or it started there. So is a packet under the old key or codec, plain
RTP too, that came late by less than a second with no later one before it: lost packets may hide
that it was overtaken.

Not judged: the MUSTs for an answer in a 1xx, RTCP (SRTCP is left out, not authenticated), an
INVITE that forks (its first 2xx counts), and a second codec change in one call.

An agent may send RTP only while it speaks (silence suppression, RFC 3551 4.1). When it sent
nothing for a second before a hold or a refresh, its silence afterwards is not the request's
doing: after a resume, nothing from it makes the check inconclusive. Around a refresh, when its
stream pauses elsewhere in the call (the same stream going on after a second or more, which a
loss burst cannot fake), its next RTP must go on with the same stream (SSRC, next sequence
number), or the check is inconclusive if none came. The summary's RTP section reports each pause
outside a hold: how many per call, and whether the RTP clock kept time across it (RFC 3550 5.1)
and marked the restart. Speech is detected with every pause heard as silence: joined by sequence
number alone, a reply would run on from the speech before the pause, and its onset go unheard.

## When the agent places the call

```sh
uv run --extra vad rtpbench cases --outbound --srtp
```

With `--outbound` the agent sends the INVITE, over UDP, and rtpbench answers it: in the agent's
first G.711 law and, with `--srtp`, on its first line with a suite rtpbench takes, under a key of
rtpbench's own. From there the case runs as above: checks and reports still call rtpbench's side
the caller, and it sends the re-INVITE. Agents often handle one in a call they placed with other
code than in a call they answered. The codec-change cases and `seq-wrap` run this way, without the
carrier. An agent that offers no G.711, or no SRTP with `--srtp`, is answered 488 and fails, as does
one that does not call within 60 s.

## Through the carrier

With `--carrier`, four more cases are what real trunks send; the carrier rewrites the call and
the agent must answer and reply to a question within 10 s. The carrier runs in the stack, in
front of the reference agent, a bundled target or an agent of your own
([targets](targets.md#carrier)):

| case | what reaches the agent |
| --- | --- |
| `compact-headers` | `f:`, `t:`, `i:`, `c:` for From, To, Call-ID, Content-Type (RFC 3261 7.3.3: MUST accept both forms) |
| `sdp-ssrc` | an offer with `a=ssrc:<id>` and no attribute (invalid per RFC 5576 10; sent by some softphones) |
| `late-offer` | an INVITE without SDP: the agent offers in its 2xx and the ACK answers (RFC 3261 13.2.1; the default of Cisco CUCM trunks) |
| `ptime-30` | the caller's audio in 30 ms packets, offered `a=ptime:30` (RFC 3551 4.2: receivers SHOULD accept 0-200 ms) |

Some cases run without the carrier only, because its media relay (rtpengine) would answer for
the agent:
- `codec-pcmu`, `codec-pcma` and the `codec-change` cases: when the agent answers with a law the
  caller did not offer, rtpengine gives the caller the offered law and transcodes.
- `hold-zero`: rtpengine passes a `c=0.0.0.0` offer on with `a=sendonly` added, which `hold`
  already covers.
- `large-invite`: the carrier, not the caller, picks the transport to the agent.
- `refer-lost` and `bye-lost`: the carrier's own transaction resends the agent's request to the
  caller.
- `invite-retransmit`: the carrier's own transaction answers the caller's copy; the agent never
  sees it.
