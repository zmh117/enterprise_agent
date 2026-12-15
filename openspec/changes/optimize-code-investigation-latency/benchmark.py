"""Synthetic-only repeatable search preparation and cleanup benchmark."""

from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
import sqlite3

from app.python_runtime.code_checkout_reader import CodeCheckoutReader
from app.python_runtime.code_source_search import SourceSearchBatch, search_options
from app.python_runtime.job_sandbox import JobSandboxManager
from backend.tests.support.code_search_fixture import add_file, make_reader

TERMS = ("performance_demo_target", "secondary_demo_target")


def trial(reader, sandbox, terms):
    matched = set()
    started = perf_counter()
    for term in terms:
        batch = SourceSearchBatch(
            sandbox, reader, search_options({"pattern": term, "glob": "*.cpp"})
        )
        try:
            batch.prepare("src")
            assert batch.scanned == 512 and not batch.stopped_reason and not batch.skipped
            matched.update(Path(p).name for p in batch.paths.values())
        finally:
            batch.close()
    elapsed = perf_counter() - started
    assert matched == {"Module505.cpp", "Module488.cpp"}
    assert sandbox.usage() == (0, 0)
    return elapsed


def main():
    with TemporaryDirectory(prefix="synthetic-search-") as td:
        root = Path(td).resolve()
        fixture = make_reader(root / "sources")
        for i in range(510):
            extra = {505: TERMS[0], 488: TERMS[1]}.get(i)
            content = f"// Demo {i}\n" + "void sample() {}\n" * 520
            if extra:
                content += f"void {extra}() {{}}\n"
            add_file(fixture, f"src/Module{i:03}.cpp", content.encode())
        with sqlite3.connect(fixture.root / ".svn/wc.db") as conn:
            conn.execute("CREATE INDEX node_key ON NODES(local_relpath)")
            conn.execute("CREATE INDEX actual_key ON ACTUAL_NODE(local_relpath)")
        sandbox = JobSandboxManager(root / "jobs").create("synthetic-job")
        try:
            for terms in (TERMS, ("|".join(TERMS),)):
                cold, warm = [], []
                for _ in range(3):
                    reader = CodeCheckoutReader(root / "sources", fixture.grant)
                    cold.append(trial(reader, sandbox, terms))
                    warm.append(trial(reader, sandbox, terms))
                print(
                    f"queries={len(terms)} fresh_s={median(cold):.3f} repeat_s={median(warm):.3f}"
                )
        finally:
            sandbox.cleanup()


if __name__ == "__main__":
    main()
