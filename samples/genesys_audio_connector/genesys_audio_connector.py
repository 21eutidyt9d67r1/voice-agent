"""Create a Foundry Voice Agent and connect it to Genesys Audio Connector."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from audiohook_client import (
    AudioHookIdentity,
    load_wav_as_pcmu,
    run_audiohook_call,
    validate_api_key,
)

API_VERSION = "v1"
TOKEN_RESOURCE = "https://ai.azure.com"
MANAGEMENT_RESOURCE = "https://management.azure.com"
PROVIDER = "genesys-audiohook"
DEFAULT_API_KEY_ENV = "FOUNDRY_API_KEY"
DEFAULT_SAMPLE_WAV = Path(__file__).resolve().parent / "sample_caller.wav"
TRACE_FLIGHT = "voice_agent_bundle"
DEFAULT_ARM_PROVIDER = "Microsoft.CognitiveServices"


def project_endpoint(value: str | None) -> str:
    """Validate the credential destination before asking Azure CLI for a token."""
    value = (value or "").strip().rstrip("/")
    message = "Set PROJECT_ENDPOINT to https://<resource>.services.ai.azure.com/api/projects/<project>."
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError(message) from None
    if (
        any(character.isspace() or ord(character) < 32 for character in value)
        or parsed.scheme != "https"
        or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.services\.ai\.azure\.com",
            parsed.hostname or "",
        )
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or "?" in value
        or "#" in value
        or not re.fullmatch(r"/api/projects/(?:_project|_default|[A-Za-z0-9][A-Za-z0-9_-]*)", parsed.path)
    ):
        raise ValueError(message)
    return f"https://{parsed.hostname}{parsed.path}"


def agent_path(name: str | None) -> str:
    if not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", name):
        raise ValueError("Set --agent-name to 1-63 letters, digits, hyphens or underscores, starting with a letter or digit.")
    return "/agents/" + quote(name, safe="")


def call_id_segment(call_id: str | None) -> str:
    if not call_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", call_id):
        raise ValueError("Set --call-id to a valid call record identifier.")
    return quote(call_id, safe="")


def connection_uri(endpoint: str | None, name: str | None) -> str:
    parsed = urlsplit(project_endpoint(endpoint))
    project = parsed.path.removeprefix("/api/projects/")
    path = f"/api/genesys/projects/{project}{agent_path(name)}/endpoint/protocols/voice/telephony/{PROVIDER}"
    return f"wss://{parsed.hostname}{path}"


def genesys_connection_settings(endpoint: str | None, name: str | None) -> dict[str, Any]:
    parsed = urlsplit(project_endpoint(endpoint))
    project = parsed.path.removeprefix("/api/projects/")
    quoted_agent = agent_path(name).removeprefix("/agents/")
    uri = connection_uri(endpoint, name)
    return {
        "connection_uri": uri,
        "base_connection_uri": f"wss://{parsed.hostname}/api/genesys/projects/{project}/agents/",
        "connector_id": f"{quoted_agent}/endpoint/protocols/voice/telephony/{PROVIDER}",
        "auth_header": "X-API-KEY",
        "query_parameters": "none",
        "audio_format": "PCMU, 8 kHz, mono, external channel",
        "notes": [
            "Use the dedicated /api/genesys/projects/ path with no query string. Do not append ?api-version=v1; APIM rejects query parameters on this route and supplies api-version=v1 internally.",
            "Set Genesys Audio Connector Credentials -> API Key to an active key for the Foundry account that owns this project (sent in X-API-KEY). Local authentication (disableLocalAuth=false) must be enabled on the Foundry account.",
            "In Genesys Cloud, set Base Connection URI to base_connection_uri and Architect's Call Audio Connector -> Connector ID to connector_id so their concatenation matches connection_uri.",
            "Use an audio-only Voice Agent without an avatar so WebSocket PCMU audio is returned.",
        ],
    }


def compress_subscription_id(subscription_id: str) -> str:
    raw = uuid.UUID(subscription_id).bytes
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def encode_project_resource_context(
    subscription_id: str,
    resource_group: str,
    account_name: str,
    project_name: str,
    provider: str = DEFAULT_ARM_PROVIDER,
) -> str:
    provider_segment = "" if provider == DEFAULT_ARM_PROVIDER else quote(provider, safe="")
    return ",".join(
        (
            compress_subscription_id(subscription_id),
            quote(resource_group, safe=""),
            provider_segment,
            quote(account_name, safe=""),
            quote(project_name, safe=""),
        )
    )


def _arm_json_request(method: str, url: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    with build_opener(NoRedirect()).open(Request(url, data=data, headers=headers, method=method), timeout=20) as response:
        raw = response.read().decode("utf-8")
    return json.loads(raw) if raw else {}


def build_foundry_trace_url(
    endpoint: str | None,
    name: str | None,
    *,
    token_getter: Any = None,
    arm_requester: Any = None,
) -> str | None:
    """Best-effort discovery of the Azure AI Foundry Portal traces URL for this agent."""
    clean_endpoint = project_endpoint(endpoint)
    clean_agent = agent_path(name).removeprefix("/agents/")
    parsed = urlsplit(clean_endpoint)
    account_name = (parsed.hostname or "").split(".", 1)[0]
    project_name = unquote(parsed.path.removeprefix("/api/projects/"))

    if project_name.lower() in {"_project", "_default"}:
        return None

    get_token = token_getter or (lambda: access_token(resource=MANAGEMENT_RESOURCE))
    requester = arm_requester or _arm_json_request
    try:
        token = get_token()
        subscription_ids: list[str] = []
        next_url: str | None = "https://management.azure.com/subscriptions?api-version=2022-12-01"
        while next_url:
            payload = requester("GET", next_url, token, None)
            subscription_ids.extend(
                item["subscriptionId"]
                for item in payload.get("value", [])
                if item.get("state") == "Enabled" and item.get("subscriptionId")
            )
            next_url = payload.get("nextLink")
        if not subscription_ids:
            return None

        escaped_name = account_name.replace("'", "''")
        query = (
            "Resources "
            "| where type =~ 'microsoft.cognitiveservices/accounts' "
            f"| where name =~ '{escaped_name}' "
            "| project name, resourceGroup, subscriptionId "
            "| limit 2"
        )
        matches: list[dict[str, Any]] = []
        graph_url = "https://management.azure.com/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"
        for idx in range(0, len(subscription_ids), 1000):
            payload = requester(
                "POST",
                graph_url,
                token,
                {"subscriptions": subscription_ids[idx : idx + 1000], "query": query},
            )
            matches.extend(payload.get("data", []))
            if len(matches) > 1:
                break
        if len(matches) != 1:
            return None
        account = matches[0]
        encoded = encode_project_resource_context(
            str(account["subscriptionId"]),
            str(account["resourceGroup"]),
            account_name,
            project_name,
        )
        return (
            f"https://ai.azure.com/nextgen/r/{encoded}/build/agents/{clean_agent}/traces"
            f"?{urlencode({'flight': TRACE_FLIGHT})}"
        )
    except Exception:
        return None


def voice_definition(model: str, model_type: str, voice: str) -> dict:
    if not model or not model.strip() or not voice or not voice.strip():
        raise ValueError("Set a model and voice before creating the Agent.")
    if model_type not in ("managed", "self_deployed"):
        raise ValueError("Model type must be managed or self_deployed.")
    return {
        "kind": "voice",
        "model_type": model_type,
        "model": model.strip(),
        "instructions": (
            "You are a friendly telephone assistant. Keep answers brief and natural. "
            "Ask one question at a time and listen when the caller interrupts. "
            "When the caller finishes or asks to leave the assistant, say a brief closing "
            "message and invoke end_conversation exactly once in the same response. "
            "The call flow handles the next step. Do not speak after invoking the tool."
        ),
        "audio": {
            "input": {"format": {"type": "audio/pcm", "rate": 24000}},
            "output": {
                "format": {"type": "audio/pcm", "rate": 24000},
                "voice": voice.strip(),
                "voice_type": "azure-standard",
            },
        },
        "output_modalities": ["audio"],
        "tools": [{
            "type": "system", "name": "end_conversation",
            "description": "After saying a brief closing message, end the assistant session and return to the call flow.",
        }],
        "store": False,
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def access_token(resource: str = TOKEN_RESOURCE) -> str:
    executable = shutil.which("az") or shutil.which("az.cmd")
    if executable is None:
        raise RuntimeError("Run this command from an Azure CLI environment signed in with az login.")
    try:
        result = subprocess.run(
            [executable, "account", "get-access-token", "--resource", resource,
             "--query", "accessToken", "--output", "tsv"],
            capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("Azure CLI could not obtain a token. Check az login before retrying.") from None
    token = result.stdout.strip()
    if result.returncode or not token or any(character.isspace() for character in token):
        raise RuntimeError("Azure CLI could not obtain a token. Check az login before retrying.")
    return token


def request(endpoint: str, operation: dict) -> dict:
    endpoint = project_endpoint(endpoint)
    url = endpoint + operation["path"] + "?" + urlencode({
        "api-version": API_VERSION, **operation.get("params", {}),
    })
    body = operation.get("body")
    outgoing = Request(
        url, method=operation["method"],
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={
            "Authorization": "Bearer " + access_token(),
            "Content-Type": "application/json",
            "Foundry-Features": "VoiceAgents=V1Preview",
        },
    )
    try:
        with build_opener(NoRedirect()).open(outgoing, timeout=60) as response:
            if response.status == 202:
                raise RuntimeError("The operation was accepted and is still pending. Check its state before retrying.")
            raw = response.read()
    except HTTPError as error:
        raise RuntimeError(f"{operation['method']} returned HTTP {error.code}.") from None
    except (URLError, OSError):
        raise RuntimeError("The request did not complete. Check the Agent state before retrying.") from None
    try:
        return json.loads(raw) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise RuntimeError("The service returned an unexpected response. Check the Agent state before retrying.") from None


def operation_for(args: argparse.Namespace) -> dict:
    path = agent_path(args.agent_name)
    if args.command == "create":
        return {"method": "POST", "path": "/agents", "body": {
            "name": args.agent_name,
            "description": "Voice assistant for a Genesys Audio Connector call flow.",
            "definition": voice_definition(args.model, args.model_type, args.voice),
        }}
    if args.command == "calls":
        if getattr(args, "call_id", None):
            return {"method": "GET", "path": path + "/telephony/calls/" + call_id_segment(args.call_id)}
        limit = getattr(args, "limit", 20)
        if limit < 1 or limit > 100:
            raise ValueError("--limit must be between 1 and 100.")
        return {"method": "GET", "path": path + "/telephony/calls",
                "params": {"provider": PROVIDER, "limit": limit}}
    if args.command == "delete":
        return {"method": "DELETE", "path": path}
    raise ValueError("Choose create, endpoint, connect, calls, or delete.")


def fetch_call_detail(endpoint: str | None, name: str | None, call_id: str) -> dict[str, Any]:
    return request(
        endpoint or "",
        {"method": "GET", "path": agent_path(name) + "/telephony/calls/" + call_id_segment(call_id)},
    )


def find_call_record_for_session(
    endpoint: str,
    name: str,
    conversation_id: str,
    session_id: str,
    *,
    attempts: int = 6,
    poll_interval: float = 2.0,
) -> dict[str, Any] | None:
    """Poll Foundry telephony call records to retrieve the detailed call record and trace."""
    matched_call_id: str | None = None
    cached_detail: dict[str, Any] | None = None
    for attempt in range(attempts):
        if matched_call_id is None:
            listing = request(
                endpoint,
                {
                    "method": "GET",
                    "path": agent_path(name) + "/telephony/calls",
                    "params": {"provider": PROVIDER, "limit": 20},
                },
            )
            items = listing.get("data", []) if isinstance(listing, dict) else []
            for item in items:
                if isinstance(item, dict) and item.get("provider_call_id") == conversation_id and item.get("id"):
                    matched_call_id = str(item["id"])
                    break
            if matched_call_id is None and items:
                for item in items[:3]:
                    if not isinstance(item, dict) or not item.get("id"):
                        continue
                    detail = fetch_call_detail(endpoint, name, str(item["id"]))
                    events = detail.get("events", []) if isinstance(detail, dict) else []
                    if any(
                        isinstance(ev, dict)
                        and ev.get("name") == "genesys.audiohook.session"
                        and ev.get("provider_event_id") == session_id
                        for ev in events
                    ):
                        matched_call_id = str(item["id"])
                        cached_detail = detail
                        break
        if matched_call_id is not None:
            detail = cached_detail or fetch_call_detail(endpoint, name, matched_call_id)
            cached_detail = None
            trace = detail.get("trace") if isinstance(detail, dict) else None
            status = detail.get("status") if isinstance(detail, dict) else None
            phase = detail.get("phase") if isinstance(detail, dict) else None
            is_terminal = phase in ("completed", "failed") or status in (
                "success",
                "completed",
                "failed",
                "cancelled",
            )
            trace_ready = isinstance(trace, dict) and (
                bool(trace.get("trace_id")) or trace.get("status") not in (None, "pending")
            )
            if is_terminal and (trace_ready or attempt >= attempts - 1):
                return detail
            if attempt >= attempts - 1:
                return detail
        if attempt < attempts - 1 and poll_interval > 0:
            time.sleep(poll_interval)
    return None


def _resolve_caller_pcmu(args: argparse.Namespace) -> tuple[bytes, str | None]:
    if args.no_audio:
        return b"", None
    if args.audio_wav:
        wav_path = Path(args.audio_wav)
        return load_wav_as_pcmu(wav_path), str(wav_path)
    if DEFAULT_SAMPLE_WAV.is_file():
        return load_wav_as_pcmu(DEFAULT_SAMPLE_WAV), str(DEFAULT_SAMPLE_WAV)
    return b"", None


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    for name in ("create", "endpoint", "connect", "calls", "delete"):
        command = commands.add_parser(name)
        command.add_argument("--project-endpoint", default=os.getenv("PROJECT_ENDPOINT"))
        command.add_argument("--agent-name", default=os.getenv("AGENT_NAME", "genesys-voice-demo"))
        if name != "endpoint":
            command.add_argument("--dry-run", action="store_true", help="Print the REST operation without sending it")
        if name == "endpoint":
            command.add_argument(
                "--uri-only",
                action="store_true",
                help="Print only the raw wss:// connection URI without Genesys configuration hints",
            )
        if name == "create":
            command.add_argument("--model", default=os.getenv("VOICE_MODEL", "gpt-realtime"))
            command.add_argument("--model-type", choices=("managed", "self_deployed"),
                                 default=os.getenv("VOICE_MODEL_TYPE", "managed"))
            command.add_argument("--voice", default=os.getenv("VOICE", "en-US-AvaNeural"))
        if name == "connect":
            command.add_argument(
                "--api-key-env",
                default=DEFAULT_API_KEY_ENV,
                help="Environment variable holding an active Foundry account key for X-API-KEY",
            )
            command.add_argument(
                "--organization-id",
                default=os.getenv("GENESYS_ORGANIZATION_ID"),
                help="Optional UUID for Audiohook-Organization-Id (defaults to a generated UUID)",
            )
            command.add_argument("--language", default="en-US", help="AudioHook open language tag")
            command.add_argument(
                "--audio-wav",
                help="Optional PCM16 WAV file to stream as caller PCMU audio (defaults to bundled sample_caller.wav)",
            )
            command.add_argument(
                "--no-audio",
                action="store_true",
                help="Skip caller audio and trailing silence; run AudioHook handshake, ping/pong, and clean close only",
            )
            command.add_argument(
                "--listen-seconds",
                type=float,
                default=8.0,
                help="Seconds to stream trailing silence and listen for agent audio (0-60)",
            )
            command.add_argument(
                "--save-audio-wav",
                help="Optional path to save returned agent audio as an 8 kHz mono PCM16 WAV file",
            )
            command.add_argument(
                "--skip-trace",
                action="store_true",
                help="Skip post-call Foundry call-record and trace URL lookup",
            )
        if name == "calls":
            command.add_argument("--limit", type=int, default=20, help="Maximum call records to list (1-100)")
            command.add_argument("--call-id", help="Fetch detailed timing, events, and trace metadata for one call")
            command.add_argument(
                "--latest",
                action="store_true",
                help="Fetch detailed timing, events, and trace metadata for the newest Genesys call",
            )
    return result


def main(argv: list[str] | None = None) -> None:
    args = parser().parse_args(argv)
    if args.command == "endpoint":
        if args.uri_only:
            print(connection_uri(args.project_endpoint, args.agent_name))
            return
        print(json.dumps(genesys_connection_settings(args.project_endpoint, args.agent_name), indent=2, ensure_ascii=False))
        return
    if args.command == "connect":
        endpoint = project_endpoint(args.project_endpoint)
        uri = connection_uri(endpoint, args.agent_name)
        if not (0 <= args.listen_seconds <= 60):
            raise ValueError("--listen-seconds must be between 0 and 60.")
        identity = AudioHookIdentity.create(organization_id=args.organization_id)
        caller_pcmu, audio_source = _resolve_caller_pcmu(args)
        effective_listen_seconds = 0.0 if args.no_audio else args.listen_seconds
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "connection_uri": uri,
                        "api_key_env": args.api_key_env,
                        "headers": identity.redacted_handshake_headers(),
                        "open_message": identity.open_message(language=args.language),
                        "caller_audio_source": audio_source,
                        "caller_pcmu_bytes": len(caller_pcmu),
                        "listen_seconds": effective_listen_seconds,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return
        api_key = validate_api_key(os.getenv(args.api_key_env), env_name=args.api_key_env)
        save_path = Path(args.save_audio_wav) if args.save_audio_wav else None
        result = asyncio.run(
            run_audiohook_call(
                uri,
                api_key,
                identity=identity,
                caller_pcmu=caller_pcmu,
                language=args.language,
                listen_seconds=effective_listen_seconds,
                save_audio_wav=save_path,
            )
        )
        result["caller_audio_source"] = audio_source
        if not args.skip_trace:
            try:
                result["call_record"] = find_call_record_for_session(
                    endpoint,
                    args.agent_name,
                    identity.conversation_id,
                    identity.session_id,
                )
            except RuntimeError as error:
                result["call_record_error"] = str(error)
            result["foundry_trace_url"] = build_foundry_trace_url(endpoint, args.agent_name)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if result["protocol"]["server_disconnect_reason"] in {"unauthorized", "error", "rejected"}:
            raise SystemExit(1)
        return
    operation = operation_for(args)
    if args.dry_run:
        print(json.dumps(operation, indent=2))
        return
    result = request(args.project_endpoint, operation)
    if args.command == "create":
        settings = genesys_connection_settings(args.project_endpoint, args.agent_name)
        result = {
            "agent": result,
            "connection_uri": settings["connection_uri"],
            "genesys_configuration": settings,
        }
    elif args.command == "calls":
        if args.latest and not args.call_id:
            items = result.get("data", []) if isinstance(result, dict) else []
            if items and isinstance(items[0], dict) and items[0].get("id"):
                result = {
                    "latest_call": fetch_call_detail(args.project_endpoint, args.agent_name, str(items[0]["id"])),
                    "foundry_trace_url": build_foundry_trace_url(args.project_endpoint, args.agent_name),
                }
            else:
                result = {
                    "latest_call": None,
                    "calls": result,
                    "foundry_trace_url": build_foundry_trace_url(args.project_endpoint, args.agent_name),
                }
        elif args.call_id:
            trace_url = build_foundry_trace_url(args.project_endpoint, args.agent_name)
            if trace_url:
                result = {**result, "foundry_trace_url": trace_url}
    elif args.command == "delete":
        result = {"deleted_agent": args.agent_name}
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1) from None
