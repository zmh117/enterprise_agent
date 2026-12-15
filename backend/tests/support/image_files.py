"""按后端 Dockerfile 的阶段继承关系重建镜像中的 /app 文件，供隔离导入测试使用。"""

from pathlib import Path
import shlex
import shutil


ROOT = Path(__file__).resolve().parents[3]


def _app_copy_instructions(dockerfile: str, stage: str):
    stages = {}
    copies = []
    for line in dockerfile.splitlines():
        if line.startswith("FROM "):
            parent, _, name = line.removeprefix("FROM ").partition(" AS ")
            copies = stages.get(parent, []).copy()
            if name:
                stages[name] = copies
        elif line.startswith("COPY "):
            _, *sources, target = shlex.split(line)
            if target.startswith("/app/"):
                copies.append((sources, target))
    return stages[stage]


def copy_image_app(stage: str, app_dir: Path) -> None:
    dockerfile = (ROOT / "backend/Dockerfile").read_text(encoding="utf-8")
    for sources, target in _app_copy_instructions(dockerfile, stage):
        destination = app_dir / target.removeprefix("/app/")
        for pattern in sources:
            matches = list(ROOT.glob(pattern))
            assert matches, pattern
            for source in matches:
                if source.is_dir():
                    shutil.copytree(
                        source,
                        destination,
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"),
                    )
                else:
                    file = destination / source.name if target.endswith("/") else destination
                    file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, file)
