# SIP Voice Agent with GPT Live

This Python sample demonstrates **inbound and outbound SIP calls** with the same
native GPT Live Voice Agent. It creates an Agent, creates or reuses same-project
`SipInbound` and `SipOutbound` connections, binds inbound SIP routing, places and
manages outbound SIP call jobs, configures transfer targets, reads call records,
and removes test bindings after testing. It enables spoken call ending and
optionally voice-requested transfer, with explicit commands for operator transfer
and hangup.

The sample uses **direct model Responses delegation**: GPT Live delegates to a
Responses model deployment, not to another Foundry Agent. SIP signaling and media
are handled by the deployed SIP Proxy, Media Gateway, and Telephony service;
no local media server is required.

```text
SIP client/PBX <-- SIP + negotiated media --> SIP Proxy / Media Gateway
                                            <-- Runtime Attach --> Telephony
                                                                   <-- native Live --> GPT Live
                                                                                       --> Responses model deployment
```

The Agent definition always uses `delegation.type=responses`. There is no backend
Agent to create or version, and this sample has no managed-Agent or client-owned
delegation mode. The service handles media conversion, native Live session
readiness, and delegation to the Responses model.

## Prerequisites

- Python 3.10+, Azure CLI sign-in (`az login`), and permission to create Agents
  and manage telephony bindings or outbound call jobs in the specified project.
- A target region/deployment with GPT Live, Live telephony, and SIP enabled for
  your direction(s). Check current regional availability in
  [Connect a voice agent to telephony via SIP](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/voice-agent-telephony-channels-sip)
  (inbound and outbound SIP have different regional rollouts).
- The service must include shared Live/Realtime system-tool
  execution support. Older versions can reject `tools` or return an
  unsupported function result (pass `--no-system-tools` to `create` on regions
  that do not yet accept `definition.tools` for Live agents; that mode also omits
  `end_conversation` instructions so active calls must be ended by the remote
  party or with the operator `end` command rather than spoken hangup). Updating
  the sample does not deploy that support.
- A GPT Live deployment and a Responses model deployment available to the project.
- Direction-specific same-project SIP Connections (not ACS or Twilio):
  - **Inbound calls** require a `SipInbound` connection referenced by a SIP
    telephony binding (`bind`).
  - **Outbound calls** require a separate `SipOutbound` connection referenced by
    an outbound call job (`call`). An inbound binding is **not** required for
    outbound-only calling, and bindings do not accept `SipOutbound`.
  - Reuse existing connections, or create them with the `connection` command below.
    That command needs ARM connection read permission and, for creation, write
    permission on the project; these are separate from data-plane permissions.
- A SIP client/PBX/SBC supporting SIP over TLS and working bidirectional media
  routing (for outbound calls, the trunk/SBC must also support non-ICE SDES-SRTP).

### SIP Connection configuration

The `connection` command below prepares the connection through ARM. An existing
connection can also be used directly with `bind` (for `SipInbound`) or `call`
(for `SipOutbound`), without ARM setup permissions.

**Inbound (`SipInbound`)** supports digest or source IP ACL authentication:

```json
{
  "properties": {
    "category": "SipInbound",
    "target": "sip",
    "authType": "CustomKeys",
    "metadata": { "sip_auth_type": "digest" },
    "credentials": {
      "keys": { "username": "<sip-username>", "password": "<sip-password>" }
    }
  }
}
```

For an IP-ACL connection use `metadata.sip_auth_type=ip_acl` and
`credentials.keys.source_cidrs` containing your actual signaling egress CIDRs.
An empty allowlist permits all source IPs; use specific egress CIDRs for testing.
Store credentials and source CIDRs in the Connection, not in the Agent definition
or public binding/call-job request. The optional binding field `allowed_calling_numbers`
filters caller identity; it does not replace SIP authentication.

**Outbound (`SipOutbound`)** supports **IP ACL authentication only** (digest
authentication is not supported for outbound). Set `target` to your trunk or SBC
`<dns-host>[:<port>]` (no `sip:`/`sips:` scheme or IP literal), and optionally
set `metadata.enabled_codecs` (this sample defaults to `pcmu,pcma`, which
current SIP Media Gateway outbound audio supports; omitting `enabled_codecs`
falls back to `g722,pcmu,pcma` on the service and fails if the gateway does
not support `g722`):

```json
{
  "properties": {
    "category": "SipOutbound",
    "target": "sbc.example.com:5061",
    "authType": "CustomKeys",
    "metadata": {
      "sip_auth_type": "ip_acl",
      "enabled_codecs": "pcmu,pcma"
    },
    "credentials": {
      "keys": { "source_cidrs": "" }
    }
  }
}
```

The [connection preparation steps](#3-prepare-the-sip-connection) below describe
creating and verifying both `SipInbound` and `SipOutbound` connections. Use
[step 4](#4-bind-and-obtain-the-sip-uri) for inbound routing and
[step 7](#7-place-outbound-sip-calls) for outbound calls.

## 1. Prepare

From the repository root, enter `samples/sip_voice_agent`:

```powershell
Set-Location samples/sip_voice_agent
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
Copy-Item .env.example .env
az login
```

Edit `.env` with your project endpoint, **deployment names**, and connection name.
Use `https://<resource>.services.ai.azure.com/api/projects/<project>` on HTTPS
port 443. The sample validates this Azure public-cloud Foundry host before
acquiring credentials or sending a token. Custom hosts, local endpoints, and
other cloud domains are not supported; HTTP redirects are disabled.
On Linux/macOS use `.venv/bin/python` and `cp .env.example .env`.
Use a new Agent name for this sample. No existing Agent definition or model deployment is updated.

## 2. Preview and create the Agent

```powershell
.venv/Scripts/python sip_voice_agent.py create --agent-name sip-live-demo --dry-run
.venv/Scripts/python sip_voice_agent.py create --agent-name sip-live-demo
```

For **outbound calls** (or an agent that handles both inbound and outbound), pass
`--greeting` so the agent speaks an opening greeting instead of waiting for the
other party to speak first:

```powershell
.venv/Scripts/python sip_voice_agent.py create --agent-name sip-live-demo --greeting "Hello, this is Contoso calling with a quick update." --dry-run
.venv/Scripts/python sip_voice_agent.py create --agent-name sip-live-demo --greeting "Hello, this is Contoso calling with a quick update."
```

The frontend handles natural speech, greetings, and interruptions; substantive
questions go to the Responses model. `GPT_LIVE_MODEL_DEPLOYMENT` selects the
frontend deployment. `RESPONSES_MODEL_DEPLOYMENT` (or `--responses-model`) selects
the backend model deployment directly, not an Agent name. The definition contains:

```json
{
  "delegation": {
    "type": "responses",
    "responses": {
      "model": "<responses-deployment>",
      "instructions": "Help a telephone assistant answer the caller's question. Return a concise, speech-friendly answer."
    }
  }
}
```

The sample uses `store=false` and declares
`"tools": [{"type": "system", "name": "end_conversation"}]`. The service owns the ending
workflow; do not replace this with an ordinary backend function of the same name.
To enable voice-requested transfer, create the Agent with the configured target names:

```powershell
Copy-Item transfer_targets.example.json transfer_targets.local.json
# Edit transfer_targets.local.json to use an authorized destination before running create.
.venv/Scripts/python sip_voice_agent.py create --agent-name sip-live-demo --transfer-targets-file transfer_targets.local.json --dry-run
.venv/Scripts/python sip_voice_agent.py create --agent-name sip-live-demo --transfer-targets-file transfer_targets.local.json
```

Use this **instead of** the earlier create command for the same Agent name.
The Agent declares `type: system, name: transfer` in its root `tools`, using the
same targets, routing and timeout contract as Realtime. Copy the example target
file and set its authorized number before creating the Agent. The service builds
any protocol-specific backend schema and invokes the shared system-tool executor;
customers do not define a Responses transfer function. Destinations are executor
settings and are not included in the model-facing schema. Recording, SMS, and DTMF
remain outside this sample.

The dry-run command can also run with just Python and explicit model arguments,
without Azure credentials, dependencies, or network access:

```powershell
python sip_voice_agent.py create --agent-name sip-live-demo --live-model gpt-live-1 --responses-model my-responses-deployment --dry-run
```

## 3. Prepare the SIP Connection

Skip this step if you already have the needed same-project `SipInbound` or
`SipOutbound` Connection and know its name. Otherwise, use dedicated connection
names in `SIP_CONNECTION_NAME` (inbound) and `SIP_OUTBOUND_CONNECTION_NAME`
(outbound). The setup command is separate from `bind` and `call`: it does not
create an Agent, a binding, or a phone call, and does not change the account or
project.

### Identify the project

Set `PROJECT_RESOURCE_ID` in `.env` to the **project** ARM resource ID:

```text
/subscriptions/<subscription-id>/resourceGroups/<group>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>
```

This is not `PROJECT_ENDPOINT`, an account-level ID, or an Agent ID. Obtain it
from the Azure portal resource view, or use Azure CLI with your resource names:

```powershell
$accountId = az cognitiveservices account show --subscription '<subscription-id>' --resource-group '<group>' --name '<account-arm-name>' --query id -o tsv
$projectId = "$accountId/projects/<project-arm-name>"
az rest --method get --url "https://management.azure.com${projectId}?api-version=2025-06-01" --query '{id:id,endpoints:properties.endpoints}' -o json
```

Check that this is the same project as `PROJECT_ENDPOINT`, then copy its `id`
to `PROJECT_RESOURCE_ID`. An account's ARM name need not equal its endpoint's
custom subdomain; do not derive the ARM ID from the endpoint hostname.
The setup command uses `https://management.azure.com` and an ARM-scoped token;
Agent and binding commands continue to use the Foundry endpoint and token.

### Choose authentication and run setup

#### Inbound (`SipInbound`, default)

For **digest**, fill `SIP_USERNAME` and `SIP_PASSWORD` in your local, git-ignored
`.env` using a dedicated username and a strong password. Use the same values in
the SIP client/PBX credential store. Do not put credentials in command-line
arguments or commit them. Leave `SIP_AUTH_TYPE` unset for the default digest mode,
or explicitly set `SIP_AUTH_TYPE=digest`.
Environment-variable interpolation is disabled when reading `.env`, so `${...}`
inside a password is preserved rather than expanded.

For **IP ACL**, set `SIP_AUTH_TYPE=ip_acl` and `SIP_SOURCE_CIDRS` to a non-empty,
comma-separated list of your actual public SIP signaling egress IPs/CIDRs. Digest
credentials are not used in this mode. For example, the **documentation-only**
value `203.0.113.10/32,2001:db8::1/128` must be replaced with real egress addresses.
Unlike the service's allow-all empty value, this sample requires an explicit,
non-empty list when creating an IP ACL connection.

```powershell
.venv/Scripts/python sip_voice_agent.py connection --dry-run
.venv/Scripts/python sip_voice_agent.py connection
```

#### Outbound (`SipOutbound`)

`SipOutbound` uses **IP ACL only** (digest is rejected). Set
`SIP_OUTBOUND_CONNECTION_NAME` and `SIP_OUTBOUND_TARGET` (`<dns-host>[:<port>]`)
in `.env` (or pass `--connection` and `--target`). Leave
`SIP_OUTBOUND_SOURCE_CIDRS` unset/empty to allow any source IP, or set explicit
CIDRs. This sample defaults `metadata.enabled_codecs` to `pcmu,pcma` (supported
by current SIP Media Gateway outbound audio); set `SIP_OUTBOUND_CODECS` or
`--codecs` to customize:

```powershell
.venv/Scripts/python sip_voice_agent.py connection --direction outbound --dry-run
.venv/Scripts/python sip_voice_agent.py connection --direction outbound
```

Use `--project-resource-id`, `--connection`, or `--auth-type` to override those
non-secret settings (plus `--direction`, `--target`, and `--codecs` for outbound).
`--dry-run` prints the conditional GET/PUT plan with credential placeholders; it
performs no authentication or network calls and prints no secrets.

The command first GETs the named project connection. If it exists, the command
checks the expected category (`SipInbound` or `SipOutbound`), `CustomKeys`, and
the authentication mode (plus `target` and effective `metadata.enabled_codecs`
when explicitly supplied for outbound; omitted `enabled_codecs` metadata falls
back to `g722,pcmu,pcma` on the service), then reports `status: existing` without
a PUT or reading credential values from the environment.
For inbound, if `SIP_AUTH_TYPE` / `--auth-type` is explicitly set, it must match
the existing mode.
Only a **404** triggers creation using your supplied configuration, followed by a
GET to verify the result before reporting `status: created`. Missing credentials,
wrong connection types, authorization failures, and other HTTP errors stop setup.
The output contains the name, resource ID, status, and authentication mode, never
the credential payload or raw server response.

Run only one setup process for a new connection name. ARM's PUT is create-or-update,
so the initial GET is not an atomic create-only guarantee against another writer.
Use a unique dedicated name; do not use this sample for concurrent provisioning
or credential rotation. No operation is automatically retried or rolled back.
If creation times out or is only accepted asynchronously, inspect ARM before
retrying or binding; it may already have created the connection.

You can verify the connection's non-secret configuration independently:

```powershell
$connectionName = 'sip-inbound-sample' # Use your SIP_CONNECTION_NAME.
az rest --method get --url "https://management.azure.com${projectId}/connections/${connectionName}?api-version=2025-06-01" --query '{id:id,category:properties.category,authType:properties.authType,metadata:properties.metadata}' -o json
```

Keep `SIP_CONNECTION_NAME` set to that name for the next step. Creating the
Connection alone does not establish SIP routing or prove a working call.

## 4. Bind and obtain the SIP URI

*(Inbound only — skip to [step 7](#7-place-outbound-sip-calls) if you are only placing outbound SIP calls.)*

```powershell
.venv/Scripts/python sip_voice_agent.py bind --agent-name sip-live-demo --dry-run
.venv/Scripts/python sip_voice_agent.py bind --agent-name sip-live-demo
```

The binding request is:

```json
{ "provider": "sip", "connection_name": "sip-inbound-sample" }
```

Optionally repeat `--allowed-caller +14255550100` for the actual caller identities
you intend to permit. Omission imposes no caller-number filter; Connection authentication still applies.

Save the returned **`binding.id`** and **`binding.incoming_call_url`**. The latter
is a SIP URI, not an HTTPS webhook. Use it unchanged, including its routing user,
host, port, region, and `transport=tls`.

Read it again at any time:

```powershell
.venv/Scripts/python sip_voice_agent.py show --agent-name sip-live-demo
.venv/Scripts/python sip_voice_agent.py show --agent-name sip-live-demo --binding-id '<returned-id>'
```

`show` without an ID prints the first page, including any pagination metadata.
`bind` creates a new binding and is not idempotent. If it times out, run `show`
before retrying; the service may already have created the binding. For Agent
creation, inspect the named Agent before retrying. Create operations are not
retried or rolled back automatically.

## 5. Configure transfer destinations

Copy `transfer_targets.example.json` to `transfer_targets.local.json` and replace
the example number with a real, authorized E.164 destination, such as a Genesys
queue's externally reachable number. The same file supplies the Agent system tool during
`create --transfer-targets-file`. The current SIP provider accepts
`destination: {"type": "phone_number", "value": "+..."}`; a Genesys queue ID,
extension, or SIP URI is not an interchangeable destination.

```powershell
.venv/Scripts/python sip_voice_agent.py targets --agent-name sip-live-demo
.venv/Scripts/python sip_voice_agent.py targets --agent-name sip-live-demo --file transfer_targets.local.json --dry-run
.venv/Scripts/python sip_voice_agent.py targets --agent-name sip-live-demo --file transfer_targets.local.json --yes
```

The `targets` command replaces the **complete agent-scoped target list** used by
operator `transfer` commands. Voice system-tool targets are in the immutable Agent
definition created above; changing the operator list does not rewrite that Agent version.
The command GETs the current ETag and sends `If-Match` on PUT; it stops on a
missing ETag or conflict. An empty array clears all targets. Inspect the result
after a timeout before deciding whether to retry.

## 6. Call and verify both directions

In your SIP client or PBX route:

1. Use the exact `incoming_call_url` as the destination and TLS for SIP signaling.
2. For digest, set the authentication username/password from the Connection in
   the client's credential store, not in this script or shell history. Let the
   client answer the SIP challenge. For IP ACL, use the allowlisted signaling
   egress address. Follow the ingress's client/trunk registration requirements;
   the generated URI itself is a call destination, not a registration account.
3. Configure media encryption and codecs to match the target gateway. Ensure SDP
   advertises a media address reachable by the peer and the negotiated ports are
   reachable in both directions; successful SIP/TLS alone does not prove media works.
4. Speak first (for example, "Hello, explain what SIP does in one sentence").
   Check that the agent understands the request, responds audibly, handles a
   follow-up, and stops speaking when interrupted.
5. On separate calls, ask to speak to `human_support`, then test an explicit
   goodbye. Confirm that transfer reaches the intended party and the farewell
   plays before hangup. Also test a busy/rejected destination and verify the
   original conversation can continue. A submitted transfer is not proof of answer.

The Agent's **24 kHz PCM is the internal MG-to-Live media format**, not a forced
SIP codec. The SIP offer/answer determines the external codec. If SDP selects
PCMU/8000, changing the Agent's sample rate will not upgrade that leg; inspect
both peers' supported codecs and the selected SDP. Wideband audio requires a
compatible codec negotiated by both peers.

Inspect the call record:

```powershell
.venv/Scripts/python sip_voice_agent.py calls --agent-name sip-live-demo
.venv/Scripts/python sip_voice_agent.py calls --agent-name sip-live-demo --call-id '<returned-call-id>'
```

The list prints up to 20 recent SIP records; the individual read includes the
service's available diagnostics. Treat records as private operational data.
A SIP `200 OK`, an existing binding, or received RTP packets alone is not a passing
conversation test: verify meaningful caller speech and an audible, relevant reply.
For `bridge_failed`, correlate the call ID and time with Media Gateway Runtime
Attach and Agents/model logs. Check deployment, authentication, runtime attach,
NAT, and firewall configuration before changing codec settings.

### Operator call controls

Use the service-generated `call.id` from `calls`, not the SIP `Call-ID` header:

```powershell
.venv/Scripts/python sip_voice_agent.py transfer --agent-name sip-live-demo --call-id '<call-id>' --target human_support --dry-run
.venv/Scripts/python sip_voice_agent.py transfer --agent-name sip-live-demo --call-id '<call-id>' --target human_support
.venv/Scripts/python sip_voice_agent.py end --agent-name sip-live-demo --call-id '<call-id>' --dry-run
.venv/Scripts/python sip_voice_agent.py end --agent-name sip-live-demo --call-id '<call-id>'
```

These commands POST once to `.../telephony/calls/{id}:transfer` with
`{"target":"human_support"}` or `.../{id}:end` without a body. They require
Agent write permission and an active call. They do not synthesize an announcement
or farewell. Check the call record and actual call outcome; do not blindly repeat
a timed-out action. Hold/resume and summary delivery are not implemented here.

For Genesys Cloud trunk, routing, authentication, and transfer settings, see
[Genesys SIP integration](GENESYS.md).

## 7. Place outbound SIP calls

The same GPT Live Voice Agent can place outbound SIP calls using a `SipOutbound`
connection. An inbound binding is not required. Set `SIP_OUTBOUND_CONNECTION_NAME`
and `SIP_OUTBOUND_SOURCE_NUMBER` (an authorized E.164 caller ID) in `.env`, or
pass `--connection` and `--from`:

```powershell
.venv/Scripts/python sip_voice_agent.py call --agent-name sip-live-demo --to +14255550123 --dry-run
.venv/Scripts/python sip_voice_agent.py call --agent-name sip-live-demo --to +14255550123
```

Optional flags on `call`:

- `--purpose "appointment_reminder"` for call categorization.
- `--structured-inputs '{"customer_name":"Alex"}'` when your agent instructions
  or `--greeting` reference `structured_inputs`.
- `--idempotency-key <key>` (1–256 chars) to safely retry an uncertain POST
  without placing duplicate calls. When omitted, the sample generates a UUID and
  prints it to stderr (flushed before sending the POST, so it is preserved even
  if the request times out) as well as in the JSON output.

`POST .../telephony/call_jobs` returns `202 Accepted` with a call-job ID,
`etag`, `location`, and `retry_after`. Acceptance queues the call; it does not
confirm that the recipient answered. Poll status with `call-jobs`:

```powershell
.venv/Scripts/python sip_voice_agent.py call-jobs --agent-name sip-live-demo
.venv/Scripts/python sip_voice_agent.py call-jobs --agent-name sip-live-demo --job-id '<returned-job-id>'
```

To cancel a pending or ringing call job (reads the current ETag and sends
`If-Match` on `:cancel`, without blind retries):

```powershell
.venv/Scripts/python sip_voice_agent.py cancel-call --agent-name sip-live-demo --job-id '<returned-job-id>' --dry-run
.venv/Scripts/python sip_voice_agent.py cancel-call --agent-name sip-live-demo --job-id '<returned-job-id>' --yes
```

Track outbound call lifecycle through `call-jobs` and cancel pending or active
jobs with `cancel-call` (`calls` lists inbound call history records).

## 8. Remove test routing

Hang up first. Delete only the binding you created:

```powershell
.venv/Scripts/python sip_voice_agent.py unbind --agent-name sip-live-demo --binding-id '<returned-id>' --yes
```

This reads the current ETag and sends it as `If-Match`; a missing ETag or a
concurrent-update `412` stops cleanup rather than using `*` or blind retries.
Deleting a binding removes routing for new calls; it is not a hangup operation.
The Agent, model deployments, and Connection remain intact, including a Connection
created by the `connection` command. Remove the dedicated test Agent
through Agent management when no longer needed. Retain shared model deployments
and Connections used by other applications.

## Offline validation

After installing the requirements in step 1, run from the sample directory:

```powershell
.venv/Scripts/python -m unittest discover -s tests -v
```

Tests use the real dotenv parser and mock HTTP responses and credentials without
calling live services.
They cover direct model Responses delegation, required deployment configuration,
optional template greetings, inbound and outbound connection reuse and creation,
digest/IP ACL and trunk-target/codec validation, ARM token isolation, secret-free
output, exact binding fields, outbound call-job creation/listing/cancellation,
transfer declarations, target replacement, call-control requests, URL escaping,
ETag cleanup, and failure propagation.
They do **not** validate real SIP/TLS/RTP, model behavior, audio quality, or deployed
feature gates. Those require the manual two-way call above.

## Related resources

- [Voice Agent samples](../README.md)
- [GPT Live Responses delegation microphone sample](../gpt_live/python/README.md)
- [Connect a voice agent to telephony via SIP](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/voice-agent-telephony-channels-sip)
- [Place outbound calls and manage campaigns](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/voice-agent-outbound-calls)
