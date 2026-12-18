"""Offline Docker probe for a *fresh disposable* /volume. See docs/svn-source-index.md."""

import asyncio
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from threading import Event, Thread

from app.modules.knowledge.infrastructure import code_source_index as index
from app.modules.knowledge.infrastructure.code_checkout_reader import CodeCheckoutReader

ROOT = Path("/volume")
WC = ROOT / "checkout"
STATE = ROOT / "probe.json"
MODE = sys.argv[1]
clock = time.perf_counter


def svn(*args):
    return subprocess.check_output(
        ["svn", "--config-dir", "/tmp/config", "--non-interactive", *args], text=True
    ).strip()


def initialize():
    from app.modules.knowledge.infrastructure.code_checkout_identity import persistent_identity

    repo = ROOT / "repo"
    src = ROOT / "initial/src"
    src.mkdir(parents=True)
    (src / "Weight.hpp").write_text(
        "enum State { Hold, Done };\nclass Weight { public: bool accept(int qty); bool accept(double qty); };\n"
    )
    (src / "Weight.cpp").write_text(
        'bool Weight::accept(int qty) {\n if (strictMode && qty>limit) throw "称重超出范围";\n return true;\n}\n'
    )
    (src / "actions.js").write_text("function submitWeight() { return api.accept(qty); }\n")
    (src / "view.vue").write_text("<button @click='submitWeight'>提交称重</button>\n")
    (src / "--options=unsafe.cpp").write_text("int decoy;\n")
    (src.parent / ".ctags").write_text("--output-format=u-ctags\n")
    for i in range(600):
        (src / f"unit{i:04}.cpp").write_text(
            f"int common{i}() {{ return {i}; }}\n"
            + "// configurable rule under review for this module\n" * 900
        )
    subprocess.run(["svnadmin", "create", repo], check=True)
    branch = repo.as_uri() + "/trunk"
    svn("import", src.parent, branch, "-m", "fixture")
    svn("checkout", "-r1", branch, WC)
    return dict(
        checkout_id="probe",
        generation=1,
        revision=1,
        source_id="fixture",
        physical_key=persistent_identity(WC, create=True),
        directory=WC.name,
        allowed_paths=["src"],
        selected_paths=[""],
        branch_path="trunk",
        repository_uuid=svn("info", "--show-item", "repos-uuid", WC),
    )


def sync():
    from app.modules.knowledge.infrastructure import code_source_index_builder as builder

    os.umask(0o027)
    g = initialize() if MODE == "create" else json.loads(STATE.read_text())
    if MODE == "update":
        svn("move", WC / "src/unit0001.cpp", WC / "src/renamed.cpp")
        (WC / "src/Weight.cpp").write_text("bool Weight::accept(int qty) { return changedRule; }\n")
        svn("commit", WC, "-m", "fixture2")
    if MODE in {"update", "back"}:
        g["revision"] = 2 if MODE == "update" else 1
        g["generation"] += 1
        svn("update", "-r", str(g["revision"]), WC)
    if MODE == "rebuild":
        g.pop("source_index_sha256", None)
    peak_bytes = 0
    finished = Event()

    def sample():
        nonlocal peak_bytes
        while not finished.wait(0.02):
            try:
                peak_bytes = max(
                    peak_bytes,
                    sum(
                        p.stat().st_size for p in (ROOT / ".source-index").rglob("*") if p.is_file()
                    ),
                )
            except FileNotFoundError:
                continue

    sampler = Thread(target=sample, daemon=True)
    sampler.start()
    before = clock()
    sha = builder.refresh(
        ROOT,
        dict(g, id=g["checkout_id"], relative_dir=g["directory"]),
        dict(g, operative_revision=g["revision"], branch_path="/trunk"),
        lambda: False,
        180,
    )
    elapsed = clock() - before
    finished.set()
    sampler.join()
    assert sha
    peak_bytes = max(
        peak_bytes,
        sum(p.stat().st_size for p in (ROOT / ".source-index").rglob("*") if p.is_file()),
    )
    g["source_index_sha256"] = sha
    STATE.write_text(json.dumps(g))
    with index.open_snapshot(ROOT, g, lambda: None) as db:
        counts = db.execute("SELECT files,covered,parsed FROM index_metadata").fetchone()
        symbols = db.execute(
            "SELECT name,role FROM source_symbols WHERE name IN ('State','accept','submitWeight')"
        ).fetchall()
        print(
            MODE,
            index.FORMAT[0],
            counts,
            round(elapsed, 3),
            "s",
            sum(p.stat().st_size for p in index.directory(ROOT, "probe").glob("*.db")),
            "bytes",
            "sampled_peak_bytes",
            peak_bytes,
        )
        assert counts[2] >= 604 and symbols.count(("accept", "declaration")) == 2
        assert ("accept", "definition") in symbols and ("State", "definition") in symbols
        assert any(row[0] == "submitWeight" for row in symbols)


async def grep(mount, pattern, scope):
    begin = clock()
    args = await mount.before_native(
        "Grep",
        dict(pattern=pattern, path="source/" + scope, output_mode="content", **{"-C": 1}),
        "probe",
    )
    batch = mount.searches["probe"]
    try:
        prepared = clock()
        result = subprocess.run(
            [
                "rg",
                "--sort",
                "path",
                "--with-filename",
                "--line-number",
                "--no-heading",
                "--color",
                "never",
                "-C1",
                "--",
                pattern,
                args["path"],
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode in (0, 1)
        rendered = await mount.after_native("probe", {"filenames": [], "content": result.stdout})
        data = rendered["hookSpecificOutput"]["updatedToolOutput"]
        diff = (data, batch.locations, batch.stopped_reason)
    finally:
        if "probe" in mount.pending:
            await mount.failed("probe")
    return diff, dict(
        ms=1000 * (clock() - begin),
        prepare=1000 * (prepared - begin),
        wait=mount._metrics["probe"]["lock_wait_ms"],
        files=batch.scanned,
        size=batch.scan_bytes,
        reused=batch.reused_files,
        **batch.navigation_metrics,
    )


def stats(rows):
    result = {}
    for key in rows[0]:
        values = sorted(r[key] for r in rows)
        result[key] = [round(statistics.median(values), 2), round(values[28], 2)]
    return result


async def cancel(mount):
    sandbox = mount.sandbox
    task = asyncio.create_task(
        mount.before_native("Grep", dict(pattern="common", path="source/src"), "node-a")
    )
    async with asyncio.timeout(5):
        while not mount.searches and not task.done():
            await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert not mount.pending and not mount.search_lock.locked()
    assert not mount.searches and sandbox.usage() == (0, 0)
    print("cancel drained")


async def compare_case(sandbox, g, name, pattern, scope):
    from app.python_runtime.code_source_mount import CodeSourceMount

    pair = [CodeSourceMount(root=ROOT, capability={}, check=lambda _: dict(g)) for _ in range(2)]
    for mount in pair:
        mount.reader, mount.grant, mount.sandbox = (
            CodeCheckoutReader(ROOT, g),
            g,
            sandbox,
        )
    samples = [[], []]
    for i in range(31 if MODE in {"benchmark", "baseline"} else 1):
        outputs = []
        costs = {}
        for on in (i % 2, 1 - i % 2):
            os.environ["CODE_SOURCE_INDEX_ENABLED"] = str(on)
            result, metrics = await grep(pair[on], pattern, scope)
            outputs.append(result)
            costs[on] = (metrics["files"], metrics["size"])
            if name in {"call", "alternatives"}:
                assert len(result[1]) == (1 if name == "call" else 3)
                if on and MODE != "baseline":
                    assert metrics.get("pattern_kind") == 2 and metrics.get("index_used") == 1
            if name == "short" and on:
                if MODE == "baseline":
                    assert metrics.get("index_fallback") == 1
                else:
                    assert metrics.get("pair_used") == 1 and metrics.get("output_truncated") == 0
            if name == "rare":
                assert bool(result[1]) == (g["revision"] == 1)
            if name in {"rare", "none"} and on:
                assert metrics.get("index_used") == 1, metrics
            if i:
                samples[on].append(metrics)
            else:
                print(name, on, "cold", metrics)
        assert outputs[0] == outputs[1], name
        if name in {"call", "alternatives"} and MODE != "baseline":
            assert all(a < b for a, b in zip(costs[1], costs[0], strict=True)), costs
        if name == "short":
            if MODE == "baseline":
                assert costs[1] == costs[0]
            else:
                assert all(a < b for a, b in zip(costs[1], costs[0], strict=True))
    if samples[0]:
        print(name, "warm", *[stats(rows) for rows in samples])


async def runtime():
    from app.python_runtime.code_source_mount import CodeSourceMount
    from app.python_runtime.job_sandbox import JobSandboxManager
    from app.python_runtime.source_lookup import lookup

    g = dict(json.loads(STATE.read_text()), analysis_id="probe")
    assert not os.access(index.directory(ROOT, "probe"), os.W_OK)
    reader = CodeCheckoutReader(ROOT, g)
    t = clock()
    matches = lookup(reader, {"name": "accept"}, lambda: False)
    assert len(matches["matches"]) == 3 and matches["status"] == "partial", matches["status"]
    print("symbol cold ms", round(1000 * (clock() - t), 2))
    assert (WC / "src/renamed.cpp").is_file() == (g["revision"] == 2)
    assert ("changedRule" in reader.verified_text("src/Weight.cpp")["text"]) == (g["revision"] == 2)
    times = []
    for _ in range(30):
        t = clock()
        assert lookup(reader, {"name": "accept"}, lambda: False) == matches
        times.append(dict(ms=1000 * (clock() - t)))
    print("symbol warm", stats(times))
    cases = [
        ("rare", "称重超出范围|strictMode", "src"),
        ("none", "notFoundHere", "src"),
        ("common", "common", "src"),
        ("small", "submitWeight", "src/actions.js"),
        ("call", r"\bsubmitWeight\s*\(", "src"),
        ("alternatives", r"\bsubmitWeight\b|\bWeight::accept\b", "src"),
        ("short", "称重", "src"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        sandbox = JobSandboxManager(Path(tmp) / "jobs").create("index-probe")
        try:
            if MODE == "cancel":
                mount = CodeSourceMount(root=ROOT, capability={}, check=lambda _: dict(g))
                mount.reader, mount.grant, mount.sandbox = reader, g, sandbox
                await cancel(mount)
                return
            for name, pattern, scope in cases:
                await compare_case(sandbox, g, name, pattern, scope)
        finally:
            sandbox.cleanup()


if __name__ == "__main__":
    if MODE in {"create", "update", "back", "rebuild"}:
        sync()
    else:
        asyncio.run(runtime())
    print("peak KiB", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
