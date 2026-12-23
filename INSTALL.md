# Signal <-> Chatwoot bridge

Two-way bridge between a Signal number (registered with **signal-cli**) and a
Chatwoot **API-channel inbox**.

**Two deployment shapes, pick one:**

| | this file (§1-§8) | `docker/README.md` |
|---|---|---|
| signal-cli | native on the host, systemd | `signal-cli-native` container |
| bridge | host venv, systemd | built from `docker/Dockerfile` |
| Docker → bridge | socat relay on the compose gateway | bridge joins `chatwoot_default` |
| webhook URL | `http://172.18.0.1:8099/chatwoot/webhook` | `http://signal-bridge:8099/chatwoot/webhook` |

The message mapping, attachment handling and signature verification are
identical in both; this file is the host-native one.

```
Signal network
     │  signal-cli daemon, JSON-RPC over HTTP on 127.0.0.1:8082
     │    POST /api/v1/rpc     -> send
     │    GET  /api/v1/events  -> SSE: inbound messages (method "receive")
     ▼
bridge.py  ──►  Chatwoot API  (Contact + Conversation + incoming Message)
   ▲
   │  POST /chatwoot/webhook  (agent replies, outgoing messages)
Chatwoot (Docker)  ──►  socat on compose gateway IP  ──►  127.0.0.1:8099
```

## 1. Signal number and signal-cli

- A phone number **separate from the WhatsApp Cloud API number** (that one
  cannot receive SMS/voice verification). A VoIP number that accepts SMS or a
  landline that accepts a voice call works. Signal offers a voice call
  fallback for verification.
- **`+E164` everywhere in this file is a placeholder** for that number in E.164
  format: `+` + country calling code + subscriber number, digits only, no
  spaces/dashes. Panama (507) example: `+50760001234` (not `+507 6000 1234`).
  Signal requires the leading `+`.
- Latest release at time of writing: **signal-cli 0.14.11**. Pick
  `signal-cli-<ver>-Linux-native.tar.gz` (no Java needed) or the JVM bundle
  (needs Java 21+).

Install (native bundle):

```bash
cd /opt
base=https://github.com/AsamK/signal-cli/releases/download/v0.14.11
curl -LO $base/signal-cli-0.14.11-Linux-native.tar.gz
curl -LO $base/signal-cli-0.14.11-Linux-native.tar.gz.asc
# verify the .asc against AsamK's GPG key (published in the repo README), then:
tar xzf signal-cli-0.14.11-Linux-native.tar.gz -C /opt
ln -s /opt/signal-cli /usr/local/bin/signal-cli
signal-cli --version
```

Create the service user and register the number as the **primary device**
(one SMS or voice code, once):

```bash
useradd -r -m -d /var/lib/signal signal
sudo -u signal -H signal-cli -a +E164 register       # code by SMS
sudo -u signal -H signal-cli -a +E164 verify 123456
```

Notes on registration:

- The `-a +E164` must come **before** the subcommand; options of the
  subcommand come **after** it: `register --voice`, not `--voice register`.
  `verify` takes the code only (no `--voice`).
- **Voice fallback**: `signal-cli -a +E164 register -v` (or `--voice`) asks for
  the code by voice call instead of SMS. Voice verification only works after an
  SMS attempt — run plain `register` first, **wait at least a minute**, then
  `register --voice`. Requesting it too early fails with:
  `Invalid verification method: Before requesting voice verification you need
  to request SMS verification and wait a minute.`
- If Signal asks for a captcha (`Captcha required for verification`), add
  `--captcha <token>`: open
  `https://signalcaptchas.org/registration/generate.html`, solve it,
  **right-click** the "Open Signal" link -> Copy Link -> use that URL.
- The voice path is not reliable for every number/version (reported failures:
  "no call arrives", "Captcha invalid"). It is a fallback, not a guarantee.
- **Rate limits (429)**: `Failed to register: [429] Rate Limited (RateLimitException)`
  (or `StatusCode: 429 (RegistrationRetryException)`) is Signal's own
  registration throttle. Every `register` attempt counts — including the failed
  "voice too early" one and captcha failures; reports show the lock after as
  few as 2-3 attempts. There is no way around it: **stop and wait** (start with
  ~1 hour, then a few hours, then 24 h). Retrying in a loop can extend the
  block. When you retry, do one clean attempt: plain `register` must go through
  without an error (that is what opens the voice path on a landline), wait the
  full minute, then `register --voice` (plus `--captcha <token>` if asked).
- The `signalcaptcha://` prefix in the captcha token is stripped by signal-cli
  automatically — paste the link as copied.

Data lives under `/var/lib/signal/.local/share/signal-cli` (HOME of the
service user).

### Removing the number

Three separate operations — they do not imply each other:

```bash
# 1. server side: deactivate the account for this number (stops all traffic).
#    By default this only deactivates: `register` again reactivates it WITHOUT
#    an SMS as long as the local data still exists. For a primary device it
#    means other users can no longer message this number.
sudo -u signal -H signal-cli -a +E164 unregister

# 2. local state: delete the account data on this host. Only after unregister.
#    Not undoable without re-registering (and re-verifying by SMS).
sudo -u signal -H signal-cli -a +E164 deleteLocalAccountData

# 3. stop feeding the bridge: remove SIGNAL_NUMBER from .env, stop the units.
```

Notes:

- Deleting the Signal *account* permanently is a Signal-app action (from the
  phone that owns it); `unregister` here only removes this device's
  registration. An unregistered (but not deleted) account still owns the number
  on Signal's side for a while.
- With Docker (see `docker/README.md`): `docker compose run --rm signal-cli -a +E164 unregister`,
  then `docker compose down` and `docker volume rm signal-cli-data` for a full
  clean slate.
- Chatwoot is not touched: contacts/conversations stay; the API inbox simply
  stops receiving. Delete the inbox or repoint the webhook if retiring the number.

## 2. signal-cli daemon

```bash
sudo -u signal -H signal-cli -a +E164 daemon --http=127.0.0.1:8082
```

- `--http=HOST:PORT`; loopback only.
- Single-account mode (`-a +E164`, as above): `/api/v1/events` has no account
  query param. In multi-account mode (daemon started without `-a`) the events
  endpoint may need `?account=+E164` — in that case set `SIGNAL_EVENTS_QUERY`
  in the bridge `.env`.
- Inbound messages are **pushed as SSE events** on `/api/v1/events`. Each event
  has an `id`; signal-cli keeps the last **1000** events in memory and replays
  them when a client reconnects with `Last-Event-ID` (since 0.14.10/PR #2133,
  and PR #2166 keeps events that arrive before the first client connects).
  The bridge reconnects with `Last-Event-ID` automatically.

The unit file is `signal-cli.service` (edit the number, install to
`/etc/systemd/system/`, `systemctl daemon-reload && systemctl enable --now
signal-cli`).

Check:

```bash
curl -s http://127.0.0.1:8082/api/v1/check          # or just: curl -v .../api/v1/events (should stream)
```

## 3. Chatwoot API inbox

1. Settings -> Inboxes -> **Add Inbox** -> **API**. Give it the webhook URL
   below and save. The inbox settings page then shows a section titled
   **API Channel** with four fields: Webhook URL, Webhook Secret, Inbox
   Identifier, User Identity Validation.
2. **Webhook URL** (Chatwoot is in Docker, so it reaches the host through the
   compose gateway; in the docker stack it is `http://signal-bridge:8099/...`):

   ```
   http://172.18.0.1:8099/chatwoot/webhook
   ```

### Which Chatwoot field goes where

| Chatwoot | `.env` | Notes |
|---|---|---|
| Webhook URL (you typed it) | — | must point at the bridge: `.../chatwoot/webhook` |
| **Webhook Secret** | `CHATWOOT_WEBHOOK_SECRET` | signs the `message_created` webhook: `X-Chatwoot-Signature: sha256=<hex>` over `{X-Chatwoot-Timestamp}.{raw_body}`. With the secret set, a missing or wrong signature is rejected (403). Leave empty to accept unsigned webhooks. |
| inbox **id** | `CHATWOOT_INBOX_ID` | the number in the page URL `/app/accounts/1/settings/inboxes/7` -> `7` |
| Profile settings -> **Access Token** | `CHATWOOT_TOKEN` | a **user** access token, sent as `Authorization: Bearer <token>`. Per user, not per inbox. The user must be an agent who can see this inbox. |
| **Inbox Identifier** | — | *not used*. This is the Client API id (`/public/api/v1/inboxes/{inbox_identifier}/...`); the bridge uses the Application API. |
| **User Identity Validation** | — | *not used*. HMAC token for the Client API (widget) auth. |

The access token is not shown on the inbox page: it lives in **Profile
Settings** (bottom-left avatar) -> Access Token, of an admin/agent of that
account. `CHATWOOT_ACCOUNT_ID` is the numeric account in the dashboard URL
(`/app/accounts/1/...`).

If the account page shows an "API channel" access token for the inbox itself,
that inbox-scoped token is also accepted as `CHATWOOT_TOKEN` (narrower
privileges: only the API inbox). Either works.

### Verify

```bash
# 401/403 = wrong token or wrong account id; 200 = fine
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $CHATWOOT_TOKEN" \
  "$CHATWOOT_URL/api/v1/accounts/$CHATWOOT_ACCOUNT_ID/inboxes/$CHATWOOT_INBOX_ID"
```

## 4. Bridge service

```bash
useradd -r -m -d /opt/signal-chatwoot-bridge sigbridge
cd /opt/signal-chatwoot-bridge
# copy bridge.py, requirements.txt, env.example -> .env (edit)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
chmod 600 .env
cp sigbridge.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sigbridge
journalctl -u sigbridge -f
```

Health: `curl http://127.0.0.1:8099/healthz`.

## 5. socat relay for Docker -> host

Chatwoot's containers cannot reach the host's `127.0.0.1`; they reach the host
through the compose network's gateway IP (same pattern as the Proton bridge).

```bash
docker network inspect chatwoot_default \
  -f '{{range .IPAM.Config}}{{.Gateway}} {{end}}'
# e.g. 172.18.0.1
```

Edit `sigbridge-socat.service` (`GATEWAY=...`), install and enable.
Relay: `172.18.0.1:8099 -> 127.0.0.1:8099`.

Firewall (ufw, if enabled) — container→host traffic hits `INPUT`:

```bash
ufw allow from 172.18.0.0/16 to any port 8099 proto tcp comment 'chatwoot -> signal bridge'
```

Test from inside the compose network:

```bash
docker run --rm --network chatwoot_default busybox \
  wget -qO- http://172.18.0.1:8099/healthz
```

## 6. Mapping

| Direction | What happens |
|---|---|
| Signal → Chatwoot | SSE event `{"method":"receive","params":{"envelope":{...}}}` → contact lookup by identifier `signal:+E164` (exact match, also matched on phone_number) — or `signal-aci:<uuid>` for a numberless sender — → existing open conversation in the inbox, else created → `incoming` message posted (JSON for text, multipart `attachments[]` when files are present) |
| Chatwoot → Signal | inbox webhook `message_created`, `message_type=outgoing`, not private, no `signal_bridge` marker → contact address (`phone_number`, else the identifier after its prefix) → `POST /api/v1/rpc` `{"method":"send","params":{"account":"+E164","recipients":["+E164 or <uuid>"],"message":"...","attachments":["data:mime;filename=name;base64,..."]}}` |
| Loop guard | bridge posts with `content_attributes.signal_bridge=true`; the webhook handler ignores those plus `private=true` notes |

### Attachments

Inbound (Signal → Chatwoot):

- The receive envelope carries `dataMessage.attachments[]` with `id`,
  `contentType`, `filename`. For each entry the bridge calls
  `getAttachment {id, recipient}` → `{"data": "<base64>"}`, decodes, and
  posts the message as **multipart/form-data** with `attachments[]` (Chatwoot
  requires multipart for files; there is no JSON URL-based way to attach on
  create). If `getAttachment` fails the bridge tries a local read from
  `SIGNAL_ATTACHMENT_DIR` and, failing that, posts the text alone and logs it.
- An attachment-only message (`message` empty/absent) is still posted — it is
  not dropped as "empty".

Outbound (Chatwoot → Signal):

- `message_created` for an outgoing message carries `attachments[]`
  (`id`, `file_type`, `content_type`, `filename`, `data_url`). The bridge
  downloads each attachment (using `data_url`, or the account API
  `GET /messages/{id}/attachment` when only `id` is present) and sends it as a
  `data:<mime>;filename=<name>;base64,<b64>` URI in the `attachments` param —
  the same format signal-cli accepts for `--attachment` on the CLI. Nothing
  touches the daemon's filesystem.
- Size cap: `MAX_ATTACHMENT_MB` (default 50). Oversize files are skipped and
  logged, the message text still goes out.

Webhook signature: the bridge accepts both formats — the current signed-webhook
headers (`X-Chatwoot-Timestamp` + `X-Chatwoot-Signature: sha256=<hex>` over
`{timestamp}.{raw_body}`) and the older API-inbox HMAC (plain hex over the
body). With `CHATWOOT_WEBHOOK_SECRET` set, a missing or wrong signature is 403.

## 7. Limits / known gaps

- **Numberless senders** (Signal Login accounts, ACI only, no phone number) are
  supported: identity is `signal-aci:<uuid>`, the Chatwoot contact has no
  `phone_number`, and replies / `getAttachment` are addressed to the UUID
  (signal-cli accepts a UUID as recipient). Filters accept E.164 or ACI.
- **Groups are ignored** (1:1 only). `extract_inbound` carries `group` in the
  parsed item but the handler does not use it.
- Signal "sync messages" (your own outgoing, copied back to the daemon) are
  ignored by `env.sync` / `sourceNumber == SIGNAL_NUMBER`.
- Chatwoot's contact search is a **substring** match; the bridge requires an
  exact `identifier` (or exact phone) match so it does not attach to a
  different contact.
- A crash window exists: SSE buffer is in memory in signal-cli and only 1000
  events; after a daemon restart the buffer is empty (messages that arrived
  while the daemon was down are lost, Signal's server has acked them).
- signal-cli rate limits (429 with challenge tokens) apply to registration and
  bulk sends; the bridge logs RPC errors and does not retry.
- Attachment bytes pass through the bridge in memory (base64 → decoded →
  multipart); a 50 MB file is ~67 MB of base64 inside the RPC JSON. For
  anything larger lower `MAX_ATTACHMENT_MB` or raise the daemon JVM heap.

## 8. Tests

`test_unit.py` — extract/signature/guard/attachment-helper unit tests (no network).
`test_integration.py` — starts stub Chatwoot + stub signal-cli (RPC + SSE)
servers and runs the bridge through: inbound text, inbound attachment
(`getAttachment` → multipart upload), contact/conversation reuse, webhook →
`send` (text and with attachment data URIs, both `data_url` and id-only),
ignored events, bad signature 403, healthz. The stub server needs
`python-multipart` (only the stub parses multipart; the bridge itself does not).

```bash
python test_unit.py
python test_integration.py
```
