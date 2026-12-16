"""仅在无网络、无凭据的临时 Runtime 容器内运行，使用回环地址提供合成模型响应。"""

import asyncio
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from types import SimpleNamespace
from tempfile import TemporaryDirectory

from app.modules.agent.domain.runtime import ToolCallBudget
from app.python_runtime.claude_client import load_claude_agent_sdk, streaming_user_prompt
from app.python_runtime.source_branches import SourceBranches
from app.python_runtime.code_source_mount import CodeSourceMount
from app.python_runtime.turn_budget import TurnBudget
from app.python_runtime.sdk_event_normalizer import SdkEventNormalizer, sdk_message_type
from app.python_runtime import branch_contract as contract
from app.python_runtime.knowledge_mcp_bridge import KnowledgeMcpBridge
from app.python_runtime.mcp_config import _code_source_hook_options
from app.shared.knowledge_tool_contracts import KNOWLEDGE_TOOL_CONTRACTS
from app.shared.tool_contract import tool_schema_hash
from app.python_runtime.job_sandbox import JobSandboxManager

model = "claude-sonnet-4-6"
mode = os.getenv("PROBE_MODE", "parallel")
counter = 0
running = peak = 0
lock = threading.Lock()
seen = []


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @staticmethod
    def tool_request(parent, guided, step, data):
        name = contract.SDK_NAME if parent else "Read"
        args = (
            {
                "branches": [
                    {"topic": "conditions", "symbol": "Review"},
                    {"topic": "failure", "symbol": "Publish"},
                ]
            }
            if parent
            else {"file_path": "source/src/Review.cpp", "offset": 1, "limit": 1}
        )
        if guided and step < 2:
            name = "Read"
            source = ("Review", "Publish")[step]
            args = {"file_path": f"source/src/{source}.cpp", "offset": 1, "limit": 1}
        if guided and step == 2:
            content = json.dumps(data["messages"], ensure_ascii=False)
            assert "宿主并行判定" in content and contract.SDK_NAME in content
        tool_id = f"toolu_parent{step}" if guided else "toolu_same"
        return name, args, tool_id

    def do_POST(self):
        global counter, running, peak
        data = json.loads(self.rfile.read(int(self.headers["content-length"])))
        with lock:
            counter += 1
            n = counter
        tools = {t.get("name") for t in data.get("tools", [])}
        parent = contract.SDK_NAME in tools
        first = not any(m["role"] == "assistant" for m in data["messages"])
        seen.append((parent, first, len(tools)))
        if not parent:
            assert tools and tools <= set(contract.READS), sorted(tools)
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.35)
            with lock:
                running -= 1
        guided = parent and mode == "guided"
        step = sum(m["role"] == "assistant" for m in data["messages"])
        if (guided and step <= 2) or first:
            name, args, tool_id = self.tool_request(parent, guided, step, data)
            block = {"type": "tool_use", "name": name, "id": tool_id, "input": {}}
            change = {"type": "input_json_delta", "partial_json": json.dumps(args)}
        else:
            content = json.dumps(data["messages"])
            proof = "branch1_proof" if "branch1_proof" in content else "branch2_proof"
            if not parent:
                assert proof in content
            elif not all(s in content for s in ("branch1_proof", "branch2_proof")):
                seen.append(("missing", "预算" in content, "error" in content))
            result = (
                "ok"
                if parent
                else json.dumps(
                    {
                        "conclusion": "confirmed",
                        "conditions": "open",
                        "exceptions": "deny",
                        "unknowns": "",
                        "evidence_ids": [proof],
                    }
                )
            )
            block = {"type": "text", "text": ""}
            change = {"type": "text_delta", "text": result}
        message = {
            "id": "msg_synthetic_" + str(n),
            "type": "message",
            "model": model,
            "role": "assistant",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 12, "output_tokens": 1},
        }

        def event(kind, **kwargs):
            return (
                "event: " + kind + "\ndata: " + json.dumps({"type": kind, **kwargs}) + "\n\n"
            ).encode()

        out = event("message_start", message=message)
        out += event("content_block_start", index=0, content_block=block)
        out += event("content_block_delta", index=0, delta=change)
        out += event("content_block_stop", index=0)
        out += event(
            "message_delta",
            delta={
                "stop_reason": "tool_use" if block["type"] == "tool_use" else "end_turn",
                "stop_sequence": None,
            },
            usage={"output_tokens": 10},
        )
        out += event("message_stop")
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        try:
            self.wfile.write(out)
        except BrokenPipeError:
            pass


async def run(root):  # noqa: PLR0915
    sdk = load_claude_agent_sdk()
    sandbox = JobSandboxManager(root / "sandbox").create("job_synthetic")
    src = root / "tree"
    (src / "src").mkdir(parents=True)
    (src / "src" / "Review.cpp").write_text("int review;\n")
    (src / "src/Publish.cpp").write_text("int review;\n")
    grant = {"analysis_id": "local", "allowed_paths": ["src"], "revision": 7}

    def check(v):
        if v["action"] == "evidence":
            return {"evidence_id": v["evidence"]["tool_call_id"][:7] + "_proof", "svn_revision": 7}
        return dict(grant)

    mount = CodeSourceMount(root=src, capability={}, check=check)
    mount.sandbox = sandbox
    sandbox.source_mount = mount
    mount.grant = grant
    mount.answers.analyses["local"] = {}
    mount.reader = SimpleNamespace(
        root=src, read=lambda *_: {"text": "int review;\n", "line_start": 1, "line_end": 1}
    )
    recorder = SimpleNamespace(
        audit={"usage": {}, "model_requests": []}, observe_code_tool_events=lambda _: None
    )
    batch = SourceBranches(
        mount=mount,
        sdk=sdk,
        binding=SimpleNamespace(model=model, effort_level="high"),
        turns=TurnBudget(16, 40, contract.READS),
        budget=ToolCallBudget(40),
        audit=SdkEventNormalizer(),
        recorder=recorder,
        tool_events=[],
        limits=SimpleNamespace(max_tool_response_chars=2000),
        deadline=time.monotonic() + 130,
    )
    if mode == "serial":
        lock = asyncio.Lock()
        original = batch._run

        async def serial(*args):
            async with lock:
                return await original(*args)

        batch._run = serial
    mount.parallel = batch
    bridge = KnowledgeMcpBridge(
        sdk=sdk,
        url="http://127.0.0.1:1",
        headers={},
        frozen={
            k: tool_schema_hash(KNOWLEDGE_TOOL_CONTRACTS[k].input_schema)
            for k in contract.DEPENDENCIES
        },
        timeout=130,
        source_guard=mount,
    )

    async def allow(name, args, ctx):
        if name == contract.SDK_NAME:
            return sdk.permission_allow(updated_input=args)
        return sdk.permission_deny(message="denied")

    extra = {}
    if mode == "guided":
        context = SimpleNamespace(
            mcp_bindings=[], effective_tool_names=("Read", contract.SDK_NAME), timeout_seconds=120
        )
        hooks = _code_source_hook_options(sdk, sandbox, context, batch.budget)["hooks"]
        extra["hooks"] = {
            key: hooks[key] for key in ("PreToolUse", "PostToolUse", "PostToolUseFailure")
        }
    options = sdk.options(
        **extra,
        model=model,
        tools=["Read"] if mode == "guided" else [],
        allowed_tools=[],
        permission_mode="default",
        can_use_tool=allow,
        mcp_servers={"knowledge_mcp": bridge.server},
        strict_mcp_config=True,
        system_prompt="Synthetic SDK test",
        setting_sources=[],
        skills=[],
        cwd=sandbox.path,
        max_turns=5,
        include_partial_messages=True,
        extra_args={"no-session-persistence": None},
    )
    if mode == "cancel":
        call = asyncio.create_task(
            batch.dispatch(
                {
                    "branches": [
                        {"topic": "conditions", "symbol": "Review"},
                        {"topic": "failure", "symbol": "Publish"},
                    ]
                },
                time.monotonic() + 120,
            )
        )
        async with asyncio.timeout(10):
            while peak < 2:
                await asyncio.sleep(0.01)
        stopped = time.monotonic()
        await batch.stop()
        await bridge.close()
        assert call.cancelled() and not mount.pending and not batch.active
        assert not list((sandbox.path / "tmp").glob("branch-*"))
        print(
            "cancel_ms",
            int((time.monotonic() - stopped) * 1000),
            "active",
            batch.active,
            "tools",
            batch.budget.attempted,
        )
        sandbox.cleanup()
        return
    start = time.monotonic()
    try:
        async with asyncio.timeout(35):
            async for item in sdk.query(
                prompt=streaming_user_prompt("Synthetic check"), options=options
            ):
                if sdk_message_type(item) == "result":
                    print("parent_error", item.is_error)
    finally:
        await batch.stop()
        await bridge.close()
        print(
            "elapsed_ms",
            int((time.monotonic() - start) * 1000),
            "parallel",
            peak,
            "requests",
            seen,
            "branches",
            batch.summary,
            "tools",
            batch.budget.attempted,
        )
        print(
            "peak_mib",
            int(Path("/sys/fs/cgroup/memory.peak").read_text()) // 1048576,
            "tmp_bytes",
            sandbox.usage()[0],
            "pending",
            len(mount.pending),
        )
        sandbox.cleanup()
    assert len(batch.summary) == 2 and all(c["status"] == "verified" for c in batch.summary)
    assert peak == (1 if mode == "serial" else 2) and not mount.pending
    if mode == "guided":
        print("decision", batch.decision)
        assert batch.decision["hints"] == 1 and batch.decision["requests"] == 1
    assert len(seen) == (8 if mode == "guided" else 6)


if __name__ == "__main__":
    assert not Path("/proc/net/route").read_text().splitlines()[1:]
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ.update(
            HOME=tmp,
            CLAUDE_CONFIG_DIR=tmp + "/config",
            ANTHROPIC_BASE_URL="http://127.0.0.1:" + str(server.server_port),
            ANTHROPIC_AUTH_TOKEN="synthetic",
            ANTHROPIC_MODEL=model,
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            CODE_INVESTIGATION_BRANCHES="2",
            CLAUDE_CODE_SKIP_PROMPT_HISTORY="1",
        )
        asyncio.run(run(root))
