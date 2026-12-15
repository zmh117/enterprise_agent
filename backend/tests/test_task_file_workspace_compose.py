from __future__ import annotations

from pathlib import Path

import re

import yaml


ROOT = Path(__file__).resolve().parents[2]


def _compose() -> dict[str, object]:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def test_compose_has_one_file_service_one_attachment_consumer_and_separate_processing_pair() -> (
    None
):
    compose = _compose()
    services = compose["services"]

    assert "file-service" in services
    assert services["file-service"]["build"]["target"] == "file-service"
    assert "file-worker" in services
    assert services["file-worker"]["command"] == [
        "python",
        "-m",
        "app.workers.file_worker",
    ]
    assert "attachment-worker" not in services
    assert "file-mcp" not in services
    assert "docling-server" not in services
    assert "docling-serve" in services
    assert "file-processing-worker" in services
    assert services["file-processing-worker"]["command"] == [
        "python",
        "-m",
        "app.workers.file_processing_worker",
    ]

    attachment_consumers = [
        name
        for name, service in services.items()
        if service.get("command")
        in (
            ["python", "-m", "app.workers.file_worker"],
            ["python", "-m", "app.workers.attachment_worker"],
        )
    ]
    assert attachment_consumers == ["file-worker"]


def test_minio_credentials_and_connections_stop_at_file_service_boundary() -> None:
    compose = _compose()
    services = compose["services"]
    compose_text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    retired_prefix = "S" + "3_"
    assert not re.search(rf"(?<![A-Z0-9_]){retired_prefix}", compose_text)
    assert not re.search(rf"(?<![A-Z0-9_]){retired_prefix}", env_example)

    for name in ("minio", "minio-init"):
        service = services[name]
        assert service["environment"]["APP_ENV"] == "${APP_ENV:-local}"
        assert service["environment"]["MINIO_ROOT_USER"] == ("${MINIO_ROOT_USER:-enterprise_agent}")
        assert service["environment"]["MINIO_ROOT_PASSWORD"] == (
            "${MINIO_ROOT_PASSWORD:-enterprise_agent_change_me}"
        )
        command = " ".join(service["command"])
        if name == "minio-init":
            command = (ROOT / "scripts/init_minio_bucket.sh").read_text()
        assert "unsafe MinIO credentials for non-local APP_ENV" in command
        assert "exit 1" in command

    for secret in ("file_storage_bootstrap_access_key", "file_storage_bootstrap_secret_key"):
        assert "file" in compose["secrets"][secret]
    for name, service in services.items():
        if name not in {"minio", "minio-init", "evidence-bucket-init"}:
            assert "MINIO_ROOT_PASSWORD" not in service.get("environment", {})
        if name not in {"evidence-loki", "evidence-bucket-init"}:
            assert "AWS_SECRET_ACCESS_KEY" not in service.get("environment", {})
            assert "BROWSER_EVIDENCE_STORAGE_ENV_FILE" not in str(service.get("env_file", []))
            assert "evidence-storage-identity" not in str(service.get("volumes", []))
        else:
            mount = "evidence-storage-identity:/run/evidence-identity"
            assert (mount + ":ro" if name == "evidence-loki" else mount) in service["volumes"]
            assert service["env_file"] == [
                "${BROWSER_EVIDENCE_STORAGE_ENV_FILE:-./services/browser_evidence/storage.env.template}"
            ]
    migrator = services["migrator"]
    assert {
        "app_config_master_key",
        "file_storage_bootstrap_access_key",
        "file_storage_bootstrap_secret_key",
    } <= set(migrator["secrets"])
    assert "bootstrap_file_storage_secrets" in migrator["command"][-1]

    file_environment = services["file-service"]["environment"]
    assert file_environment["FILE_STORAGE_ACCESS_KEY_REF"].startswith(
        "${FILE_STORAGE_ACCESS_KEY_REF:-secret://platform/"
    )
    assert file_environment["FILE_STORAGE_SECRET_KEY_REF"].startswith(
        "${FILE_STORAGE_SECRET_KEY_REF:-secret://platform/"
    )
    assert file_environment["FILE_STORAGE_BUCKET"] == ("${FILE_STORAGE_BUCKET:-agent-files}")
    assert "FILE_STORAGE_LEGACY_ATTACHMENT_BUCKET" not in file_environment
    assert "MINIO_ROOT_USER" not in file_environment
    assert "MINIO_ROOT_PASSWORD" not in file_environment

    for name in (
        "agent-worker",
        "python-agent-runtime-a",
        "python-agent-runtime-b",
        "file-worker",
        "delivery-dispatch-worker",
        "admin-web",
    ):
        service = services[name]
        environment = service.get("environment", {})
        assert "MINIO_ROOT_USER" not in environment, name
        assert "MINIO_ROOT_PASSWORD" not in environment, name
        assert "FILE_STORAGE_LEGACY_ATTACHMENT_BUCKET" not in environment, name
        assert "minio" not in service.get("depends_on", {}), name

    minio_init = services["minio-init"]
    assert "agent-attachments" not in str(minio_init)
    assert "FILE_STORAGE_LEGACY_ATTACHMENT_BUCKET" not in minio_init["environment"]


def test_file_identity_registration_requires_migration_and_is_read_only_at_runtime() -> None:
    services = _compose()["services"]
    minio_init = services["minio-init"]
    assert minio_init["depends_on"]["migrator"]["condition"] == "service_completed_successfully"
    assert minio_init["command"] == ["files"]
    mount = "file-storage-identity:/run/file-storage-identity"
    assert mount in minio_init["volumes"]
    assert mount + ":ro" in services["file-service"]["volumes"]
    assert services["file-service"]["depends_on"]["minio-init"]["condition"] == (
        "service_completed_successfully"
    )


def test_default_browser_evidence_uses_private_http_services() -> None:
    compose = _compose()
    services = compose["services"]
    assert services["evidence-loki"]["image"].startswith("grafana/loki@sha256:")
    assert services["evidence-loki"].get("pull_policy") != "never"
    assert services["api-server"]["environment"]["BROWSER_EVIDENCE_WRITE_URL"] == (
        "http://evidence-alloy:3500"
    )
    assert services["api-server"]["environment"]["BROWSER_EVIDENCE_READ_URL"] == (
        "http://evidence-loki:3100"
    )
    assert compose["networks"]["evidence-ingress"]["internal"] is True
    assert compose["networks"]["evidence-objects"]["internal"] is True
    assert set(services["evidence-loki"]["networks"]) == {"evidence-ingress", "evidence-objects"}
    assert services["evidence-alloy"]["networks"] == ["evidence-ingress"]
    assert {
        name
        for name, service in services.items()
        if "evidence-ingress" in service.get("networks", [])
    } == {"api-server", "evidence-alloy", "evidence-loki"}
    assert (
        services["evidence-bucket-init"]["depends_on"]["file-service"]["condition"]
        == "service_healthy"
    )
    for name in ("evidence-alloy", "evidence-loki", "evidence-bucket-init"):
        assert not services[name].get("profiles")
        assert not services[name].get("ports")


def test_only_file_workspace_infrastructure_defines_the_minio_client() -> None:
    adapters = []
    for path in (ROOT / "backend" / "app").rglob("*.py"):
        if "boto3.client(" in path.read_text(encoding="utf-8"):
            adapters.append(path.relative_to(ROOT).as_posix())
    assert adapters == ["backend/app/modules/file_workspace/storage.py"]


def test_worker_identity_bootstrap_is_role_separated_and_file_service_is_hardened() -> None:
    services = _compose()["services"]
    file_service = services["file-service"]
    file_worker = services["file-worker"]
    delivery_worker = services["delivery-dispatch-worker"]
    processing_worker = services["file-processing-worker"]

    assert file_service["read_only"] is True
    assert file_service["cap_drop"] == ["ALL"]
    assert file_service["security_opt"] == ["no-new-privileges:true"]
    assert set(file_service["secrets"]) == {
        "app_config_master_key",
        "principal_jwks",
    }
    assert "file_worker_bootstrap_token" in file_worker["secrets"]
    assert "delivery_worker_bootstrap_token" not in file_worker["secrets"]
    assert "delivery_worker_bootstrap_token" in delivery_worker["secrets"]
    assert "file_worker_bootstrap_token" not in delivery_worker["secrets"]
    assert set(processing_worker["secrets"]) == {
        "file_processing_worker_bootstrap_token",
        "docling_api_key",
    }
    assert "file_worker_bootstrap_token" not in processing_worker["secrets"]
    assert "delivery_worker_bootstrap_token" not in processing_worker["secrets"]
    assert "principal_jwt_private_key" not in file_worker["secrets"]
    assert "principal_jwt_private_key" not in delivery_worker["secrets"]

    api = services["api-server"]
    assert {
        "principal_jwt_private_key",
        "file_worker_bootstrap_token",
        "file_processing_worker_bootstrap_token",
        "delivery_worker_bootstrap_token",
    } <= set(api["secrets"])
    assert file_worker["depends_on"]["api-server"]["condition"] == "service_healthy"
    assert delivery_worker["depends_on"]["api-server"]["condition"] == "service_healthy"
    assert processing_worker["depends_on"]["api-server"]["condition"] == "service_healthy"

    compose_text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "FILE_WORKER_PRINCIPAL_TOKEN_FILE" not in compose_text
    assert "DELIVERY_WORKER_PRINCIPAL_TOKEN_FILE" not in compose_text
    assert "file-worker-principal.jwt" not in compose_text
    assert "delivery-worker-principal.jwt" not in compose_text
    assert "SERVICE_PRINCIPAL_PRIVATE_KEY_FILE" not in compose_text
    assert "SERVICE_PRINCIPAL_JWKS_FILE" not in compose_text
    assert "service_principal_private_key" not in compose_text
    assert "service_principal_jwks" not in compose_text
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "SERVICE_PRINCIPAL_PRIVATE_KEY_FILE" not in env_example
    assert "SERVICE_PRINCIPAL_JWKS_FILE" not in env_example


def test_runtime_tmpfs_and_per_job_limits_are_explicitly_configured() -> None:
    services = _compose()["services"]
    service = services["python-agent-runtime-a"]
    assert service["tmpfs"] == services["python-agent-runtime-b"]["tmpfs"]
    assert "${AGENT_RUNTIME_TMPFS_SIZE:-1g}" in service["tmpfs"][0]
    environment = service["environment"]
    assert environment["PYTHON_AGENT_RUNTIME_SANDBOX_CAPACITY_BYTES"] == (
        "${AGENT_RUNTIME_SANDBOX_CAPACITY_BYTES:-536870912}"
    )
    assert environment["PYTHON_AGENT_RUNTIME_SANDBOX_MAX_FILE_BYTES"] == (
        "${AGENT_RUNTIME_SANDBOX_MAX_FILE_BYTES:-15728640}"
    )
    assert environment["PYTHON_AGENT_RUNTIME_SANDBOX_MAX_FILES"] == (
        "${AGENT_RUNTIME_SANDBOX_MAX_FILES:-128}"
    )
    assert environment["PYTHON_AGENT_RUNTIME_SANDBOX_MAX_INPUT_FILES"] == (
        "${AGENT_RUNTIME_SANDBOX_MAX_INPUT_FILES:-40}"
    )
    assert environment["PYTHON_AGENT_RUNTIME_SANDBOX_MAX_WORK_OUTPUT_FILES"] == (
        "${AGENT_RUNTIME_SANDBOX_MAX_WORK_OUTPUT_FILES:-80}"
    )
    assert environment["PYTHON_AGENT_RUNTIME_SANDBOX_MAX_TMP_FILES"] == (
        "${AGENT_RUNTIME_SANDBOX_MAX_TMP_FILES:-8}"
    )


def test_backend_image_contains_file_service_and_file_worker_targets() -> None:
    dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM api-server AS file-service" in dockerfile
    assert "import app.workers.file_worker" in dockerfile
    assert "FROM agent-worker AS file-processing-worker" in dockerfile
    assert "import app.workers.file_processing_worker" in dockerfile
    assert "COPY backend/app/modules/file_workspace" in dockerfile
    assert "COPY backend/app/modules/document_processing" in dockerfile
