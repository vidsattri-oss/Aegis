import io
import json
import os
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import test_workspace
from aegis import demo
from aegis.cli import main
from aegis.contracts import CONTRACTS, PERSONAS
from aegis.credentials import ProviderCredentials
from aegis.engine import Lead, ModelResponseTimeout, discover_models, with_model_pool
from aegis.integrations import complete, list_provider_models, provider_settings
from aegis.store import Store

FOUNDRY_RESOURCE = "https://fixture.services.ai.azure.com"
FOUNDRY_PROJECT = FOUNDRY_RESOURCE + "/api/projects/trial"
DEPLOYMENTS = FOUNDRY_PROJECT + "/deployments?api-version=v1&deploymentType=ModelDeployment"


class KeyringFixture:
    available = True

    def __init__(self):
        self.values = {}

    def store(self, slot, key):
        self.values[slot] = key

    def get(self, slot):
        return self.values.get(slot)

    def forget(self, slot):
        self.values.pop(slot, None)


class ProviderModelsTest(unittest.TestCase):
    def test_additional_instruction_preserves_role_output_contract(self):
        personas = []

        def model(settings, key, persona, data, timeout):
            personas.append(persona)
            return '{"summary":"Verified research","findings":["A grounded finding."],"sources":[],"decisions":["Keep claims scoped."]}', (2, 2)

        with tempfile.TemporaryDirectory() as directory, closing(Lead(
            directory, docker=test_workspace.DockerFixture(), model=model, keyring=KeyringFixture()
        )) as lead:
            settings = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
            project = lead.store.project("Research prompt", "")
            sid = lead.store.session(project["id"], "Research official documentation.", settings)
            session = lead.get(sid)
            session["execution"] = lead.execution_settings()
            data = {"stage": "research", "assignment": "Research official documentation.", "retry_context": None}
            with lead.agent(session, "research", "research", 1, data, time.monotonic() + 10) as agent:
                lead.ask_model(session, "research", data, agent, time.monotonic() + 10, False,
                               instruction="Cite only the exact verified source identifiers.")

        self.assertEqual(len(personas), 1)
        self.assertIn("Required output: " + CONTRACTS["research"], personas[0])
        self.assertIn("Cite only the exact verified source identifiers.", personas[0])
        self.assertIn(PERSONAS["research"], personas[0])

    def test_foundry_discovery_lists_deployment_names_for_inference(self):
        next_page = DEPLOYMENTS + "&skipToken=next"
        first = {"value": [{"type": "ModelDeployment", "name": "team-reasoning", "modelName": "base-model"},
                           {"type": "OtherDeployment", "name": "skip-me"}], "nextLink": next_page}
        second = {"value": [{"type": "ModelDeployment", "name": "team-chat", "modelName": "another-base"}]}
        with tempfile.TemporaryDirectory() as directory:
            credentials = ProviderCredentials(Store(directory), backend=KeyringFixture())
            settings = provider_settings({"kind": "foundry", "endpoint": FOUNDRY_PROJECT + "/"}, require_model=False)
            for key, headers in (
                ("fixture-provider-secret", {"api-key": "fixture-provider-secret"}),
                ("eyJhbGciOiJub25lIn0.eyJzdWIiOiJmaXh0dXJlIn0.token", {"Authorization":
                 "Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiJmaXh0dXJlIn0.token"}),
            ):
                with self.subTest(header=next(iter(headers))):
                    pages = [(json.dumps(page).encode(), "application/json") for page in (first, second)]
                    with patch("aegis.integrations.request", side_effect=pages) as request:
                        result = discover_models(settings, credentials, key)
                    self.assertEqual([call.args[0] for call in request.call_args_list], [DEPLOYMENTS, next_page])
                    self.assertTrue(all(call.kwargs["headers"] == headers for call in request.call_args_list))
                    self.assertEqual([model["id"] for model in result["models"]], ["team-chat", "team-reasoning"])
                    self.assertFalse(credentials.status(settings)["has_key"])
            self.assertEqual(provider_settings(settings)["model"], "")
            with self.assertRaisesRegex(ValueError, "Deployment or model is required"):
                provider_settings({"kind": "foundry", "endpoint": FOUNDRY_RESOURCE})
            response_chat = b'{"choices":[{"message":{"content":"OK"}}]}'
            with patch("aegis.integrations.request", return_value=(response_chat, "application/json")) as request:
                complete({**settings, "model": result["models"][0]["id"]}, "fixture-provider-secret", "Test", {}, 5)
            self.assertEqual(request.call_args.kwargs["payload"]["model"], "team-chat")

    def test_foundry_discovery_does_not_call_the_catalog_or_external_continuation(self):
        resource = provider_settings({"kind": "foundry", "endpoint": FOUNDRY_RESOURCE}, require_model=False)
        project = provider_settings({"kind": "foundry", "endpoint": FOUNDRY_PROJECT}, require_model=False)
        response = {"value": [], "nextLink": "https://elsewhere.invalid/deployments?api-version=v1"}
        with patch("aegis.integrations.request", return_value=(json.dumps(response).encode(), "application/json")) as request:
            with self.assertRaisesRegex(ValueError, "Paste the Foundry project endpoint"):
                list_provider_models(resource, "fixture-provider-secret")
            request.assert_not_called()
            with self.assertRaisesRegex(ValueError, "invalid deployment continuation"):
                list_provider_models(project, "fixture-provider-secret")
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.args[0], DEPLOYMENTS)

    def test_foundry_deepseek_completion_returns_the_answer_and_keeps_usage(self):
        settings = provider_settings({"kind": "foundry", "endpoint": FOUNDRY_PROJECT, "model": "team-reasoning"})
        answer = '{"ok":true}'
        literal_tag = '{"example":"</think>"}'
        cases = (
            (f"Fixture reasoning\n</think>\n{answer}", answer),
            (f"Fixture reasoning</think>\n{answer}", answer),
            (f"<think>Fixture reasoning</think>\n```json\n{answer}\n```", answer),
            (answer, answer),
            (literal_tag, literal_tag),
            (f"```json\n{literal_tag}\n```", literal_tag),
        )
        for content, expected in cases:
            with self.subTest(content=content):
                response = {"model": "DeepSeek-V3.2-Speciale", "choices": [{"message": {"content": content}}],
                            "usage": {"prompt_tokens": 35, "completion_tokens": 59}}
                with patch("aegis.integrations.request", return_value=(json.dumps(response).encode(), "application/json")) as request:
                    result, usage = complete(settings, "fixture-provider-secret", "Test", {}, 5)
                self.assertEqual(request.call_args.kwargs["payload"]["response_format"], {"type": "json_object"})
                self.assertEqual(result, expected)
                self.assertEqual(usage, (35, 59))

    def test_cli_models_prints_foundry_deployment_names(self):
        config = {"AEGIS_PROVIDER": "foundry", "AEGIS_ENDPOINT": FOUNDRY_PROJECT, "AEGIS_API_KEY": "fixture-key"}
        response = b'{"value":[{"type":"ModelDeployment","name":"team-chat","modelName":"foundation-model"}]}'
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, config, clear=True), redirect_stdout(stdout):
            with patch("aegis.integrations.request", return_value=(response, "application/json")) as request:
                with self.assertRaises(SystemExit) as exit_status:
                    main(["--data", directory, "models"])
            self.assertEqual(exit_status.exception.code, 0)
        self.assertEqual(request.call_args.args[0], DEPLOYMENTS)
        self.assertEqual(stdout.getvalue(), "team-chat\n")

    def test_foundry_pool_routes_factory_agents_without_a_default_deployment(self):
        calls = []

        def model(settings, key, persona, data, timeout):
            self.assertEqual(key, "workspace-foundry-key")
            if data.get("task") == "choose_agent_model":
                return json.dumps({"model": "chat-b", "reason": "Suitable for the assigned fixture task."}), (1, 1)
            role = next(role for role, instruction in PERSONAS.items() if persona.startswith(instruction))
            first_for_role = all(previous_role != role for previous_role, _ in calls)
            calls.append((role, settings["model"]))
            if first_for_role and role in ("lead", "development"):
                raise TimeoutError("Fixture provider response timed out")
            if role == "review":
                value = {"passed": True, "checks": ["Verified the contract."], "feedback": "Accepted."}
            elif "Propose the next high-value evidence" in persona:
                value = {"done": bool(data["evidence"]), "urls": [] if data["evidence"] else [demo.SOURCE], "packages": []}
            else:
                value = demo.EXAMPLES[data["stage"]]
            return json.dumps(test_workspace.release_verdict(data, value)), (3, 2)

        models = {"value": [
            {"type": "ModelDeployment", "name": "chat-a", "capabilities": {"chatCompletion": "true"}},
            {"type": "ModelDeployment", "name": "chat-b", "capabilities": {"chat_completion": True}},
            {"type": "ModelDeployment", "name": "vectors", "capabilities": {"embeddings": "true"}},
        ]}
        with tempfile.TemporaryDirectory() as directory, closing(Lead(
            directory, docker=test_workspace.DockerFixture(), model=model, scan=lambda *_: [],
            fetch=lambda *args: {"url": args[0], "excerpt": "Verified source fixture."}, keyring=KeyringFixture()
        )) as lead:
            with patch("aegis.integrations.request", return_value=(json.dumps(models).encode(), "application/json")):
                settings = lead.configure({"kind": "foundry", "endpoint": FOUNDRY_PROJECT, "api_key": "workspace-foundry-key",
                                           "role_models": {"development": "chat-b", "review": "chat-a"}})
                with self.assertRaisesRegex(ValueError, "missing from the project's chat deployments"):
                    lead.configure({"kind": "foundry", "endpoint": FOUNDRY_PROJECT, "role_models": {"lead": "vectors"}})
            self.assertEqual(settings["model"], "")
            self.assertEqual([(item["id"], item["chat"]) for item in settings["deployments"]],
                             [("chat-a", True), ("chat-b", True), ("vectors", False)])
            project = lead.store.project("Foundry pool", "")
            sid = lead.launch(project["id"], demo.PROMPT)
            result = test_workspace.WorkspaceTest.completed(lead, sid)
            self.assertEqual(result["state"], "completed", result["error"])
            self.assertEqual({alias for _, alias in calls}, {"chat-a", "chat-b"})
            self.assertCountEqual([alias for role, alias in calls if role == "lead"], ["chat-a", "chat-b"])
            self.assertEqual([alias for role, alias in calls if role == "development"], ["chat-b", "chat-b"])
            self.assertEqual(dict(calls)["review"], "chat-a")
            logs = lead.store.telemetry(sid, role="development")["events"]
            self.assertTrue(any(event["tool"] == "model.chat" and event["model"] == "chat-b" for event in logs))
            self.assertNotIn("workspace-foundry-key", repr(result))

    def test_lead_selects_an_agent_model_and_records_its_reason(self):
        calls = []
        candidates = []
        timeout_large = False

        def model(settings, key, persona, data, timeout):
            calls.append((settings["model"], data))
            if data.get("task") == "choose_agent_model":
                self.assertEqual(data["role"], "development")
                candidates.append({item["id"] for item in data["available_models"]})
                return json.dumps({"model": "large", "reason": "Fits this implementation assignment."}), (1, 1)
            if timeout_large and settings["model"] == "large":
                raise TimeoutError("Fixture deployment timed out")
            return '{"summary":"Fixture response"}', (2, 2)

        with tempfile.TemporaryDirectory() as directory, closing(Lead(
            directory, docker=test_workspace.DockerFixture(), model=model, keyring=KeyringFixture()
        )) as lead:
            base = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "small"})
            provider = with_model_pool(base, [{"id": "small", "chat": True}, {"id": "large", "chat": True},
                                             {"id": "medium", "chat": True},
                                             {"id": "vectors", "chat": False}], {})
            project = lead.store.project("Lead selection", "")
            sid = lead.store.session(project["id"], "Implement the local app.", provider)
            session = lead.get(sid)
            session["execution"] = lead.execution_settings()
            data = {"stage": "development", "assignment": "Implement the source", "retry_context": None}
            until = time.monotonic() + 10
            with lead.agent(session, "development", "development", 1, data, until) as agent:
                for _ in range(2):
                    lead.ask_model(session, "development", data, agent, until, False)
            self.assertEqual(len(calls), 3)
            self.assertEqual([alias for alias, _ in calls[1:]], ["large", "large"])
            event = lead.store.row("SELECT payload FROM events WHERE session_id=? AND kind='model_selected'", (sid,))
            self.assertEqual(event["payload"]["model"], "large")
            self.assertEqual(event["payload"]["message"], "Fits this implementation assignment.")
            timeout_large = True
            until = time.monotonic() + 10
            with self.assertRaises(ModelResponseTimeout):
                with lead.agent(session, "development", "development", 2, data, until) as agent:
                    lead.ask_model(session, "development", data, agent, until, False)
            lead.model_timeout_until.clear()
            with lead.agent(session, "development", "development", 3, data, until) as agent:
                lead.ask_model(session, "development", data, agent, until, False)
            self.assertEqual(candidates, [{"small", "medium", "large"}] * 2 + [{"small", "medium"}])
            self.assertTrue(all(alias in candidates[-1] for alias, _ in calls[-2:]))
            timeout_event = lead.store.row("SELECT payload FROM events WHERE session_id=? AND kind='model_timeout'", (sid,))
            self.assertEqual(timeout_event["payload"]["model"], "large")

    def test_malformed_model_json_is_skipped_for_automatic_selection(self):
        selector_candidates = []
        model_calls = []
        malformed = True

        def model(settings, key, persona, data, timeout):
            nonlocal malformed
            model_calls.append((settings["model"], data.get("task")))
            if data.get("task") == "choose_agent_model":
                names = [item["id"] for item in data["available_models"]]
                selector_candidates.append(names)
                selected = "large" if "large" in names else names[0]
                return json.dumps({"model": selected, "reason": "Best available fixture deployment."}), (1, 1)
            if settings["model"] == "large" and malformed:
                malformed = False
                return '{"summary":"Fixture response"} extra text', (2, 1)
            return '{"summary":"Fixture response"}', (2, 2)

        with tempfile.TemporaryDirectory() as directory, closing(Lead(
            directory, docker=test_workspace.DockerFixture(), model=model, keyring=KeyringFixture()
        )) as lead:
            base = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "small"})
            provider = with_model_pool(base, [{"id": "small", "chat": True}, {"id": "large", "chat": True},
                                             {"id": "medium", "chat": True}], {})
            project = lead.store.project("Malformed model output", "")
            sid = lead.store.session(project["id"], "Build a local app.", provider)
            session = lead.get(sid)
            session["execution"] = lead.execution_settings()
            data = {"stage": "research", "assignment": "Research official implementation sources", "retry_context": None}
            until = time.monotonic() + 10
            with self.assertRaisesRegex(ValueError, "exactly one JSON object"):
                with lead.agent(session, "research", "research", 1, data, until) as agent:
                    lead.ask_model(session, "research", data, agent, until, False)
            self.assertEqual(selector_candidates[0], ["small", "large", "medium"])
            failure = lead.store.row("SELECT payload FROM events WHERE session_id=? AND kind='model_format_failure'", (sid,))
            self.assertEqual(failure["payload"]["model"], "large")
            lead.store.write("DELETE FROM events WHERE session_id=? AND kind='model_format_failure'", (sid,))
            lead.model_timeout_until.clear()
            data["retry_context"] = {"message": "Return one valid JSON object."}
            with lead.agent(session, "research", "research", 2, data, until) as agent:
                result = lead.ask_model(session, "research", data, agent, until, False)
            self.assertEqual(result, {"summary": "Fixture response"})
            self.assertEqual(selector_candidates[1], ["small", "medium"])
            self.assertEqual(model_calls[-1], ("small", None))

    def test_retry_can_assign_a_new_deployment_to_one_role(self):
        with tempfile.TemporaryDirectory() as directory, closing(Lead(
            directory, docker=test_workspace.DockerFixture(), keyring=KeyringFixture()
        )) as lead:
            base = provider_settings({"kind": "foundry", "endpoint": FOUNDRY_PROJECT, "model": ""})
            saved = with_model_pool(base, [{"id": "old", "chat": True}], {"review": "old"})
            current = with_model_pool(base, [{"id": "old", "chat": True}, {"id": "gpt-6-luna", "chat": True}], {})
            lead.store.set("provider", current)
            project = lead.store.project("Model refresh", "")
            sid = lead.store.session(project["id"], "Build a local app", saved)
            lead.store.update(sid, state="failed", stage="development")
            with patch.object(lead, "submit") as submit:
                with self.assertRaisesRegex(ValueError, "missing from the project's chat deployments"):
                    lead.retry(sid, role_models={"development": "unknown"})
                self.assertEqual(lead.get(sid)["state"], "failed")
                lead.retry(sid, role_models={"development": "gpt-6-luna"})
                submit.assert_called_once_with(sid)
            updated = lead.get(sid)
            self.assertEqual(updated["state"], "queued")
            self.assertEqual(updated["provider"]["role_models"], {"review": "old", "development": "gpt-6-luna"})
            self.assertEqual(lead.store.setting("provider"), current)
            lead.store.update(sid, state="failed")
            with patch.object(lead, "submit"):
                lead.retry(sid, role_models={"development": None})
            self.assertEqual(lead.get(sid)["provider"]["role_models"], {"review": "old"})

    def test_saved_credentials_survive_restart_and_are_scoped_by_endpoint(self):
        provider = provider_settings({"kind": "compatible", "endpoint": "https://model.example/v1", "model": "alias"})
        key = "fixture-local-keyring-secret"
        keyring = KeyringFixture()
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as other:
            store = Store(directory)
            credentials = ProviderCredentials(store, backend=keyring)
            credentials.update(provider, key=key)
            self.assertFalse(credentials.status(provider)["credential_saved"])
            credentials.update(provider, remember=True)
            self.assertEqual(list(keyring.values.values()), [key])
            for path in Path(directory).glob("*.sqlite3*"):
                self.assertNotIn(key.encode(), path.read_bytes())
            restarted = ProviderCredentials(Store(directory), backend=keyring)
            self.assertEqual(restarted.get({**provider, "model": "another-deployment"}), key)
            self.assertIsNone(restarted.get({**provider, "endpoint": "https://other.example/v1"}))
            self.assertIsNone(ProviderCredentials(Store(other), backend=keyring).get(provider))
            restarted.update(provider, forget=True)
            self.assertFalse(restarted.status(provider)["has_key"])
            self.assertIsNone(restarted.get(provider))
            self.assertEqual(keyring.values, {})

    def test_unavailable_keyring_explains_reentry_and_reports_saved_secret_as_unreadable(self):
        class MissingKeyring:
            available = False

            def get(self, _):
                raise AssertionError("Unavailable keyring must not be queried")

        provider = provider_settings({"kind": "compatible", "endpoint": "https://model.example/v1", "model": "alias"})
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            credentials = ProviderCredentials(store, backend=MissingKeyring())
            store.set("keyring-" + credentials.slot(provider), True)

            status = credentials.status(provider)
            self.assertTrue(status["credential_saved"])
            self.assertFalse(status["has_key"])
            self.assertFalse(status["credential_loaded"])
            with self.assertRaisesRegex(ValueError, "Enter it in Model Provider for this run"):
                credentials.get(provider)

            credentials.update(provider, key="fixture-memory-only-key")
            self.assertEqual(credentials.get(provider), "fixture-memory-only-key")
            self.assertTrue(credentials.status(provider)["credential_loaded"])
