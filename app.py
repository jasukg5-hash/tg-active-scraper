import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetParticipantsRequest
from telethon.tl.functions.messages import GetDialogsRequest
from telethon.tl.types import (
    ChannelParticipantsAdmins,
    InputPeerChannel,
    InputPeerEmpty,
    PeerChannel,
    User,
)

API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
TG_SESSION = os.environ.get("TG_SESSION", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "templates" / "index.html"

app = FastAPI(title="Telegram Active Talkers Scraper")


def require_auth(x_app_password: str = Header(default="")):
    if APP_PASSWORD and x_app_password != APP_PASSWORD:
        raise HTTPException(status_code=401, detail="Invalid app password")


def get_client() -> TelegramClient:
    if not API_ID or not API_HASH or not TG_SESSION:
        raise HTTPException(
            status_code=500,
            detail="Missing API_ID, API_HASH, or TG_SESSION environment variables.",
        )
    return TelegramClient(StringSession(TG_SESSION), API_ID, API_HASH)


def format_time_ago(dt: datetime) -> str:
    now = datetime.now(timezone.utc)
    total_seconds = max(0, int((now - dt).total_seconds()))
    if total_seconds < 60:
        return f"{total_seconds}s ago"
    if total_seconds < 3600:
        return f"{total_seconds // 60}m ago"
    if total_seconds < 86400:
        return f"{total_seconds // 3600}h ago"
    return f"{total_seconds // 86400}d ago"


async def get_admin_ids(client: TelegramClient, entity) -> set[int]:
    admin_ids: set[int] = set()
    try:
        offset = 0
        limit = 200
        while True:
            participants = await client(
                GetParticipantsRequest(
                    channel=entity,
                    filter=ChannelParticipantsAdmins(),
                    offset=offset,
                    limit=limit,
                    hash=0,
                )
            )
            if not participants.users:
                break
            for u in participants.users:
                admin_ids.add(u.id)
            if len(participants.users) < limit:
                break
            offset += len(participants.users)
    except Exception:
        pass
    return admin_ids


class GroupRef(BaseModel):
    id: int
    access_hash: int | None = None


class ScrapeRequest(BaseModel):
    group_ids: list[int] = Field(default_factory=list)
    groups: list[GroupRef] = Field(default_factory=list)
    days: int = Field(default=2, ge=1, le=30)


@app.get("/", response_class=HTMLResponse)
async def home():
    if not INDEX_FILE.is_file():
        raise HTTPException(status_code=404, detail="templates/index.html not found")
    return FileResponse(INDEX_FILE)


@app.get("/api/groups", dependencies=[Depends(require_auth)])
async def list_groups():
    async with get_client() as client:
        result = await client(
            GetDialogsRequest(
                offset_date=None,
                offset_id=0,
                offset_peer=InputPeerEmpty(),
                limit=200,
                hash=0,
            )
        )
        groups = [
            {
                "id": c.id,
                "access_hash": getattr(c, "access_hash", None),
                "title": c.title,
            }
            for c in result.chats
            if getattr(c, "megagroup", False)
        ]
        return {"groups": groups}


@app.post("/api/scrape", dependencies=[Depends(require_auth)])
async def scrape_groups(payload: ScrapeRequest):
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=payload.days)
    all_members: dict[int, dict] = {}
    errors: list[str] = []

    targets: list[GroupRef] = list(payload.groups)
    if not targets and payload.group_ids:
        targets = [GroupRef(id=gid) for gid in payload.group_ids]

    async with get_client() as client:
        me = await client.get_me()
        # Populate Telethon's entity cache from dialogs first
        dialogs = await client(
            GetDialogsRequest(
                offset_date=None,
                offset_id=0,
                offset_peer=InputPeerEmpty(),
                limit=200,
                hash=0,
            )
        )
        chat_map = {c.id: c for c in dialogs.chats if getattr(c, "megagroup", False)}

        for g in targets:
            try:
                chat = chat_map.get(g.id)
                if chat is not None:
                    entity = chat
                elif g.access_hash is not None:
                    entity = InputPeerChannel(g.id, g.access_hash)
                else:
                    entity = await client.get_entity(PeerChannel(g.id))

                admin_ids = await get_admin_ids(client, entity)
                msg_count = 0
                max_messages = 25000  # safety guard per group to avoid Render HTTP timeout

                async for message in client.iter_messages(entity, limit=max_messages):
                    if not message.date or message.date < cutoff_date:
                        break
                    msg_count += 1
                    if msg_count % 2000 == 0:
                        await asyncio.sleep(0.3)

                    sender = message.sender
                    if not isinstance(sender, User):
                        continue
                    if sender.bot or sender.id == me.id or sender.id in admin_ids:
                        continue

                    uid = sender.id
                    if uid not in all_members or message.date > all_members[uid]["raw_date"]:
                        full_name = (
                            f"{sender.first_name or ''} {sender.last_name or ''}".strip()
                            or "User"
                        )
                        all_members[uid] = {
                            "id": uid,
                            "name": full_name,
                            "username": sender.username,
                            "is_premium": bool(getattr(sender, "premium", False)),
                            "raw_date": message.date,
                            "time_ago": format_time_ago(message.date),
                        }
                await asyncio.sleep(0.5)
            except Exception as e:
                errors.append(f"{g.id}: {e}")

    sorted_users = sorted(all_members.values(), key=lambda x: x["raw_date"], reverse=True)
    for u in sorted_users:
        u.pop("raw_date", None)

    return {
        "days": payload.days,
        "errors": errors,
        "all": sorted_users,
        "premium": [u for u in sorted_users if u["is_premium"]],
        "usernames": [u for u in sorted_users if u["username"]],
        "ids_only": [u for u in sorted_users if not u["username"]],
    }
    
