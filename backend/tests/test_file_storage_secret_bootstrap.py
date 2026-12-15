from __future__ import annotations

from pathlib import Path
import secrets

import pytest

from app.cli import bootstrap_file_storage_secrets as bootstrap
from app.cli.bootstrap_file_storage_secrets import (
    FileStorageSecretBootstrapError,
    FileStorageSecretConflict,
    _read_secret,
    bootstrap_secret,
)
from app.shared.config import Settings
from app.shared.database import Database, default_migrations_dir
from app.shared.migrations import Migrator


class _Repository:
    def __init__(self) -> None:
        self.existing: dict[str, object] | None = None

    def get_platform_secret_by_code(self, code: str) -> dict[str, object] | None:
        del code
        return self.existing


class _Provider:
    def __init__(self) -> None:
        self.repository = _Repository()
        self.value = ""
        self.created: list[dict[str, object]] = []

    def create_secret(self, **values: object) -> None:
        self.created.append(values)
        self.value = str(values["value"])
        self.repository.existing = {"status": "enabled"}

    def resolve(self, ref: str) -> str:
        del ref
        return self.value


def test_local_file_storage_secret_bootstrap_creates_then_preserves() -> None:
    provider = _Provider()
    assert bootstrap_secret(provider, code="minio-file-access-key", value="local-access") == (
        "created"
    )
    assert provider.created[0]["purpose"] == "local-compose-file-storage-bootstrap"
    assert bootstrap_secret(provider, code="minio-file-access-key", value="local-access") == (
        "preserved"
    )
    assert len(provider.created) == 1

    with pytest.raises(FileStorageSecretConflict, match="explicit rotation"):
        bootstrap_secret(provider, code="minio-file-access-key", value="changed-access")
    assert provider.value == "local-access"
    assert len(provider.created) == 1


def test_local_file_storage_secret_file_must_be_owner_only(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("protected-value", encoding="utf-8")
    secret.chmod(0o400)
    assert _read_secret(str(secret), label="test secret") == "protected-value"

    secret.chmod(0o644)
    with pytest.raises(FileStorageSecretBootstrapError, match="owner-only"):
        _read_secret(str(secret), label="test secret")


def test_migrator_rejects_changed_pair_without_rotating_or_logging(tmp_path, monkeypatch, capsys):
    settings = Settings(
        database_dsn=f"sqlite:///{tmp_path / 'platform.db'}",
        app_config_master_key=secrets.token_hex(32),
        environment="test",
    )
    db = Database(settings.database_dsn)
    try:
        Migrator(db, default_migrations_dir(), migrator_build="file-storage-test").run()
    finally:
        db.close()
    monkeypatch.setattr(bootstrap, "load_settings", lambda: settings)
    monkeypatch.setenv("FILE_STORAGE_SECRET_BOOTSTRAP_ENABLED", "true")
    pair = {"ACCESS_KEY": secrets.token_hex(10), "SECRET_KEY": secrets.token_hex(20)}
    for name, value in pair.items():
        path = tmp_path / name
        path.write_text(value)
        path.chmod(0o400)
        monkeypatch.setenv(f"FILE_STORAGE_BOOTSTRAP_{name}_FILE", str(path))
    assert bootstrap.main() == 0
    for name in pair:
        changed = tmp_path / f"changed_{name}"
        changed.write_text(secrets.token_hex(10))
        changed.chmod(0o400)
        with monkeypatch.context() as patch:
            patch.setenv(f"FILE_STORAGE_BOOTSTRAP_{name}_FILE", str(changed))
            assert bootstrap.main() == 1
        log = capsys.readouterr()
        assert "PLATFORM_SECRETS_DIR" in log.out
        assert all(
            value not in log.out + log.err for value in (*pair.values(), changed.read_text())
        )
        assert bootstrap.main() == 0
        assert "access_key=preserved secret_key=preserved" in capsys.readouterr().out
