"""Offline contract tests for the Genesys Audio Connector sample."""

import io
import json
import math
from pathlib import Path
import struct
import tempfile
import threading
import unittest
import wave
import asyncio
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import audiohook_client
import genesys_audio_connector as sample

ENDPOINT = "https://example.services.ai.azure.com/api/projects/support"


class SampleTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(sample.os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def arguments(self, *values):
        return sample.parser().parse_args(list(values))

    def response(self, status=200, body=b'{"name":"demo"}'):
        response = Mock(status=status)
        response.read.return_value = body
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    def test_agent_declares_spoken_system_ending_and_audio(self):
        operation = sample.operation_for(self.arguments("create", "--agent-name", "demo"))
        self.assertEqual((operation["method"], operation["path"]), ("POST", "/agents"))
        self.assertEqual(operation["body"]["name"], "demo")
        definition = operation["body"]["definition"]
        self.assertEqual(definition["kind"], "voice")
        self.assertEqual(definition["output_modalities"], ["audio"])
        self.assertEqual(definition["audio"]["input"]["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertEqual(definition["audio"]["output"]["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertEqual([(t["type"], t["name"]) for t in definition["tools"]], [("system", "end_conversation")])
        self.assertFalse(definition["store"])

    def test_custom_model_uses_the_deployment_name_and_voice(self):
        args = self.arguments("create", "--agent-name", "demo", "--model-type", "self_deployed",
                              "--model", "my-deployment", "--voice", "en-US-AndrewNeural")
        definition = sample.operation_for(args)["body"]["definition"]
        self.assertEqual(definition["model_type"], "self_deployed")
        self.assertEqual(definition["model"], "my-deployment")
        self.assertEqual(definition["audio"]["output"]["voice"], "en-US-AndrewNeural")

    def test_empty_model_or_voice_is_rejected(self):
        for model, voice in [("", "Ava"), ("model", " ")]:
            with self.subTest(model=model, voice=voice), self.assertRaises(ValueError):
                sample.voice_definition(model, "managed", voice)

    def test_connection_uri_uses_the_agent_scoped_public_route(self):
        uri = sample.connection_uri(ENDPOINT + "/", "demo")
        self.assertEqual(
            uri,
            "wss://example.services.ai.azure.com/api/genesys/projects/support/agents/demo/endpoint/protocols/voice/telephony/genesys-audiohook",
        )
        self.assertNotIn("?", uri)
        settings = sample.genesys_connection_settings(ENDPOINT, "demo")
        self.assertEqual(settings["base_connection_uri"] + settings["connector_id"], uri)
        self.assertEqual(settings["auth_header"], "X-API-KEY")
        self.assertEqual(settings["query_parameters"], "none")
        self.assertEqual(sample.project_endpoint(ENDPOINT.replace(".com", ".com:443")), ENDPOINT)

    def test_default_project_alias_is_preserved_in_endpoint_cli_output(self):
        for alias in ("_project", "_default"):
            endpoint = f"https://example.services.ai.azure.com/api/projects/{alias}"
            expected = f"wss://example.services.ai.azure.com/api/genesys/projects/{alias}/agents/demo/endpoint/protocols/voice/telephony/genesys-audiohook"
            with self.subTest(alias=alias):
                self.assertEqual(sample.project_endpoint(endpoint + "/"), endpoint)
                with patch.object(sample, "access_token") as token, redirect_stdout(io.StringIO()) as output:
                    sample.main(["endpoint", "--project-endpoint", endpoint, "--agent-name", "demo"])
                payload = json.loads(output.getvalue())
                self.assertEqual(payload["connection_uri"], expected)
                self.assertEqual(payload["base_connection_uri"] + payload["connector_id"], expected)
                with patch.object(sample, "access_token") as token_raw, redirect_stdout(io.StringIO()) as raw_out:
                    sample.main(["endpoint", "--uri-only", "--project-endpoint", endpoint, "--agent-name", "demo"])
                self.assertEqual(raw_out.getvalue().strip(), expected)
                token.assert_not_called()
                token_raw.assert_not_called()

    def test_network_commands_preserve_the_default_project_alias(self):
        endpoint = "https://example.services.ai.azure.com/api/projects/_project"
        for command, method, suffix in [
            ("create", "POST", "/agents?api-version=v1"),
            ("calls", "GET", "/agents/demo/telephony/calls?api-version=v1&provider=genesys-audiohook&limit=20"),
            ("delete", "DELETE", "/agents/demo?api-version=v1"),
        ]:
            opener = Mock()
            opener.open.return_value = self.response()
            with self.subTest(command=command), patch.object(sample, "access_token", return_value="test-token"), patch.object(sample, "build_opener", return_value=opener), redirect_stdout(io.StringIO()):
                sample.main([command, "--project-endpoint", endpoint, "--agent-name", "demo"])
                outgoing = opener.open.call_args.args[0]
                self.assertEqual(outgoing.full_url, endpoint + suffix)
                self.assertEqual(outgoing.get_method(), method)
                self.assertEqual(outgoing.get_header("Authorization"), "Bearer test-token")
                opener.open.assert_called_once()

    def test_bad_endpoint_is_rejected_before_credentials_are_requested(self):
        endpoints = [
            "", "http://example.services.ai.azure.com/api/projects/support",
            "https://example.services.ai.azure.com.attacker.test/api/projects/support",
            "https://attacker.test/api/projects/support", ENDPOINT + "?api-key=secret",
            ENDPOINT + "#fragment", ENDPOINT + "/extra", ENDPOINT.replace("support", ".."),
            ENDPOINT.replace("support", "a%2fb"), ENDPOINT.replace(".com", ".com:444"),
            ENDPOINT.replace("support", "_other"), ENDPOINT.replace("support", "_project/extra"),
            ENDPOINT.replace("support", "_project%2Fextra"),
            ENDPOINT.replace(".com", ".com:private_value"),
            ENDPOINT.replace("https://", "https://user:password@"), ENDPOINT.replace("support", "sup\nport"),
        ]
        with patch.object(sample, "access_token") as token:
            for endpoint in endpoints:
                with self.subTest(endpoint=endpoint), self.assertRaises(ValueError) as caught:
                    sample.request(endpoint, {"method": "GET", "path": "/agents/demo"})
                self.assertNotIn("private_value", str(caught.exception))
            token.assert_not_called()

    def test_invalid_agent_name_cannot_change_the_route(self):
        for name in ["", "..", "a/b", "a?x=1", "a#b", "a%2fb", "a b", "a" * 64]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                sample.connection_uri(ENDPOINT, name)

    def test_call_list_has_provider_filter_and_bounded_page(self):
        self.assertEqual(sample.operation_for(self.arguments("calls", "--agent-name", "demo")), {
            "method": "GET", "path": "/agents/demo/telephony/calls",
            "params": {"provider": "genesys-audiohook", "limit": 20},
        })

    def test_delete_targets_only_the_named_agent(self):
        self.assertEqual(sample.operation_for(self.arguments("delete", "--agent-name", "demo")),
                         {"method": "DELETE", "path": "/agents/demo"})

    def test_previews_and_endpoint_do_not_authenticate_or_send_requests(self):
        with patch.object(sample, "request") as send, patch.object(sample, "access_token") as token:
            for operation in ("create", "calls", "delete"):
                with self.subTest(operation=operation), redirect_stdout(io.StringIO()) as output:
                    sample.main([operation, "--agent-name", "demo", "--dry-run"])
                    self.assertIn("method", json.loads(output.getvalue()))
            with redirect_stdout(io.StringIO()) as output:
                sample.main(["connect", "--project-endpoint", ENDPOINT, "--agent-name", "demo", "--no-audio", "--dry-run"])
                preview = json.loads(output.getvalue())
                self.assertEqual(preview["connection_uri"], sample.connection_uri(ENDPOINT, "demo"))
                self.assertEqual(preview["headers"]["X-API-KEY"], "<redacted>")
                self.assertEqual(preview["open_message"]["type"], "open")
                self.assertIsNone(preview["caller_audio_source"])
                self.assertEqual(preview["caller_pcmu_bytes"], 0)
                self.assertEqual(preview["listen_seconds"], 0.0)
            with redirect_stdout(io.StringIO()) as output:
                sample.main(["endpoint", "--agent-name", "demo", "--project-endpoint", ENDPOINT])
                self.assertEqual(json.loads(output.getvalue())["connection_uri"], sample.connection_uri(ENDPOINT, "demo"))
            send.assert_not_called()
            token.assert_not_called()

    def test_rest_request_sends_bearer_and_preview_header_to_validated_endpoint(self):
        opener = Mock()
        opener.open.return_value = self.response(body=b'{"data":[]}')
        operation = sample.operation_for(self.arguments("calls", "--agent-name", "demo"))
        with patch.object(sample, "access_token", return_value="test-token"), patch.object(sample, "build_opener", return_value=opener) as factory:
            self.assertEqual(sample.request(ENDPOINT, operation), {"data": []})
        outgoing = opener.open.call_args.args[0]
        self.assertEqual(outgoing.full_url, ENDPOINT + "/agents/demo/telephony/calls?api-version=v1&provider=genesys-audiohook&limit=20")
        self.assertEqual(outgoing.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(outgoing.get_header("Foundry-features"), "VoiceAgents=V1Preview")
        self.assertIsInstance(factory.call_args.args[0], sample.NoRedirect)
        opener.open.assert_called_once()

    def test_redirect_is_not_followed_by_the_real_http_transport(self):
        received = []

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{self.server.server_port}/target")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
            worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05))
            worker.start()
            try:
                request = sample.Request(f"http://127.0.0.1:{server.server_port}/start",
                                         headers={"Authorization": "Bearer test-token"})
                with self.assertRaises(HTTPError) as caught:
                    sample.build_opener(sample.NoRedirect()).open(request, timeout=5)
                self.assertEqual(caught.exception.code, 302)
                caught.exception.close()
                self.assertEqual(received, [("/start", "Bearer test-token")])
            finally:
                server.shutdown()
                worker.join()

    def test_create_sends_the_definition_as_json(self):
        opener = Mock()
        opener.open.return_value = self.response(status=201)
        operation = sample.operation_for(self.arguments("create", "--agent-name", "demo"))
        with patch.object(sample, "access_token", return_value="test-token"), patch.object(sample, "build_opener", return_value=opener):
            sample.request(ENDPOINT, operation)
        outgoing = opener.open.call_args.args[0]
        self.assertEqual(outgoing.get_method(), "POST")
        self.assertEqual(json.loads(outgoing.data), operation["body"])

    def test_http_errors_do_not_echo_response_bodies_or_retry(self):
        for status in (302, 401, 403, 409, 500):
            opener = Mock()
            opener.open.side_effect = HTTPError(ENDPOINT, status, "private detail", {}, io.BytesIO(b"secret response"))
            with self.subTest(status=status), patch.object(sample, "access_token", return_value="test-token"), patch.object(sample, "build_opener", return_value=opener):
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}") as caught:
                    sample.request(ENDPOINT, {"method": "POST", "path": "/agents"})
                self.assertNotIn("secret", str(caught.exception))
                self.assertNotIn("private", str(caught.exception))
                opener.open.assert_called_once()

    def test_accepted_operation_is_not_reported_complete(self):
        opener = Mock()
        opener.open.return_value = self.response(status=202)
        with patch.object(sample, "access_token", return_value="test-token"), patch.object(sample, "build_opener", return_value=opener):
            with self.assertRaisesRegex(RuntimeError, "still pending"):
                sample.request(ENDPOINT, {"method": "POST", "path": "/agents"})
        opener.open.assert_called_once()

    def test_empty_delete_response_is_successful(self):
        opener = Mock()
        opener.open.return_value = self.response(status=204, body=b"")
        with patch.object(sample, "access_token", return_value="test-token"), patch.object(sample, "build_opener", return_value=opener):
            self.assertEqual(sample.request(ENDPOINT, {"method": "DELETE", "path": "/agents/demo"}), {})

    def test_transport_failure_is_not_retried(self):
        opener = Mock()
        opener.open.side_effect = URLError("private transport detail")
        with patch.object(sample, "access_token", return_value="test-token"), patch.object(sample, "build_opener", return_value=opener):
            with self.assertRaisesRegex(RuntimeError, "did not complete"):
                sample.request(ENDPOINT, {"method": "POST", "path": "/agents"})
        opener.open.assert_called_once()

    def test_cli_token_is_captured_without_changing_the_cli_context(self):
        with patch.object(sample.shutil, "which", return_value="az"), patch.object(sample.subprocess, "run", return_value=Mock(returncode=0, stdout="test-token\n")) as run:
            self.assertEqual(sample.access_token(), "test-token")
            self.assertEqual(run.call_args.args[0], ["az", "account", "get-access-token", "--resource", "https://ai.azure.com", "--query", "accessToken", "--output", "tsv"])
            self.assertTrue(run.call_args.kwargs["capture_output"])

    def test_failed_cli_sign_in_does_not_echo_cli_output(self):
        with patch.object(sample.shutil, "which", return_value="az"), patch.object(sample.subprocess, "run", return_value=Mock(returncode=1, stdout="private token", stderr="private diagnostic")):
            with self.assertRaisesRegex(RuntimeError, "az login") as caught:
                sample.access_token()
            self.assertNotIn("private", str(caught.exception))

    def test_create_and_delete_cli_report_the_requested_agent(self):
        with patch.object(sample, "request", return_value={"name": "demo"}) as send:
            with redirect_stdout(io.StringIO()) as output:
                sample.main(["create", "--project-endpoint", ENDPOINT, "--agent-name", "demo"])
            created_output = json.loads(output.getvalue())
            self.assertEqual(created_output["connection_uri"], sample.connection_uri(ENDPOINT, "demo"))
            self.assertEqual(
                created_output["genesys_configuration"]["base_connection_uri"]
                + created_output["genesys_configuration"]["connector_id"],
                created_output["connection_uri"],
            )
            self.assertEqual(send.call_args.args[1]["method"], "POST")
            with redirect_stdout(io.StringIO()) as output:
                sample.main(["delete", "--project-endpoint", ENDPOINT, "--agent-name", "demo"])
            self.assertEqual(json.loads(output.getvalue()), {"deleted_agent": "demo"})
            self.assertEqual(send.call_args.args[1], {"method": "DELETE", "path": "/agents/demo"})

    def test_calls_detail_and_latest_include_trace_url(self):
        detail = {
            "id": "call-123",
            "provider": "genesys-audiohook",
            "provider_call_id": "conv-123",
            "status": "completed",
            "trace": {"status": "exported", "trace_id": "0123456789abcdef0123456789abcdef"},
        }
        trace_url = "https://ai.azure.com/nextgen/r/encoded/build/agents/demo/traces?flight=voice_agent_bundle"
        with patch.object(sample, "request", return_value=detail) as send, patch.object(
            sample, "build_foundry_trace_url", return_value=trace_url
        ):
            with redirect_stdout(io.StringIO()) as output:
                sample.main(["calls", "--project-endpoint", ENDPOINT, "--agent-name", "demo", "--call-id", "call-123"])
            rendered = json.loads(output.getvalue())
            self.assertEqual(rendered["trace"]["trace_id"], "0123456789abcdef0123456789abcdef")
            self.assertEqual(rendered["foundry_trace_url"], trace_url)
            self.assertEqual(send.call_args.args[1], {"method": "GET", "path": "/agents/demo/telephony/calls/call-123"})

        with patch.object(
            sample,
            "request",
            side_effect=[{"data": [{"id": "call-123", "provider_call_id": "conv-123"}]}, detail],
        ), patch.object(sample, "build_foundry_trace_url", return_value=trace_url):
            with redirect_stdout(io.StringIO()) as output:
                sample.main(["calls", "--project-endpoint", ENDPOINT, "--agent-name", "demo", "--latest"])
            rendered = json.loads(output.getvalue())
            self.assertEqual(rendered["latest_call"]["id"], "call-123")
            self.assertEqual(rendered["foundry_trace_url"], trace_url)

    def test_find_call_record_matches_conversation_id_and_fetches_trace_detail(self):
        summary = {"data": [{"id": "call-456", "provider_call_id": "conv-456", "status": "success", "phase": "completed"}]}
        detail = {
            "id": "call-456",
            "provider_call_id": "conv-456",
            "status": "success",
            "phase": "completed",
            "trace": {"status": "available", "trace_id": "fedcba9876543210fedcba9876543210"},
        }
        with patch.object(sample, "request", side_effect=[summary, detail]) as mock_request:
            found = sample.find_call_record_for_session(ENDPOINT, "demo", "conv-456", "sess-456", attempts=4, poll_interval=0)
        self.assertEqual(found, detail)
        self.assertEqual(mock_request.call_count, 2)

    def test_build_foundry_trace_url_encodes_subscription_and_resource(self):
        def fake_arm(method, url, token, body):
            self.assertEqual(token, "mgmt-token")
            if method == "GET":
                return {"value": [{"subscriptionId": "11111111-2222-3333-4444-555555555555", "state": "Enabled"}]}
            self.assertIn("example", body["query"])
            return {
                "data": [
                    {
                        "name": "example",
                        "resourceGroup": "rg-voice",
                        "subscriptionId": "11111111-2222-3333-4444-555555555555",
                    }
                ]
            }

        url = sample.build_foundry_trace_url(
            ENDPOINT,
            "demo",
            token_getter=lambda: "mgmt-token",
            arm_requester=fake_arm,
        )
        self.assertIsNotNone(url)
        self.assertTrue(url.startswith("https://ai.azure.com/nextgen/r/"))
        self.assertTrue(url.endswith("/build/agents/demo/traces?flight=voice_agent_bundle"))

    def test_pcmu_round_trip_and_wav_loading(self):
        tone_samples = [int(12000 * math.sin(2.0 * math.pi * 440.0 * i / 16000.0)) for i in range(1600)]
        pcm16 = struct.pack(f"<{len(tone_samples)}h", *tone_samples)
        encoded = audiohook_client.encode_pcmu(pcm16)
        decoded = audiohook_client.decode_pcmu(encoded)
        self.assertEqual(len(encoded), len(tone_samples))
        self.assertEqual(len(decoded), len(pcm16))
        self.assertGreater(audiohook_client.non_silent_duration_ms(decoded, sample_rate=16000), 0)
        self.assertEqual(audiohook_client.encode_pcmu(struct.pack("<h", 0)), b"\xff")

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "input_16k.wav"
            with wave.open(str(wav_path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(pcm16)
            pcmu_8k = audiohook_client.load_wav_as_pcmu(wav_path)
        self.assertEqual(len(pcmu_8k), 800)

    def test_live_audiohook_websocket_protocol_over_loopback(self):
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def scenario():
            observed = {"headers": None, "query": None, "binary_bytes": 0, "types": []}
            tone_8k = struct.pack(
                "<1600h",
                *[int(10000 * math.sin(2.0 * math.pi * 520.0 * i / 8000.0)) for i in range(1600)],
            )
            agent_pcmu = audiohook_client.encode_pcmu(tone_8k)

            async def ws_handler(request):
                observed["headers"] = dict(request.headers)
                observed["query"] = request.query_string
                if request.query_string:
                    return web.Response(status=400, text="query not allowed")
                if request.headers.get("X-API-KEY") != "secret-key-123":
                    return web.Response(status=401, text="private unauthorized detail")
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                server_seq = 0
                session_id = request.headers["Audiohook-Session-Id"]
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        observed["binary_bytes"] += len(msg.data)
                        if observed["binary_bytes"] == 3200:
                            # Only answer after receiving trailing silence.
                            for offset in range(0, len(agent_pcmu), 80):
                                await ws.send_bytes(agent_pcmu[offset : offset + 80])
                        continue
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    data = json.loads(msg.data)
                    kind = data["type"]
                    observed["types"].append(kind)
                    client_seq = data["seq"]
                    if kind == "open":
                        server_seq += 1
                        await ws.send_json(
                            {
                                "version": "2",
                                "type": "opened",
                                "seq": server_seq,
                                "clientseq": client_seq,
                                "id": session_id,
                                "parameters": {"startPaused": False, "media": [audiohook_client.MEDIA_OFFER]},
                            }
                        )
                    elif kind == "ping":
                        server_seq += 1
                        await ws.send_json(
                            {
                                "version": "2",
                                "type": "pong",
                                "seq": server_seq,
                                "clientseq": client_seq,
                                "id": session_id,
                                "parameters": {},
                            }
                        )
                        await ws.send_bytes(agent_pcmu)
                    elif kind == "close":
                        server_seq += 1
                        await ws.send_json(
                            {
                                "version": "2",
                                "type": "closed",
                                "seq": server_seq,
                                "clientseq": client_seq,
                                "id": session_id,
                                "parameters": {},
                            }
                        )
                        await ws.close()
                        break
                return ws

            app = web.Application()
            route_path = "/api/genesys/projects/support/agents/demo/endpoint/protocols/voice/telephony/genesys-audiohook"
            app.router.add_get(route_path, ws_handler)
            async with TestServer(app) as server:
                ws_url = str(server.make_url(route_path)).replace("http://", "ws://")
                with tempfile.TemporaryDirectory() as tmp:
                    saved_wav = Path(tmp) / "agent.wav"
                    result = await audiohook_client.run_audiohook_call(
                        ws_url,
                        "secret-key-123",
                        caller_pcmu=b"\xff" * 1600,
                        listen_seconds=0.3,
                        settle_seconds=0.0,
                        frame_interval=0.02,
                        save_audio_wav=saved_wav,
                        allow_insecure_ws=True,
                    )
                    self.assertTrue(saved_wav.is_file())
                self.assertTrue(result["websocket_connected"])
                self.assertEqual(result["http_status"], 101)
                self.assertTrue(result["protocol"]["opened"])
                self.assertTrue(result["protocol"]["closed"])
                self.assertEqual(observed["query"], "")
                self.assertEqual(observed["headers"]["X-API-KEY"], "secret-key-123")
                self.assertIn("Audiohook-Organization-Id", observed["headers"])
                self.assertIn("Audiohook-Correlation-Id", observed["headers"])
                self.assertIn("Audiohook-Session-Id", observed["headers"])
                self.assertEqual(observed["types"], ["open", "ping", "close"])
                self.assertGreaterEqual(observed["binary_bytes"], 3200)
                self.assertEqual(result["media"]["agent_bytes_received"], 3200)
                self.assertEqual(result["media"]["agent_non_silent_ms"], 400)
                self.assertEqual(result["media"]["listen_non_silent_ms"], 200)

                with self.assertRaisesRegex(RuntimeError, "HTTP 401") as caught:
                    await audiohook_client.run_audiohook_call(
                        ws_url,
                        "wrong-secret-key",
                        allow_insecure_ws=True,
                    )
                self.assertNotIn("wrong-secret-key", str(caught.exception))
                self.assertNotIn("private unauthorized detail", str(caught.exception))

        asyncio.run(scenario())

    def test_connect_no_audio_uses_zero_listen_seconds_and_sends_no_media(self):
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        with patch.dict(sample.os.environ, {"FOUNDRY_API_KEY": "secret-key-123"}, clear=True), patch.object(
            sample,
            "run_audiohook_call",
            return_value={
                "websocket_connected": True,
                "protocol": {"server_disconnect_reason": None},
                "media": {"caller_frames_sent": 0, "caller_bytes_sent": 0},
            },
        ) as mock_call, redirect_stdout(io.StringIO()) as output:
            sample.main(
                [
                    "connect",
                    "--project-endpoint",
                    ENDPOINT,
                    "--agent-name",
                    "demo",
                    "--no-audio",
                    "--skip-trace",
                ]
            )
        self.assertEqual(mock_call.call_args.kwargs["caller_pcmu"], b"")
        self.assertEqual(mock_call.call_args.kwargs["listen_seconds"], 0.0)
        rendered = json.loads(output.getvalue())
        self.assertIsNone(rendered["caller_audio_source"])

        async def loopback_no_audio():
            observed = {"binary_bytes": 0, "types": []}

            async def ws_handler(request):
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                server_seq = 0
                session_id = request.headers["Audiohook-Session-Id"]
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        observed["binary_bytes"] += len(msg.data)
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        data = json.loads(msg.data)
                        kind = data["type"]
                        observed["types"].append(kind)
                        server_seq += 1
                        if kind == "open":
                            await ws.send_json(
                                {
                                    "version": "2",
                                    "type": "opened",
                                    "seq": server_seq,
                                    "clientseq": data["seq"],
                                    "id": session_id,
                                    "parameters": {"startPaused": False, "media": [audiohook_client.MEDIA_OFFER]},
                                }
                            )
                        elif kind == "ping":
                            await ws.send_json(
                                {
                                    "version": "2",
                                    "type": "pong",
                                    "seq": server_seq,
                                    "clientseq": data["seq"],
                                    "id": session_id,
                                    "parameters": {},
                                }
                            )
                        elif kind == "close":
                            await ws.send_json(
                                {
                                    "version": "2",
                                    "type": "closed",
                                    "seq": server_seq,
                                    "clientseq": data["seq"],
                                    "id": session_id,
                                    "parameters": {},
                                }
                            )
                            await ws.close()
                            break
                return ws

            app = web.Application()
            route_path = "/api/genesys/projects/support/agents/demo/endpoint/protocols/voice/telephony/genesys-audiohook"
            app.router.add_get(route_path, ws_handler)
            async with TestServer(app) as server:
                ws_url = str(server.make_url(route_path)).replace("http://", "ws://")
                result = await audiohook_client.run_audiohook_call(
                    ws_url,
                    "secret-key-123",
                    caller_pcmu=b"",
                    listen_seconds=0.0,
                    allow_insecure_ws=True,
                )
                self.assertEqual(observed["binary_bytes"], 0)
                self.assertEqual(observed["types"], ["open", "ping", "close"])
                self.assertEqual(result["media"]["caller_frames_sent"], 0)
                self.assertEqual(result["media"]["caller_bytes_sent"], 0)
                self.assertTrue(result["protocol"]["closed"])

        asyncio.run(loopback_no_audio())

    def test_paused_audio_unblocks_on_disconnect_and_unexpected_close(self):
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def run_case(mode: str):
            observed = {"types": [], "binary_bytes": 0}

            async def ws_handler(request):
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                server_seq = 0
                session_id = request.headers["Audiohook-Session-Id"]
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        observed["binary_bytes"] += len(msg.data)
                        continue
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    data = json.loads(msg.data)
                    kind = data["type"]
                    observed["types"].append(kind)
                    if kind == "open":
                        server_seq += 1
                        await ws.send_json(
                            {
                                "version": "2",
                                "type": "opened",
                                "seq": server_seq,
                                "clientseq": data["seq"],
                                "id": session_id,
                                "parameters": {"startPaused": True, "media": [audiohook_client.MEDIA_OFFER]},
                            }
                        )
                    elif kind == "ping":
                        server_seq += 1
                        await ws.send_json(
                            {
                                "version": "2",
                                "type": "pong",
                                "seq": server_seq,
                                "clientseq": data["seq"],
                                "id": session_id,
                                "parameters": {},
                            }
                        )
                        if mode == "disconnect":
                            await asyncio.sleep(0.05)
                            server_seq += 1
                            await ws.send_json(
                                {
                                    "version": "2",
                                    "type": "disconnect",
                                    "seq": server_seq,
                                    "clientseq": data["seq"],
                                    "id": session_id,
                                    "parameters": {"reason": "completed"},
                                }
                            )
                        elif mode == "drop":
                            await asyncio.sleep(0.05)
                            await ws.close()
                            break
                        elif mode == "resume":
                            await asyncio.sleep(0.05)
                            server_seq += 1
                            await ws.send_json(
                                {
                                    "version": "2",
                                    "type": "resume",
                                    "seq": server_seq,
                                    "clientseq": data["seq"],
                                    "id": session_id,
                                    "parameters": {},
                                }
                            )
                    elif kind == "close":
                        server_seq += 1
                        await ws.send_json(
                            {
                                "version": "2",
                                "type": "closed",
                                "seq": server_seq,
                                "clientseq": data["seq"],
                                "id": session_id,
                                "parameters": {},
                            }
                        )
                        await ws.close()
                        break
                return ws

            app = web.Application()
            route_path = "/api/genesys/projects/support/agents/demo/endpoint/protocols/voice/telephony/genesys-audiohook"
            app.router.add_get(route_path, ws_handler)
            async with TestServer(app) as server:
                ws_url = str(server.make_url(route_path)).replace("http://", "ws://")
                coro = audiohook_client.run_audiohook_call(
                    ws_url,
                    "secret-key-123",
                    caller_pcmu=b"\xff" * 1600,
                    listen_seconds=0.0,
                    pause_timeout=0.1 if mode == "timeout" else 2.0,
                    frame_interval=0.01,
                    allow_insecure_ws=True,
                )
                return await asyncio.wait_for(coro, timeout=3.0), observed

        result, observed = asyncio.run(run_case("disconnect"))
        self.assertEqual(result["protocol"]["server_disconnect_reason"], "completed")
        self.assertTrue(result["protocol"]["closed"])
        self.assertEqual(observed["types"], ["open", "paused", "ping", "close"])
        self.assertEqual(observed["binary_bytes"], 0)

        with self.assertRaisesRegex(RuntimeError, "Timed out waiting for AudioHook resume"):
            asyncio.run(run_case("timeout"))

        with self.assertRaisesRegex(RuntimeError, "closed before expected protocol message"):
            asyncio.run(run_case("drop"))

        resumed_result, resumed_observed = asyncio.run(run_case("resume"))
        self.assertTrue(resumed_result["protocol"]["closed"])
        self.assertEqual(resumed_observed["types"], ["open", "paused", "ping", "resumed", "close"])
        self.assertEqual(resumed_observed["binary_bytes"], 1600)

    def test_early_disconnect_and_fast_acknowledgements(self):
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def scenario(reject_at):
            received = []

            async def handler(request):
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                async for msg in ws:
                    data = msg.json()
                    kind = data["type"]
                    received.append(kind)
                    reply = {"open": "opened", "ping": "pong", "close": "closed"}[kind]
                    params = {"media": [audiohook_client.MEDIA_OFFER]} if kind == "open" else {}
                    if kind == reject_at:
                        reply, params = "disconnect", {"reason": "rejected"}
                    await ws.send_json({
                        "version": "2", "id": data["id"], "type": reply,
                        "seq": len(received), "clientseq": data["seq"], "parameters": params,
                    })
                return ws

            send = aiohttp.ClientWebSocketResponse.send_str

            async def draining_send(ws, data):
                await send(ws, data)
                await asyncio.sleep(0.03)  # Let the reader process the ACK before the write returns.

            app = web.Application()
            app.router.add_get("/", handler)
            async with TestServer(app) as server:
                with patch.object(aiohttp.ClientWebSocketResponse, "send_str", draining_send):
                    result = await audiohook_client.run_audiohook_call(
                        str(server.make_url("/")).replace("http:", "ws:"), "test-key",
                        allow_insecure_ws=True, listen_seconds=0, open_timeout=0.5, ping_timeout=0.5,
                    )
            self.assertEqual(received, ["open", "close"] if reject_at == "open" else ["open", "ping", "close"])
            self.assertTrue(result["protocol"]["closed"])
            self.assertEqual(result["protocol"]["server_disconnect_reason"], "rejected" if reject_at else None)

        for stage in ("open", "ping", None):
            asyncio.run(scenario(stage))

    def test_aliases_skip_trace_discovery(self):
        for alias in ("_default", "_project"):
            token = Mock()
            self.assertIsNone(sample.build_foundry_trace_url(ENDPOINT.replace("support", alias), "demo", token_getter=token))
            token.assert_not_called()

    def test_failed_disconnect_preserves_json_and_trace(self):
        for reason in ("rejected", "unauthorized", "error"):
            result = {"protocol": {"server_disconnect_reason": reason, "closed": True}}
            with (
                patch.dict(sample.os.environ, {"FOUNDRY_API_KEY": "test-key"}),
                patch.object(sample, "run_audiohook_call", return_value=result),
                patch.object(sample, "find_call_record_for_session", return_value={"id": "call"}),
                patch.object(sample, "build_foundry_trace_url", return_value=None),
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(SystemExit) as error,
            ):
                sample.main(["connect", "--project-endpoint", ENDPOINT, "--no-audio"])
            self.assertEqual(error.exception.code, 1)
            self.assertEqual(json.loads(output.getvalue())["call_record"]["id"], "call")

    def test_websocket_redirect_never_reaches_target(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def scenario():
            hits = []

            async def target(request):
                hits.append(request.path)
                return web.Response()

            async def redirect(request):
                raise web.HTTPFound(location=str(destination.make_url("/target")))

            app, other = web.Application(), web.Application()
            app.router.add_get("/", redirect)
            other.router.add_get("/target", target)
            async with TestServer(other) as destination, TestServer(app) as origin:
                with self.assertRaisesRegex(RuntimeError, "Refusing a redirect"):
                    await audiohook_client.run_audiohook_call(
                        str(origin.make_url("/")).replace("http:", "ws:"), "test-key", allow_insecure_ws=True
                    )
            self.assertEqual(hits, [])

        asyncio.run(scenario())

    def test_distinct_asyncio_timeout_error_is_handled_for_python_310(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        class Py310AsyncTimeoutError(Exception):
            pass

        async def scenario():
            async def ws_handler(request):
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                async for _ in ws:
                    await asyncio.sleep(1.0)
                return ws

            app = web.Application()
            route_path = "/api/genesys/projects/support/agents/demo/endpoint/protocols/voice/telephony/genesys-audiohook"
            app.router.add_get(route_path, ws_handler)
            async with TestServer(app) as server:
                ws_url = str(server.make_url(route_path)).replace("http://", "ws://")
                with patch.object(audiohook_client.asyncio, "TimeoutError", Py310AsyncTimeoutError):
                    with self.assertRaisesRegex(RuntimeError, "Timed out waiting for a Genesys AudioHook protocol response"):
                        await audiohook_client.run_audiohook_call(
                            ws_url,
                            "secret-key-123",
                            open_timeout=0.05,
                            allow_insecure_ws=True,
                        )

                    real_wait_for = asyncio.wait_for

                    async def fake_wait_for(awaitable, timeout=None):
                        awaitable.close()
                        raise Py310AsyncTimeoutError()

                    with patch.object(audiohook_client.asyncio, "wait_for", side_effect=fake_wait_for):
                        with self.assertRaisesRegex(RuntimeError, "WebSocket connection did not complete"):
                            await audiohook_client.run_audiohook_call(
                                ws_url,
                                "secret-key-123",
                                connect_timeout=0.05,
                                allow_insecure_ws=True,
                            )
                    self.assertIs(asyncio.wait_for, real_wait_for)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
