# Signal integration for OpenBotV2

A dedicated Signal account is connected through an isolated gateway. The gateway calls only OpenBot's public v2 REST contract; it does not read OpenBot's database or call private runtime endpoints.

## Architecture

Signal mobile user -> Signal linked device / signal-cli daemon -> Signal Gateway -> OpenBot v2 API -> selected Bot(s) -> LiteLLM -> vLLM/Nemotron.

The gateway keeps a small SQLite mapping from (Signal sender, selected Bot set) to an OpenBot conversation. Each sender is mapped to their own OpenBot API key so OpenBot identity, organization membership, Bot visibility and conversation permissions remain enforced by OpenBot.

## Requirements

- DGX Spark running Linux ARM64 and Docker Compose v2.
- OpenBotV2 running and reachable from the integration network.
- One OpenBot API key per Signal user (create in OpenBot Settings -> API keys). Use the narrowest available account/organization permissions.
- A dedicated Signal number/account. Link it as a secondary device from Signal mobile.
- A signal-cli image that supports the DGX Spark's `linux/arm64` architecture. The default image can be overridden with `SIGNAL_CLI_IMAGE`; verify its manifest before deployment. Upstream signal-cli's native library support is architecture-dependent and its README explicitly calls out other architectures.

## Configure

1. Copy `.env.example` to `.env`; never commit `.env`.
2. Set `SIGNAL_ACCOUNT` to the dedicated Signal account number in E.164 format.
3. Set `SIGNAL_ALLOWED_USERS_JSON` to a JSON object keyed by the sender's E.164 number. Each entry has `api_key` and optional `organization_id`. Example:
   ```json
   {"+66812345678":{"api_key":"obk_REPLACE_ME","organization_id":"default"}}
   ```
   Each Signal user must have their own OpenBot API key. Do not reuse an administrator key for multiple people.
4. Set `SIGNAL_AGENTS_JSON` to the Bot IDs that already exist in OpenBot. Example:
   ```json
   {"assistant":["general-assistant"],"research":["bot_research_id"],"coding":["bot_coding_id"],"all":["general-assistant","bot_research_id","bot_coding_id"]}
   ```
   Bot IDs are OpenBot Bot IDs, not display names. The `all` group is a real group conversation and the Bots answer in the order listed.
5. Set `OPENBOT_NETWORK` to the Docker network shared with OpenBot. For a Compose project named `openbot`, this is commonly `openbot_default`; verify with `docker network ls`. If the network has a different name, set it exactly.
6. Verify the Signal image architecture:
   ```sh
   docker buildx imagetools inspect "$SIGNAL_CLI_IMAGE"
   ```
   Confirm `linux/arm64` is listed before starting. Do not assume an x86_64-only native build will run on DGX Spark.

## Link the dedicated Signal account

Start only signal-cli first:

```sh
docker compose up -d signal-cli
docker compose logs -f signal-cli
```

Generate a link URI inside the container (the exact CLI invocation is available in signal-cli's current release; the command below prints a QR/link URI):

```sh
docker compose exec signal-cli signal-cli link -n "OpenBot DGX Spark"
```

Scan the QR code with Signal mobile -> Settings -> Linked Devices -> Link New Device. The signal-cli data volume persists the linked-device keys. Do not delete it unless intentionally unlinking/re-registering.

Then start the gateway:

```sh
docker compose up -d --build gateway
docker compose logs -f gateway
```

## Commands

- `/help`
- `/agents`
- `/agent assistant`, `/agent research`, `/agent coding`, `/agent all`
- `/reset` (starts a fresh OpenBot conversation for the selected Bot set)
- `/status`
- Any other text is sent to the selected Bot set.

## Test

1. Check health: `curl -fsS http://127.0.0.1:8088/health`.
2. From an allowlisted Signal account, send `/help`; expect a command list.
3. Send `/agents`; verify only configured Bot aliases appear.
4. Send `/agent research`, then a short question; expect a reply from OpenBot.
5. Send `/agent all` and ask a question; verify each configured Bot replies in sequence.
6. Send the same test from a non-allowlisted Signal number; it must receive no AI response and must not create an OpenBot conversation.
7. Restart the gateway; send another message and verify the existing conversation resumes (SQLite volume).
8. Check `docker compose logs gateway` and OpenBot audit events for errors and correct per-user identity.

## Operational security

- Do not publish ports 7583 or 8080. The signal-cli RPC and event stream are reachable only on the private Compose network.
- Gateway health is bound to host loopback only.
- Keep the Signal account data volume and gateway SQLite volume persistent and backed up securely.
- Restrict the allowlist. A Signal account is not an identity provider; possession of an allowlisted phone number is the gateway's admission factor.
- The gateway does not execute arbitrary shell commands, MCP tools or admin actions directly. OpenBot enforces Bot permissions and policies.
- Message contents are decrypted inside signal-cli/gateway before being sent to OpenBot. Signal E2E encryption does not encrypt content once it reaches this server.
- Keep signal-cli current. Signal server-side changes can break older releases.

## API contract used

- `POST /api/v2/organizations/{organizationId}/conversations` with `{botIds, group}`
- `POST /api/v2/organizations/{organizationId}/conversations/{conversationId}/messages` with `{id, text}`
- `GET /api/v2/organizations/{organizationId}/conversations/{conversationId}/messages?limit=50`

All API calls use the per-sender OpenBot API key as `Authorization: Bearer` and an `Idempotency-Key` on writes. The gateway polls the conversation's message list for completed Bot replies because a Signal message has no browser WebSocket to consume OpenBot's live thread stream.

This first integration intentionally supports text messages and text replies. Attachments, voice notes, streaming token-by-token replies, group chats and rich AG-UI components are follow-up work.
