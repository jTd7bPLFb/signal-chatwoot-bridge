# Signal <-> Chatwoot bridge — Docker stack

Two containers, one stack:

```
signal-cli  (registry.gitlab.com/packaging/signal-cli/signal-cli-native:v0-14-11-1)
    │  JSON-RPC HTTP on the private compose network, no host port
    ▼
bridge      (this directory's Dockerfile, built from ../bridge.py)
    │  joins chatwoot_default to call the Chatwoot API and to be called
    ▼
chatwoot_default   (existing network, created by the Chatwoot compose project)
```

Compared to the host-native setup (`../INSTALL.md`):
- no systemd units for the bridge, no socat, no host Java/glibc dependencies
- `signal-cli` is a container: update = bump one tag and `docker compose up -d`
- the webhook URL Chatwoot posts to is now `http://signal-bridge:8099/chatwoot/webhook`
  (a network alias of the `bridge` service on `chatwoot_default`), not
  `http://172.18.0.1:8099/...` — the service name `bridge` also resolves.

## 1. Prerequisites

- Docker + compose plugin on the host that runs Chatwoot (the `chatwoot_default`
  network must already exist: `docker network inspect chatwoot_default`).
- The bridge image is not published; it is built locally from the parent dir.
- A Signal number that can receive one SMS/voice code (or you link an existing
  Signal account as secondary — see §3).

## 2. Configure

```bash
cd signal-chatwoot-bridge/docker
cp .env.example .env
# edit .env: SIGNAL_NUMBER, CHATWOOT_INBOX_ID, CHATWOOT_TOKEN, CHATWOOT_WEBHOOK_SECRET
```

`CHATWOOT_URL` defaults to `http://rails:3000` — the service name the official
Chatwoot production compose uses for Rails. If your project renamed it, put the
real service name here (it must be resolvable from inside `chatwoot_default`).

In Chatwoot: Settings -> Inboxes -> API inbox -> webhook URL:

```
http://signal-bridge:8099/chatwoot/webhook
```

The compose file gives the `bridge` service the network alias `signal-bridge`
on `chatwoot_default`; the plain service name `bridge` resolves there too
(`http://bridge:8099/...`), so either works.

### Which Chatwoot field goes into which `.env` variable

The inbox settings page has an **API Channel** section with Webhook URL, Webhook
Secret, Inbox Identifier and User Identity Validation. Only the first two are
for the bridge (plus the inbox id from the URL):

| Chatwoot | `.env` | Notes |
|---|---|---|
| Webhook URL | — | you type it: `http://signal-bridge:8099/chatwoot/webhook` |
| **Webhook Secret** | `CHATWOOT_WEBHOOK_SECRET` | signs `message_created`; wrong/missing is 403 when set. Empty = unsigned accepted. |
| inbox **id** (page URL `/settings/inboxes/<N>`) | `CHATWOOT_INBOX_ID` | the number, e.g. `7` |
| Profile Settings -> **Access Token** | `CHATWOOT_TOKEN` | user access token (`Authorization: Bearer`), agent of that account. An inbox-scoped access token works too if the page shows one. |
| **Inbox Identifier** | — | not used (Client API id) |
| **User Identity Validation** | — | not used (Client API HMAC) |

Verify from the host:

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $CHATWOOT_TOKEN" \
  "$CHATWOOT_URL/api/v1/accounts/$CHATWOOT_ACCOUNT_ID/inboxes/$CHATWOOT_INBOX_ID"
```

## 3. First-time Signal registration (interactive, once)

`+E164` below is a placeholder for the number in E.164 format: `+` + country
code + subscriber digits, no spaces (`+50760001234`, not `+507 6000 1234`).

The signal-cli daemon does not expose `register`/`verify` over JSON-RPC, so the
initial number registration is a one-off interactive `docker compose run`:

```bash
# primary device: code arrives by SMS
docker compose run --rm signal-cli -a +E164 register

# decode the JSON line printed above for `verificationCode`, then:
docker compose run --rm signal-cli -a +E164 verify 123456
```

Notes:

- Order matters: `-a +E164` before the subcommand, subcommand options after it.
- **Voice fallback**: `docker compose run --rm signal-cli -a +E164 register --voice`
  (`-v`). Voice only works **after an SMS attempt** — run plain `register`
  first, **wait at least a minute**, then `register --voice`. Too early fails
  with `Invalid verification method: Before requesting voice verification you
  need to request SMS verification and wait a minute.` If Signal asks for a
  captcha, add `--captcha <token>` (solve
  `https://signalcaptchas.org/registration/generate.html`, right-click the
  "Open Signal" link -> Copy Link -> use the URL). Not reliable for every
  number.
- **Rate limits (429)**: `Failed to register: [429] Rate Limited
  (RateLimitException)` (or `StatusCode: 429 (RegistrationRetryException)`) is
  Signal's registration throttle. Every `register` attempt counts, including
  the failed "voice too early" one and captcha failures; the lock can kick in
  after 2-3 attempts. Stop and wait (~1 hour, then a few hours, then 24 h).
  Retrying in a loop extends the block. Retry once, cleanly: plain `register`
  must succeed without error (that opens the voice path), wait the minute,
  then `register --voice` with `--captcha` if asked. The `signalcaptcha://`
  prefix is stripped by signal-cli automatically.

Wait for the daemon to be ready only after this: `docker compose up -d` starts
`signal-cli` first; if the number is not registered/verified the daemon exits
and `restart: unless-stopped` retries until it is.

Alternative: link an existing Signal account as a secondary device (QR):

```bash
docker compose run --rm signal-cli link -n bridge
# prints a sgnl://linkdevice?uuid=... URI; open it in the Signal app on the
# phone that owns the account (Settings -> Linked devices -> +).
```

## 4. Start

```bash
docker compose build
docker compose up -d
docker compose logs -f bridge
```

Check from a container on `chatwoot_default`:

```bash
docker run --rm --network chatwoot_default busybox \
  wget -qO- http://bridge:8099/healthz
```

## 5. Updating signal-cli

```bash
# edit the image tag in docker-compose.yml (signal-cli service), e.g. to the next
# release, then:
docker compose pull signal-cli
docker compose up -d signal-cli bridge
```

The `signal-cli-data` volume (keys, session) is untouched by updates.

## 5a. Removing the number

Three separate operations:

```bash
# 1. server side: deactivate the account (stops all traffic). `register` again
#    reactivates it without an SMS as long as the local data still exists.
docker compose run --rm signal-cli -a +E164 unregister

# 2. local state: wipe it. Then the volume too, for a clean slate:
docker compose down
docker volume rm signal-cli-data

# 3. remove SIGNAL_NUMBER from .env; the bridge cannot send after this.
```

- `unregister` only removes this device's registration. Deleting the Signal
  *account* permanently is a Signal-app action on the phone that owns it; an
  unregistered (not deleted) account still owns the number on Signal's side for
  a while.
- Chatwoot is not touched: contacts and conversations stay, the API inbox just
  stops receiving. Delete the inbox / repoint the webhook if retiring the
  number.

## 6. Notes and limits

- No ports are published to the host. signal-cli has no auth and no TLS; its
  only network is `signal-bridge-private`, where the only other container is the
  bridge. Never add it to `chatwoot_default` or publish 8080. (That network is
  NOT `internal: true`: signal-cli needs egress to Signal's servers, so it has
  a normal default gateway — the isolation is the absence of any other peer.)
- The bridge is not reachable from the host (no published port); use
  `docker compose exec bridge ...` or the logs.
- The healthcheck uses bash's `/dev/tcp` (the packaging image is
  Debian-slim and has no curl/wget/nc — verified from the image layers), so it
  only checks that the daemon is accepting TCP connections on 8080.
- The bridge listens on `0.0.0.0` inside its container (HOST env); that is
  required for the Chatwoot container to reach it over the compose network.
- Everything else (message mapping, attachments, signature formats, gaps) is
  identical to the host-native version — see `../INSTALL.md` §6–§7.
- Restarting the bridge replays from signal-cli's in-memory SSE buffer
  (last 1000 events) using `Last-Event-ID`; messages that arrive while
  signal-cli itself is restarting are lost (Signal has already acked them).
- The `signal-cli` container's `command` can be extended with
  `--receive-mode manual` if you ever put a second client on the events
  stream; not needed with a single bridge.
- Numberless senders (Signal Login, ACI only) are supported and keyed
  `signal-aci:<uuid>`; `IDENTIFIER_PREFIX`, `ACI_IDENTIFIER_PREFIX`,
  `IGNORE_SENDERS`, `ALLOW_SENDERS` are pass-through in `.env`.
