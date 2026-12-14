import asyncio
import json
import logging
import os
import sqlite3
import uuid
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("openbot-signal")

SIGNAL_RPC_URL = os.getenv("SIGNAL_RPC_URL", "http://signal-cli:8080").rstrip("/")
SIGNAL_ACCOUNT = os.environ["SIGNAL_ACCOUNT"]
OPENBOT_BASE_URL = os.getenv("OPENBOT_BASE_URL", "http://server:3001").rstrip("/")
DB_PATH = os.getenv("GATEWAY_DB", "/data/gateway.sqlite3")
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL_SECONDS", "2"))
REPLY_TIMEOUT = int(os.getenv("REPLY_TIMEOUT_SECONDS", "180"))
ALLOWED_USERS: dict[str, dict[str, str]] = json.loads(os.getenv("SIGNAL_ALLOWED_USERS_JSON", "{}"))
AGENTS: dict[str, list[str]] = json.loads(os.getenv("SIGNAL_AGENTS_JSON", "{}"))
DEFAULT_AGENT = os.getenv("SIGNAL_DEFAULT_AGENT", "assistant")

signal_http = httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5))
openbot_http = httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5))


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
        sender TEXT NOT NULL,
        agent_key TEXT NOT NULL,
        organization_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        PRIMARY KEY(sender, agent_key)
    )""")
    conn.commit()
    return conn


def session_get(sender: str, agent_key: str) -> str | None:
    with db() as conn:
        row = conn.execute(
            "SELECT conversation_id FROM sessions WHERE sender=? AND agent_key=?",
            (sender, agent_key),
        ).fetchone()
    return row[0] if row else None


def session_set(sender: str, agent_key: str, organization_id: str, conversation_id: str) -> None:
    with db() as conn:
        conn.execute(
            """INSERT INTO sessions(sender,agent_key,organization_id,conversation_id)
            VALUES(?,?,?,?) ON CONFLICT(sender,agent_key) DO UPDATE SET
            organization_id=excluded.organization_id, conversation_id=excluded.conversation_id""",
            (sender, agent_key, organization_id, conversation_id),
        )


def session_reset(sender: str, agent_key: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE sender=? AND agent_key=?", (sender, agent_key))


def user_config(sender: str) -> dict[str, str] | None:
    return ALLOWED_USERS.get(sender)


async def signal_rpc(method: str, params: dict[str, Any]) -> Any:
    response = await signal_http.post(
        f"{SIGNAL_RPC_URL}/api/v1/rpc",
        json={"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params},
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("error"):
        raise RuntimeError(payload["error"].get("message", "signal-cli RPC error"))
    return payload.get("result")


async def send_signal(recipient: str, message: str) -> None:
    # Signal's send RPC accepts one or more E.164 recipients.
    await signal_rpc("send", {"account": SIGNAL_ACCOUNT, "recipients": [recipient], "message": message[:6000]})


def api_headers(api_key: str, idempotency: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if idempotency:
        headers["Idempotency-Key"] = str(uuid.uuid4())
    return headers


async def openbot_request(method: str, path: str, api_key: str, body: dict | None = None, params: dict | None = None):
    response = await openbot_http.request(
        method, f"{OPENBOT_BASE_URL}{path}", headers=api_headers(api_key, method in {"POST", "PATCH", "PUT", "DELETE"}),
        json=body, params=params,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"OpenBot API returned {response.status_code}: {response.text[:500]}")
    return response.json() if response.content else {}


def org_path(org: str) -> str:
    return f"/api/v2/organizations/{org}"


async def ensure_conversation(sender: str, user: dict[str, str], alias: str) -> tuple[str, list[str]]:
    bot_ids = AGENTS.get(alias)
    if not bot_ids:
        raise ValueError(f"Unknown or unconfigured Agent: {alias}")
    agent_key = ",".join(bot_ids)
    existing = session_get(sender, agent_key)
    if existing:
        return existing, bot_ids
    org = user.get("organization_id", "default")
    result = await openbot_request(
        "POST", f"{org_path(org)}/conversations", user["api_key"],
        {"botIds": bot_ids, "group": len(bot_ids) > 1},
    )
    conversation = result.get("conversation", {})
    conversation_id = conversation.get("id")
    if not conversation_id:
        raise RuntimeError("OpenBot did not return conversation.id")
    session_set(sender, agent_key, org, conversation_id)
    return conversation_id, bot_ids


async def wait_for_replies(user: dict[str, str], org: str, conversation_id: str, bot_ids: list[str], sent_id: str) -> str:
    deadline = asyncio.get_running_loop().time() + REPLY_TIMEOUT
    while asyncio.get_running_loop().time() < deadline:
        result = await openbot_request(
            "GET", f"{org_path(org)}/conversations/{conversation_id}/messages",
            user["api_key"], params={"limit": 50},
        )
        messages = result.get("messages", [])
        # API returns newest first. Only report completed/failed Bot messages after this user turn.
        own_index = next((i for i, m in enumerate(messages) if m.get("id") == sent_id), None)
        if own_index is not None:
            candidates = messages[:own_index]
            replies = [
                m for m in reversed(candidates)
                if m.get("role") == "bot" and m.get("botId") in bot_ids
                and m.get("status") in {"completed", "failed"} and m.get("text")
            ]
            done_ids = {m.get("botId") for m in replies}
            if all(bot_id in done_ids for bot_id in bot_ids):
                return "\n\n".join(
                    f"[{m.get('botId')}] {m.get('text')}" for m in replies
                )[:6000]
        await asyncio.sleep(POLL_INTERVAL)
    return "รับคำสั่งแล้ว แต่ Agent ยังไม่ตอบภายในเวลาที่กำหนด ตรวจสอบสถานะได้ด้วย /status"


async def process_text(sender: str, text: str) -> str | None:
    user = user_config(sender)
    if not user:
        log.warning("Rejected non-allowlisted sender: %s", sender)
        return None
    selected = DEFAULT_AGENT
    # Persist the selected alias for this sender.
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS preferences (sender TEXT PRIMARY KEY, agent_alias TEXT NOT NULL)")
        row = conn.execute("SELECT agent_alias FROM preferences WHERE sender=?", (sender,)).fetchone()
        selected = row[0] if row else DEFAULT_AGENT

    command, _, argument = text.strip().partition(" ")
    command = command.lower()
    if command == "/help":
        return "OpenBot Signal commands:\n/agents - list agents\n/agent <name> - select agent or group\n/reset - new conversation\n/status - gateway status\nSend any other text to chat."
    if command == "/agents":
        return "Available Agents:\n" + "\n".join(f"- {name}" for name in AGENTS)
    if command == "/agent":
        if argument not in AGENTS:
            return "Unknown Agent. Use /agents to list available agents."
        with db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS preferences (sender TEXT PRIMARY KEY, agent_alias TEXT NOT NULL)")
            conn.execute("INSERT INTO preferences(sender,agent_alias) VALUES(?,?) ON CONFLICT(sender) DO UPDATE SET agent_alias=excluded.agent_alias", (sender, argument))
        return f"Selected Agent: {argument}"
    if command == "/reset":
        ids = AGENTS.get(selected, [])
        session_reset(sender, ",".join(ids))
        return f"Conversation reset for {selected}."
    if command == "/status":
        try:
            r = await signal_http.get(f"{SIGNAL_RPC_URL}/api/v1/check")
            r.raise_for_status()
            return f"Signal Gateway online. OpenBot: {OPENBOT_BASE_URL}. Selected Agent: {selected}."
        except Exception as exc:
            return f"Gateway online; Signal daemon check failed: {exc}"

    org = user.get("organization_id", "default")
    conversation_id, bot_ids = await ensure_conversation(sender, user, selected)
    message_id = f"signal-{uuid.uuid4()}"
    await openbot_request(
        "POST", f"{org_path(org)}/conversations/{conversation_id}/messages", user["api_key"],
        {"id": message_id, "text": text},
    )
    return await wait_for_replies(user, org, conversation_id, bot_ids, message_id)


async def handle_signal_event(event: dict[str, Any]) -> None:
    params = event.get("params", {})
    envelope = params.get("envelope", {})
    data = envelope.get("dataMessage", {})
    message = data.get("message")
    sender = envelope.get("sourceNumber") or envelope.get("source")
    if not message or not sender or sender == SIGNAL_ACCOUNT:
        return
    try:
        reply = await process_text(sender, message)
        if reply:
            await send_signal(sender, reply)
    except Exception:
        log.exception("Failed to process Signal message from %s", sender)
        try:
            await send_signal(sender, "ขออภัย ระบบประมวลผลข้อความไม่สำเร็จ กรุณาลองใหม่หรือติดต่อผู้ดูแลระบบ")
        except Exception:
            log.exception("Could not send failure notice")


async def event_loop() -> None:
    delay = 1
    while True:
        try:
            async with signal_http.stream("GET", f"{SIGNAL_RPC_URL}/api/v1/events", timeout=None) as response:
                response.raise_for_status()
                delay = 1
                data_lines: list[str] = []
                async for line in response.aiter_lines():
                    if line.startswith("data:"):
                        data_lines.append(line[5:].strip())
                    elif line == "" and data_lines:
                        raw = "\n".join(data_lines)
                        data_lines.clear()
                        try:
                            event = json.loads(raw)
                            if event.get("method") == "receive":
                                asyncio.create_task(handle_signal_event(event))
                        except json.JSONDecodeError:
                            log.warning("Invalid Signal SSE event")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Signal event stream disconnected; retrying in %ss", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


@asynccontextmanager
async def lifespan(_: FastAPI):
    with db():
        pass
    task = asyncio.create_task(event_loop())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await signal_http.aclose()
    await openbot_http.aclose()


app = FastAPI(title="OpenBot Signal Gateway", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health():
    try:
        r = await signal_http.get(f"{SIGNAL_RPC_URL}/api/v1/check")
        signal_ok = r.status_code == 200
    except Exception:
        signal_ok = False
    return JSONResponse({"ok": signal_ok, "signalCli": signal_ok, "openbotConfigured": bool(OPENBOT_BASE_URL)})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("GATEWAY_PORT", "8088")))
