from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import voice_connection as voice
from app.services.auth import DbDep, ManagerDep

router = APIRouter(prefix="/api/voice-connection", tags=["Your carrier"])


class ConnectIn(BaseModel):
    provider: str = Field(max_length=16)
    account_sid: str = Field(default="", max_length=64)
    sip_password: str = Field(default="", max_length=256)
    secret: str = Field(default="", max_length=256)
    address: str = Field(default="", max_length=255)
    auth_username: str = Field(default="", max_length=128)
    numbers: list[str] = Field(default_factory=list, max_length=200)


class NumbersIn(BaseModel):
    numbers: list[str] = Field(default_factory=list, max_length=200)


@router.get("")
async def status(ctx: ManagerDep, db: DbDep):
    return voice.to_dict(await voice.get(db, ctx.org.id))


@router.put("")
async def connect(body: ConnectIn, ctx: ManagerDep, db: DbDep):
    """Save the account's own carrier and point its calling trunk at it."""
    try:
        conn = await voice.connect(db, ctx.org, body, ctx.user.id)
    except voice.VoiceError as exc:
        raise HTTPException(422, str(exc)) from exc
    return voice.to_dict(conn)


@router.post("/numbers")
async def set_numbers(body: NumbersIn, ctx: ManagerDep, db: DbDep):
    try:
        conn = await voice.set_numbers(db, ctx.org.id, body.numbers)
    except voice.VoiceError as exc:
        raise HTTPException(422, str(exc)) from exc
    return voice.to_dict(conn)


@router.get("/twilio/numbers")
async def twilio_numbers(ctx: ManagerDep, db: DbDep):
    """The numbers in the account's connected Twilio account, so they can pick them instead of typing them."""
    conn = await voice.get(db, ctx.org.id)
    if conn is None or conn.provider != "twilio" or not conn.secret_enc:
        raise HTTPException(409, "Connect your Twilio account first.")
    from app.services import secret_store

    try:
        numbers = await voice.twilio_numbers(conn.account_sid, secret_store.decrypt_value(conn.secret_enc))
    except voice.VoiceError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"numbers": numbers}


@router.delete("")
async def disconnect(ctx: ManagerDep, db: DbDep):
    await voice.disconnect(db, ctx.org)
    return {"connected": False}
