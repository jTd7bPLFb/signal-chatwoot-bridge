#!/usr/bin/env python3
"""Offline tests for bridge.py (no network, no signal-cli, no Chatwoot).

Run:  /home/u10aac47e/chatwoot-bot/.venv/bin/python test_unit.py
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os

os.environ.setdefault("SIGNAL_NUMBER", "+15550000001")
os.environ.setdefault("CHATWOOT_WEBHOOK_SECRET", "s3cret")
os.environ.setdefault("CHATWOOT_TOKEN", "tok")

import bridge  # noqa: E402

FAILS: list[str] = []


def check(name: str, got, want) -> None:
    ok = got == want
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        print("     got: ", repr(got)[:300])
        print("     want:", repr(want)[:300])
        FAILS.append(name)


def env(**kw):
    base = {"sourceNumber": "+15550000001"}
    base.update(kw)
    return base


def sse(data) -> dict:
    """The JSON-RPC notification shape signal-cli emits on /api/v1/events."""
    return {"jsonrpc": "2.0", "method": "receive", "params": data}


# --- extract_inbound -------------------------------------------------------
def test_extract():
    e = bridge.extract_inbound(sse({"envelope": env(
        sourceNumber="+15557770000", sourceName="Ann",
        dataMessage={"message": "hello", "timestamp": 1})}))
    check("SSE receive notification -> text", e["text"], "hello")
    check("SSE receive notification -> phone", e["phone"], "+15557770000")
    check("SSE receive notification -> name", e["name"], "Ann")

    # bare envelope (no method wrapper)
    e = bridge.extract_inbound({"envelope": env(
        sourceNumber="+15557770000", dataMessage={"message": "bare"})})
    check("bare envelope text", e["text"], "bare")

    # flat envelope fields (no envelope wrapper)
    e = bridge.extract_inbound({"sourceNumber": "+15557770000",
                                "dataMessage": {"message": "flat"}})
    check("flat envelope", e["text"], "flat")

    # own echo / sync -> None
    check("sync echo ignored",
          bridge.extract_inbound(sse({"envelope": env(sync={"dataMessage": {"message": "x"}})})),
          None)
    check("own number ignored",
          bridge.extract_inbound(sse({"envelope": env(sourceNumber="+15550000001",
                                                      dataMessage={"message": "x"})})), None)

    # dict-style source address
    e = bridge.extract_inbound({"envelope": {"sourceAddress": {"number": "+15557770000"},
                                            "dataMessage": {"message": "hi"}}})
    check("sourceAddress dict phone", e["phone"], "+15557770000")

    e = bridge.extract_inbound(sse({"envelope": env(
        sourceNumber=None, source={"+15557770000": {}},
        dataMessage={"message": "hi"})}))
    check("dict source without number -> None", e, None)

    # ACI-only sender (numberless, Signal Login): accepted now, keyed on the ACI
    ACI = "4b0e0f7a-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
    e = bridge.extract_inbound(sse({"envelope": {"sourceUuid": ACI,
                                                   "dataMessage": {"message": "hi"}}}))
    check("aci-only sender -> kind aci", e["kind"], "aci")
    check("aci-only sender -> addr is the uuid", e["addr"], ACI)
    check("aci-only sender -> no phone", e["phone"], None)
    check("aci-only sender -> name falls back to addr", e["name"], ACI)

    # ACI in sourceAddress.uuid, no number anywhere
    e = bridge.extract_inbound(sse({"envelope": {
        "sourceAddress": {"uuid": ACI.upper()},
        "dataMessage": {"message": "hi"}}}))
    check("sourceAddress.uuid -> lowercased aci", e["addr"], ACI)

    # an E.164 sender with a uuid present keeps the phone as the address
    e = bridge.extract_inbound(sse({"envelope": {"sourceNumber": "+15557770000",
                                                   "sourceUuid": ACI,
                                                   "dataMessage": {"message": "hi"}}}))
    check("phone wins when both present", (e["kind"], e["addr"]),
          ("phone", "+15557770000"))

    # a sender with neither a number nor a uuid-shaped identifier -> None
    check("no number and no uuid -> None",
          bridge.extract_inbound(sse({"envelope": {"source": "garbage",
                                                   "dataMessage": {"message": "hi"}}})), None)
    check("uuid-shaped garbage -> None",
          bridge.extract_inbound(sse({"envelope": {"sourceUuid": "not-a-uuid",
                                                   "dataMessage": {"message": "hi"}}})), None)

    # attachments only
    e = bridge.extract_inbound(sse({"envelope": env(
        sourceNumber="+15557770000",
        dataMessage={"attachments": [{"fileName": "a.jpg"}]})}))
    check("attachment-only kept", e["text"], "")
    check("attachment list", len(e["attachments"]), 1)

    # empty / reaction
    check("empty dataMessage -> None",
          bridge.extract_inbound(sse({"envelope": env(
              sourceNumber="+15557770000", dataMessage={"message": ""})})), None)
    check("reaction ignored",
          bridge.extract_inbound(sse({"envelope": env(
              sourceNumber="+15557770000",
              dataMessage={"reaction": {"emoji": "\U0001f44d"}})})), None)

    # non-receive method -> handled by caller, but extract must not blow up
    check("other method object -> None",
          bridge.extract_inbound({"jsonrpc": "2.0", "method": "receipt",
                                  "params": {"envelope": {}}}), None)


# --- verify_chatwoot --------------------------------------------------------
def test_verify():
    raw = b'{"event":"message_created"}'
    # legacy api-inbox format: plain hex over raw body
    sig = hmac.new(b"s3cret", raw, hashlib.sha256).hexdigest()
    check("valid signature (legacy)",
          bridge.verify_chatwoot(raw, {"x-chatwoot-signature": sig}), True)
    # current format: sha256= over "{timestamp}.{body}"
    ts = "1700000000"
    sig2 = "sha256=" + hmac.new(b"s3cret", f"{ts}.".encode() + raw,
                                 hashlib.sha256).hexdigest()
    check("valid signature (timestamp)",
          bridge.verify_chatwoot(raw, {"x-chatwoot-signature": sig2,
                                       "x-chatwoot-timestamp": ts}), True)
    check("bad signature",
          bridge.verify_chatwoot(raw, {"x-chatwoot-signature": "00" * 32}), False)
    check("missing signature with secret set",
          bridge.verify_chatwoot(raw, {}), False)
    bridge.CHATWOOT_WEBHOOK_SECRET = ""
    check("no secret configured -> pass", bridge.verify_chatwoot(raw, {}), True)
    bridge.CHATWOOT_WEBHOOK_SECRET = "s3cret"


# --- attachment helpers -----------------------------------------------------
def test_attachment_helpers():
    from pathlib import Path
    check("safe_name strips path", bridge._safe_name("../../etc/passwd", "x"), "passwd")
    check("safe_name fallback", bridge._safe_name(None, "f"), "f")
    check("ext image/jpeg", bridge._ext_for("image/jpeg"), ".jpg")
    check("ext unknown", bridge._ext_for("application/x-foo"), "")
    check("event attachments top-level",
          bridge._event_attachments({"attachments": [{"id": 1}, {"id": 2}]}),
          [{"id": 1}, {"id": 2}])
    check("event attachments from conversation messages",
          bridge._event_attachments({"id": 9, "conversation": {"messages": [
              {"id": 9, "attachments": [{"id": 3}]}]}}), [{"id": 3}])
    check("event attachments none", bridge._event_attachments({}), [])


# --- send-path guards -------------------------------------------------------
def test_guards():
    import asyncio

    class FakeClient:
        async def request(self, *a, **kw):
            raise AssertionError("no HTTP expected for ignored events")

    async def run():
        for name, ev in [
            ("non message_created", {"event": "conversation_created"}),
            ("incoming msg", {"event": "message_created", "message_type": "incoming"}),
            ("private note", {"event": "message_created", "message_type": "outgoing",
                              "private": True}),
            ("bridge marker", {"event": "message_created", "message_type": "outgoing",
                               "content_attributes": {"signal_bridge": True}}),
            ("no content", {"event": "message_created", "message_type": "outgoing",
                            "content": ""}),
        ]:
            try:
                await bridge.handle_chatwoot_event(FakeClient(), ev)
                print("ok   guard: " + name)
            except AssertionError:
                print("FAIL guard: " + name + " (reached HTTP)")
                FAILS.append("guard: " + name)

    asyncio.run(run())


if __name__ == "__main__":
    test_extract()
    test_verify()
    test_attachment_helpers()
    test_guards()
    print()
    if FAILS:
        print("FAILED:", FAILS)
        raise SystemExit(1)
    print("all tests passed")
