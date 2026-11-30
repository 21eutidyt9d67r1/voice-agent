"""Offline tests for Agent definitions, SIP bindings, and REST operations."""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location(
    "sip_voice_agent", Path(__file__).resolve().parents[1] / "sip_voice_agent.py"
)
sample = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sample)


def response(body=None, status=200, headers=None):
    return SimpleNamespace(status_code=status, headers=headers or {}, json=lambda: body)


class SampleTests(unittest.TestCase):
    def args(self, *values):
        with patch.dict(sample.os.environ, {}, clear=True):
            return sample.build_parser().parse_args(values)

    def test_responses_definition_matches_native_live_shape(self):
        definition = sample.voice_definition("live-deployment", "marin", "responses-deployment")
        self.assertEqual(definition["kind"], "voice")
        self.assertEqual(definition["sub_protocol"], "live")
        self.assertEqual(definition["model_type"], "self_deployed")
        self.assertEqual(definition["model"], "live-deployment")
        self.assertEqual(definition["audio"], {
            "format": {"type": "audio/pcm", "rate": 24000}, "output": {"voice": "marin"},
        })
        self.assertFalse(definition["store"])
        self.assertEqual(definition["tools"], [{"type": "system", "name": "end_conversation"}])
        self.assertEqual(definition["delegation"], {
            "type": "responses",
            "responses": {"model": "responses-deployment", "instructions": sample.BACKEND_INSTRUCTIONS},
        })
        for key in ("live_config", "greeting", "system_tools", "conversation_engine", "turn_detection"):
            self.assertNotIn(key, definition)
        self.assertIn("Delegate to the backend", definition["instructions"])

    def test_create_voice_transfer_uses_same_system_contract_as_realtime(self):
        path = Path(__file__).resolve().parents[1] / "transfer_targets.example.json"
        result = sample.execute(self.args(
            "create", "--agent-name", "demo", "--live-model", "live", "--responses-model", "responses",
            "--transfer-targets-file", str(path), "--dry-run",
        ), None)
        definition = result["body"]["definition"]
        tool = definition["tools"][1]
        self.assertEqual((tool["type"], tool["name"]), ("system", "transfer"))
        self.assertEqual(tool["targets"][0]["name"], "human_support")
        self.assertEqual(tool["targets"][0]["routing"], {"strategy": "sequential", "ring_timeout_seconds": 20})
        self.assertNotIn("tools", definition["delegation"]["responses"])
        self.assertNotIn("system_tools", definition)
        self.assertNotIn("+14255550100", definition["instructions"])

    def test_targets_replacement_uses_etag_and_replaces_exact_file(self):
        body = {"transfer_targets": [{
            "name": "support", "description": "Human support",
            "destination": {"type": "phone_number", "value": "+14255550100"},
        }]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "targets.json"
            path.write_text(json.dumps(body), encoding="utf-8")
            send = Mock(side_effect=[response({}, headers={"ETag": '"old"'}), response(body, headers={"ETag": '"new"'})])
            result = sample.execute(self.args("targets", "--agent-name", "demo", "--file", str(path), "--yes"), send)
            self.assertEqual(result, {"configuration": body, "etag": '"new"'})
            self.assertEqual(send.call_args.kwargs, {"json": body, "headers": {"If-Match": '"old"'}})

    def test_targets_preview_is_offline_and_live_replace_requires_yes_and_etag(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "targets.json"
            path.write_text('{"transfer_targets": []}', encoding="utf-8")
            args = self.args("targets", "--agent-name", "demo", "--file", str(path), "--dry-run")
            send = Mock(side_effect=AssertionError("offline"))
            self.assertEqual(sample.execute(args, send)["then"]["body"], {"transfer_targets": []})
            send.assert_not_called()
            args.dry_run = False
            with self.assertRaises(ValueError):
                sample.execute(args, send)
            send.assert_not_called()
            args.yes = True
            for etag in (None, " ", "*"):
                with self.subTest(etag=etag):
                    send = Mock(return_value=response({}, headers={"ETag": etag}))
                    with self.assertRaises(RuntimeError):
                        sample.execute(args, send)
                    self.assertEqual(send.call_count, 1)

    def test_invalid_targets_never_send_http(self):
        for body in (
            {}, {"transfer_targets": None}, {"transfer_targets": [{}]},
            {"transfer_targets": [{"name": "support", "description": "Human", "destination": {"type": "sip", "value": "sip:user@example.test"}}]},
        ):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "targets.json"
                path.write_text(json.dumps(body), encoding="utf-8")
                send = Mock()
                with self.assertRaises(ValueError):
                    sample.execute(self.args("targets", "--agent-name", "demo", "--file", str(path), "--yes"), send)
                send.assert_not_called()

    def test_localized_digits_are_rejected_before_agent_or_target_requests(self):
        for number in ("+1４２５５５５０１００", "+1٤٢٥٥٥٥٠١٠٠"):
            with self.subTest(number=number), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "targets.json"
                path.write_text(json.dumps({"transfer_targets": [{
                    "name": "support", "description": "Human support",
                    "destination": {"type": "phone_number", "value": number},
                }]}), encoding="utf-8")
                for values in (
                    ("targets", "--agent-name", "demo", "--file", str(path), "--yes"),
                    ("create", "--agent-name", "demo", "--live-model", "live", "--responses-model", "backend",
                     "--transfer-targets-file", str(path)),
                ):
                    for preview in ([], ["--dry-run"]):
                        send = Mock()
                        with self.assertRaises(ValueError):
                            sample.execute(self.args(*values, *preview), send)
                        send.assert_not_called()

    def test_call_controls_use_service_call_id_and_only_target_name(self):
        for command, extra, kwargs in (("transfer", ["--target", "support"], {"json": {"target": "support"}}), ("end", [], {})):
            with self.subTest(command=command):
                args = self.args(command, "--agent-name", "a/b", "--call-id", "c?x=1", *extra)
                send = Mock(return_value=response({"status": "managing"}))
                sample.execute(args, send)
                send.assert_called_once_with("POST", f"/agents/a%2Fb/telephony/calls/c%3Fx%3D1:{command}", **kwargs)
                args.dry_run = True
                send.reset_mock()
                self.assertEqual(sample.execute(args, send)["method"], "POST")
                send.assert_not_called()

    def test_mutating_control_timeout_is_not_retried(self):
        send = Mock(side_effect=TimeoutError("Outcome unknown"))
        with self.assertRaises(TimeoutError):
            sample.execute(self.args("transfer", "--agent-name", "demo", "--call-id", "call", "--target", "support"), send)
        send.assert_called_once()

    def test_responses_deployment_uses_environment_or_explicit_cli_override(self):
        environment = {"GPT_LIVE_MODEL_DEPLOYMENT": "live", "RESPONSES_MODEL_DEPLOYMENT": "env-responses"}
        for options, expected in (([], "env-responses"), (["--responses-model", "cli-responses"], "cli-responses")):
            with self.subTest(options=options), patch.dict(sample.os.environ, environment, clear=True):
                args = sample.build_parser().parse_args(["create", "--agent-name", "demo", "--dry-run", *options])
                definition = sample.execute(args, None)["body"]["definition"]
                self.assertEqual(definition["delegation"]["responses"]["model"], expected)
                self.assertEqual(definition["delegation"]["type"], "responses")

    def test_missing_deployments_or_voice_fail_before_http(self):
        for values in (
            ("", "marin", "responses"), ("live", "", "responses"),
            ("live", "marin", None), ("live", "marin", ""), ("live", "marin", " "),
        ):
            with self.subTest(values=values):
                args = self.args("create", "--agent-name", "demo")
                args.live_model, args.voice, args.responses_model = values
                send = Mock(side_effect=AssertionError("No HTTP before configuration is valid"))
                with self.assertRaises(ValueError):
                    sample.execute(args, send)
                send.assert_not_called()

    def test_create_rejects_managed_backend_options(self):
        for option in ("--backend-agent", "--backend-version"):
            with self.subTest(option=option), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.args("create", "--agent-name", "demo", option, "unused")
            self.assertEqual(error.exception.code, 2)

    def test_create_dry_run_never_calls_http(self):
        send = Mock(side_effect=AssertionError("HTTP must not be called"))
        result = sample.execute(self.args(
            "create", "--agent-name", "demo", "--live-model", "live",
            "--responses-model", "responses", "--dry-run",
        ), send)
        self.assertEqual(result["path"], "/agents")
        self.assertEqual(result["body"]["name"], "demo")
        send.assert_not_called()

    def test_main_dry_run_does_not_resolve_project_or_import_azure(self):
        argv = [
            "sip_voice_agent.py", "create", "--agent-name", "demo",
            "--live-model", "live", "--responses-model", "responses", "--dry-run",
        ]
        with patch.object(sample.sys, "argv", argv), patch.object(
            sample, "project_endpoint", side_effect=AssertionError("No remote setup"),
        ), contextlib.redirect_stdout(io.StringIO()) as output:
            sample.main()
        self.assertEqual(json.loads(output.getvalue())["method"], "POST")

    def test_create_posts_only_voice_agent_with_direct_model_delegation(self):
        send = Mock(return_value=response({"name": "demo"}))
        sample.execute(self.args(
            "create", "--agent-name", "demo", "--live-model", "live",
            "--responses-model", "responses-deployment",
        ), send)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args, ("POST", "/agents"))
        self.assertEqual(send.call_args.kwargs["json"]["name"], "demo")
        self.assertEqual(send.call_args.kwargs["json"]["definition"]["delegation"], {
            "type": "responses",
            "responses": {"model": "responses-deployment", "instructions": sample.BACKEND_INSTRUCTIONS},
        })

    def test_binding_body_has_only_public_inbound_fields(self):
        self.assertEqual(sample.binding_body(" inbound ", []), {
            "provider": "sip", "connection_name": "inbound",
        })
        self.assertEqual(sample.binding_body("inbound", ["+14255550100"]), {
            "provider": "sip", "connection_name": "inbound",
            "allowed_calling_numbers": ["+14255550100"],
        })
        with self.assertRaises(ValueError):
            sample.binding_body(" ", [])

    def test_bind_dry_run_and_server_owned_id_uri(self):
        uri = "sip:agent_opaque_westus2@gateway.example:5061;transport=tls"
        body = {"id": "sip:opaque", "provider": "sip", "incoming_call_url": uri}
        send = Mock(return_value=response(body, status=201, headers={"ETag": '"v1"'}))
        args = self.args("bind", "--agent-name", "demo", "--connection", "inbound", "--dry-run")
        self.assertEqual(sample.execute(args, send)["body"]["provider"], "sip")
        send.assert_not_called()
        args.dry_run = False
        self.assertEqual(sample.execute(args, send), {"binding": body, "etag": '"v1"'})
        send.assert_called_once_with(
            "POST", "/agents/demo/telephony/bindings",
            json={"provider": "sip", "connection_name": "inbound"},
        )

    def test_failed_binding_is_not_retried_or_rolled_back(self):
        send = Mock(side_effect=TimeoutError("Outcome unknown"))
        with self.assertRaises(TimeoutError):
            sample.execute(self.args("bind", "--agent-name", "demo", "--connection", "inbound"), send)
        self.assertEqual(send.call_count, 1)

    def test_unbind_gets_etag_and_deletes_only_one_binding(self):
        send = Mock(side_effect=[response({"provider": "sip"}, headers={"ETag": '"current"'}), response(status=204)])
        result = sample.execute(self.args(
            "unbind", "--agent-name", "demo", "--binding-id", "sip:abc", "--yes",
        ), send)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0].args, ("GET", "/agents/demo/telephony/bindings/sip%3Aabc"))
        self.assertEqual(send.call_args_list[1].args, ("DELETE", "/agents/demo/telephony/bindings/sip%3Aabc"))
        self.assertEqual(send.call_args_list[1].kwargs, {"headers": {"If-Match": '"current"'}})
        self.assertEqual(result["agent_retained"], "demo")

    def test_unbind_requires_confirmation_valid_etag_and_sip_provider(self):
        args = self.args("unbind", "--agent-name", "demo", "--binding-id", "sip:abc")
        send = Mock()
        with self.assertRaises(ValueError):
            sample.execute(args, send)
        send.assert_not_called()
        args.yes = True
        for provider, etag in (("sip", None), ("sip", " "), ("sip", "*"), ("twilio", '"v1"')):
            with self.subTest(provider=provider, etag=etag):
                send = Mock(return_value=response({"provider": provider}, headers={"ETag": etag}))
                with self.assertRaises((ValueError, RuntimeError)):
                    sample.execute(args, send)
                self.assertEqual(send.call_count, 1)

    def test_unbind_concurrent_update_is_not_retried(self):
        send = Mock(side_effect=[
            response({"provider": "sip"}, headers={"ETag": '"v1"'}), RuntimeError("HTTP 412"),
        ])
        with self.assertRaisesRegex(RuntimeError, "412"):
            sample.execute(self.args("unbind", "--agent-name", "demo", "--binding-id", "id", "--yes"), send)
        self.assertEqual(send.call_count, 2)

    def test_show_and_calls_use_scoped_routes_and_preserve_pages(self):
        page = {"data": [{"id": "id"}], "has_more": True, "last_id": "id"}
        send = Mock(return_value=response(page))
        self.assertEqual(sample.execute(self.args("show", "--agent-name", "demo"), send), page)
        send.assert_called_once_with("GET", "/agents/demo/telephony/bindings", params={"provider": "sip"})
        send.reset_mock()
        self.assertEqual(sample.execute(self.args("calls", "--agent-name", "demo"), send), page)
        send.assert_called_once_with("GET", "/agents/demo/telephony/calls", params={"provider": "sip", "limit": 20})
        send.reset_mock()
        sample.execute(self.args("calls", "--agent-name", "a/b", "--call-id", "c?x=1"), send)
        send.assert_called_once_with("GET", "/agents/a%2Fb/telephony/calls/c%3Fx%3D1")

    def test_http_refreshes_token_keeps_feature_header_and_does_not_redirect(self):
        session = Mock()
        session.request.return_value = response(status=204)
        credential = Mock()
        credential.get_token.side_effect = [SimpleNamespace(token="one"), SimpleNamespace(token="two")]
        endpoint = "https://resource.services.ai.azure.com/api/projects/demo"
        for _ in range(2):
            sample.request(session, credential, endpoint, "DELETE", "/agents/demo/telephony/bindings/id",
                           headers={"If-Match": '"v1"'})
        first, second = session.request.call_args_list
        self.assertEqual(first.kwargs["headers"]["Authorization"], "Bearer one")
        self.assertEqual(second.kwargs["headers"]["Authorization"], "Bearer two")
        self.assertEqual(second.kwargs["headers"]["If-Match"], '"v1"')
        self.assertEqual(second.kwargs["headers"]["Foundry-Features"], "VoiceAgents=V1Preview")
        self.assertFalse(second.kwargs["allow_redirects"])
        self.assertEqual(second.kwargs["params"], {"api-version": "v1"})
        credential.get_token.assert_called_with("https://ai.azure.com/.default")

    def test_http_failures_are_not_retried_or_printed_verbatim(self):
        for status in (302, 400, 401, 403, 409, 412, 500):
            with self.subTest(status=status):
                session = Mock()
                session.request.return_value = response(status=status, headers={"x-ms-request-id": "req-1"})
                session.request.return_value.text = "secret-response"
                credential = Mock()
                credential.get_token.return_value = SimpleNamespace(token="secret-token")
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}") as error:
                    sample.request(session, credential,
                                   "https://resource.services.ai.azure.com/api/projects/demo",
                                   "POST", "/agents", json={})
                self.assertNotIn("secret", str(error.exception))
                self.assertIn("req-1", str(error.exception))
                session.request.assert_called_once()

    def test_endpoint_rejects_nonproject_credential_or_query_urls(self):
        valid = "https://resource.services.ai.azure.com/api/projects/demo"
        self.assertEqual(sample.project_endpoint(valid + "/"), valid)
        for invalid in (
            "http://example.com/api/projects/demo", "https://user:pass@example.com/api/projects/demo",
            valid + "?token=abc", valid + "#part", valid + "/agents", "https://example.com", "",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                sample.project_endpoint(invalid)

    def test_endpoint_accepts_documented_foundry_hosts(self):
        for authority in (
            "resource.services.ai.azure.com", "resource-1.services.ai.azure.com:443",
            "RESOURCE.SERVICES.AI.AZURE.COM",
        ):
            endpoint = f"https://{authority}/api/projects/demo"
            with self.subTest(endpoint=endpoint):
                self.assertEqual(sample.project_endpoint(endpoint + "/"), endpoint)

    def test_empty_query_or_fragment_delimiters_fail_before_token_or_http(self):
        valid = "https://resource.services.ai.azure.com/api/projects/demo"
        for suffix in ("?", "#", "?#", "/?", "/#", "?/", "#/"):
            with self.subTest(suffix=suffix):
                session = Mock()
                credential = Mock()
                with self.assertRaises(ValueError):
                    sample.project_endpoint(valid + suffix)
                with self.assertRaises(ValueError):
                    sample.request(session, credential, valid + suffix, "GET", "/agents/demo")
                credential.get_token.assert_not_called()
                session.request.assert_not_called()

    def test_untrusted_endpoint_is_rejected_before_token_or_request(self):
        for authority in (
            "example.com", "localhost", "127.0.0.1", "[::1]",
            "services.ai.azure.com", "evilservices.ai.azure.com",
            "resource.services.ai.azure.com.example.com",
            "resource.services.ai.azure.com@evil.example",
            r"evil.example\.services.ai.azure.com",
            "evil.example%2f.services.ai.azure.com",
            "resource.services.ai.azure.com:8443",
            "resource.services.ai.azure.com:not-a-port",
        ):
            with self.subTest(authority=authority):
                credential = Mock()
                session = Mock()
                endpoint = f"https://{authority}/api/projects/demo"
                with self.assertRaises(ValueError):
                    sample.project_endpoint(endpoint)
                with self.assertRaises(ValueError):
                    sample.request(session, credential, endpoint, "GET", "/agents/demo")
                credential.get_token.assert_not_called()
                session.request.assert_not_called()

    def test_main_rejects_untrusted_cli_or_environment_before_authentication(self):
        endpoint = "https://example.com/api/projects/demo"
        for source in ("cli", "environment"):
            with self.subTest(source=source):
                credential_factory = Mock(side_effect=AssertionError("Must not authenticate"))
                session_factory = Mock(side_effect=AssertionError("Must not open a session"))
                modules = {
                    "dotenv": SimpleNamespace(load_dotenv=Mock()),
                    "requests": SimpleNamespace(Session=session_factory),
                    "azure.identity": SimpleNamespace(DefaultAzureCredential=credential_factory),
                }
                argv = ["sip_voice_agent.py"]
                environment = {}
                if source == "cli":
                    argv += ["--project-endpoint", endpoint]
                else:
                    environment["PROJECT_ENDPOINT"] = endpoint
                argv += ["show", "--agent-name", "demo"]
                with patch.dict(sample.os.environ, environment, clear=True), patch.dict(
                    sample.sys.modules, modules,
                ), patch.object(sample.sys, "argv", argv), self.assertRaises(ValueError):
                    sample.main()
                credential_factory.assert_not_called()
                session_factory.assert_not_called()


class ConnectionTests(unittest.TestCase):
    resource_id = (
        "/subscriptions/00000000-1111-2222-3333-444444444444/resourceGroups/sample-rg"
        "/providers/Microsoft.CognitiveServices/accounts/sample-resource/projects/demo"
    )
    path = resource_id + "/connections/inbound"

    def setUp(self):
        environment = patch.dict(sample.os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.session = Mock()
        self.credential = Mock()
        self.credential.get_token.return_value = SimpleNamespace(token="secret-arm-token")

    def args(self, *values):
        return sample.build_parser().parse_args([
            "connection", "--project-resource-id", self.resource_id, "--connection", "inbound", *values,
        ])

    def existing(self, auth_type="digest", **properties):
        return response({"properties": {
            "category": "SipInbound", "authType": "CustomKeys",
            "metadata": {"sip_auth_type": auth_type},
            "credentials": {"keys": {"password": "secret-server-value"}}, **properties,
        }})

    def run_command(self, args):
        return sample.execute(args, lambda method, path, **kw: sample.arm_request(
            self.session, self.credential, method, path, **kw,
        ))

    def test_existing_connection_is_reused_without_credentials_or_put(self):
        for mode in ("digest", "ip_acl"):
            with self.subTest(mode=mode):
                send = Mock(return_value=self.existing(mode))
                result = sample.execute(self.args(), send)
                self.assertEqual(result, {"connection_name": "inbound", "resource_id": self.path,
                                          "status": "existing", "auth_type": mode})
                send.assert_called_once_with("GET", self.path, allow_not_found=True)
                self.assertNotIn("secret", json.dumps(result))

    def test_wrong_category_auth_type_or_mode_is_not_overwritten(self):
        for properties in (
            {"category": "SipOutbound"}, {"category": "Twilio"}, {"authType": "ApiKey"},
            {"metadata": {"sip_auth_type": "unsupported"}},
            {"metadata": {"sip_auth_type": "ip_acl"}},
        ):
            with self.subTest(properties=properties):
                send = Mock(return_value=self.existing(**properties))
                with self.assertRaises(ValueError):
                    sample.execute(self.args("--auth-type", "digest"), send)
                send.assert_called_once_with("GET", self.path, allow_not_found=True)

    def test_missing_digest_connection_is_created_then_read_back(self):
        self.session.request.side_effect = [response(status=404), response(status=200), self.existing()]
        with patch.dict(sample.os.environ, {"SIP_USERNAME": "caller", "SIP_PASSWORD": " secret-password "}):
            result = self.run_command(self.args())
        self.assertEqual(result["status"], "created")
        calls = self.session.request.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["GET", "PUT", "GET"])
        self.assertEqual(calls[1].kwargs["json"], {"properties": {
            "category": "SipInbound", "target": "sip", "authType": "CustomKeys",
            "metadata": {"sip_auth_type": "digest"},
            "credentials": {"keys": {"username": "caller", "password": " secret-password "}},
        }})
        for call in calls:
            self.assertEqual(call.args[1], "https://management.azure.com" + self.path)
            self.assertEqual(call.kwargs["params"], {"api-version": "2025-06-01"})
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer secret-arm-token")
            self.assertNotIn("Foundry-Features", call.kwargs["headers"])
        self.assertEqual(self.credential.get_token.call_count, 3)
        self.credential.get_token.assert_called_with("https://management.azure.com/.default")
        self.assertNotIn("secret", json.dumps(result))

    def test_missing_ip_acl_connection_uses_explicit_source_addresses(self):
        send = Mock(side_effect=[response(status=404), response(status=201), self.existing("ip_acl")])
        with patch.dict(sample.os.environ, {"SIP_SOURCE_CIDRS": "203.0.113.10/32,2001:db8::1/128"}):
            result = sample.execute(self.args("--auth-type", "ip_acl"), send)
        self.assertEqual(result["status"], "created")
        properties = send.call_args_list[1].kwargs["json"]["properties"]
        self.assertEqual(properties["metadata"], {"sip_auth_type": "ip_acl"})
        self.assertEqual(properties["credentials"]["keys"], {"source_cidrs": "203.0.113.10/32,2001:db8::1/128"})

    def test_missing_or_invalid_credentials_never_issue_put(self):
        cases = [
            ("digest", {}), ("digest", {"SIP_USERNAME": "caller"}),
            ("digest", {"SIP_USERNAME": "caller", "SIP_PASSWORD": " "}),
            ("ip_acl", {}), ("ip_acl", {"SIP_SOURCE_CIDRS": ""}),
            ("ip_acl", {"SIP_SOURCE_CIDRS": "203.0.113.10/32,"}),
            ("ip_acl", {"SIP_SOURCE_CIDRS": "invalid-private-value"}),
        ]
        for mode, environment in cases:
            with self.subTest(mode=mode, keys=list(environment)), patch.dict(sample.os.environ, environment, clear=True):
                send = Mock(return_value=response(status=404))
                with self.assertRaises(ValueError) as error:
                    sample.execute(self.args("--auth-type", mode), send)
                send.assert_called_once_with("GET", self.path, allow_not_found=True)
                self.assertNotIn("invalid-private-value", str(error.exception))

    def test_http_errors_are_not_missing_connections_and_do_not_leak_response(self):
        for status in (301, 302, 400, 401, 403, 409, 429, 500):
            with self.subTest(status=status):
                self.session.request.reset_mock()
                error = response(status=status, headers={"x-ms-request-id": "req-1"})
                error.text = "secret-response"
                self.session.request.return_value = error
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}") as raised:
                    self.run_command(self.args())
                self.session.request.assert_called_once()
                self.assertNotIn("secret", str(raised.exception))

    def test_put_conflict_is_not_retried_or_rolled_back(self):
        for status in (400, 403, 409, 412, 500):
            with self.subTest(status=status), patch.dict(sample.os.environ, {"SIP_USERNAME": "caller", "SIP_PASSWORD": "secret"}):
                self.session.request.reset_mock()
                self.session.request.side_effect = [response(status=404), response(status=status)]
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    self.run_command(self.args())
                self.assertEqual([c.args[0] for c in self.session.request.call_args_list], ["GET", "PUT"])

    def test_put_timeout_is_not_retried_or_rolled_back(self):
        send = Mock(side_effect=[response(status=404), TimeoutError("Outcome unknown")])
        with patch.dict(sample.os.environ, {"SIP_USERNAME": "caller", "SIP_PASSWORD": "secret"}), self.assertRaises(TimeoutError):
            sample.execute(self.args(), send)
        self.assertEqual([c.args[0] for c in send.call_args_list], ["GET", "PUT"])

    def test_accepted_creation_is_not_reported_complete(self):
        send = Mock(side_effect=[response(status=404), response(status=202)])
        with patch.dict(sample.os.environ, {"SIP_USERNAME": "caller", "SIP_PASSWORD": "secret"}), self.assertRaisesRegex(RuntimeError, "not confirmed"):
            sample.execute(self.args(), send)
        self.assertEqual(send.call_count, 2)

    def test_readback_failure_does_not_report_success_or_delete(self):
        self.session.request.side_effect = [response(status=404), response(status=200), response(status=404)]
        with patch.dict(sample.os.environ, {"SIP_USERNAME": "caller", "SIP_PASSWORD": "secret"}), self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            self.run_command(self.args())
        self.assertEqual([c.args[0] for c in self.session.request.call_args_list], ["GET", "PUT", "GET"])

    def test_dry_run_never_reads_or_prints_credentials_or_calls_http(self):
        for mode in ("digest", "ip_acl"):
            with self.subTest(mode=mode), patch.dict(sample.os.environ, {
                "SIP_USERNAME": "secret-user", "SIP_PASSWORD": "secret-password", "SIP_SOURCE_CIDRS": "secret-value",
            }):
                send = Mock(side_effect=AssertionError("No HTTP"))
                result = sample.execute(self.args("--auth-type", mode, "--dry-run"), send)
                self.assertEqual(result["method"], "GET")
                self.assertEqual(result["if_missing"]["method"], "PUT")
                self.assertNotIn("secret", json.dumps(result))
                send.assert_not_called()

    def test_resource_id_and_name_reject_url_injection_before_authentication(self):
        for path in (
            "https://evil.example" + self.path, self.path + "?secret=value", self.path + "#fragment",
            self.path + "/listsecrets", self.path.replace("/projects/demo", "/projects/.."),
            self.path.replace("/projects/demo", "/projects/%2e%2e"), self.resource_id + "/connections/../other",
            self.path.replace("00000000-1111-2222-3333-444444444444", "not-a-subscription"),
            self.path.replace("/projects/demo", ""),
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                sample.arm_request(self.session, self.credential, "GET", path)
        self.credential.get_token.assert_not_called()
        self.session.request.assert_not_called()

    def test_invalid_connection_settings_fail_before_credentials_are_created(self):
        factory = Mock(side_effect=AssertionError("Must not authenticate"))
        modules = {"azure.identity": SimpleNamespace(DefaultAzureCredential=factory)}
        for resource_id, name in (("", "inbound"), (self.resource_id, ""), (self.resource_id, "bad/name")):
            argv = ["sip_voice_agent.py", "connection", "--project-resource-id", resource_id, "--connection", name]
            with self.subTest(resource_id=resource_id, name=name), patch.dict(
                sample.sys.modules, modules,
            ), patch.object(sample.sys, "argv", argv), self.assertRaises(ValueError):
                sample.main()
        factory.assert_not_called()

    def test_unknown_auth_type_from_environment_cannot_create_connection(self):
        send = Mock(return_value=response(status=404))
        with patch.dict(sample.os.environ, {"SIP_AUTH_TYPE": "unsupported"}), self.assertRaises(ValueError):
            sample.execute(self.args(), send)
        send.assert_called_once_with("GET", self.path, allow_not_found=True)

    def test_connection_dry_run_works_without_optional_dependencies(self):
        argv = ["sip_voice_agent.py", "connection", "--project-resource-id", self.resource_id,
                "--connection", "inbound", "--dry-run"]
        with patch.dict(sample.sys.modules, {"requests": None, "azure.identity": None, "dotenv": None}), patch.object(
            sample.sys, "argv", argv,
        ), contextlib.redirect_stdout(io.StringIO()) as output:
            sample.main()
        self.assertEqual(json.loads(output.getvalue())["if_missing"]["method"], "PUT")

    def test_main_connection_uses_arm_without_foundry_endpoint(self):
        self.session.__enter__ = Mock(return_value=self.session)
        self.session.__exit__ = Mock(return_value=False)
        self.credential.__enter__ = Mock(return_value=self.credential)
        self.credential.__exit__ = Mock(return_value=False)
        self.session.request.return_value = self.existing()
        modules = {
            "dotenv": SimpleNamespace(load_dotenv=Mock()),
            "requests": SimpleNamespace(Session=Mock(return_value=self.session)),
            "azure.identity": SimpleNamespace(DefaultAzureCredential=Mock(return_value=self.credential)),
        }
        argv = ["sip_voice_agent.py", "connection"]
        environment = {"PROJECT_RESOURCE_ID": self.resource_id, "SIP_CONNECTION_NAME": "inbound"}
        with patch.dict(sample.os.environ, environment), patch.dict(sample.sys.modules, modules), patch.object(
            sample.sys, "argv", argv,
        ), contextlib.redirect_stdout(io.StringIO()) as output:
            sample.main()
        self.assertEqual(json.loads(output.getvalue())["status"], "existing")
        self.credential.get_token.assert_called_once_with(sample.ARM_TOKEN_SCOPE)
        self.session.__exit__.assert_called_once()
        self.credential.__exit__.assert_called_once()

    def test_main_preserves_literal_dotenv_password_through_arm_creation(self):
        from dotenv import load_dotenv

        self.session.__enter__ = Mock(return_value=self.session)
        self.session.__exit__ = Mock(return_value=False)
        self.credential.__enter__ = Mock(return_value=self.credential)
        self.credential.__exit__ = Mock(return_value=False)
        password = " before-${SIP_TEST_SET}-${SIP_TEST_UNSET}-after "
        for quote in ("'", '"'):
            with self.subTest(quote=quote):
                self.session.request.reset_mock()
                self.session.request.side_effect = [response(status=404), response(status=200), self.existing()]
                config = io.StringIO(f"SIP_USERNAME=caller\nSIP_PASSWORD={quote}{password}{quote}\n")
                loader = Mock(side_effect=lambda config=config, **kwargs: load_dotenv(stream=config, **kwargs))
                modules = {
                    "dotenv": SimpleNamespace(load_dotenv=loader),
                    "requests": SimpleNamespace(Session=Mock(return_value=self.session)),
                    "azure.identity": SimpleNamespace(DefaultAzureCredential=Mock(return_value=self.credential)),
                }
                environment = {"PROJECT_RESOURCE_ID": self.resource_id, "SIP_CONNECTION_NAME": "inbound",
                               "SIP_TEST_SET": "must-not-expand"}
                with patch.dict(sample.os.environ, environment, clear=True), patch.dict(
                    sample.sys.modules, modules,
                ), patch.object(sample.sys, "argv", ["sip_voice_agent.py", "connection"]), contextlib.redirect_stdout(
                    io.StringIO(),
                ) as output:
                    sample.main()
                calls = self.session.request.call_args_list
                self.assertEqual([call.args[0] for call in calls], ["GET", "PUT", "GET"])
                self.assertEqual(calls[1].kwargs["json"]["properties"]["credentials"]["keys"]["password"], password)
                loader.assert_called_once_with(interpolate=False)
                self.assertEqual(json.loads(output.getvalue())["status"], "created")
                self.assertNotIn(password, output.getvalue())
                self.assertNotIn("must-not-expand", output.getvalue())


class OutboundTests(unittest.TestCase):
    resource_id = ConnectionTests.resource_id
    path = resource_id + "/connections/outbound"

    def setUp(self):
        environment = patch.dict(sample.os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def args(self, *values):
        return sample.build_parser().parse_args(values)

    def outbound_conn_args(self, *values):
        return self.args(
            "connection", "--direction", "outbound",
            "--project-resource-id", self.resource_id, "--connection", "outbound", *values,
        )

    def existing_outbound(self, target="sbc.example.com:5061", auth_type="ip_acl", enabled_codecs="pcmu,pcma", **properties):
        metadata = {"sip_auth_type": auth_type}
        if enabled_codecs is not None:
            metadata["enabled_codecs"] = enabled_codecs
        return response({"properties": {
            "category": "SipOutbound", "target": target, "authType": "CustomKeys",
            "metadata": metadata,
            "credentials": {"keys": {"source_cidrs": "secret-cidr-value"}}, **properties,
        }})

    def test_create_with_greeting_sets_template_greeting_and_opening_instructions(self):
        result = sample.execute(self.args(
            "create", "--agent-name", "demo", "--live-model", "live", "--responses-model", "responses",
            "--greeting", "Hello from Contoso.", "--dry-run",
        ), None)
        definition = result["body"]["definition"]
        self.assertEqual(definition["greeting"], {"type": "template", "text": "Hello from Contoso."})
        self.assertNotIn("Wait for the caller to speak first.", definition["instructions"])
        self.assertIn(sample.OUTBOUND_INSTRUCTIONS_OPENING, definition["instructions"])
        with self.assertRaises(ValueError):
            sample.voice_definition("live", "marin", "responses", greeting="   ")
        no_tools = sample.execute(self.args(
            "create", "--agent-name", "demo", "--live-model", "live", "--responses-model", "responses",
            "--greeting", "Hi", "--no-system-tools", "--dry-run",
        ), None)["body"]["definition"]
        self.assertNotIn("tools", no_tools)
        self.assertEqual(no_tools["greeting"], {"type": "template", "text": "Hi"})
        self.assertIn(sample.OUTBOUND_INSTRUCTIONS_OPENING, no_tools["instructions"])
        self.assertNotIn("end_conversation", no_tools["instructions"])
        self.assertNotIn("end_conversation", no_tools["delegation"]["responses"]["instructions"])
        self.assertEqual(no_tools["delegation"]["responses"]["instructions"], sample.BACKEND_INSTRUCTIONS_NO_SYSTEM_TOOLS)
        with self.assertRaises(ValueError):
            sample.voice_definition("live", "marin", "responses", transfer_targets=[{"name": "a"}], include_system_tools=False)

    def test_existing_outbound_connection_is_reused_and_ignores_inbound_digest_env(self):
        send = Mock(return_value=self.existing_outbound())
        with patch.dict(sample.os.environ, {
            "SIP_AUTH_TYPE": "digest", "SIP_CONNECTION_NAME": "inbound",
            "SIP_OUTBOUND_TARGET": "", "SIP_OUTBOUND_CODECS": "",
        }):
            result = sample.execute(self.outbound_conn_args(), send)
        self.assertEqual(result, {
            "connection_name": "outbound", "resource_id": self.path, "category": "SipOutbound",
            "target": "sbc.example.com:5061", "enabled_codecs": "pcmu,pcma",
            "status": "existing", "auth_type": "ip_acl",
        })
        send.assert_called_once_with("GET", self.path, allow_not_found=True)
        self.assertNotIn("secret", json.dumps(result))

    def test_missing_outbound_connection_is_created_with_ip_acl_and_optional_codecs(self):
        send = Mock(side_effect=[
            response(status=404), response(status=201), self.existing_outbound(enabled_codecs="g722,pcmu,opus"),
        ])
        result = sample.execute(self.outbound_conn_args(
            "--target", "sbc.example.com:5061", "--codecs", "G722, pcmu, OPUS",
        ), send)
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["category"], "SipOutbound")
        self.assertEqual(result["enabled_codecs"], "g722,pcmu,opus")
        self.assertEqual(send.call_args_list[1].kwargs["json"], {"properties": {
            "category": "SipOutbound", "target": "sbc.example.com:5061", "authType": "CustomKeys",
            "metadata": {"sip_auth_type": "ip_acl", "enabled_codecs": "g722,pcmu,opus"},
            "credentials": {"keys": {"source_cidrs": ""}},
        }})

    def test_outbound_connection_rejects_digest_and_wrong_existing_properties(self):
        send = Mock(side_effect=AssertionError("No HTTP before outbound auth validation"))
        for extra in (["--auth-type", "digest"], ["--auth-type", "digest", "--dry-run"]):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                sample.execute(self.outbound_conn_args("--target", "sbc.example.com:5061", *extra), send)
        for properties in (
            {"category": "SipInbound"}, {"authType": "ApiKey"},
            {"metadata": {"sip_auth_type": "digest"}}, {"target": "other.example.com:5061"},
        ):
            with self.subTest(properties=properties):
                mock_send = Mock(return_value=self.existing_outbound(**properties))
                with self.assertRaises(ValueError):
                    sample.execute(self.outbound_conn_args("--target", "sbc.example.com:5061"), mock_send)
                mock_send.assert_called_once_with("GET", self.path, allow_not_found=True)
        for existing_codecs, requested in ((None, "pcmu,pcma"), ("g722,pcmu", "pcmu,pcma"), ("pcmu,pcma", "pcma,pcmu")):
            with self.subTest(existing_codecs=existing_codecs, requested=requested):
                mock_send = Mock(return_value=self.existing_outbound(enabled_codecs=existing_codecs))
                with self.assertRaises(ValueError):
                    sample.execute(self.outbound_conn_args("--codecs", requested), mock_send)
                mock_send.assert_called_once_with("GET", self.path, allow_not_found=True)
        matching_send = Mock(return_value=self.existing_outbound(enabled_codecs="PCMU, pcma"))
        reused = sample.execute(self.outbound_conn_args("--codecs", "pcmu,pcma"), matching_send)
        self.assertEqual(reused["status"], "existing")
        self.assertEqual(reused["enabled_codecs"], "pcmu,pcma")
        matching_send.assert_called_once_with("GET", self.path, allow_not_found=True)
        fallback_send = Mock(return_value=self.existing_outbound(enabled_codecs=None))
        fallback_reused = sample.execute(self.outbound_conn_args(), fallback_send)
        self.assertEqual(fallback_reused["enabled_codecs"], "g722,pcmu,pcma")
        fallback_send.assert_called_once_with("GET", self.path, allow_not_found=True)

    def test_inbound_connection_rejects_outbound_only_flags(self):
        send = Mock(side_effect=AssertionError("No HTTP"))
        for flag, value in (("--target", "sbc.example.com:5061"), ("--codecs", "g722")):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                sample.execute(self.args(
                    "connection", "--project-resource-id", self.resource_id,
                    "--connection", "inbound", flag, value,
                ), send)

    def test_outbound_target_codecs_and_cidrs_validation(self):
        for valid in ("sbc.example.com", "sbc.example.com:5061", "sbc.example.com."):
            self.assertEqual(sample.sip_outbound_target(valid), valid)
        for invalid in (
            "", " ", "sips:sbc.example.com:5061", "sip:sbc.example.com", "https://sbc.example.com",
            "192.0.2.1", "192.0.2.1:5061", "127.1", "[2001:db8::1]:5061", "2001:db8::1",
            "sbc.example.com:0", "sbc.example.com:65536", "sbc.example.com:05061",
            "sbc.example.com/path", "user@sbc.example.com", "sbc.example.com;transport=tls",
            "sbc .example.com", "-bad.example.com", "sbc..example.com",
        ):
            with self.subTest(target=invalid), self.assertRaises(ValueError):
                sample.sip_outbound_target(invalid)
        for bad_codecs in ("", " ", "g722,", "g722,g722", "unknown"):
            with self.subTest(codecs=bad_codecs), self.assertRaises(ValueError):
                sample.sip_outbound_codecs(bad_codecs)
        for bad_cidrs in (" ", "203.0.113.10/32,", "fe80::1%1/64", "::ffff:127.0.0.1/128", "secret-bad-cidr"):
            with self.subTest(cidrs=bad_cidrs), patch.dict(
                sample.os.environ, {"SIP_OUTBOUND_SOURCE_CIDRS": bad_cidrs},
            ):
                send = Mock(return_value=response(status=404))
                with self.assertRaises(ValueError) as raised:
                    sample.execute(self.outbound_conn_args("--target", "sbc.example.com:5061"), send)
                send.assert_called_once_with("GET", self.path, allow_not_found=True)
                self.assertNotIn("secret-bad-cidr", str(raised.exception))

    def test_outbound_connection_dry_run_is_offline_and_never_leaks_cidrs(self):
        argv = ["sip_voice_agent.py", "connection", "--direction", "outbound",
                "--project-resource-id", self.resource_id, "--connection", "outbound", "--dry-run"]
        with patch.dict(sample.os.environ, {"SIP_OUTBOUND_SOURCE_CIDRS": "secret-cidr"}), patch.dict(
            sample.sys.modules, {"requests": None, "azure.identity": None, "dotenv": None},
        ), patch.object(sample.sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()) as output:
            sample.main()
        preview = json.loads(output.getvalue())
        self.assertEqual(preview["if_missing"]["body"]["properties"]["category"], "SipOutbound")
        self.assertEqual(preview["if_missing"]["body"]["properties"]["metadata"]["enabled_codecs"], "pcmu,pcma")
        self.assertNotIn("secret-cidr", output.getvalue())

    def test_call_places_outbound_job_with_idempotency_key_and_no_retries(self):
        job = {"id": "job-1", "status": "queued"}
        send = Mock(return_value=response(job, status=202, headers={
            "ETag": 'W/"0"', "Location": "https://example/jobs/job-1", "Retry-After": "2",
        }))
        args = self.args(
            "call", "--agent-name", "a/b", "--connection", "sip-out",
            "--from", "+14255550100", "--to", "+14255550123",
            "--purpose", "reminder", "--structured-inputs", '{"customer_name":"Alex"}',
            "--idempotency-key", "key-123",
        )
        with contextlib.redirect_stderr(io.StringIO()) as err:
            result = sample.execute(args, send)
        self.assertEqual(result, {
            "call_job": job, "etag": 'W/"0"', "location": "https://example/jobs/job-1",
            "retry_after": "2", "idempotency_key": "key-123",
        })
        self.assertIn("key-123", err.getvalue())
        send.assert_called_once_with(
            "POST", "/agents/a%2Fb/telephony/call_jobs",
            json={
                "connection_name": "sip-out",
                "source": {"type": "phone_number", "value": "+14255550100"},
                "destination": {"type": "phone_number", "value": "+14255550123"},
                "purpose": "reminder",
                "structured_inputs": {"customer_name": "Alex"},
            },
            headers={"Idempotency-Key": "key-123"},
        )
        timeout_send = Mock(side_effect=TimeoutError("Outcome unknown"))
        generated_args = self.args(
            "call", "--agent-name", "a/b", "--connection", "sip-out",
            "--from", "+14255550100", "--to", "+14255550123",
        )
        with contextlib.redirect_stderr(io.StringIO()) as timeout_err, self.assertRaises(TimeoutError):
            sample.execute(generated_args, timeout_send)
        timeout_send.assert_called_once()
        sent_key = timeout_send.call_args.kwargs["headers"]["Idempotency-Key"]
        self.assertIn(sent_key, timeout_err.getvalue())

    def test_call_dry_run_uses_env_defaults_without_network_or_optional_deps(self):
        argv = ["sip_voice_agent.py", "call", "--agent-name", "demo", "--to", "+14255550123", "--dry-run"]
        env = {"SIP_OUTBOUND_CONNECTION_NAME": "sip-out", "SIP_OUTBOUND_SOURCE_NUMBER": "+14255550100"}
        with patch.dict(sample.os.environ, env, clear=True), patch.dict(
            sample.sys.modules, {"requests": None, "azure.identity": None, "dotenv": None},
        ), patch.object(sample.sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()) as output:
            sample.main()
        preview = json.loads(output.getvalue())
        self.assertEqual(preview["method"], "POST")
        self.assertEqual(preview["path"], "/agents/demo/telephony/call_jobs")
        self.assertEqual(preview["body"]["connection_name"], "sip-out")
        self.assertTrue(preview["headers"]["Idempotency-Key"])

    def test_call_validation_rejects_bad_inputs_before_http(self):
        cases = [
            (["--connection", "sip-out", "--from", "+1４２５５５５０１００", "--to", "+14255550123"],),
            (["--connection", "sip-out", "--from", "+14255550100", "--to", "+1٤٢٥٥٥٥٠١٠٠"],),
            (["--connection", "sip-out", "--from", "4255550100", "--to", "+14255550123"],),
            (["--from", "+14255550100", "--to", "+14255550123"],),
            (["--connection", "sip-out", "--from", "+14255550100", "--to", "+14255550123", "--purpose", " "],),
            (["--connection", "sip-out", "--from", "+14255550100", "--to", "+14255550123", "--structured-inputs", "[]"],),
            (["--connection", "sip-out", "--from", "+14255550100", "--to", "+14255550123", "--structured-inputs", "{"],),
            (["--connection", "sip-out", "--from", "+14255550100", "--to", "+14255550123", "--idempotency-key", "a\nb"],),
            (["--connection", "sip-out", "--from", "+14255550100", "--to", "+14255550123", "--idempotency-key", "x" * 257],),
        ]
        for (extra,) in cases:
            with self.subTest(extra=extra):
                send = Mock(side_effect=AssertionError("No HTTP"))
                with self.assertRaises(ValueError):
                    sample.execute(self.args("call", "--agent-name", "demo", *extra), send)

    def test_call_jobs_and_cancel_call_routes_etags_and_confirmation(self):
        page = {"data": [{"id": "job-1"}], "has_more": False}
        send = Mock(return_value=response(page))
        self.assertEqual(sample.execute(self.args("call-jobs", "--agent-name", "demo", "--status", "queued"), send), page)
        send.assert_called_once_with("GET", "/agents/demo/telephony/call_jobs", params={"limit": 20, "status": "queued"})
        send = Mock(return_value=response({"id": "job?1"}, headers={"ETag": 'W/"2"'}))
        self.assertEqual(
            sample.execute(self.args("call-jobs", "--agent-name", "a/b", "--job-id", "job?1"), send),
            {"call_job": {"id": "job?1"}, "etag": 'W/"2"'},
        )
        send.assert_called_once_with("GET", "/agents/a%2Fb/telephony/call_jobs/job%3F1")
        with self.assertRaises(ValueError):
            sample.execute(self.args("call-jobs", "--agent-name", "demo", "--job-id", "job-1", "--status", "queued"), Mock())

        preview = sample.execute(self.args("cancel-call", "--agent-name", "demo", "--job-id", "job-1", "--dry-run"), Mock())
        self.assertEqual(preview["then"]["path"], "/agents/demo/telephony/call_jobs/job-1:cancel")
        no_confirm = Mock()
        with self.assertRaises(ValueError):
            sample.execute(self.args("cancel-call", "--agent-name", "demo", "--job-id", "job-1"), no_confirm)
        no_confirm.assert_not_called()
        for bad_etag in (None, " ", "*"):
            with self.subTest(etag=bad_etag):
                etag_send = Mock(return_value=response({"id": "job-1"}, headers={"ETag": bad_etag}))
                with self.assertRaises(RuntimeError):
                    sample.execute(self.args("cancel-call", "--agent-name", "demo", "--job-id", "job-1", "--yes"), etag_send)
                self.assertEqual(etag_send.call_count, 1)
        cancel_send = Mock(side_effect=[
            response({"id": "job-1"}, headers={"ETag": 'W/"0"'}),
            response({"id": "job-1", "status": "cancelling"}, status=202, headers={"ETag": 'W/"1"', "Retry-After": "2"}),
        ])
        cancelled = sample.execute(self.args("cancel-call", "--agent-name", "a/b", "--job-id", "j?1", "--yes"), cancel_send)
        self.assertEqual(cancelled, {"call_job": {"id": "job-1", "status": "cancelling"}, "etag": 'W/"1"', "retry_after": "2"})
        self.assertEqual(cancel_send.call_args_list[1].args, ("POST", "/agents/a%2Fb/telephony/call_jobs/j%3F1:cancel"))
        self.assertEqual(cancel_send.call_args_list[1].kwargs, {"headers": {"If-Match": 'W/"0"'}})

    def test_main_invalid_outbound_connection_fails_before_authentication(self):
        factory = Mock(side_effect=AssertionError("Must not authenticate"))
        modules = {"azure.identity": SimpleNamespace(DefaultAzureCredential=factory)}
        for extra in (["--auth-type", "digest"], ["--target", "sips:sbc.example.com"]):
            argv = [
                "sip_voice_agent.py", "connection", "--direction", "outbound",
                "--project-resource-id", self.resource_id, "--connection", "outbound", *extra,
            ]
            with self.subTest(extra=extra), patch.dict(sample.sys.modules, modules), patch.object(
                sample.sys, "argv", argv,
            ), self.assertRaises(ValueError):
                sample.main()
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
