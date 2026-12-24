"""rtpbench's LiveKit target: a LiveKit Agents worker on the OpenAI Realtime model through Azure
OpenAI (`RealtimeModel.with_azure`, as LiveKit's Azure docs set it), on the structure of LiveKit's
starter agent, set up as targets/aivc sets AI Voice Connector CE: the same instructions, welcome
message, voice and tool descriptions, transfers to TRANSFER_TO (LiveKit's documented cold
transfer, a SIP REFER). Before the worker starts, an inbound trunk for the number rtpbench
dials (from any address, no auth: LiveKit wants a number, addresses or auth) and a dispatch rule
that puts each call in its own room, as LiveKit's SIP docs create them. `agent.py call URI` has
the agent call rtpbench instead: it creates a room whose metadata is the URI, and the worker, which
joins every new room, calls that before it starts its session, as LiveKit's outbound example does.

Env: AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY, AZURE_OPENAI_DEPLOYMENT, TRANSFER_TO,
LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET; RTPBENCH_SRTP, when set, has the trunk take
SRTP (off by default in LiveKit) and the agent's own calls require it.
"""

import asyncio
import os
import secrets
import sys
from pathlib import Path

from livekit import api, rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    RunContext,
    cli,
    function_tool,
    get_job_context,
)
from livekit.agents.beta import EndCallTool
from livekit.plugins import openai

NUMBER = "agent"  # the Request-URI user rtpbench calls (bench.TARGETS)
# the compose healthcheck's: the server can dispatch to this worker. Its own health check answers
# once its HTTP server is up, seconds before it registers; a call in between gets a room no
# worker ever joins, and rings unanswered
REGISTERED = Path("/tmp/registered")


class Assistant(Agent):
    def __init__(self) -> None:
        super().__init__(instructions="You are a helpful assistant.", tools=[EndCallTool()])

    async def on_enter(self) -> None:
        self.session.generate_reply(
            instructions="Please greet the user with the following: Hello! How can I help you?"
        )

    @function_tool()
    async def transfer_call(self, context: RunContext) -> str:
        """call the function if a request was received to transfer a call with an operator, a
        person"""
        job = get_job_context()
        caller = next(
            p
            for p in job.room.remote_participants.values()
            if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
        )
        request = api.TransferSIPParticipantRequest(
            room_name=job.room.name,
            participant_identity=caller.identity,
            transfer_to=os.environ["TRANSFER_TO"],
        )
        try:
            await job.api.sip.transfer_sip_participant(request)
        except Exception as e:
            return f"transfer failed: {e}"
        return "transferred"


server = AgentServer()


@server.on("worker_registered")
def registered(worker_id: str, info: object) -> None:
    REGISTERED.touch()


async def dial(ctx: JobContext, uri: str) -> None:
    """Call `uri` (sip:USER@HOST) into the job's room; returns once it answers."""
    user, _, host = uri.removeprefix("sip:").partition("@")
    request = api.CreateSIPParticipantRequest(
        trunk=api.SIPOutboundConfig(hostname=host, transport=api.SIPTransport.SIP_TRANSPORT_UDP),
        sip_number=NUMBER,
        sip_call_to=user,
        room_name=ctx.room.name,
        participant_identity="callee",
        wait_until_answered=True,
    )
    if os.environ.get("RTPBENCH_SRTP"):
        request.media_encryption = api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_REQUIRE
    await ctx.api.sip.create_sip_participant(request)


@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    if uri := ctx.job.room.metadata:
        await ctx.connect()
        await dial(ctx, uri)
    session: AgentSession = AgentSession(
        llm=openai.realtime.RealtimeModel.with_azure(
            azure_deployment=os.environ["AZURE_OPENAI_DEPLOYMENT"], voice="alloy"
        )
    )
    await session.start(room=ctx.room, agent=Assistant())


async def setup() -> None:
    async with api.LiveKitAPI() as lk:
        for _ in range(60):  # the server may still be starting
            try:
                await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
                break
            except Exception:
                await asyncio.sleep(1)
        trunk = api.SIPInboundTrunkInfo(name="rtpbench", numbers=[NUMBER])
        if os.environ.get("RTPBENCH_SRTP"):
            trunk.media_encryption = api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_ALLOW
        await lk.sip.create_inbound_trunk(api.CreateSIPInboundTrunkRequest(trunk=trunk))
        rule = api.SIPDispatchRule(
            dispatch_rule_individual=api.SIPDispatchRuleIndividual(room_prefix="call-")
        )
        await lk.sip.create_dispatch_rule(api.CreateSIPDispatchRuleRequest(rule=rule))


async def call(uri: str) -> None:
    async with api.LiveKitAPI() as lk:
        name = f"outbound-{secrets.token_hex(4)}"
        await lk.room.create_room(api.CreateRoomRequest(name=name, metadata=uri))


if __name__ == "__main__":
    if sys.argv[1:] == ["setup"]:
        asyncio.run(setup())
    elif sys.argv[1:2] == ["call"]:
        asyncio.run(call(sys.argv[2]))
    else:
        cli.run_app(server)
