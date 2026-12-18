from __future__ import annotations

import hashlib
import json
import io
import urllib.error
from collections.abc import Callable, Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.modules.agent.domain.runtime import (
    AgentExecutionContext,
    AgentRunRequest,
    AgentRunResult,
    McpRuntimeBinding,
)
from app.modules.agent.infrastructure.runtime_http_client import (
    AgentRuntimeHttpClient,
    RuntimeClientSettings,
    RuntimeGrantIssuer,
    RuntimePrincipalTokens,
    UrlLibRuntimeTransport,
    probe_runtime_readiness,
)
from app.modules.job.application.create_agent_job_service import CreateAgentJobCommand
from app.modules.job.infrastructure.execution_audit_repository import (
    ExecutionAuditRepository,
)
from app.modules.mcp_tool_runtime.manifest import MCP_TOOL_MANIFEST
from app.shared.mcp_server_policy import (
    DINGTALK_MCP_SERVER_CODE,
    KNOWLEDGE_MCP_SERVER_CODE,
    ONES_MCP_SERVER_CODE,
)
from app.modules.model_connection.domain import (
    ANTHROPIC_COMPATIBLE_PROTOCOL,
    ModelRuntimeBinding,
)
from app.shared.exceptions import (
    ExecutionTimeout,
    NonRetryableExecutionError,
    RetryableExecutionError,
)
from app.shared.build_identity import BuildIdentity
from app.shared.tool_contract import PROMPT_TEMPLATE_VERSION, canonical_json_sha256
from app.python_runtime.executor import agent_request_from_runtime_request
from app.python_runtime.run_audit import encode_audit_chunks
from app.python_runtime.tool_contract import build_tool_contract_observation
from backend.tests.business_mcp_fixtures import (
    TEST_BUSINESS_SERVER_CODE,
    TEST_BUSINESS_TOOL_IDENTIFIER,
    business_mcp_test_policies,
)
from backend.tests.helpers import container


class _PassiveResponse:
    def __init__(self, payload: dict[str, Any], *, status: int = 200) -> None:
        self.payload = payload
        self.status = status

    def __enter__(self) -> _PassiveResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


@pytest.mark.parametrize(
    ("reported", "ready_reported", "expected", "is_ready"),
    [
        (PROMPT_TEMPLATE_VERSION, PROMPT_TEMPLATE_VERSION, PROMPT_TEMPLATE_VERSION, True),
        ("agent-system-prompt-v25", "agent-system-prompt-v25", PROMPT_TEMPLATE_VERSION, False),
        ("agent-system-prompt-v8", "agent-system-prompt-v8", PROMPT_TEMPLATE_VERSION, False),
        (None, None, PROMPT_TEMPLATE_VERSION, False),
        (PROMPT_TEMPLATE_VERSION, "agent-system-prompt-v8", PROMPT_TEMPLATE_VERSION, False),
        ("synthetic-private-value", "synthetic-private-value", PROMPT_TEMPLATE_VERSION, False),
        ("synthetic-private-value", "synthetic-private-value", "synthetic-private-value", False),
        ("agent-system-prompt-v8", "agent-system-prompt-v8", "agent-system-prompt-v8", True),
        ("agent-system-prompt-v8", "agent-system-prompt-v8", None, True),
    ],
)
def test_passive_runtime_readiness_calls_only_version_and_ready(
    monkeypatch: pytest.MonkeyPatch,
    reported: str | None,
    ready_reported: str | None,
    expected: str | None,
    is_ready: bool,
) -> None:
    paths: list[str] = []

    def fake_urlopen(request: Any, timeout: int) -> _PassiveResponse:
        del timeout
        paths.append(request.full_url)
        assert request.method == "GET"
        assert request.get_header("Authorization") is None
        if request.full_url.endswith("/version"):
            return _PassiveResponse(
                {
                    "runtime": "python-v1",
                    "runtime_version": "0.1.0",
                    **({"prompt_template_version": reported} if reported else {}),
                    "pool_enabled": True,
                    "node_id": "runtime-local",
                    "instance_id": "11111111-1111-4111-8111-111111111111",
                    "busy": False,
                    "draining": False,
                    "protocol_version": "1.5",
                    "sdk_version": "0.3.226",
                    "cli_version": "2.1.226",
                    "build_identity": {
                        "component": "python-runtime",
                        "source_revision": "test-revision",
                        "build_id": "test-build",
                        "platform": "linux/arm64",
                        "image_digest": f"sha256:{'1' * 64}",
                    },
                }
            )
        return _PassiveResponse(
            {
                "ready": True,
                **({"prompt_template_version": ready_reported} if ready_reported else {}),
                "database": "ready",
                "master_key": "ready",
                "build_identity": {
                    "component": "python-runtime",
                    "source_revision": "test-revision",
                    "build_id": "test-build",
                    "platform": "linux/arm64",
                    "image_digest": f"sha256:{'1' * 64}",
                },
            }
        )

    monkeypatch.setattr(
        "app.modules.agent.infrastructure.runtime_http_client.runtime_urlopen", fake_urlopen
    )
    result = probe_runtime_readiness(
        RuntimeClientSettings(
            base_url="http://agent-runtime:9102",
            allowed_runtime_hosts=("agent-runtime",),
            allow_insecure_internal_http=True,
        ),
        expected_prompt_version=expected,
    )

    assert result["ready"] is is_ready
    assert result["prompt_status"] == (
        "NOT_CHECKED" if expected is None else "MATCH" if is_ready else "MISMATCH"
    )
    assert "synthetic-private-value" not in json.dumps(result)
    assert result["model_invoked"] is False
    assert result["mcp_invoked"] is False
    assert result["build_identity"]["platform"] == "linux/arm64"
    assert paths == [
        "http://agent-runtime:9102/version",
        "http://agent-runtime:9102/ready",
    ]


def test_passive_runtime_readiness_preserves_degraded_dependency_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(request: Any, timeout: int) -> _PassiveResponse:
        del timeout
        if request.full_url.endswith("/version"):
            return _PassiveResponse(
                {
                    "runtime": "python-v1",
                    "runtime_version": "0.1.0",
                    "prompt_template_version": PROMPT_TEMPLATE_VERSION,
                    "pool_enabled": True,
                    "node_id": "runtime-local",
                    "instance_id": "11111111-1111-4111-8111-111111111111",
                    "busy": False,
                    "draining": False,
                    "protocol_version": "1.5",
                    "sdk_version": "0.3.226",
                    "cli_version": "2.1.226",
                    "build_identity": {
                        "component": "python-runtime",
                        "source_revision": "test-revision",
                        "build_id": "test-build",
                        "platform": "linux/amd64",
                    },
                }
            )
        body = json.dumps(
            {
                "ready": False,
                "prompt_template_version": PROMPT_TEMPLATE_VERSION,
                "database": "ready",
                "master_key": "unavailable",
                "build_identity": {
                    "component": "python-runtime",
                    "source_revision": "test-revision",
                    "build_id": "test-build",
                    "platform": "linux/amd64",
                },
            }
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            request.full_url,
            503,
            "not ready",
            {},
            io.BytesIO(body),
        )

    monkeypatch.setattr(
        "app.modules.agent.infrastructure.runtime_http_client.runtime_urlopen", fake_urlopen
    )
    result = probe_runtime_readiness(
        RuntimeClientSettings(
            base_url="http://agent-runtime:9102",
            allowed_runtime_hosts=("agent-runtime",),
            allow_insecure_internal_http=True,
        )
    )

    assert result["ready"] is False
    assert result["identity"] == "verified"
    assert result["database"] == "ready"
    assert result["master_key"] == "unavailable"
    assert result["model_invoked"] is False
    assert result["mcp_invoked"] is False


def test_passive_runtime_readiness_fails_closed_without_build_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(request: Any, timeout: int) -> _PassiveResponse:
        del timeout
        if request.full_url.endswith("/version"):
            return _PassiveResponse(
                {
                    "runtime": "python-v1",
                    "runtime_version": "0.1.0",
                    "pool_enabled": True,
                    "node_id": "runtime-local",
                    "instance_id": "11111111-1111-4111-8111-111111111111",
                    "busy": False,
                    "draining": False,
                    "protocol_version": "1.5",
                    "sdk_version": "0.3.226",
                    "cli_version": "2.1.226",
                }
            )
        return _PassiveResponse({"ready": True, "database": "ready", "master_key": "ready"})

    monkeypatch.setattr(
        "app.modules.agent.infrastructure.runtime_http_client.runtime_urlopen", fake_urlopen
    )

    result = probe_runtime_readiness(
        RuntimeClientSettings(
            base_url="http://agent-runtime:9102",
            allowed_runtime_hosts=("agent-runtime",),
            allow_insecure_internal_http=True,
        )
    )

    assert result["ready"] is False
    assert result["identity"] == "invalid"
    assert result["build_identity"] is None


def _private_key() -> tuple[bytes, bytes]:
    private = Ed25519PrivateKey.generate()
    private_pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


@pytest.mark.parametrize(
    "code,message",
    [
        ("runtime_cancelled", "Agent 执行已取消"),
        (
            "runtime_invocation_outcome_unknown",
            "Runtime 执行中断，未能确认最终结果；为避免重复调用，本次不自动重试",
        ),
    ],
)
def test_pool_terminal_failure_explains_cancellation_or_unknown_without_reinvoking(
    monkeypatch: pytest.MonkeyPatch, code: str, message: str
) -> None:
    client, _ = _client(GoldenTransport())
    run_request = _request()
    frozen = client._execution_request(run_request)
    client.pool = SimpleNamespace(require=lambda *_: {"state": "TERMINAL", "terminal_code": code})
    monkeypatch.setattr(client, "_frozen_request", lambda _: frozen)
    monkeypatch.setattr(
        "app.modules.agent.infrastructure.runtime_http_client.probe_runtime_readiness",
        lambda *args, **kwargs: pytest.fail("terminal invocation must not contact a Runtime"),
    )
    with pytest.raises(NonRetryableExecutionError) as caught:
        client._run_pool(run_request)
    assert caught.value.error_code == code
    assert caught.value.safe_message == message


@pytest.mark.parametrize("state", ["PREPARED", "RUNNING", "TERMINAL"])
def test_pool_selects_frozen_prompt_for_new_calls_and_preserves_recovery(
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    client, _ = _client(GoldenTransport())
    client.settings = replace(
        client.settings,
        nodes=(("a", "http://runtime-a:8090"), ("b", "http://runtime-b:8090")),
        allowed_runtime_hosts=("runtime-a", "runtime-b"),
    )
    run_request = _request()
    frozen = client._execution_request(
        replace(
            run_request,
            context=replace(run_request.context, prompt_template_version="agent-system-prompt-v8"),
        )
    )
    original = json.dumps(frozen, sort_keys=True)
    client.pool = SimpleNamespace(
        require=lambda *_: {
            "state": state,
            "terminal_code": "",
            "node_id": "a",
            "instance_id": "boot-a",
        },
        record_replacement=lambda *_: None,
    )
    monkeypatch.setattr(client, "_frozen_request", lambda _: frozen)
    monkeypatch.setattr(client, "_principal_tokens", lambda *_: RuntimePrincipalTokens())
    probes = []

    def probe(
        settings: RuntimeClientSettings, *, expected_prompt_version: str | None
    ) -> dict[str, Any]:
        node = "a" if "runtime-a" in settings.base_url else "b"
        probes.append((node, expected_prompt_version))
        return {
            "ready": expected_prompt_version is None or node == "b",
            "pool_enabled": True,
            "node_id": node,
            "instance_id": "boot-" + node,
        }

    sent = []

    def consume(*args: Any, **kwargs: Any) -> AgentRunResult:
        assert args[1] is frozen
        sent.append(kwargs)
        return AgentRunResult(final_answer="synthetic result")

    monkeypatch.setattr(
        "app.modules.agent.infrastructure.runtime_http_client.probe_runtime_readiness", probe
    )
    monkeypatch.setattr(client, "_consume_stream", consume)
    assert client._run_pool(run_request).final_answer == "synthetic result"
    assert json.dumps(frozen, sort_keys=True) == original
    if state == "PREPARED":
        assert probes == [("a", "agent-system-prompt-v8"), ("b", "agent-system-prompt-v8")]
        assert sent[0]["instance"] == ("b", "boot-b")
        assert sent[0]["recovery"] is False
    else:
        assert probes == [("a", None)]
        assert sent[0]["url"].endswith("/recover")
        assert sent[0]["recovery"] is True


def test_prompt_mismatch_transport_error_is_safe_and_not_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject(request: Any, *, timeout: int) -> Any:
        del timeout
        raise urllib.error.HTTPError(
            request.full_url,
            409,
            "conflict",
            {},
            io.BytesIO(
                json.dumps(
                    {
                        "code": "runtime_prompt_version_mismatch",
                        "message": "synthetic-private-value",
                    }
                ).encode()
            ),
        )

    monkeypatch.setattr(
        "app.modules.agent.infrastructure.runtime_http_client.runtime_urlopen", reject
    )
    with pytest.raises(NonRetryableExecutionError) as raised:
        list(
            UrlLibRuntimeTransport().stream(
                url="http://runtime.test/executions", body=b"{}", headers={}, timeout_seconds=1
            )
        )
    assert raised.value.error_code == "runtime_prompt_version_mismatch"
    assert "统一更新" in raised.value.safe_message
    assert "synthetic-private-value" not in raised.value.safe_message


def _context() -> AgentExecutionContext:
    return AgentExecutionContext(
        system_role="readonly project agent",
        safety_rules=["readonly"],
        user_question="find failed work items",
        project_code="project-1",
        allowed_tools=[],
        tool_restrictions=["bounded"],
        skills={},
        retrieved_context={},
        conversation_summary="none",
        timeout_seconds=120,
        max_turns=12,
        max_tool_calls=30,
        publication_id="agent-publication-1",
        application_publication_id="application-publication-1",
        model_runtime_binding=ModelRuntimeBinding(
            protocol=ANTHROPIC_COMPATIBLE_PROTOCOL,
            base_url="https://api.deepseek.com/anthropic",
            model="deepseek-chat",
            default_opus_model="deepseek-chat",
            default_sonnet_model="deepseek-chat",
            default_haiku_model="deepseek-chat",
            subagent_model="deepseek-chat",
            effort_level="max",
            connection_revision_id="model-connection-revision-1",
            config_hash="a" * 64,
            secret_ref="secret://platform/must-not-cross-worker-boundary",
        ),
        mcp_bindings=(
            McpRuntimeBinding(
                server_code="tool-mcp",
                tool_name="query_database",
                required_scope="tool:query_database",
                tool_schema_hash="b" * 64,
            ),
        ),
        runtime_kind="python-v1",
        job_tool_snapshot_hash="f" * 64,
        control_plane_build_identity={
            "component": "control-plane",
            "source_revision": "test-revision",
            "build_id": "test-build",
            "platform": "linux/amd64",
        },
    )


def _request() -> AgentRunRequest:
    return AgentRunRequest(
        job_id="job-1",
        user_id="app-user-1",
        project_code="project-1",
        context=_context(),
        invocation_id="job-1.attempt-0",
    )


def _provenance(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "runtime_kind": "python-v1",
        "runtime_version": "0.1.0",
        "protocol_version": request["protocol_version"],
        "sdk_version": "0.3.226",
        "cli_version": "2.1.226",
        "runtime_build_identity": {
            "component": "python-runtime",
            "source_revision": "test-revision",
            "build_id": "test-build",
            "platform": "linux/amd64",
        },
        "model_connection_revision_id": request["model_connection"]["revision_id"],
        "model_connection_config_hash": request["model_connection"]["config_hash"],
    }


class GoldenTransport:
    def __init__(
        self,
        *,
        terminal_status: str = "SUCCEEDED",
        failure: dict[str, str] | None = None,
        run_audit: dict[str, Any] | None = None,
    ) -> None:
        self.terminal_status = terminal_status
        self.failure = failure
        self.run_audit = run_audit
        self.request: dict[str, Any] = {}
        self.headers: dict[str, str] = {}
        self.cancel_payload: dict[str, Any] = {}

    def stream(
        self,
        *,
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout_seconds: int,
    ) -> Iterator[bytes]:
        del url, timeout_seconds
        self.request = json.loads(body)
        self.headers = headers
        provenance = _provenance(self.request)
        file_tools = [
            {
                "server_code": "file-service",
                "tool_name": str(tool["tool_name"]),
                "schema_hash": str(tool["tool_schema_hash"]),
                "status": "MATCH",
            }
            for server in self.request["mcp_servers"]
            if server["server_code"] == "file-service"
            for tool in server["tools"]
        ]
        file_live = (
            {
                "status": "OBSERVED",
                "tools": file_tools,
                "toolset_hash": canonical_json_sha256(
                    [
                        {
                            "tool_name": item["tool_name"],
                            "schema_hash": item["schema_hash"],
                        }
                        for item in file_tools
                    ]
                ),
                "build_identity": {
                    "component": "file-service",
                    "source_revision": "test-revision",
                    "build_id": "test-build",
                    "platform": "linux/amd64",
                },
            }
            if file_tools
            else None
        )
        observation = build_tool_contract_observation(
            agent_request_from_runtime_request(self.request, None).context,
            file_live=file_live,
            runtime_build_identity=BuildIdentity(
                "python-runtime",
                "test-revision",
                "test-build",
                "linux/amd64",
            ),
        )
        events = [
            {
                "protocol_version": self.request["protocol_version"],
                "invocation_id": self.request["invocation_id"],
                "request_digest": self.request["request_digest"],
                "sequence": 1,
                "event_type": "execution_started",
                "timestamp": "2026-08-09T00:00:00Z",
                "payload": provenance,
            },
            {
                "protocol_version": self.request["protocol_version"],
                "invocation_id": self.request["invocation_id"],
                "request_digest": self.request["request_digest"],
                "sequence": 2,
                "event_type": "tool_contract_observed",
                "timestamp": "2026-08-09T00:00:01Z",
                "payload": observation,
            },
            {
                "protocol_version": self.request["protocol_version"],
                "invocation_id": self.request["invocation_id"],
                "request_digest": self.request["request_digest"],
                "sequence": 3,
                "event_type": "tool_event",
                "timestamp": "2026-08-09T00:00:01Z",
                "payload": {
                    "tool_call_id": "tool-call-1",
                    "server_code": self.request["mcp_servers"][0]["server_code"],
                    "tool_name": self.request["mcp_servers"][0]["tools"][0]["tool_name"],
                    "status": "SUCCEEDED",
                    "request_summary": {"project_code": "project-1"},
                    "response_summary": {"count": 1},
                    "duration_ms": 10,
                    "tool_origin": "mcp",
                    "mcp_call_id": "mcp-call-1",
                    "persisted_tool_call_id": "agent-tool-call-1",
                },
            },
        ]
        audit_sha256 = ""
        audit_chunks: list[dict[str, Any]] = []
        if self.request["protocol_version"] == "1.5" and self.run_audit:
            audit_sha256, audit_chunks = encode_audit_chunks(self.run_audit)
            for payload in audit_chunks:
                events.append(
                    {
                        "protocol_version": self.request["protocol_version"],
                        "invocation_id": self.request["invocation_id"],
                        "request_digest": self.request["request_digest"],
                        "sequence": len(events) + 1,
                        "event_type": "audit_chunk",
                        "timestamp": "2026-08-09T00:00:01Z",
                        "payload": payload,
                    }
                )
        terminal: dict[str, Any] = {
            "protocol_version": self.request["protocol_version"],
            "invocation_id": self.request["invocation_id"],
            "request_digest": self.request["request_digest"],
            "last_sequence": len(events) + 1,
            "status": self.terminal_status,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 4,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
            "runtime_provenance": provenance,
        }
        if audit_sha256:
            terminal["audit_sha256"] = audit_sha256
            terminal["audit_chunk_count"] = len(audit_chunks)
        terminal["accounting"] = {
            "status": "COMPLETE",
            "duration_ms": 20,
            "duration_api_ms": 10,
            "num_turns": 1,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 4,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
            "model_usage": [],
            "estimated_cost_usd": 0.001,
            "permission_denials_count": 0,
        }
        if self.terminal_status == "SUCCEEDED":
            terminal["final_answer"] = "final answer"
        else:
            terminal["failure"] = self.failure or {
                "code": "runtime_model_rate_limited",
                "retry_class": "TRANSIENT",
                "safe_message": "模型服务当前繁忙，请稍后重试",
            }
        events.append(
            {
                "protocol_version": self.request["protocol_version"],
                "invocation_id": self.request["invocation_id"],
                "request_digest": self.request["request_digest"],
                "sequence": len(events) + 1,
                "event_type": "terminal",
                "timestamp": "2026-08-09T00:00:02Z",
                "payload": terminal,
            }
        )
        yield from (f"{json.dumps(event)}\n".encode() for event in events)

    def post(
        self,
        *,
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout_seconds: int,
    ) -> dict[str, Any]:
        del url, headers, timeout_seconds
        self.cancel_payload = json.loads(body)
        return {"status": "cancelled"}


def _client(
    transport: Any,
    *,
    events: list[dict[str, Any]] | None = None,
    event_sink: Callable[[str, dict[str, Any]], None] | None = None,
    principal_token_issuer: Any | None = None,
    server_policies: Any | None = None,
    allowed_mcp_server_codes: tuple[str, ...] | None = None,
):
    private_pem, public_pem = _private_key()
    captured_events = events if events is not None else []
    return (
        AgentRuntimeHttpClient(
            settings=RuntimeClientSettings(
                base_url="http://agent-runtime:8090",
                allowed_runtime_hosts=("agent-runtime",),
                **(
                    {"allowed_mcp_server_codes": allowed_mcp_server_codes}
                    if allowed_mcp_server_codes is not None
                    else {}
                ),
                allow_insecure_internal_http=True,
            ),
            grant_issuer=RuntimeGrantIssuer(private_pem, now=lambda: 1_800_000_000),
            principal_token_issuer=principal_token_issuer,
            server_policies=server_policies,
            transport=transport,
            event_sink=(
                event_sink
                if event_sink is not None
                else lambda _job_id, event: captured_events.append(event)
            ),
        ),
        public_pem,
    )


def test_runtime_client_default_allowlist_includes_governed_business_mcp() -> None:
    settings = RuntimeClientSettings(
        base_url="http://agent-runtime:8090",
        allowed_runtime_hosts=("agent-runtime",),
    )

    assert DINGTALK_MCP_SERVER_CODE in settings.allowed_mcp_server_codes
    assert KNOWLEDGE_MCP_SERVER_CODE in settings.allowed_mcp_server_codes


def test_worker_builds_exact_request_and_validates_ndjson_terminal() -> None:
    transport = GoldenTransport()
    persisted_events: list[dict[str, Any]] = []
    client, public_pem = _client(transport, events=persisted_events)

    result = client.run(_request())

    assert result.final_answer == "final answer"
    assert result.runtime_provenance["runtime_kind"] == "python-v1"
    assert len(result.tool_events) == 1
    assert [event["sequence"] for event in persisted_events] == [1, 2, 3, 4]
    runtime_claims = jwt.decode(
        transport.headers["Authorization"].removeprefix("Bearer "),
        public_pem,
        algorithms=["EdDSA"],
        audience="agent-runtime",
        issuer="enterprise-agent-worker",
        options={"verify_exp": False, "verify_iat": False, "verify_nbf": False},
    )
    assert runtime_claims["azp"] == "agent-worker"
    assert runtime_claims["runtime_kind"] == "python-v1"
    assert runtime_claims["job_id"] == "job-1"
    assert runtime_claims["request_digest"] == transport.request["request_digest"]
    assert runtime_claims["application_publication_id"] == "application-publication-1"
    assert runtime_claims["exp"] - runtime_claims["iat"] == 180
    assert "secret_ref" not in json.dumps(transport.request)
    assert transport.request["runtime_kind"] == "python-v1"
    assert transport.request["mcp_servers"][0]["server_code"] == "tool-mcp"
    assert transport.request["mcp_servers"][0]["tools"] == [
        {
            "tool_name": "query_database",
            "required_scope": "tool:query_database",
            "tool_schema_hash": "b" * 64,
        }
    ]
    assert "access_token" not in transport.request["mcp_servers"][0]
    assert "url" not in transport.request["mcp_servers"][0]


@pytest.mark.parametrize(
    "opt_in,regular_limit,preview_limit,preview_bytes,accepted",
    [
        (True, 4, 2, 8192, True),
        (False, 4, 2, 8192, False),
        (True, 3, 2, 8192, False),
        (True, 4, 1, 8192, False),
        (True, 4, 2, 1, False),
    ],
)
def test_browser_previews_have_a_separate_bounded_stream_allowance(
    monkeypatch, opt_in, regular_limit, preview_limit, preview_bytes, accepted
):
    from app.modules.agent.infrastructure import runtime_http_client as runtime

    class PreviewTransport(GoldenTransport):
        def stream(self, **kwargs):
            events = [json.loads(line) for line in super().stream(**kwargs)]
            preview = {**events[1], "event_type": "assistant_text", "payload": {"text": "正文"}}
            events[2:2] = [dict(preview), dict(preview)]
            events[-1]["payload"]["last_sequence"] = len(events)
            for sequence, event in enumerate(events, 1):
                yield json.dumps({**event, "sequence": sequence}).encode()

    monkeypatch.setattr(runtime, "MAX_RUNTIME_EVENTS", regular_limit)
    monkeypatch.setattr(runtime, "BROWSER_PREVIEW_EVENTS", preview_limit)
    monkeypatch.setattr(runtime, "BROWSER_PREVIEW_BYTES", preview_bytes)
    context = {"response_presentation": "browser-markdown"}
    if opt_in:
        context["browser_preview_budget"] = "separate-v1"
    request = _request()
    request = replace(request, context=replace(request.context, retrieved_context=context))
    client, _ = _client(PreviewTransport())
    if accepted:
        assert client.run(request).final_answer == "final answer"
    else:
        with pytest.raises(NonRetryableExecutionError) as rejected:
            client.run(request)
        assert rejected.value.error_code == "runtime_protocol_error"


def test_worker_reassembles_complete_v15_run_audit_with_metadata_only_chunk_events() -> None:
    run_audit = {
        "system_prompt": "完整系统提示词",
        "user_prompt": "完整用户与文件上下文",
        "api_responses": [{"body": {"content": "模型原始响应"}}],
        "tool_executions": [{"output": "工具结果原文"}],
    }
    persisted_events: list[dict[str, Any]] = []
    client, _ = _client(
        GoldenTransport(run_audit=run_audit),
        events=persisted_events,
    )

    result = client.run(_request())

    assert result.run_audit == run_audit
    chunk_events = [event for event in persisted_events if event["event_type"] == "audit_chunk"]
    assert chunk_events
    assert [event["sequence"] for event in persisted_events] == list(
        range(1, len(persisted_events) + 1)
    )
    assert all("content" not in event["payload"] for event in chunk_events)
    assert all(event["payload"]["content_status"] == "OMITTED" for event in chunk_events)
    assert all(event["payload"]["encoded_character_count"] > 0 for event in chunk_events)


def test_v15_audit_chunk_metadata_keeps_real_runtime_event_repository_contiguous() -> None:
    runtime = container(allow_direct_jobs=True)
    runtime.create_agent_job_service.published_agent_runtime_enabled = True
    runtime.create_agent_job_service.runtime_readiness_guard = None
    job = runtime.create_agent_job_service.execute(
        CreateAgentJobCommand(
            idempotency_key="runtime-audit-chunk-sequence",
            requester_id="user_local_admin",
            user_message="diagnose",
            source_channel="debug_api",
        )
    )
    request = replace(
        _request(),
        job_id=job.id,
        invocation_id=f"{job.id}.attempt-0",
    )
    run_audit = {
        "system_prompt": "完整系统提示词",
        "user_prompt": "完整用户与文件上下文",
        "api_responses": [{"body": {"content": "模型原始响应"}}],
    }
    client, _ = _client(
        GoldenTransport(run_audit=run_audit),
        event_sink=ExecutionAuditRepository(runtime.database).record_runtime_event,
    )

    result = client.run(request)

    persisted_events = runtime.run_audit_repository.list_runtime_events(job.id)
    assert result.run_audit == run_audit
    assert [event["sequence"] for event in persisted_events] == list(
        range(1, len(persisted_events) + 1)
    )
    chunk_events = [event for event in persisted_events if event["event_type"] == "audit_chunk"]
    assert chunk_events
    assert all("content" not in event["payload"] for event in chunk_events)
    assert all(event["payload"]["content_status"] == "OMITTED" for event in chunk_events)
    assert persisted_events[-1]["event_type"] == "terminal"


def test_worker_attaches_complete_v15_run_audit_to_runtime_failure() -> None:
    metadata = {
        "subtype": "success",
        "terminal_reason": "api_error",
        "api_error_status": 429,
        "is_error": True,
        "error_count": 0,
    }
    run_audit = {
        "status": "FAILED",
        "system_prompt": "失败调用完整提示词",
        "error": {
            "message": "synthetic-private-error",
            "sdk_result": {**metadata, "result": "synthetic-private-response"},
        },
    }
    client, _ = _client(GoldenTransport(terminal_status="FAILED", run_audit=run_audit))

    with pytest.raises(RetryableExecutionError) as raised:
        client.run(_request())

    assert getattr(raised.value, "run_audit") == run_audit
    assert raised.value.diagnostics["sdk_result"] == metadata
    assert "synthetic-private" not in json.dumps(raised.value.diagnostics)


def test_worker_passes_manifest_v5_without_projection() -> None:
    transport = GoldenTransport()
    client, _public_pem = _client(transport)
    canonical_item = {
        "file_id": "file-source-1",
        "version_id": "version-source-1",
        "display_name": "source.txt",
        "format_code": "TXT",
        "source_kind": "CURRENT_MESSAGE",
        "allowed_actions": ["READ_METADATA", "MATERIALIZE"],
        "auto_materialize": True,
        "conflict_candidate": False,
        "source_received_at": "2026-08-22T02:26:30+00:00",
        "version_created_at": "2026-08-22T02:26:31+00:00",
        "representation_id": None,
        "representation_kind": None,
        "representation_size_bytes": None,
        "representation_sha256": None,
        "representation_format_code": None,
        "representation_created_at": None,
    }
    runtime_item = {
        key: value for key, value in canonical_item.items() if not key.startswith("representation_")
    }
    stored_hash = hashlib.sha256(
        json.dumps(
            {
                "schema_version": 5,
                "workspace_catalog_revision_id": "workspace-catalog-revision-1",
                "items": [canonical_item],
            },
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    context = replace(
        _context(),
        runtime_protocol_version="1.4",
        retrieved_context={
            "file_manifest": {
                "schema_version": 5,
                "workspace_catalog_revision_id": "workspace-catalog-revision-1",
                "manifest_hash": stored_hash,
                "observed_at": "2026-08-22T02:26:33.478129+00:00",
                "readability_notices": [
                    {
                        "file_name": "failed.docx",
                        "status": "UNAVAILABLE",
                        "error_code": "docling_conversion_failed",
                    }
                ],
                "items": [
                    {
                        **runtime_item,
                        "materialization_size_bytes": 128,
                    }
                ],
            }
        },
    )

    result = client.run(replace(_request(), context=context))

    assert result.final_answer == "final answer"
    projected = transport.request["prompt"]["retrieved_context"]["file_manifest"]
    assert projected == transport.request["file_context"]["file_manifest"]
    assert projected["schema_version"] == 5
    assert projected["workspace_catalog_revision_id"] == "workspace-catalog-revision-1"
    assert projected["items"][0]["materialization_size_bytes"] == 128
    assert projected["items"][0]["file_id"] == "file-source-1"
    assert projected["readability_notices"] == [
        {
            "file_name": "failed.docx",
            "status": "UNAVAILABLE",
            "error_code": "docling_conversion_failed",
        }
    ]
    assert (
        projected["manifest_hash"]
        == hashlib.sha256(
            json.dumps(
                {
                    "schema_version": 5,
                    "workspace_catalog_revision_id": "workspace-catalog-revision-1",
                    "items": [canonical_item],
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    )


class _PrincipalTokenIssuer:
    def __init__(self, *, business_tokens: dict[str, str] | None = None) -> None:
        self.business_tokens = business_tokens or {
            ONES_MCP_SERVER_CODE: "test-only-principal-token"
        }
        self.business_calls: list[tuple[str, str]] = []
        self.file_job_ids: list[str] = []

    def issue_business_mcp_for_job(self, *, job_id: str, server_code: str) -> str:
        self.business_calls.append((job_id, server_code))
        return self.business_tokens[server_code]

    def issue_file_for_job(self, *, job_id: str) -> str:
        self.file_job_ids.append(job_id)
        return "test-only-file-principal-token"


def test_runtime_principal_token_mapping_is_readonly_and_hidden() -> None:
    tokens = RuntimePrincipalTokens(
        business={ONES_MCP_SERVER_CODE: "must-not-appear"},
        files="file-must-not-appear",
    )

    assert repr(tokens) == "RuntimePrincipalTokens(business=<hidden>, files=<hidden>)"
    with pytest.raises(TypeError):
        tokens.business[ONES_MCP_SERVER_CODE] = "reused"  # type: ignore[index]


def test_worker_projects_principal_only_to_runtime_header_for_ones_mcp() -> None:
    issuer = _PrincipalTokenIssuer()
    transport = GoldenTransport()
    captured_events: list[dict[str, Any]] = []
    client, _ = _client(
        transport,
        events=captured_events,
        principal_token_issuer=issuer,
    )
    request = _request()
    request = replace(
        request,
        context=replace(
            request.context,
            allowed_tools=["ones_work_item_search"],
            mcp_bindings=(
                McpRuntimeBinding(
                    server_code="ones-mcp",
                    tool_name="ones_work_item_search",
                    required_scope="mcp:ones-mcp:ones_work_item_search:invoke",
                    tool_schema_hash="c" * 64,
                ),
            ),
        ),
    )

    result = client.run(request)

    assert result.final_answer == "final answer"
    assert issuer.business_calls == [("job-1", ONES_MCP_SERVER_CODE)]
    assert transport.headers["X-MCP-Principal-Token-Ones-Mcp"] == ("test-only-principal-token")
    assert "X-MCP-Principal-Token" not in transport.headers
    assert transport.request["mcp_servers"][0]["server_code"] == "ones-mcp"
    persisted = json.dumps([transport.request, captured_events])
    assert "test-only-principal-token" not in persisted


def test_worker_accepts_frozen_knowledge_tools_and_routes_principal() -> None:
    token = "test-only-knowledge-principal-token"
    issuer = _PrincipalTokenIssuer(business_tokens={KNOWLEDGE_MCP_SERVER_CODE: token})
    transport = GoldenTransport()
    client, _ = _client(transport, principal_token_issuer=issuer)
    tool_names = ("knowledge_list_bases", "knowledge_search")
    request = replace(
        _request(),
        context=replace(
            _request().context,
            allowed_tools=list(tool_names),
            mcp_bindings=tuple(
                McpRuntimeBinding(
                    server_code=KNOWLEDGE_MCP_SERVER_CODE,
                    tool_name=tool_name,
                    required_scope=f"mcp:knowledge-mcp:{tool_name}:invoke",
                    tool_schema_hash=MCP_TOOL_MANIFEST[tool_name].schema_hash,
                )
                for tool_name in tool_names
            ),
        ),
    )

    result = client.run(request)

    assert result.final_answer == "final answer"
    assert issuer.business_calls == [("job-1", KNOWLEDGE_MCP_SERVER_CODE)]
    assert [server["server_code"] for server in transport.request["mcp_servers"]] == [
        KNOWLEDGE_MCP_SERVER_CODE
    ]
    assert [tool["tool_name"] for tool in transport.request["mcp_servers"][0]["tools"]] == list(
        tool_names
    )
    assert transport.headers["X-MCP-Principal-Token-Knowledge-Mcp"] == token
    assert token not in json.dumps(transport.request)


def test_worker_fails_closed_when_ones_mcp_has_no_principal_issuer() -> None:
    client, _ = _client(GoldenTransport())
    request = _request()
    request = replace(
        request,
        context=replace(
            request.context,
            allowed_tools=["ones_work_item_search"],
            mcp_bindings=(
                McpRuntimeBinding(
                    server_code="ones-mcp",
                    tool_name="ones_work_item_search",
                    required_scope="mcp:ones-mcp:ones_work_item_search:invoke",
                    tool_schema_hash="c" * 64,
                ),
            ),
        ),
    )

    with pytest.raises(NonRetryableExecutionError) as raised:
        client.run(request)

    assert raised.value.error_code == "principal_token_issuer_unavailable"


def test_worker_issues_a_separate_file_principal_for_file_mcp() -> None:
    issuer = _PrincipalTokenIssuer()
    client, _ = _client(
        GoldenTransport(),
        principal_token_issuer=issuer,
    )
    request = _request()
    request = replace(
        request,
        context=replace(
            request.context,
            runtime_protocol_version="1.4",
            allowed_tools=["file_prepare_materialization"],
            mcp_bindings=(
                McpRuntimeBinding(
                    server_code="file-service",
                    tool_name="file_prepare_materialization",
                    required_scope=("mcp:file-service:file_prepare_materialization:invoke"),
                    tool_schema_hash="d" * 64,
                ),
            ),
        ),
    )

    execution_request = client._execution_request(request)
    tokens = client._principal_tokens(request, execution_request)

    assert dict(tokens.business) == {}
    assert tokens.files == "test-only-file-principal-token"
    assert issuer.business_calls == []
    assert issuer.file_job_ids == ["job-1"]
    assert "test-only-file-principal-token" not in json.dumps(execution_request)


def test_worker_projects_two_business_principals_to_distinct_runtime_headers() -> None:
    policies = business_mcp_test_policies()
    issuer = _PrincipalTokenIssuer(
        business_tokens={
            ONES_MCP_SERVER_CODE: "test-only-ones-principal-token",
            TEST_BUSINESS_SERVER_CODE: "test-only-second-principal-token",
        }
    )
    transport = GoldenTransport()
    captured_events: list[dict[str, Any]] = []
    client, _ = _client(
        transport,
        events=captured_events,
        principal_token_issuer=issuer,
        server_policies=policies,
        allowed_mcp_server_codes=tuple(policies),
    )
    request = replace(
        _request(),
        context=replace(
            _request().context,
            runtime_protocol_version="1.4",
            allowed_tools=["ones_work_item_search", TEST_BUSINESS_TOOL_IDENTIFIER],
            mcp_bindings=(
                McpRuntimeBinding(
                    server_code=ONES_MCP_SERVER_CODE,
                    tool_name="ones_work_item_search",
                    required_scope="mcp:ones-mcp:ones_work_item_search:invoke",
                    tool_schema_hash="c" * 64,
                ),
                McpRuntimeBinding(
                    server_code=TEST_BUSINESS_SERVER_CODE,
                    tool_name=TEST_BUSINESS_TOOL_IDENTIFIER,
                    required_scope=("mcp:test-business-mcp:test_business_lookup:invoke"),
                    tool_schema_hash="d" * 64,
                ),
            ),
        ),
    )

    result = client.run(request)
    execution_request = transport.request

    assert result.final_answer == "final answer"
    assert issuer.business_calls == [
        ("job-1", ONES_MCP_SERVER_CODE),
        ("job-1", TEST_BUSINESS_SERVER_CODE),
    ]
    assert transport.headers["X-MCP-Principal-Token-Ones-Mcp"] == ("test-only-ones-principal-token")
    assert transport.headers["X-MCP-Principal-Token-Test-Business-Mcp"] == (
        "test-only-second-principal-token"
    )
    serialized = json.dumps([execution_request, captured_events], sort_keys=True)
    assert "test-only-ones-principal-token" not in serialized
    assert "test-only-second-principal-token" not in serialized


def test_worker_projects_business_and_file_principals_to_separate_headers() -> None:
    issuer = _PrincipalTokenIssuer()
    transport = GoldenTransport()
    client, _ = _client(transport, principal_token_issuer=issuer)
    request = replace(
        _request(),
        context=replace(
            _request().context,
            runtime_protocol_version="1.4",
            allowed_tools=["ones_work_item_search", "file_prepare_materialization"],
            mcp_bindings=(
                McpRuntimeBinding(
                    server_code=ONES_MCP_SERVER_CODE,
                    tool_name="ones_work_item_search",
                    required_scope="mcp:ones-mcp:ones_work_item_search:invoke",
                    tool_schema_hash="c" * 64,
                ),
                McpRuntimeBinding(
                    server_code="file-service",
                    tool_name="file_prepare_materialization",
                    required_scope=("mcp:file-service:file_prepare_materialization:invoke"),
                    tool_schema_hash="d" * 64,
                ),
            ),
        ),
    )

    result = client.run(request)

    assert result.final_answer == "final answer"
    assert issuer.business_calls == [("job-1", ONES_MCP_SERVER_CODE)]
    assert issuer.file_job_ids == ["job-1"]
    assert transport.headers["X-MCP-Principal-Token-Ones-Mcp"] == ("test-only-principal-token")
    assert transport.headers["X-File-Principal-Token"] == ("test-only-file-principal-token")
    serialized = json.dumps(transport.request)
    assert "test-only-principal-token" not in serialized
    assert "test-only-file-principal-token" not in serialized


@pytest.mark.parametrize(
    "token",
    ["", "x" * 8193, "invalid\rprincipal", "invalid\nprincipal", "非ascii"],
)
def test_worker_rejects_invalid_business_principal_before_transport(token: str) -> None:
    issuer = _PrincipalTokenIssuer(business_tokens={ONES_MCP_SERVER_CODE: token})
    client, _ = _client(GoldenTransport(), principal_token_issuer=issuer)
    request = replace(
        _request(),
        context=replace(
            _request().context,
            allowed_tools=["ones_work_item_search"],
            mcp_bindings=(
                McpRuntimeBinding(
                    server_code=ONES_MCP_SERVER_CODE,
                    tool_name="ones_work_item_search",
                    required_scope="mcp:ones-mcp:ones_work_item_search:invoke",
                    tool_schema_hash="c" * 64,
                ),
            ),
        ),
    )

    with pytest.raises(NonRetryableExecutionError) as rejected:
        client.run(request)

    assert rejected.value.error_code == "principal_token_invalid"


def test_worker_maps_runtime_failure_and_preserves_prior_tool_events() -> None:
    client, _ = _client(GoldenTransport(terminal_status="FAILED"))

    with pytest.raises(RetryableExecutionError) as raised:
        client.run(_request())

    assert raised.value.error_code == "runtime_model_rate_limited"
    assert len(raised.value.tool_events) == 1
    assert raised.value.diagnostics["runtime_provenance"]["sdk_version"] == "0.3.226"


@pytest.mark.parametrize(
    "code",
    ["runtime_model_authentication", "runtime_model_permission_denied", "code_runtime_unavailable"],
)
def test_worker_preserves_configuration_failure_without_retry(code: str) -> None:
    safe_message = "运行配置校验失败，请管理员检查部署。"
    client, _ = _client(
        GoldenTransport(
            terminal_status="FAILED",
            failure={"code": code, "retry_class": "CONFIGURATION", "safe_message": safe_message},
        )
    )
    with pytest.raises(NonRetryableExecutionError) as captured:
        client.run(_request())
    assert captured.value.error_code == code
    assert captured.value.safe_message == safe_message


@pytest.mark.parametrize("retry_class", ["NEVER", "TRANSIENT"])
def test_worker_restores_runtime_timeout_without_retryable_transport_semantics(
    retry_class: str,
) -> None:
    client, _ = _client(
        GoldenTransport(
            terminal_status="FAILED",
            failure={
                "code": "runtime_timeout",
                "retry_class": retry_class,
                "safe_message": "Claude 运行超时",
            },
        )
    )

    with pytest.raises(ExecutionTimeout) as raised:
        client.run(_request())

    assert raised.value.error_code == "runtime_timeout"
    assert len(raised.value.tool_events) == 1
    assert raised.value.diagnostics["runtime_provenance"]["sdk_version"] == "0.3.226"


class BrokenSequenceTransport(GoldenTransport):
    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        lines = list(super().stream(**kwargs))
        event = json.loads(lines[1])
        event["sequence"] = 3
        lines[1] = f"{json.dumps(event)}\n".encode()
        yield from lines


def test_worker_rejects_sequence_gap_before_committing_terminal() -> None:
    client, _ = _client(BrokenSequenceTransport())

    with pytest.raises(NonRetryableExecutionError) as raised:
        client.run(_request())

    assert raised.value.error_code == "runtime_protocol_error"
    assert "事件身份、协议版本或序号不一致" in raised.value.safe_message


@pytest.mark.parametrize("protocol_version", ["1.4", "1.5"])
@pytest.mark.parametrize("ones_result_job", [False, True])
def test_default_prompt_version_crosses_worker_and_runtime_observation(
    protocol_version: str,
    ones_result_job: bool,
) -> None:
    transport = GoldenTransport()
    events: list[dict[str, Any]] = []
    client, _ = _client(transport, events=events, principal_token_issuer=_PrincipalTokenIssuer())
    context = replace(_context(), runtime_protocol_version=protocol_version)
    if ones_result_job:
        tool = MCP_TOOL_MANIFEST["ones_work_item_search"]
        context = replace(
            context,
            mcp_bindings=(
                McpRuntimeBinding(
                    server_code=tool.server_code,
                    tool_name="ones_work_item_search",
                    required_scope="mcp:ones-mcp:ones_work_item_search:invoke",
                    tool_schema_hash=tool.schema_hash,
                ),
            ),
        )
    # Do not replace the default version with the observation's version in this test.
    result = client.run(replace(_request(), context=context))
    observation = events[1]["payload"]
    assert transport.request["prompt"]["template_version"] == PROMPT_TEMPLATE_VERSION
    assert observation["prompt"]["template_version"] == context.prompt_template_version
    assert result.final_answer == "final answer"
    assert events[-1]["event_type"] == "terminal"
    if ones_result_job:
        builtins = {
            item["tool_name"]
            for item in observation["effective_tools"]
            if item["origin"] == "sdk_builtin"
        }
        assert builtins == {"Read", "Glob", "Grep"}


class MismatchedToolContractTransport(GoldenTransport):
    def __init__(self, field: str, actual: str = "agent-system-prompt-v5") -> None:
        super().__init__()
        self.field, self.actual = field, actual

    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        for line in super().stream(**kwargs):
            event = json.loads(line)
            if event["event_type"] == "tool_contract_observed":
                payload = event["payload"]
                if self.field == "prompt.template_version":
                    payload["prompt"]["template_version"] = self.actual
                elif self.field == "snapshot_hash":
                    payload["snapshot_hash"] = "0" * 64
                elif self.field.endswith("build_identity"):
                    component = (
                        "control-plane"
                        if self.field.startswith("control_plane")
                        else "agent-worker"
                    )
                    for identity in payload["component_build_identities"]:
                        if identity["component"] == component:
                            identity["build_id"] = "synthetic-sensitive-build-must-not-echo"
                payload["observation_hash"] = canonical_json_sha256(
                    {k: v for k, v in payload.items() if k != "observation_hash"}
                )
                if self.field == "observation_hash":
                    payload["observation_hash"] = "0" * 64
            yield (json.dumps(event) + "\n").encode()


@pytest.mark.parametrize(
    "field",
    [
        "prompt.template_version",
        "snapshot_hash",
        "observation_hash",
        "control_plane_build_identity",
        "worker_build_identity",
    ],
)
def test_contract_rejection_preserves_safe_difference_without_accepting_event(field: str) -> None:
    events: list[dict[str, Any]] = []
    client, _ = _client(MismatchedToolContractTransport(field), events=events)
    with pytest.raises(NonRetryableExecutionError) as raised:
        client.run(_request())
    error = raised.value
    assert error.error_code == "runtime_protocol_error"
    assert error.diagnostics["runtime_protocol_field"] == field
    assert error.diagnostics["runtime_event_sequence"] == 2
    assert field in error.safe_message
    assert "事件 #2" in error.safe_message
    assert "期望" in error.safe_message and "实际" in error.safe_message
    assert "synthetic-sensitive-build" not in error.safe_message
    assert [event["event_type"] for event in events] == ["execution_started"]
    assert error.tool_events == []


def test_protocol_difference_reaches_job_error_step_and_execution_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = container(allow_direct_jobs=True)
    runtime.create_agent_job_service.published_agent_runtime_enabled = True
    runtime.create_agent_job_service.runtime_readiness_guard = None
    job = runtime.create_agent_job_service.execute(
        CreateAgentJobCommand(
            idempotency_key="runtime-version-failure-evidence",
            requester_id="user_local_admin",
            user_message="synthetic protocol test",
            source_channel="debug_api",
        )
    )
    audit = ExecutionAuditRepository(runtime.database)
    client, _ = _client(
        MismatchedToolContractTransport("prompt.template_version"),
        event_sink=audit.record_runtime_event,
    )
    monkeypatch.setattr(runtime.agent_executor.context_builder, "build", lambda _job: _context())
    runtime.agent_executor.runtime_client = client
    with pytest.raises(NonRetryableExecutionError) as raised:
        runtime.agent_executor.execute(job.id, fail_on_error=False)
    error = raised.value
    assert error.error_code == "runtime_protocol_error"
    action = runtime.retry_service.handle_failure(
        runtime.agent_repository.get_job(job.id),
        error,
        "synthetic-protocol-failure",
    )
    assert action == "dead"
    steps = runtime.database.execute(
        "select content from agent_step where job_id = ? and step_type = 'error'",
        (job.id,),
    )
    assert [step["content"] for step in steps] == [error.safe_message]
    summary = audit.rebuild_summary(job.id)
    assert summary["failure_summary"] == error.safe_message
    assert summary["failure_code"] == "runtime_protocol_error"
    assert summary["execution_failure_stage"] == "RUNTIME_PROTOCOL"
    assert f"期望 {PROMPT_TEMPLATE_VERSION}，实际 agent-system-prompt-v5" in error.safe_message
    assert runtime.run_audit_repository.list_tool_calls(job.id) == []
    assert [
        event["event_type"] for event in runtime.run_audit_repository.list_runtime_events(job.id)
    ] == ["execution_started"]


@pytest.mark.parametrize(
    "actual",
    [
        "Authorization: Bearer synthetic-secret-do-not-echo",
        "https://user:synthetic-password@invalid.example/business-message",
        "agent-system-prompt-v6\nsynthetic-private-body",
        "synthetic-private-body",
        "agent-system-prompt-v" + "9" * 100,
    ],
)
def test_prompt_version_diagnostics_never_echo_noncanonical_strings(actual: str) -> None:
    client, _ = _client(MismatchedToolContractTransport("prompt.template_version", actual))
    with pytest.raises(NonRetryableExecutionError) as raised:
        client.run(_request())
    error = raised.value
    assert actual not in error.safe_message
    assert actual not in json.dumps(error.diagnostics)
    if error.diagnostics:
        assert error.diagnostics["runtime_actual"] == "无效格式（值已省略）"
    else:
        assert "事件结构或字段格式无效" in error.safe_message
    assert len(error.safe_message) < 300


def _resequence_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for sequence, event in enumerate(events, start=1):
        event["sequence"] = sequence
        if event["event_type"] == "terminal":
            event["payload"]["last_sequence"] = sequence
    return events


class MissingToolContractTransport(GoldenTransport):
    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        events = [json.loads(line) for line in super().stream(**kwargs)]
        events = [event for event in events if event["event_type"] != "tool_contract_observed"]
        yield from (f"{json.dumps(event)}\n".encode() for event in _resequence_events(events))


class DuplicateToolContractTransport(GoldenTransport):
    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        events = [json.loads(line) for line in super().stream(**kwargs)]
        observation = next(
            event for event in events if event["event_type"] == "tool_contract_observed"
        )
        events.insert(2, json.loads(json.dumps(observation)))
        yield from (f"{json.dumps(event)}\n".encode() for event in _resequence_events(events))


class DriftSucceededTransport(GoldenTransport):
    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        events = [json.loads(line) for line in super().stream(**kwargs)]
        events = [event for event in events if event["event_type"] != "tool_event"]
        observation = next(
            event for event in events if event["event_type"] == "tool_contract_observed"
        )
        payload = observation["payload"]
        payload["status"] = "DRIFT"
        unhashed = {key: value for key, value in payload.items() if key != "observation_hash"}
        payload["observation_hash"] = canonical_json_sha256(unhashed)
        yield from (f"{json.dumps(event)}\n".encode() for event in _resequence_events(events))


@pytest.mark.parametrize(
    "transport",
    [MissingToolContractTransport(), DuplicateToolContractTransport(), DriftSucceededTransport()],
)
def test_worker_rejects_missing_duplicate_or_nonmatching_tool_contract(
    transport: GoldenTransport,
) -> None:
    client, _ = _client(transport)

    with pytest.raises(NonRetryableExecutionError) as raised:
        client.run(_request())

    assert raised.value.error_code == "runtime_protocol_error"


class RecoverTerminalTransport(GoldenTransport):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.digests: list[str] = []
        self.header_sets: list[dict[str, str]] = []

    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        self.calls += 1
        self.header_sets.append(dict(kwargs["headers"]))
        lines = list(super().stream(**kwargs))
        self.digests.append(self.request["request_digest"])
        yield from (lines[:-1] if self.calls == 1 else lines)


def test_worker_reconnects_once_with_same_invocation_to_recover_terminal() -> None:
    transport = RecoverTerminalTransport()
    issuer = _PrincipalTokenIssuer()
    client, _ = _client(transport, principal_token_issuer=issuer)
    request = replace(
        _request(),
        context=replace(
            _request().context,
            allowed_tools=["ones_work_item_search"],
            mcp_bindings=(
                McpRuntimeBinding(
                    server_code=ONES_MCP_SERVER_CODE,
                    tool_name="ones_work_item_search",
                    required_scope="mcp:ones-mcp:ones_work_item_search:invoke",
                    tool_schema_hash="c" * 64,
                ),
            ),
        ),
    )

    result = client.run(request)

    assert result.final_answer == "final answer"
    assert transport.calls == 2
    assert len(set(transport.digests)) == 1
    assert issuer.business_calls == [("job-1", ONES_MCP_SERVER_CODE)]
    assert len(transport.header_sets) == 2
    assert transport.header_sets[0] == transport.header_sets[1]
    assert transport.header_sets[0]["X-MCP-Principal-Token-Ones-Mcp"] == (
        "test-only-principal-token"
    )


class InterruptedInProgressTransport(GoldenTransport):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.digests: list[str] = []

    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        self.calls += 1
        lines = list(super().stream(**kwargs))
        self.digests.append(self.request["request_digest"])
        if self.calls == 1:
            yield lines[0]
        raise RetryableExecutionError(
            "runtime connection was lost",
            safe_message="Agent Runtime 通信失败",
            error_code="runtime_transport_error",
            diagnostics={"cancel_reason": "CLIENT_DISCONNECTED"},
        )


def test_observed_stream_never_advances_to_a_new_attempt_when_recovery_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InterruptedInProgressTransport()
    persisted_events: list[dict[str, Any]] = []
    client, _ = _client(transport, events=persisted_events)
    monkeypatch.setattr(
        "app.modules.agent.infrastructure.runtime_http_client.time.sleep",
        lambda _seconds: None,
    )

    with pytest.raises(NonRetryableExecutionError) as raised:
        client.run(_request())

    assert raised.value.error_code == "runtime_invocation_outcome_unknown"
    assert raised.value.diagnostics["runtime_events_observed"] == 1
    assert transport.calls == 1 + 12
    assert len(set(transport.digests)) == 1
    assert [event["sequence"] for event in persisted_events] == [1]
    assert transport.cancel_payload["invocation_id"] == "job-1.attempt-0"


class ReconnectFailureTransport(GoldenTransport):
    def __init__(self, *, cancel_reason: str) -> None:
        super().__init__()
        self.calls = 0
        self.cancel_reason = cancel_reason

    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        del kwargs
        self.calls += 1
        raise RetryableExecutionError(
            "runtime connection was lost",
            safe_message="Agent Runtime 通信失败",
            error_code="runtime_transport_error",
            diagnostics={"cancel_reason": self.cancel_reason},
        )
        yield b""  # pragma: no cover - keeps this a generator for the transport protocol


@pytest.mark.parametrize("reason", ["CLIENT_DISCONNECTED", "WORKER_TIMEOUT"])
def test_worker_cancels_same_invocation_when_terminal_reconnect_also_fails(
    reason: str,
) -> None:
    transport = ReconnectFailureTransport(cancel_reason=reason)
    client, _ = _client(transport)

    with pytest.raises(RetryableExecutionError) as raised:
        client.run(_request())

    assert raised.value.error_code == "runtime_transport_error"
    assert transport.calls == 2
    assert transport.cancel_payload == {
        "protocol_version": "1.5",
        "invocation_id": "job-1.attempt-0",
        "request_digest": transport.cancel_payload["request_digest"],
        "reason": reason,
    }
    assert len(transport.cancel_payload["request_digest"]) == 64


def test_worker_cancel_uses_same_invocation_digest_and_grant() -> None:
    transport = GoldenTransport()
    client, _ = _client(transport)

    result = client.cancel(_request(), "JOB_CANCELLED")

    assert result == {"status": "cancelled"}
    assert transport.cancel_payload["invocation_id"] == "job-1.attempt-0"
    assert len(transport.cancel_payload["request_digest"]) == 64


def test_runtime_client_rejects_missing_publication_or_model_binding() -> None:
    client, _ = _client(GoldenTransport())
    missing_publication = _request()
    missing_publication = replace(
        missing_publication,
        context=replace(missing_publication.context, publication_id=""),
    )

    with pytest.raises(NonRetryableExecutionError) as publication_error:
        client.run(missing_publication)
    assert publication_error.value.error_code == "runtime_publication_binding_missing"
