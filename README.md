# Signal ↔ Chatwoot bridge

Two-way bridge between a **Signal** number (registered with [signal-cli](https://github.com/AsamK/signal-cli)) and a **Chatwoot** API-channel inbox. Text and attachments, both directions.

```
Signal network
     │   signal-cli daemon, JSON-RPC over HTTP
     │     POST /api/v1/rpc     → send, getAttachment
     │     GET  /api/v1/events  → SSE: inbound messages (method "receive")
     ▼
  bridge  ──►  Chatwoot API   Contact + Conversation + incoming Message
     ▲
     │   POST /chatwoot/webhook   (agent replies, outgoing messages)
  Chatwoot
```

Chatwoot has no Signal channel. The bridge plugs that gap: Signal messages land in an **API** inbox as ordinary conversations (agents reply, label, assign as usual), and agent replies are sent back over Signal.

## What it does

- **Signal → Chatwoot**: every inbound message creates or reuses a contact (identifier `signal:+E164`, or `signal-aci:<uuid>` for a numberless Signal Login sender) and an open conversation in the API inbox, then posts an incoming message. Inbound attachments are fetched via `getAttachment` and posted as multipart `attachments[]`.
- **Chatwoot → Signal**: the API inbox webhook fires `message_created` for agent replies; outgoing messages (not private notes, not our own echo) are sent via `POST /api/v1/rpc` `send`, with attachments as `data:` URIs.
- **Loop guard**: bridge-posted messages carry `content_attributes.signal_bridge=true`; the webhook handler ignores those and `private=true` notes.
- **No polling**: inbound is an SSE subscription to `/api/v1/events` with `Last-Event-ID` reconnect replay (signal-cli buffers the last 1000 events).
- **Webhook signatures**: accepts the current Chatwoot format (`X-Chatwoot-Timestamp` + `X-Chatwoot-Signature: sha256=…` over `{timestamp}.{raw_body}`) and the older API-inbox HMAC (hex over the body).

## Two deployment shapes — pick one

| | host-native (`INSTALL.md`) | Docker stack (`docker/README.md`) |
|---|---|---|
| signal-cli | native on the host, systemd | `registry.gitlab.com/packaging/signal-cli/signal-cli-native` container |
| bridge | host venv, systemd | built from `docker/Dockerfile` |
| Docker → bridge | socat relay on the compose gateway | bridge joins `chatwoot_default` |
| webhook URL | `http://172.18.0.1:8099/chatwoot/webhook` | `http://signal-bridge:8099/chatwoot/webhook` |
| update signal-cli | re-download, restart unit | bump the image tag, `docker compose up -d` |

Both use the same `bridge.py` and the same message mapping. If you already run Chatwoot in Docker, the Docker stack is the shorter path: no host packages, no socat, no systemd units.

### Quick start (Docker)

```bash
cd docker
cp .env.example .env          # SIGNAL_NUMBER, CHATWOOT_INBOX_ID, CHATWOOT_TOKEN
# one-time, interactive: register the Signal number
docker compose run --rm signal-cli -a +E164 register
docker compose run --rm signal-cli -a +E164 verify 123456
docker compose up -d
```

Then in Chatwoot create an **API** inbox and set its webhook to `http://signal-bridge:8099/chatwoot/webhook`.
See [`docker/README.md`](docker/README.md) for prerequisites, the `chatwoot_default` network, and notes.

### Quick start (host-native)

See [`INSTALL.md`](INSTALL.md) — signal-cli 0.14.11 native bundle, systemd units, socat relay, Chatwoot API inbox, and the test commands.

## Requirements

- A phone number that can receive one SMS or voice code (the WhatsApp Cloud API number **cannot** — it is not a phone you can receive codes on). Signal offers a voice-call verification fallback (`register -v`/`--voice`, only after an SMS attempt, may ask for a captcha), and the format is E.164: `+` + country code + number, digits only (`+50760001234`, not `+507 6000 1234`).
- Chatwoot (self-hosted CE works) with an API-channel inbox: inbox id (the number in `/settings/inboxes/<N>`), access token (Profile Settings -> Access Token), webhook URL, and the inbox's Webhook Secret. The API inbox page's **Inbox Identifier** and **User Identity Validation** are Client-API fields and are not used by the bridge.
- signal-cli 0.14.11 (the daemon's `/api/v1/events` replay and numberless-account linking arrive in 0.14.10+).

Removing the number later is three separate steps — deactivate on the server (`signal-cli -a +E164 unregister`), delete local state (`deleteLocalAccountData` or drop the `signal-cli-data` volume), and remove `SIGNAL_NUMBER` from `.env`. See [`INSTALL.md`](INSTALL.md) §1 and [`docker/README.md`](docker/README.md) §5a; Chatwoot contacts stay, the inbox just stops receiving.

## Limits

- **1:1 only** — Signal groups are ignored.
- Senders with a number are keyed `signal:+E164`; **numberless** senders (Signal Login, ACI only) are keyed `signal-aci:<uuid>`, have no phone_number, and are replied to by UUID — signal-cli accepts a UUID as recipient.
- A crash window exists: signal-cli's SSE buffer is in memory (1000 events); messages arriving while the daemon itself is down are lost (Signal has acked them).
- Attachments are capped at `MAX_ATTACHMENT_MB` (default 50), in memory in both directions.

## Tests

```bash
python test_unit.py          # extract / signature / guard / attachment helpers, no network
python test_integration.py   # stub Chatwoot + stub signal-cli (RPC + SSE), full flows
```

The integration test needs `python-multipart` (only the stub parses multipart) and `fastapi`, `uvicorn`, `httpx` from `requirements.txt`.

## License

MIT — see [`LICENSE`](LICENSE).
