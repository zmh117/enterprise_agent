"""合成约 128 MiB 的授权 SVN 工作集，对比首次、重复、合并与正则检索。"""

from hashlib import sha1
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import sqlite3

from app.python_runtime.code_source_search import SourceSearchBatch, search_options
from app.python_runtime.job_sandbox import JobSandboxManager
from backend.tests.support.code_search_fixture import make_reader


def populate(reader):
    with sqlite3.connect(reader.root / ".svn/wc.db") as db:
        db.execute("CREATE INDEX node_key ON NODES(local_relpath)")
        db.execute("CREATE INDEX actual_key ON ACTUAL_NODE(local_relpath)")
        for i in range(7122):
            path = f"src/Module{i:04}.cpp"
            extra = {4: "first_condition", 7071: "next_condition"}.get(i, "")
            raw = (
                f"// {i}\n"
                + "void synthetic_function(int v) { do_work(v); }\n" * 400
                + f"// {extra}\n"
            ).encode()
            checksum = sha1(raw).hexdigest()
            pristine = reader.root / f".svn/pristine/{checksum[:2]}/{checksum}.svn-base"
            pristine.parent.mkdir(parents=True, exist_ok=True)
            pristine.write_bytes(raw)
            (reader.root / path).write_bytes(raw)
            db.execute(
                "INSERT INTO NODES(local_relpath,repos_path,kind,checksum) VALUES(?,?,'file',?)",
                (path, "trunk/" + path, "$sha1$" + checksum),
            )


def main():
    with TemporaryDirectory(prefix="source-index-") as td:
        root = Path(td).resolve()
        reader = make_reader(root / "sources")
        sandbox = JobSandboxManager(root / "jobs").create("synthetic-job")
        populate(reader)
        try:
            for label, pattern, expected in (
                ("cold", "first_condition", [4]),
                ("warm", "next_condition", [7071]),
                ("merged", "first_condition|next_condition", [4, 7071]),
                ("regex", r"(first|next)_conditio[n]", [4, 7071]),
            ):
                batch = SourceSearchBatch(
                    sandbox, reader, search_options({"pattern": pattern, "glob": "*.cpp"})
                )
                start = perf_counter()
                try:
                    batch.prepare("src")
                    assert not batch.stopped_reason and not batch.skipped and batch.scanned == 7124
                    assert {Path(x).name for x in batch.paths.values()} == {
                        f"Module{n:04}.cpp" for n in expected
                    }
                finally:
                    batch.close()
                elapsed = perf_counter() - start
                assert sandbox.usage() == (0, 0)
                print(
                    label,
                    round(elapsed, 3),
                    batch.scanned,
                    batch.scan_bytes,
                    getattr(batch, "reused_files", 0),
                    batch._sequence,
                    flush=True,
                )
        finally:
            sandbox.cleanup()


if __name__ == "__main__":
    main()
