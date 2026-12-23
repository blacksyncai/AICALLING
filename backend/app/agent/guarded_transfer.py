"""Warm transfer with the same speech rules as the main call (Dec 23, Starlink).

The library's WarmTransferTask briefs the teammate with a plain Agent: no speech guard. On gpt-oss it spoke its
own notes and the tool call ("We need to call connect_to_caller. { "type": ... }"), answered for the teammate
("Sure, go ahead and connect me.") and connected the caller in that same reply. Here:
- every reply on the teammate leg goes through the speech guard (notes, JSON, tool names, imagined turns cut);
- nothing is said until the teammate's line is actually answered (no talking into ringing or early media);
- connect_to_caller only works after the handoff has been said and the teammate has answered it.
"""

from __future__ import annotations

from livekit import api, rtc
from livekit.agents import Agent, AgentSession, get_job_context, llm, room_io
from livekit.agents.beta.workflows import WarmTransferTask
from livekit.agents.llm import StopResponse
from livekit.agents.types import NOT_GIVEN

import structlog

log = structlog.get_logger(__name__)

NOT_YET = ("Not connected yet: say the handoff first, then wait for the teammate to say they'll take the call. "
           "Never answer for them.")


def _answered(room: rtc.Room | None, identity: str) -> bool:
    """The teammate's SIP leg is picked up (LiveKit sets sip.callStatus to "active" on answer)."""
    p = room.remote_participants.get(identity) if room is not None else None
    if p is None:
        return False
    status = (p.attributes or {}).get("sip.callStatus")
    return status is None or status == "active"  # no attribute: SIP status unknown, the participant is there


class _BriefingAgent(Agent):
    def __init__(self, task: "GuardedWarmTransferTask", **kwargs) -> None:
        super().__init__(**kwargs)
        self._task = task

    async def llm_node(self, chat_ctx, tools, model_settings):
        from app.agent.speech_guard import guarded

        if not _answered(self._task._teammate_room, self._task._human_agent_identity):
            raise StopResponse()  # still ringing: say nothing
        self._task._replies += 1

        def _cut(dropped: str) -> None:
            log.warning("transfer_leak_cut", dropped=dropped[:80])

        async for chunk in guarded(Agent.default.llm_node(self, chat_ctx, tools, model_settings), _cut):
            yield chunk


class GuardedWarmTransferTask(WarmTransferTask):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._replies = 0
        self._teammate_room: rtc.Room | None = None

    @llm.function_tool(flags=llm.ToolFlag.IGNORE_ON_ENTER)
    async def connect_to_caller(self) -> str | None:
        """Called when the human agent wants to connect to the caller."""
        # The reply that said the handoff can't also connect: the teammate has to answer it first.
        if self._replies < 2:
            log.info("transfer_connect_too_early", replies=self._replies)
            return NOT_YET
        await WarmTransferTask.connect_to_caller(self)
        return None

    async def _dial_human_agent(self) -> AgentSession:
        """Same as the library's, with the guarded briefing agent."""
        assert self._caller_room is not None
        job_ctx = get_job_context()
        room = rtc.Room()
        name = self._caller_room.name + "-human-agent"
        token = (api.AccessToken().with_identity(self._caller_room.local_participant.identity)
                 .with_grants(api.VideoGrants(room_join=True, room=name, can_update_own_metadata=True,
                                              can_publish=True, can_subscribe=True))
                 .with_kind("agent")).to_jwt()
        await room.connect(job_ctx._info.url, token)
        self._teammate_room = room
        room.on("disconnected", self._on_human_agent_room_close)
        sess: AgentSession = AgentSession(
            vad=self.session.vad or NOT_GIVEN, llm=self.session.llm or NOT_GIVEN,
            stt=self.session.stt or NOT_GIVEN, tts=self.session.tts or NOT_GIVEN,
            turn_detection=self.session.turn_detection or NOT_GIVEN)
        agent = _BriefingAgent(self, instructions=self.instructions, turn_detection=self.turn_detection, stt=self.stt,
                               vad=self.vad, llm=self.llm, tts=self.tts, tools=self.tools, chat_ctx=self.chat_ctx,
                               allow_interruptions=self.allow_interruptions)
        await sess.start(agent=agent, room=room,
                         room_options=room_io.RoomOptions(close_on_disconnect=True, delete_room_on_close=True,
                                                          participant_identity=self._human_agent_identity),
                         record=False)
        req = api.CreateSIPParticipantRequest(
            sip_trunk_id=self._sip_trunk_id, sip_call_to=self._sip_call_to, room_name=name,
            participant_identity=self._human_agent_identity, wait_until_answered=True,
            sip_number=self._sip_number or None, headers=self._sip_headers, dtmf=self._dtmf or "")
        if self._ringing_timeout is not None:
            req.ringing_timeout.FromNanoseconds(int(self._ringing_timeout * 1e9))
        if self._sip_connection is not None:
            req.trunk.CopyFrom(self._sip_connection)
        await job_ctx.api.sip.create_sip_participant(req)
        return sess
