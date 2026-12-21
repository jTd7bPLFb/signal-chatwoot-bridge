#!/usr/bin/env python3
"""Integration test with stub HTTP servers: fake signal-cli daemon (RPC + SSE)
and fake Chatwoot API. Runs bridge.py's runtime against them, offline.

Covers: inbound text/attachments, contact+conversation reuse, outgoing
webhook -> send, outgoing attachments -> data URIs, loop guards, signature
formats (legacy + timestamped), healthz.

Run:  /home/u10aac47e/chatwoot-bot/.venv/bin/python test_integration.py
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys

os.environ["SIGNAL_NUMBER"] = "+15550000001"
os.environ["CHATWOOT_WEBHOOK_SECRET"] = "s3cret"
os.environ["CHATWOOT_TOKEN"] = "tok"
os.environ["CHATWOOT_INBOX_ID"] = "7"
os.environ["CHATWOOT_ACCOUNT_ID"] = "1"
os.environ["LOG_LEVEL"] = "WARNING"

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

# --- fake Chatwoot ---------------------------------------------------------
cw = FastAPI()
CW = {"contacts": {}, "conversations": {}, "messages": [], "uploads": [],
      "files": {}, "next_contact": 1, "next_conv": 1}
ATT_BYTES = b"\x89PNG\r\n\x1a\n" + b"A" * 64


@cw.get("/api/v1/accounts/{acct}/contacts/search")
async def cw_search(acct: int, q: str = ""):
    q = q.strip().lower()
    out = []
    for c in CW["contacts"].values():
        hay = " ".join(str(c.get(k) or "") for k in
                       ("name", "email", "phone_number", "identifier")).lower()
        if q and q in hay:
            out.append(c)
    return {"meta": {"count": len(out)}, "payload": out}


@cw.post("/api/v1/accounts/{acct}/contacts")
async def cw_contact_new(acct: int, request: Request):
    body = await request.json()
    cid = CW["next_contact"]
    CW["next_contact"] += 1
    c = {"id": cid, **body}
    CW["contacts"][cid] = c
    return {"payload": {"contact": c, "contact_inbox": {"source_id": f"s{cid}"}}}


@cw.get("/api/v1/accounts/{acct}/contacts/{cid}")
async def cw_contact(acct: int, cid: int):
    c = CW["contacts"].get(cid)
    return {"payload": c} if c else JSONResponse({"error": "nf"}, status_code=404)


@cw.get("/api/v1/accounts/{acct}/contacts/{cid}/conversations")
async def cw_contact_convs(acct: int, cid: int):
    return [v for v in CW["conversations"].values() if v["contact_id"] == cid]


@cw.post("/api/v1/accounts/{acct}/conversations")
async def cw_conv_new(acct: int, request: Request):
    body = await request.json()
    vid = CW["next_conv"]
    CW["next_conv"] += 1
    v = {"id": vid, **body}
    CW["conversations"][vid] = v
    return {"id": vid, "inbox_id": body["inbox_id"]}


@cw.post("/api/v1/accounts/{acct}/conversations/{vid}/messages")
async def cw_msg_new(acct: int, vid: int, request: Request):
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("multipart/form-data"):
        form = await request.form()
        files = []
        for key, val in form.multi_items():
            if key == "attachments[]" and hasattr(val, "read"):
                fn = getattr(val, "filename", "blob")
                content = await val.read()
                files.append((fn, len(content),
                              val.content_type if hasattr(val, "content_type") else None))
        msg = {
            "conversation_id": vid,
            "content": form.get("content") or "",
            "message_type": form.get("message_type"),
            "private": str(form.get("private")).lower() == "true",
            "content_attributes": json.loads(form.get("content_attributes") or "{}"),
            "files": files,
            "multipart": True,
        }
        CW["uploads"].append(msg["files"])
    else:
        body = await request.json()
        msg = {"conversation_id": vid, **body}
    CW["messages"].append(msg)
    return {"id": len(CW["messages"]), "content": msg.get("content")}


@cw.get("/api/v1/accounts/{acct}/messages/{mid}/attachment")
async def cw_attachment(acct: int, mid: int):
    return Response(content=ATT_BYTES, media_type="image/png")


# --- fake signal-cli -------------------------------------------------------
sig = FastAPI()
SIG = {"sends": [], "sse_events": [], "rpc_calls": [], "att_recipients": [],
       "connected": asyncio.Event()}
ATT_SIGNAL = {"id": "att-1.jpg", "contentType": "image/jpeg", "filename": "photo.jpg",
              "size": 5}
ATT_PAYLOAD = b"\xff\xd8\xff\xe0HelloJPEG"


@sig.post("/api/v1/rpc")
async def sig_rpc(request: Request):
    body = await request.json()
    SIG["rpc_calls"].append(body.get("method"))
    if body.get("method") == "send":
        SIG["sends"].append(body["params"])
        return {"jsonrpc": "2.0", "id": body.get("id"), "result": {"timestamp": 1}}
    if body.get("method") == "getAttachment":
        SIG["att_recipients"].append((body.get("params") or {}).get("recipient"))
        return {"jsonrpc": "2.0", "id": body.get("id"),
                "result": {"data": base64.b64encode(ATT_PAYLOAD).decode()}}
    return {"jsonrpc": "2.0", "id": body.get("id"), "result": None}


@sig.get("/api/v1/events")
async def sig_events(request: Request):
    SIG["connected"].set()

    async def gen():
        idx = 0
        yield ": keepalive\n\n"
        while True:
            while idx < len(SIG["sse_events"]):
                ev = SIG["sse_events"][idx]
                idx += 1
                yield f"id: {ev['id']}\ndata: {json.dumps(ev['payload'])}\n\n"
            await asyncio.sleep(0.05)

    return StreamingResponse(gen(), media_type="text/event-stream")


async def main() -> int:
    import socket

    def free_port() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    p_cw, p_sig, p_br = free_port(), free_port(), free_port()
    s1 = uvicorn.Server(uvicorn.Config(cw, host="127.0.0.1", port=p_cw, log_level="error"))
    s2 = uvicorn.Server(uvicorn.Config(sig, host="127.0.0.1", port=p_sig, log_level="error"))
    t1 = asyncio.create_task(s1.serve())
    t2 = asyncio.create_task(s2.serve())
    await asyncio.sleep(0.6)

    os.environ["CHATWOOT_URL"] = f"http://127.0.0.1:{p_cw}"
    os.environ["SIGNAL_URL"] = f"http://127.0.0.1:{p_sig}"
    os.environ["CHATWOOT_URL"] = os.environ["CHATWOOT_URL"]

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import bridge

    cfg3 = uvicorn.Config(bridge.app, host="127.0.0.1", port=p_br,
                          log_level="error", lifespan="on")
    s3 = uvicorn.Server(cfg3)
    t3 = asyncio.create_task(s3.serve())
    await asyncio.sleep(1.0)

    fails: list[str] = []

    def check(name, got, want):
        ok = got == want
        print(("ok   " if ok else "FAIL ") + name)
        if not ok:
            print("     got: ", repr(got)[:300])
            print("     want:", repr(want)[:300])
            fails.append(name)

    def sign(payload: dict) -> tuple[bytes, dict]:
        raw = json.dumps(payload).encode()
        ts = "1700000000"
        sigv = "sha256=" + hmac.new(b"s3cret", f"{ts}.".encode() + raw,
                                    hashlib.sha256).hexdigest()
        return raw, {"Content-Type": "application/json",
                     "x-chatwoot-signature": sigv, "x-chatwoot-timestamp": ts}

    # 1. SSE connected
    check("SSE stream connected", SIG["connected"].is_set(), True)

    # 2. Inbound text
    SIG["sse_events"].append({
        "id": "1",
        "payload": {"jsonrpc": "2.0", "method": "receive",
                    "params": {"envelope": {
                        "sourceNumber": "+15557770000", "sourceName": "Ann",
                        "dataMessage": {"message": "hello from signal",
                                        "timestamp": 1700000000000}}}},
    })
    await asyncio.sleep(0.8)
    check("contact created", len(CW["contacts"]), 1)
    c = next(iter(CW["contacts"].values()))
    check("contact identifier", c["identifier"], "signal:+15557770000")
    check("conversation created", len(CW["conversations"]), 1)
    check("text message posted", CW["messages"][-1]["content"], "hello from signal")
    check("message incoming", CW["messages"][-1]["message_type"], "incoming")
    check("bridge marker set",
          CW["messages"][-1]["content_attributes"]["signal_bridge"], True)
    check("text message was JSON", CW["messages"][-1].get("multipart", False), False)

    # 3. Inbound attachment (getAttachment -> multipart upload)
    SIG["sse_events"].append({
        "id": "2",
        "payload": {"jsonrpc": "2.0", "method": "receive",
                    "params": {"envelope": {
                        "sourceNumber": "+15557770000",
                        "dataMessage": {"message": "", "timestamp": 1700000001000,
                                        "attachments": [dict(ATT_SIGNAL, id="att-1.jpg")]}}}},
    })
    await asyncio.sleep(0.8)
    check("getAttachment RPC called", SIG["rpc_calls"].count("getAttachment"), 1)
    check("getAttachment recipient is the phone", SIG["att_recipients"][0],
          "+15557770000")
    last = CW["messages"][-1]
    check("attachment message is multipart", last.get("multipart", False), True)
    check("one file uploaded", len(last["files"]), 1)
    check("file name kept", last["files"][0][0], "photo.jpg")
    check("file bytes", last["files"][0][1], len(ATT_PAYLOAD))
    check("file mime", last["files"][0][2], "image/jpeg")
    check("bridge marker on multipart",
          last["content_attributes"].get("signal_bridge"), True)

    # 4. Second text message reuses contact + conversation
    SIG["sse_events"].append({
        "id": "3",
        "payload": {"jsonrpc": "2.0", "method": "receive",
                    "params": {"envelope": {
                        "sourceNumber": "+15557770000",
                        "dataMessage": {"message": "second", "timestamp": 1700000002000}}}},
    })
    await asyncio.sleep(0.5)
    check("no duplicate contact", len(CW["contacts"]), 1)
    check("no duplicate conversation", len(CW["conversations"]), 1)
    check("second message posted", CW["messages"][-1]["content"], "second")

    # 5. Chatwoot webhook: agent reply (text) -> signal-cli send
    conv = next(iter(CW["conversations"].values()))
    webhook_ev = {
        "event": "message_created",
        "message_type": "outgoing",
        "private": False,
        "content": "agent reply",
        "inbox_id": 7,
        "conversation": {
            "id": conv["id"], "inbox_id": 7,
            "contact_id": c["id"], "meta": {"contact": c},
        },
    }
    raw, hdr = sign(webhook_ev)
    async with httpx.AsyncClient() as cl:
        r = await cl.post(f"http://127.0.0.1:{p_br}/chatwoot/webhook", content=raw,
                          headers=hdr)
    check("webhook accepted", r.status_code, 200)
    await asyncio.sleep(0.5)
    check("signal send called", len(SIG["sends"]), 1)
    sent1 = SIG["sends"][0]
    check("send account", sent1["account"], "+15550000001")
    check("send recipients", sent1["recipients"], ["+15557770000"])
    check("send message", sent1["message"], "agent reply")
    check("no attachments param for text-only", "attachments" in sent1, False)

    # 6. Chatwoot webhook: agent reply WITH attachment (data_url) -> data URI
    att_ev = dict(webhook_ev, content="", attachments=[{
        "id": 55, "file_type": "image", "content_type": "image/png",
        "filename": "screenshot.png",
        "data_url": f"http://127.0.0.1:{p_cw}/api/v1/accounts/1/messages/55/attachment",
    }])
    raw, hdr = sign(att_ev)
    async with httpx.AsyncClient() as cl:
        r = await cl.post(f"http://127.0.0.1:{p_br}/chatwoot/webhook", content=raw,
                          headers=hdr)
    check("attachment webhook accepted", r.status_code, 200)
    await asyncio.sleep(0.8)
    check("second send called", len(SIG["sends"]), 2)
    sent2 = SIG["sends"][1]
    check("attachment send has attachments", len(sent2.get("attachments", [])), 1)
    uri = sent2.get("attachments", [""])[0]
    check("data URI prefix", uri.startswith("data:"), True)
    check("data URI has filename", "filename=screenshot.png" in uri, True)
    check("data URI has base64", ";base64," in uri, True)
    b64 = uri.split(";base64,", 1)[1]
    check("data URI payload", base64.b64decode(b64), ATT_BYTES)

    # 7. Attachment via id-only attachment entry (no data_url)
    att_ev2 = dict(webhook_ev, content="see attached", attachments=[{
        "id": 55, "file_type": "image", "content_type": "image/png",
        "filename": "screenshot.png"}])
    raw, hdr = sign(att_ev2)
    async with httpx.AsyncClient() as cl:
        await cl.post(f"http://127.0.0.1:{p_br}/chatwoot/webhook", content=raw,
                      headers=hdr)
    await asyncio.sleep(0.8)
    sent3 = SIG["sends"][2]
    check("id-only attachment resolved via API", len(sent3.get("attachments", [])), 1)
    check("text kept with attachment", sent3["message"], "see attached")

    # 8. Private note / bridge echo / incoming must not send
    n_before = len(SIG["sends"])
    for ev in (dict(webhook_ev, private=True),
               dict(webhook_ev, content_attributes={"signal_bridge": True}),
               dict(webhook_ev, message_type="incoming")):
        raw, hdr = sign(ev)
        async with httpx.AsyncClient() as cl:
            await cl.post(f"http://127.0.0.1:{p_br}/chatwoot/webhook", content=raw,
                          headers=hdr)
    await asyncio.sleep(0.4)
    check("no send for ignored events", len(SIG["sends"]), n_before)

    # 9. Bad signature -> 403
    async with httpx.AsyncClient() as cl:
        r = await cl.post(f"http://127.0.0.1:{p_br}/chatwoot/webhook", content=b"{}",
                          headers={"Content-Type": "application/json",
                                   "x-chatwoot-signature": "00" * 32})
    check("bad signature -> 403", r.status_code, 403)

    # 10. Numberless (ACI) sender: contact by signal-aci:<uuid>, reply to the UUID
    ACI = "4b0e0f7a-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
    SIG["sse_events"].append({
        "id": "4",
        "payload": {"jsonrpc": "2.0", "method": "receive",
                    "params": {"envelope": {
                        "sourceUuid": ACI, "sourceName": "",
                        "dataMessage": {"message": "from a numberless account",
                                        "timestamp": 1700000003000}}}},
    })
    await asyncio.sleep(0.8)
    check("aci contact created", len(CW["contacts"]), 2)
    aci_contact = [c for c in CW["contacts"].values()
                   if c.get("identifier") == f"signal-aci:{ACI}"]
    check("aci contact found", len(aci_contact), 1)
    ac = aci_contact[0] if aci_contact else {}
    check("aci contact has no phone_number", "phone_number" in ac, False)
    check("aci message posted", CW["messages"][-1]["content"], "from a numberless account")

    # reply to the numberless contact: send must go to the UUID
    aci_conv = [v for v in CW["conversations"].values() if v["contact_id"] == ac.get("id")]
    check("aci conversation created", len(aci_conv), 1)
    aci_ev = {
        "event": "message_created", "message_type": "outgoing", "private": False,
        "content": "reply to numberless", "inbox_id": 7,
        "conversation": {
            "id": aci_conv[0]["id"] if aci_conv else 0, "inbox_id": 7,
            "contact_id": ac.get("id"), "meta": {"contact": ac},
        },
    }
    raw, hdr = sign(aci_ev)
    async with httpx.AsyncClient() as cl:
        r = await cl.post(f"http://127.0.0.1:{p_br}/chatwoot/webhook", content=raw,
                          headers=hdr)
    check("aci webhook accepted", r.status_code, 200)
    await asyncio.sleep(0.8)
    sent_aci = [s for s in SIG["sends"] if s["recipients"] == [ACI]]
    check("send addressed to the uuid", len(sent_aci), 1)
    check("send text", sent_aci[0]["message"] if sent_aci else None, "reply to numberless")

    # 11. Numberless sender with an attachment: getAttachment recipient is the UUID
    SIG["sse_events"].append({
        "id": "5",
        "payload": {"jsonrpc": "2.0", "method": "receive",
                    "params": {"envelope": {
                        "sourceUuid": ACI,
                        "dataMessage": {"message": "", "timestamp": 1700000004000,
                                        "attachments": [dict(ATT_SIGNAL, id="att-2.jpg")]}}}},
    })
    await asyncio.sleep(0.8)
    check("getAttachment recipient is the uuid", SIG["att_recipients"][-1], ACI)
    check("aci attachment message multipart", CW["messages"][-1].get("multipart"), True)
    check("aci attachment file uploaded", len(CW["messages"][-1].get("files", [])), 1)

    # 12. healthz
    async with httpx.AsyncClient() as cl:
        r = await cl.get(f"http://127.0.0.1:{p_br}/healthz")
    check("healthz", r.json().get("ok"), True)

    for server in (s1, s2, s3):
        server.should_exit = True
    for t in (t1, t2, t3):
        try:
            await asyncio.wait_for(t, timeout=3)
        except Exception:
            t.cancel()

    print()
    if fails:
        print("FAILED:", fails)
        return 1
    print("all integration tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
