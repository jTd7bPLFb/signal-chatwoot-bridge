#!/usr/bin/env python3
"""
Signal <-> Chatwoot bridge.

Two directions, one process:

  Signal -> Chatwoot
      signal-cli daemon exposes the JSON-RPC API over HTTP:
        POST /api/v1/rpc      requests (send, getAttachment, ...)
        GET  /api/v1/events   server-sent events: every inbound message as a
                              JSON-RPC notification  {"method":"receive",
                              "params":{"envelope":{...}}}
      The bridge subscribes to /api/v1/events (with Last-Event-ID replay on
      reconnect; signal-cli keeps the last 1000 events in memory), maps each
      inbound message to a Chatwoot Contact + Conversation in an "API" inbox
      and posts it as an incoming message. Inbound attachments are fetched
      with getAttachment (base64) and posted as multipart/form-data.

  Chatwoot -> Signal
      The API inbox's webhook (agent replies) is delivered to POST
      /chatwoot/webhook. Outgoing messages (message_type=outgoing, not a
      private note, not our own echo) are sent through POST /api/v1/rpc
      with method "send"; attachments in the webhook are downloaded and sent
      as data: URIs in the "attachments" param.

Run:  python bridge.py   (uvicorn; also works as `uvicorn bridge:app ...`)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("sigbridge")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        log.error("env %s=%r is not an integer - using %d", name, raw, default)
        return default


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
CHATWOOT_URL = os.getenv("CHATWOOT_URL", "http://127.0.0.1:3000").rstrip("/")
ACCOUNT_ID = _env_int("CHATWOOT_ACCOUNT_ID", 1)
INBOX_ID = _env_int("CHATWOOT_INBOX_ID", 1)                # the "API" inbox id
CHATWOOT_TOKEN = os.getenv("CHATWOOT_TOKEN", "").strip()   # inbox/agent access token
CHATWOOT_WEBHOOK_SECRET = os.getenv("CHATWOOT_WEBHOOK_SECRET", "").strip()

# signal-cli daemon (json-rpc over HTTP).
SIGNAL_URL = os.getenv("SIGNAL_URL", "http://127.0.0.1:8082").rstrip("/")
SIGNAL_NUMBER = os.getenv("SIGNAL_NUMBER", "").strip()     # +E164 of the registered number
# Optional trailing query for /api/v1/events, e.g. "?account=+E164".
SIGNAL_EVENTS_QUERY = os.getenv("SIGNAL_EVENTS_QUERY", "").strip()

# HTTP server this bridge listens on (the webhook receiver).
HOST = os.getenv("HOST", "127.0.0.1")
PORT = _env_int("PORT", 8099)

# Sender filters (comma separated E164).
IGNORE_SENDERS = {s.strip() for s in os.getenv("IGNORE_SENDERS", "").split(",") if s.strip()}
ALLOW_SENDERS = {s.strip() for s in os.getenv("ALLOW_SENDERS", "").split(",") if s.strip()}

# Chatwoot contact identifier prefix - keeps Signal contacts from colliding
# with WhatsApp / email contacts on the same account.
#   E.164 senders   -> signal:+15557770000
#   numberless (ACI) -> signal-aci:<uuid>
IDENTIFIER_PREFIX = os.getenv("IDENTIFIER_PREFIX", "signal:")
ACI_IDENTIFIER_PREFIX = os.getenv("ACI_IDENTIFIER_PREFIX", "signal-aci:")

# Marker written into our own Chatwoot messages so the webhook can skip them.
OUTGOING_ATTR = "signal_bridge"

# SSE reconnect backoff.
SSE_BACKOFF_MIN = float(os.getenv("SSE_BACKOFF_MIN", "1"))
SSE_BACKOFF_MAX = float(os.getenv("SSE_BACKOFF_MAX", "30"))

# --- attachments -----------------------------------------------------------
# Max bytes accepted in either direction (Signal itself caps at 100 MB).
MAX_ATTACHMENT_MB = _env_int("MAX_ATTACHMENT_MB", 50)
MAX_ATTACHMENT_BYTES = MAX_ATTACHMENT_MB * 1024 * 1024
# signal-cli attachment store ($XDG_DATA_HOME/signal-cli/attachments or
# ~/.local/share/signal-cli/attachments). Optional fallback read for inbox
# attachments when getAttachment is unavailable.
SIGNAL_ATTACHMENT_DIR = os.getenv(
    "SIGNAL_ATTACHMENT_DIR", "/var/lib/signal/.local/share/signal-cli/attachments").strip()
# Timeout for the getAttachment RPC (large base64 payload).
SIG_ATTACH_TIMEOUT = float(os.getenv("SIG_ATTACH_TIMEOUT", "120"))

# --------------------------------------------------------------------------
# Filesystem helpers
# --------------------------------------------------------------------------
def _safe_name(name: str | None, fallback: str) -> str:
    """Strip path separators and control chars from a filename."""
    if not name:
        return fallback
    base = os.path.basename(name.replace("\\", "/")).strip()
    base = "".join(ch for ch in base if ch.isprintable() and ch not in '/"<>|:*?')
    return base or fallback


def _ext_for(mime: str | None) -> str:
    m = (mime or "").lower()
    return {
        "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
        "image/gif": ".gif", "image/webp": ".webp", "image/heic": ".heic",
        "video/mp4": ".mp4", "video/3gpp": ".3gp", "audio/mpeg": ".mp3",
        "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/ogg": ".ogg",
        "audio/amr": ".amr", "application/pdf": ".pdf",
        "application/zip": ".zip", "text/plain": ".txt",
    }.get(m, "")


# --------------------------------------------------------------------------
# Chatwoot API
# --------------------------------------------------------------------------
def cw_headers() -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if CHATWOOT_TOKEN:
        h["Authorization"] = f"Bearer {CHATWOOT_TOKEN}"
    return h


def cw_auth_headers() -> dict[str, str]:
    """Headers for multipart requests (no explicit Content-Type: httpx sets
    it with the boundary)."""
    h = {}
    if CHATWOOT_TOKEN:
        h["Authorization"] = f"Bearer {CHATWOOT_TOKEN}"
    return h


async def cw_request(client: httpx.AsyncClient, method: str, path: str,
                     **kw: Any) -> Any:
    url = f"{CHATWOOT_URL}/api/v1/accounts/{ACCOUNT_ID}{path}"
    r = await client.request(method, url, headers=cw_headers(), **kw)
    if r.status_code >= 400:
        log.error("chatwoot %s %s -> %s %s", method, path, r.status_code, r.text[:400])
        return None
    try:
        return r.json()
    except ValueError:
        return None


def _identifier_for(addr: str, kind: str) -> str:
    """Chatwoot contact identifier for a Signal peer.
    kind 'phone' (E.164) -> signal:+E164 ; kind 'aci' -> signal-aci:<uuid>."""
    return (IDENTIFIER_PREFIX + addr) if kind == "phone" else (ACI_IDENTIFIER_PREFIX + addr)


async def cw_find_contact(client: httpx.AsyncClient, addr: str, kind: str) -> dict | None:
    ident = _identifier_for(addr, kind)
    res = await cw_request(client, "GET", "/contacts/search", params={"q": ident})
    items = (res or {}).get("payload", []) if isinstance(res, dict) else []
    if isinstance(items, dict):            # some versions wrap in a dict
        items = items.get("payload") or items.get("contacts") or []
    for c in items:
        if not isinstance(c, dict):
            continue
        if c.get("identifier") == ident:
            return c
        if kind == "phone" and c.get("phone_number") == addr:
            return c
    return None


async def cw_ensure_contact(client: httpx.AsyncClient, addr: str, kind: str,
                            name: str | None = None) -> int | None:
    contact = await cw_find_contact(client, addr, kind)
    if contact:
        return contact.get("id")
    ident = _identifier_for(addr, kind)
    payload: dict[str, Any] = {
        "inbox_id": INBOX_ID,
        "name": name or addr,
        "identifier": ident,
    }
    # A numberless (ACI) sender has no phone number - omit the field rather
    # than send an empty one, which Chatwoot would treat as "cleared".
    if kind == "phone":
        payload["phone_number"] = addr
    res = await cw_request(client, "POST", "/contacts", json=payload)
    if isinstance(res, dict):
        p = res.get("payload") or {}
        c = p.get("contact") if isinstance(p, dict) else None
        if not isinstance(c, dict):
            c = p if isinstance(p, dict) else {}
        if c.get("id"):
            return c["id"]
    contact = await cw_find_contact(client, addr, kind)   # race / already exists
    return contact.get("id") if contact else None


async def cw_ensure_conversation(client: httpx.AsyncClient, contact_id: int) -> int | None:
    res = await cw_request(client, "GET", f"/contacts/{contact_id}/conversations")
    for c in (res or []):
        if (isinstance(c, dict) and c.get("inbox_id") == INBOX_ID
                and c.get("status") in ("open", "pending", "snoozed")):
            return c.get("id")
    res = await cw_request(client, "POST", "/conversations", json={
        "source_id": f"signal:{contact_id}",
        "inbox_id": INBOX_ID,
        "contact_id": contact_id,
        "status": "open",
        "additional_attributes": {"channel": "signal"},
    })
    if isinstance(res, dict):
        return res.get("id")
    return None


async def cw_post_message(client: httpx.AsyncClient, conversation_id: int,
                          text: str, files: list[tuple[str, bytes, str]] | None = None) -> Any:
    """Post an incoming message. files = [(filename, bytes, mimetype), ...].

    With files the endpoint requires multipart/form-data (attachments[]);
    without files plain JSON."""
    if not files:
        body: dict[str, Any] = {
            "content": text,
            "message_type": "incoming",
            "private": False,
            "content_attributes": {OUTGOING_ATTR: True},
        }
        return await cw_request(client, "POST",
                                f"/conversations/{conversation_id}/messages",
                                json=body)
    url = f"{CHATWOOT_URL}/api/v1/accounts/{ACCOUNT_ID}/conversations/{conversation_id}/messages"
    data = {
        "content": text or "",
        "message_type": "incoming",
        "private": "false",
        "content_attributes": json.dumps({OUTGOING_ATTR: True}),
    }
    multipart = [("attachments[]", (fn, content, mime or "application/octet-stream"))
                 for fn, content, mime in files]
    try:
        r = await client.post(url, data=data, files=multipart,
                              headers=cw_auth_headers())
    except httpx.HTTPError as exc:
        log.error("chatwoot multipart post failed: %s", exc)
        return None
    if r.status_code >= 400:
        log.error("chatwoot multipart post -> %s %s", r.status_code, r.text[:400])
        return None
    try:
        return r.json()
    except ValueError:
        return None


# --------------------------------------------------------------------------
# signal-cli JSON-RPC (POST /api/v1/rpc)
# --------------------------------------------------------------------------
async def sig_rpc(client: httpx.AsyncClient, method: str, params: dict,
                  timeout: float = 60.0) -> Any:
    payload = {"jsonrpc": "2.0", "id": int(time.time() * 1000),
               "method": method, "params": params}
    try:
        r = await client.post(f"{SIGNAL_URL}/api/v1/rpc", json=payload, timeout=timeout)
    except httpx.HTTPError as exc:
        log.warning("signal rpc %s failed: %s", method, exc)
        return None
    if r.status_code >= 400:
        log.error("signal rpc %s -> %s %s", method, r.status_code, r.text[:400])
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    if isinstance(data, dict) and "error" in data:
        log.error("signal rpc %s error: %s", method, data["error"])
        return None
    return data.get("result") if isinstance(data, dict) else data


async def sig_get_attachment(client: httpx.AsyncClient, att_id: Any,
                             recipient: str) -> bytes | None:
    """Fetch one attachment: getAttachment RPC -> base64 data. Falls back to
    a local read from signal-cli's attachment store."""
    if not att_id:
        return None
    res = await sig_rpc(client, "getAttachment",
                        {"id": str(att_id), "recipient": recipient},
                        timeout=SIG_ATTACH_TIMEOUT)
    data_b64: str | None = None
    if isinstance(res, dict):
        data_b64 = res.get("data") or res.get("base64") or res.get("content")
    elif isinstance(res, str):
        data_b64 = res
    if data_b64:
        try:
            raw = base64.b64decode(data_b64)
        except Exception as exc:
            log.warning("getAttachment %s: bad base64 (%s)", att_id, exc)
            raw = None
        if raw is not None:
            if len(raw) > MAX_ATTACHMENT_BYTES:
                log.warning("attachment %s too large (%d bytes), skipped", att_id, len(raw))
                return None
            return raw
    # Fallback: signal-cli stores received attachments on disk.
    try:
        base = Path(SIGNAL_ATTACHMENT_DIR)
        if base.is_dir():
            for p in base.glob(str(att_id).replace("/", "_") + "*"):
                if p.is_file():
                    raw = p.read_bytes()
                    if len(raw) <= MAX_ATTACHMENT_BYTES:
                        return raw
    except OSError as exc:
        log.debug("attachment store lookup failed: %s", exc)
    return None


# --------------------------------------------------------------------------
# Mapping signal-cli message -> Chatwoot
# --------------------------------------------------------------------------
def _phone_of(addr: Any) -> str | None:
    """Addresses show up as "+E164", {"number": "+E164", ...} or nested
    {"source": ...}. Return the E164 if present."""
    if isinstance(addr, str):
        return addr if addr.startswith("+") else None
    if isinstance(addr, dict):
        for k in ("number", "sourceNumber", "source"):
            v = addr.get(k)
            if v:
                p = _phone_of(v)
                if p:
                    return p
    return None


def _uuid_of(addr: Any) -> str | None:
    """ACI/UUID of a peer: sourceUuid / sourceAddress.uuid / a bare UUID
    string. Returns a lowercase uuid string if present."""
    if isinstance(addr, str):
        s = addr.strip()
        # a plain string that is not an E.164 is either an ACI (uuid-shaped)
        # or something we cannot address - accept the uuid shape only.
        if s.startswith("+"):
            return None
        if len(s) == 36 and s.count("-") == 4:
            return s.lower()
        if len(s) == 32 and all(c in "0123456789abcdefABCDEF" for c in s):
            return s.lower()
        return None
    if isinstance(addr, dict):
        for k in ("sourceUuid", "uuid", "aci", "source"):
            v = addr.get(k)
            if v:
                u = _uuid_of(v)
                if u:
                    return u
    return None


def extract_inbound(msg: dict) -> dict | None:
    """Normalize a signal-cli receive notification into
    {kind, addr, phone, uuid, name, text, attachments, ts, group} or None.

    kind is 'phone' for an E.164 sender (addr = +E164) or 'aci' for a
    numberless (Signal Login) sender (addr = UUID). `phone` is empty / None
    for the ACI case. `addr` is always the string to use as a Signal address
    (recipient for send/getAttachment).

    msg may be the JSON-RPC notification {"method":"receive","params":{...}}
    or the bare envelope object (params).
    """
    if not isinstance(msg, dict):
        return None
    if msg.get("method") == "receive":
        params = msg.get("params") or {}
        if isinstance(params, dict):
            msg = params.get("result", params) if "result" in params else params
    env = msg.get("envelope") if isinstance(msg.get("envelope"), dict) else msg
    if not isinstance(env, dict):
        return None
    # Our own sent messages come back as sync messages - ignore.
    if env.get("sync") or env.get("sourceNumber") == SIGNAL_NUMBER:
        return None
    data = env.get("dataMessage")
    if not isinstance(data, dict):
        data = env.get("data_message") if isinstance(env.get("data_message"), dict) else {}
    text = data.get("message")
    attachments = data.get("attachments") or []
    if not text and not attachments:
        return None
    phone = _phone_of(env.get("sourceNumber") or env.get("source")
                      or env.get("sourceAddress"))
    uuid = None
    if not phone:
        # numberless sender (Signal Login): the ACI is the address
        uuid = _uuid_of(env.get("sourceUuid") or env.get("source_address")
                        or env.get("sourceAddress") or env.get("source"))
    if phone:
        kind, addr = "phone", phone
    elif uuid:
        kind, addr = "aci", uuid
    else:
        log.debug("skipping message without an E164 source or ACI")
        return None
    if addr in IGNORE_SENDERS or phone in IGNORE_SENDERS:
        return None
    if ALLOW_SENDERS and addr not in ALLOW_SENDERS and phone not in ALLOW_SENDERS:
        return None
    return {
        "kind": kind,
        "addr": addr,
        "phone": phone,
        "uuid": uuid,
        "name": env.get("sourceName") or env.get("source_name") or addr,
        "text": text or "",
        "attachments": attachments,
        "ts": env.get("timestamp") or data.get("timestamp"),
        "group": data.get("group"),
    }


async def _inbound_files(client: httpx.AsyncClient, item: dict) -> list[tuple[str, bytes, str]]:
    """Download the inbound Signal attachments; failures are skipped."""
    files: list[tuple[str, bytes, str]] = []
    recipient = item["addr"]          # E.164, or the ACI for numberless senders
    for i, att in enumerate(item.get("attachments") or []):
        if not isinstance(att, dict):
            continue
        att_id = att.get("id")
        mime = att.get("contentType") or "application/octet-stream"
        raw = await sig_get_attachment(client, att_id, recipient)
        if raw is None:
            log.warning("attachment %s from %s could not be fetched", att_id, recipient)
            continue
        fname = _safe_name(att.get("filename"), f"attachment-{i + 1}{_ext_for(mime)}")
        files.append((fname, raw, mime))
    return files


async def handle_inbound(client: httpx.AsyncClient, msg: dict) -> None:
    item = extract_inbound(msg)
    if not item:
        return
    addr, kind = item["addr"], item["kind"]
    log.info("inbound %s=%s chars=%d attachments=%d",
             kind, addr, len(item["text"]), len(item["attachments"] or []))
    contact_id = await cw_ensure_contact(client, addr, kind, item["name"])
    if not contact_id:
        log.error("could not ensure contact for %s", addr)
        return
    conversation_id = await cw_ensure_conversation(client, contact_id)
    if not conversation_id:
        log.error("could not ensure conversation for contact %s", contact_id)
        return
    files = await _inbound_files(client, item) if item["attachments"] else []
    res = await cw_post_message(client, conversation_id, item["text"], files or None)
    if res is None:
        log.error("could not post message for %s", addr)
    else:
        log.info("posted to conversation %s (contact %s, files=%d)",
                 conversation_id, contact_id, len(files))


# --------------------------------------------------------------------------
# SSE consumer: GET /api/v1/events
# --------------------------------------------------------------------------
class SseConsumer:
    """Keeps one connection to signal-cli's /api/v1/events and reconnects
    with Last-Event-ID so buffered events (last 1000) are not lost."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.last_event_id: str | None = None

    async def _dispatch(self, event_id: str | None, data: str) -> None:
        if event_id:
            self.last_event_id = event_id
        data = data.strip()
        if not data:
            return
        try:
            obj = json.loads(data)
        except ValueError:
            log.debug("non-JSON SSE data: %.200s", data)
            return
        if isinstance(obj, dict) and obj.get("method") not in (None, "receive"):
            return
        try:
            await handle_inbound(self.client, obj)
        except Exception:
            log.exception("inbound handling failed")

    async def run(self) -> None:
        url = f"{SIGNAL_URL}/api/v1/events{SIGNAL_EVENTS_QUERY}"
        backoff = SSE_BACKOFF_MIN
        while True:
            headers = {"Accept": "text/event-stream"}
            if self.last_event_id:
                headers["Last-Event-ID"] = self.last_event_id
            try:
                timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
                async with self.client.stream("GET", url, headers=headers,
                                              timeout=timeout) as r:
                    if r.status_code >= 400:
                        log.error("events -> %s", r.status_code)
                        await r.aread()
                        raise httpx.HTTPError(f"HTTP {r.status_code}")
                    log.info("SSE connected (Last-Event-ID=%s)", self.last_event_id)
                    backoff = SSE_BACKOFF_MIN
                    event_id: str | None = None
                    data_lines: list[str] = []
                    async for line in r.aiter_lines():
                        if line == "":
                            if data_lines:
                                await self._dispatch(event_id, "\n".join(data_lines))
                            event_id, data_lines = None, []
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("id:"):
                            event_id = line[3:].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
                        elif line.startswith("event:"):
                            pass
                    log.warning("SSE stream ended; reconnecting")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("SSE connection failed: %s", exc)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, SSE_BACKOFF_MAX)


# --------------------------------------------------------------------------
# Chatwoot webhook -> Signal
# --------------------------------------------------------------------------
def verify_chatwoot(raw: bytes, headers: dict[str, str]) -> bool:
    """Verify Chatwoot's webhook signature.

    Current format (signed webhooks):  X-Chatwoot-Signature: sha256=<hex>
    over "{X-Chatwoot-Timestamp}.{raw_body}".
    Older API-inbox HMAC: plain hex HMAC over raw_body only.
    Both are accepted when the secret is set; no secret = no verification."""
    if not CHATWOOT_WEBHOOK_SECRET:
        return True
    sig = (headers.get("x-chatwoot-signature") or "").strip()
    if not sig:
        return False
    ts = (headers.get("x-chatwoot-timestamp") or "").strip()
    candidates = []
    if ts:
        signed = f"{ts}.".encode() + raw
        candidates.append("sha256=" + hmac.new(
            CHATWOOT_WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest())
    candidates.append(hmac.new(
        CHATWOOT_WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest())
    return any(hmac.compare_digest(c, sig) for c in candidates)


async def _contact_address(client: httpx.AsyncClient, conversation: dict,
                           event: dict) -> str | None:
    """The Signal address (E.164 or ACI) to reply to for this conversation.

    phone_number first; else the contact identifier with either prefix
    (signal:+E164 for numbered senders, signal-aci:<uuid> for numberless)."""
    meta = conversation.get("meta")
    if isinstance(meta, dict):
        contact = meta.get("contact")
        if isinstance(contact, dict) and contact.get("phone_number"):
            return contact.get("phone_number")
        if isinstance(contact, dict):
            ident = contact.get("identifier") or ""
            if ident.startswith(ACI_IDENTIFIER_PREFIX):
                return ident[len(ACI_IDENTIFIER_PREFIX):]
            if ident.startswith(IDENTIFIER_PREFIX):
                return ident[len(IDENTIFIER_PREFIX):]
    contact_id = conversation.get("contact_id")
    if not contact_id and isinstance(meta, dict):
        c = meta.get("contact")
        if isinstance(c, dict):
            contact_id = c.get("id")
    if not contact_id:
        return None
    res = await cw_request(client, "GET", f"/contacts/{contact_id}")
    payload = res.get("payload") if isinstance(res, dict) else None
    c = payload.get("contact") if isinstance(payload, dict) and "contact" in payload else payload
    if not isinstance(c, dict):
        return None
    if c.get("phone_number"):
        return c["phone_number"]
    ident = c.get("identifier") or ""
    if ident.startswith(ACI_IDENTIFIER_PREFIX):
        return ident[len(ACI_IDENTIFIER_PREFIX):]
    if ident.startswith(IDENTIFIER_PREFIX):
        return ident[len(IDENTIFIER_PREFIX):]
    return None


def _event_attachments(event: dict) -> list[dict]:
    """Attachments from a message_created webhook: usually event["attachments"];
    fall back to conversation.messages[] entry with the same id."""
    atts = event.get("attachments")
    if isinstance(atts, list) and atts:
        return [a for a in atts if isinstance(a, dict)]
    for m in ((event.get("conversation") or {}).get("messages") or []):
        if isinstance(m, dict) and m.get("id") == event.get("id"):
            a = m.get("attachments")
            if isinstance(a, list):
                return [x for x in a if isinstance(x, dict)]
    return []


async def _outbound_attachment_uris(client: httpx.AsyncClient,
                                    atts: list[dict]) -> list[str]:
    """Download Chatwoot attachments and turn them into data: URIs that
    signal-cli's send accepts ("attachments": ["data:;filename=x;base64,..."])."""
    uris: list[str] = []
    for a in atts:
        url = a.get("data_url") or a.get("url")
        if not url:
            aid = a.get("id")
            if not aid:
                continue
            url = f"{CHATWOOT_URL}/api/v1/accounts/{ACCOUNT_ID}/messages/{aid}/attachment"
        try:
            async with client.stream("GET", url, headers=cw_auth_headers()) as r:
                if r.status_code >= 400:
                    log.warning("attachment download %s -> %s", url, r.status_code)
                    continue
                content = await r.aread()
        except httpx.HTTPError as exc:
            log.warning("attachment download %s failed: %s", url, exc)
            continue
        if len(content) > MAX_ATTACHMENT_BYTES:
            log.warning("attachment %s too large (%d bytes), skipped",
                        a.get("id") or url, len(content))
            continue
        mime = a.get("content_type") or a.get("file_type") or "application/octet-stream"
        if "/" not in mime:
            mime = "application/octet-stream"
        fname = _safe_name(a.get("filename") or a.get("file_name")
                           or f"attachment{a.get('extension') or ''}", "attachment")
        b64 = base64.b64encode(content).decode()
        uris.append(f"data:{mime};filename={fname};base64,{b64}")
    return uris


async def handle_chatwoot_event(client: httpx.AsyncClient, event: dict) -> None:
    if event.get("event") != "message_created":
        return
    if event.get("message_type") != "outgoing":
        return
    if event.get("private") is True:                     # private note
        return
    attrs = event.get("content_attributes") or {}
    if isinstance(attrs, dict) and attrs.get(OUTGOING_ATTR):
        return                                            # our own echo
    conversation = event.get("conversation") or {}
    inbox_id = conversation.get("inbox_id") or event.get("inbox_id")
    if INBOX_ID and inbox_id and inbox_id != INBOX_ID:
        return
    text = event.get("content") or ""
    atts = _event_attachments(event)
    if not text and not atts:
        return
    addr = await _contact_address(client, conversation, event)
    if not addr:
        log.warning("outgoing message: contact address not resolvable; ignoring")
        return
    attach_uris = await _outbound_attachment_uris(client, atts) if atts else []
    log.info("outgoing -> %s chars=%d attachments=%d", addr, len(text), len(attach_uris))
    params: dict[str, Any] = {
        "account": SIGNAL_NUMBER,
        "recipients": [addr],
        "message": text,
    }
    if attach_uris:
        params["attachments"] = attach_uris
    res = await sig_rpc(client, "send", params, timeout=SIG_ATTACH_TIMEOUT)
    if res is None:
        log.error("signal send failed for %s", addr)


# --------------------------------------------------------------------------
# FastAPI app + background tasks
# --------------------------------------------------------------------------
app = FastAPI()
_state: dict[str, Any] = {"client": None, "sse_task": None}


@app.on_event("startup")
async def _startup() -> None:
    client = httpx.AsyncClient(timeout=90.0)
    _state["client"] = client
    log.info("bridge starting: signal=%s chatwoot=%s inbox=%s",
             SIGNAL_NUMBER, CHATWOOT_URL, INBOX_ID)
    if not SIGNAL_NUMBER:
        log.error("SIGNAL_NUMBER is empty - sends will fail")
    consumer = SseConsumer(client)
    _state["sse_task"] = asyncio.create_task(consumer.run())


@app.on_event("shutdown")
async def _shutdown() -> None:
    t = _state.get("sse_task")
    if t:
        t.cancel()
    client = _state.get("client")
    if client:
        await client.aclose()


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "signal": SIGNAL_NUMBER, "inbox": INBOX_ID}


@app.post("/chatwoot/webhook")
async def chatwoot_webhook(request: Request) -> JSONResponse:
    raw = await request.body()
    if not verify_chatwoot(raw, dict(request.headers)):
        return JSONResponse({"ok": False, "error": "bad signature"}, status_code=403)
    try:
        event = json.loads(raw)
    except ValueError:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    client = _state.get("client")
    if client is None:
        return JSONResponse({"ok": False, "error": "not ready"}, status_code=503)
    try:
        await handle_chatwoot_event(client, event)
    except Exception:
        log.exception("chatwoot event failed")
        # Never 500 to Chatwoot - it would mark the delivery failed and retry.
    return JSONResponse({"ok": True})


def main() -> None:
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT, log_level=os.getenv("LOG_LEVEL", "info").lower())


if __name__ == "__main__":
    main()
