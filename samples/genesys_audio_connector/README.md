# Genesys Audio Connector with a Foundry Voice Agent

Connect a Genesys Cloud call flow to a Foundry Voice Agent. This sample creates
the Agent, generates the dedicated Genesys Audio Connector connection URI and
configuration split, verifies live AudioHook v2 WebSocket connectivity and audio
end-to-end, and inspects Genesys call records and Foundry traces.
The caller speaks with the Agent through Audio Connector. When the assistant
session ends, Architect continues with the next action configured in the flow.

```mermaid
flowchart LR
    Caller["Caller"]

    subgraph Genesys["Genesys Cloud"]
        direction TB
        Flow["Inbound call flow<br/>Architect"]
        Connector["Audio Connector"]
        Next["Continue according to<br/>the configured call flow"]
        End["End call"]
        Queue["Contact-center queue"]

        Flow <--> Connector
        Connector -->|Assistant session completes| Next
        Next -->|Disconnect| End
        Next -->|Transfer to ACD| Queue
    end

    subgraph Foundry["Azure AI Foundry"]
        direction TB
        Agent["Voice Agent<br/>Conversation instructions and voice"]
        Model["Speech and AI model"]

        Agent <--> Model
    end

    Caller <-->|Phone call| Flow
    Connector <-->|Secure WebSocket<br/>Two-way audio| Agent
```

The continuation is selected in the Architect flow.

## 1. Create the Agent

From the repository root, install the sample dependency (needed for the live
`connect` verification step) and create the audio-only Voice Agent:

```powershell
Set-Location samples/genesys_audio_connector
pip install -r requirements.txt
az login
$env:PROJECT_ENDPOINT = "https://<resource>.services.ai.azure.com/api/projects/<project>"
$env:AGENT_NAME = "genesys-voice-demo"

python genesys_audio_connector.py create --dry-run
python genesys_audio_connector.py create
```

`PROJECT_ENDPOINT` accepts a project name, `_project`, or `_default` to select
the default project, as described in the [Foundry REST reference](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/aiproject#agents---list-agents).

Prerequisites for Genesys Audio Connector:

- Local authentication (`disableLocalAuth=false`) must be enabled on the
  Foundry (`AIServices`) account so APIM can authenticate `X-API-KEY`.
- Use an audio-only Voice Agent without an avatar so WebSocket PCMU audio is
  returned.
- To view OpenTelemetry spans on the Foundry Portal **Traces** page, connect an
  Application Insights resource to your Foundry project.

The default model is managed `gpt-realtime`, with the `en-US-AvaNeural` voice.
To select a model deployment from the project, add these model options to the
preview and create commands:

```powershell
python genesys_audio_connector.py create --model-type self_deployed --model "my-realtime-deployment" --dry-run
```

The Agent answers briefly, listens when interrupted, and declares the
`end_conversation` system tool. When the caller finishes, it says a closing
message and invokes that tool in the same response.

The commands accept `--project-endpoint` and `--agent-name` directly as well.
On Linux or macOS, set the same environment variables with `export`.

## 2. Print the connection URI and Genesys configuration hints

Print the dedicated Genesys AudioHook connection URI and the recommended
Genesys Cloud field split:

```powershell
python genesys_audio_connector.py endpoint
```

Pass `--uri-only` if you only need the raw `wss://` string. The final URI has
this form:

```text
wss://<resource>.services.ai.azure.com/api/genesys/projects/<project>/agents/genesys-voice-demo/endpoint/protocols/voice/telephony/genesys-audiohook
```

Important route and credential rules:

- Use the dedicated `/api/genesys/projects/` path with **no query string**. Do
  **not** append `?api-version=v1` or any other query parameter; APIM rejects
  query strings on this route with HTTP 400 and injects `api-version=v1`
  internally.
- Authenticate with an active Foundry account key in the `X-API-KEY` header
  (Genesys Cloud's **API Key** credential field). Do not send `Authorization`,
  `api-key`, `Ocp-Apim-Subscription-Key`, or `Sec-WebSocket-Protocol`.

## 3. Verify a real AudioHook WebSocket call and trace

Before configuring Genesys Cloud, run a real AudioHook v2 WebSocket call from
this sample against your live Foundry endpoint:

```powershell
$env:FOUNDRY_API_KEY = "<active-foundry-account-key>"
python genesys_audio_connector.py connect --dry-run
python genesys_audio_connector.py connect --save-audio-wav agent_reply.wav
```

The `connect` command opens a real `wss://` connection to the
`/api/genesys/projects/.../genesys-audiohook` route with `X-API-KEY` and the
required `Audiohook-Organization-Id`, `Audiohook-Correlation-Id`, and
`Audiohook-Session-Id` UUID headers, completes `open` -> `opened` and
`ping` -> `pong`, streams 8 kHz mono PCMU audio from `sample_caller.wav` (or
your own `--audio-wav`), captures the returned agent PCMU audio, closes cleanly
with `close` -> `closed`, and then queries Foundry for the real server-side
call record (`timing`, `events`, and `trace.trace_id`) and the Azure AI Foundry
Portal **Traces** URL.

Use `--no-audio` to test only the AudioHook handshake, `ping`/`pong`, and
clean teardown, or `--skip-trace` if you do not want the post-call `az login`
REST lookup.

## 4. Configure Genesys Cloud Audio Connector and Architect

In Genesys Cloud, follow the official [Audio Connector installation guide](https://help.genesys.cloud/articles/install-audio-connector-from-genesys-appfoundry/)
and [configuration and activation guide](https://help.genesys.cloud/articles/configure-and-activate-audio-connector-in-genesys-cloud/).
Use the values printed by `python genesys_audio_connector.py endpoint`:

| Setting | Value |
| --- | --- |
| Base Connection URI (Integration Properties) | `wss://<resource>.services.ai.azure.com/api/genesys/projects/<project>/agents/` |
| Connector ID (Architect Call Audio Connector action) | `genesys-voice-demo/endpoint/protocols/voice/telephony/genesys-audiohook` |
| Final WebSocket URI (concatenated) | `wss://<resource>.services.ai.azure.com/api/genesys/projects/<project>/agents/genesys-voice-demo/endpoint/protocols/voice/telephony/genesys-audiohook` |
| Query parameters | None (do not append `?api-version=v1`) |
| API Key (Integration Credentials) | An active key for the Foundry account that owns the project (sent as `X-API-KEY`) |
| Client Secret (Integration Credentials) | Not validated by Foundry's current APIM handshake; supply a placeholder only if Genesys requires a non-empty value |
| Audio | PCMU, 8 kHz, mono, external channel |

Activate the integration, then add a [Call Audio Connector](https://help.genesys.cloud/articles/call-audio-connector-action/)
action to an inbound call flow in Architect and select the integration. Genesys
appends the action's **Connector ID** to the integration's **Base Connection
URI**; verify the concatenated URI matches `connection_uri` with no query
string.

Configure the flow to continue after the assistant session completes:

| Call experience | Next action in Architect |
| --- | --- |
| Finish after speaking with the assistant | [Disconnect](https://help.genesys.cloud/articles/disconnect-action/) |
| Continue with a contact-center representative | [Transfer to ACD](https://help.genesys.cloud/articles/transfer-acd-action/), with the destination queue selected in Architect |

Choose the continuation for that flow and configure its recovery path. Save and
publish the flow, then assign it to the Genesys inbound call route.

## 5. Try a conversation in Genesys Cloud

Call the number assigned to the flow. For example:

1. Say, “Hello. Can you briefly explain what you can help with?”
2. Ask a follow-up question, or interrupt the answer to change the topic.
3. Say, “Thank you. I am finished with the assistant.”

The Agent says its closing message and ends the assistant session. Architect
then follows the configured continuation: disconnect the call or transfer it to
the selected queue.

## 6. Inspect call records and traces

```powershell
python genesys_audio_connector.py calls
python genesys_audio_connector.py calls --latest
python genesys_audio_connector.py calls --call-id <call-id>
```

`calls` lists recent Genesys call records filtered to `genesys-audiohook`. Pass
`--latest` or `--call-id <call-id>` to retrieve the full call detail—including
`timing`, server-side lifecycle `events`, the `trace` block (`trace_id`,
`root_span_id`, `conversation_id`, `status`), and a direct `foundry_trace_url`
to view the OpenTelemetry trace in the Azure AI Foundry Portal. Use
`provider_call_id` to correlate a Foundry record with its Genesys conversation
ID.

## 7. Clean up

Remove the sample action from the call flow and publish that flow before deleting
the sample Agent:

```powershell
python genesys_audio_connector.py delete --dry-run
python genesys_audio_connector.py delete
```

## Test the sample

```powershell
python -m unittest discover -s . -p "test_*.py" -v
```

The tests exercise the Agent payload, dedicated `/api/genesys/projects/` URI
and Genesys configuration split, authentication destination, REST requests,
PCMU WAV encoding/decoding, call-record trace lookup, and a full AudioHook v2
WebSocket handshake and audio exchange against a local loopback server.
