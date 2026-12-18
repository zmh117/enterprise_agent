# syntax=docker/dockerfile:1.7

# Includes Compose 5.1.3: nested required fallbacks must be evaluated lazily.
FROM docker:29.4.1-cli AS knowledge-docker-cli

FROM python:3.12-slim AS code-storage-init
COPY backend/docker/initialize_code_storage.py /usr/local/bin/initialize-code-storage.py
ENTRYPOINT ["python", "-B", "/usr/local/bin/initialize-code-storage.py"]

FROM python:3.12-slim AS python-deps
ARG BUILD_SOURCE_REVISION=local-dev
ARG BUILD_ID=local-dev
ARG TARGETPLATFORM=linux/unknown
ARG BUILD_IMAGE_DIGEST=
ENV BUILD_SOURCE_REVISION=${BUILD_SOURCE_REVISION}
ENV BUILD_ID=${BUILD_ID}
ENV BUILD_PLATFORM=${TARGETPLATFORM}
ENV BUILD_IMAGE_DIGEST=${BUILD_IMAGE_DIGEST}
WORKDIR /app
COPY backend/docker/normalize_secrets_entrypoint.sh /usr/local/bin/normalize-secrets-entrypoint
RUN chmod 0555 /usr/local/bin/normalize-secrets-entrypoint
COPY pyproject.toml /app/
RUN python - <<'PY'
import tomllib
from pathlib import Path

config = tomllib.loads(Path("pyproject.toml").read_text())
project = config["project"]
groups = {
    "base": project["dependencies"],
    "build": config["build-system"]["requires"],
    **project["optional-dependencies"],
}
directory = Path("/tmp/platform-requirements")
directory.mkdir()
for name, requirements in groups.items():
    (directory / f"{name}.txt").write_text("\n".join(requirements) + "\n")
PY
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/build.txt -r /tmp/platform-requirements/base.txt
COPY contracts/browser-extension/v1/protocol.schema.json /app/contracts/browser-extension/v1/protocol.schema.json
ENV PYTHONPATH=/app/backend
ENTRYPOINT ["/usr/local/bin/normalize-secrets-entrypoint"]

FROM python-deps AS claude-runtime
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/base.txt -r /tmp/platform-requirements/python-runtime.txt

FROM python-deps AS database-deps
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/base.txt -r /tmp/platform-requirements/database.txt

FROM python-deps AS agent-test-data-seeder
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/base.txt "pymysql>=1.1" "pymssql>=2.3" "redis>=5.0"
COPY backend/app/__init__.py /app/backend/app/
COPY backend/app/agent_test_data /app/backend/app/agent_test_data
RUN python -c "import app.agent_test_data.seeder"
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-deps --no-build-isolation .
CMD ["python", "-m", "app.agent_test_data.seeder", "seed"]

FROM python-deps AS migrator
COPY services/__init__.py /app/services/
COPY services/knowledge_reranker /app/services/knowledge_reranker
COPY services/knowledge_embedding /app/services/knowledge_embedding
COPY backend/app/__init__.py /app/backend/app/
COPY backend/app/cli /app/backend/app/cli
COPY backend/app/shared /app/backend/app/shared
COPY backend/app/modules /app/backend/app/modules
COPY backend/maintenance /app/backend/maintenance
COPY backend/migrations /app/backend/migrations
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-deps --no-build-isolation .
CMD ["python", "-m", "app.cli.migrate"]

FROM database-deps AS api-server
COPY backend/app/__init__.py backend/app/bootstrap.py backend/app/main.py /app/backend/app/
COPY backend/app/acceptance /app/backend/app/acceptance
COPY backend/app/cli /app/backend/app/cli
COPY backend/app/shared /app/backend/app/shared
COPY backend/app/modules /app/backend/app/modules
COPY backend/migrations /app/backend/migrations
COPY backend/seeds /app/backend/seeds
COPY contracts/agent-runtime/v1.4 /app/contracts/agent-runtime/v1.4
COPY contracts/agent-runtime/v1.5 /app/contracts/agent-runtime/v1.5
COPY .claude/skills /app/.claude/skills
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-deps --no-build-isolation .
RUN --network=none pip check \
    && FEATURE_WEB_ADMIN=true python -c "from app.main import create_app; assert '/api/admin/business-applications/{code}/draft' in create_app().openapi()['paths']"
CMD ["python", "-m", "uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

FROM python-deps AS dingtalk-stream-ingress
COPY backend/app/__init__.py backend/app/bootstrap.py /app/backend/app/
COPY backend/app/shared /app/backend/app/shared
COPY backend/app/modules /app/backend/app/modules
COPY backend/app/workers /app/backend/app/workers
COPY backend/migrations /app/backend/migrations
COPY backend/seeds /app/backend/seeds
RUN python -c "import app.bootstrap; import app.workers.dingtalk_stream_ingress_worker"
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-deps --no-build-isolation .
CMD ["python", "-m", "app.workers.dingtalk_stream_ingress_worker"]

FROM python-deps AS agent-worker
RUN mkdir -p /var/lib/code-knowledge/artifacts \
    && chown 10002:10002 /var/lib/code-knowledge/artifacts
COPY backend/app/__init__.py backend/app/bootstrap.py /app/backend/app/
COPY backend/app/cli /app/backend/app/cli
COPY backend/app/shared /app/backend/app/shared
COPY backend/app/modules/__init__.py /app/backend/app/modules/
COPY backend/app/modules/admin /app/backend/app/modules/admin
COPY backend/app/modules/agent /app/backend/app/modules/agent
COPY backend/app/modules/agent_config /app/backend/app/modules/agent_config
COPY backend/app/modules/attachments /app/backend/app/modules/attachments
COPY backend/app/modules/audit /app/backend/app/modules/audit
COPY backend/app/modules/authorization_center /app/backend/app/modules/authorization_center
COPY backend/app/modules/business_application /app/backend/app/modules/business_application
COPY backend/app/modules/channel /app/backend/app/modules/channel
COPY backend/app/modules/delivery /app/backend/app/modules/delivery
COPY backend/app/modules/document_processing /app/backend/app/modules/document_processing
COPY backend/app/modules/external_action /app/backend/app/modules/external_action
COPY backend/app/modules/dingding/__init__.py /app/backend/app/modules/dingding/
COPY backend/app/modules/dingding/application /app/backend/app/modules/dingding/application
COPY backend/app/modules/dingding/infrastructure /app/backend/app/modules/dingding/infrastructure
COPY backend/app/modules/file_workspace /app/backend/app/modules/file_workspace
COPY backend/app/modules/identity /app/backend/app/modules/identity
COPY backend/app/modules/identity_discovery /app/backend/app/modules/identity_discovery
COPY backend/app/modules/mcp_audit /app/backend/app/modules/mcp_audit
COPY backend/app/modules/mcp_tool_runtime /app/backend/app/modules/mcp_tool_runtime
COPY backend/app/modules/knowledge /app/backend/app/modules/knowledge
COPY backend/app/modules/job/__init__.py /app/backend/app/modules/job/
COPY backend/app/modules/job/application /app/backend/app/modules/job/application
COPY backend/app/modules/job/domain /app/backend/app/modules/job/domain
COPY backend/app/modules/job/infrastructure /app/backend/app/modules/job/infrastructure
COPY backend/app/modules/managed_channel /app/backend/app/modules/managed_channel
COPY backend/app/modules/message_bus /app/backend/app/modules/message_bus
COPY backend/app/modules/model_connection /app/backend/app/modules/model_connection
COPY backend/app/modules/permission /app/backend/app/modules/permission
COPY backend/app/modules/platform_config /app/backend/app/modules/platform_config
COPY backend/app/modules/workflow /app/backend/app/modules/workflow
COPY backend/app/modules/webhook /app/backend/app/modules/webhook
COPY backend/app/workers /app/backend/app/workers
COPY backend/migrations /app/backend/migrations
COPY backend/seeds /app/backend/seeds
COPY contracts/agent-runtime/v1.4 /app/contracts/agent-runtime/v1.4
COPY contracts/agent-runtime/v1.5 /app/contracts/agent-runtime/v1.5
COPY .claude/skills /app/.claude/skills
RUN python -c "import app.bootstrap; import app.workers.agent_job_worker; import app.workers.job_dispatch_worker; import app.workers.delivery_dispatch_worker; import app.workers.webhook_dispatch_worker; import app.workers.channel_dispatch_worker; import app.workers.file_worker; import app.workers.file_processing_worker"
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-deps --no-build-isolation .
CMD ["python", "-m", "app.workers.agent_job_worker"]

FROM agent-worker AS file-processing-worker
USER root
RUN groupadd --system --gid 10006 file-processing-worker \
    && useradd --system --uid 10006 --gid 10006 --no-create-home file-processing-worker \
    && python -c "import app.workers.file_processing_worker"
USER 10006:10006
CMD ["python", "-m", "app.workers.file_processing_worker"]

FROM claude-runtime AS python-agent-runtime
RUN sed -i 's|http://deb.debian.org/|https://deb.debian.org/|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends ripgrep \
    && rm -rf /var/lib/apt/lists/*
COPY backend/app/__init__.py /app/backend/app/
COPY backend/app/python_runtime /app/backend/app/python_runtime
COPY backend/app/shared /app/backend/app/shared
COPY backend/app/modules/__init__.py /app/backend/app/modules/
COPY backend/app/modules/agent/__init__.py /app/backend/app/modules/agent/
COPY backend/app/modules/agent/domain /app/backend/app/modules/agent/domain
COPY backend/app/modules/agent/infrastructure/__init__.py /app/backend/app/modules/agent/infrastructure/
COPY backend/app/modules/agent/infrastructure/generated_runtime_contracts*.py backend/app/modules/agent/infrastructure/runtime_protocol.py backend/app/modules/agent/infrastructure/runtime_pool_store.py backend/app/modules/agent/infrastructure/runtime_request.py backend/app/modules/agent/infrastructure/tool_manifest.py /app/backend/app/modules/agent/infrastructure/
COPY backend/app/modules/mcp_tool_runtime/__init__.py backend/app/modules/mcp_tool_runtime/contracts.py backend/app/modules/mcp_tool_runtime/manifest.py /app/backend/app/modules/mcp_tool_runtime/
# Keep this as a narrow namespace-package whitelist. Its __init__.py imports the repository layer.
COPY backend/app/modules/file_workspace/contracts.py backend/app/modules/file_workspace/domain.py backend/app/modules/file_workspace/text_format_policy.py /app/backend/app/modules/file_workspace/
# Runtime reads the shared checkout through a readonly grant; no knowledge repository or SVN CLI.
COPY backend/app/modules/knowledge/__init__.py /app/backend/app/modules/knowledge/
COPY backend/app/modules/knowledge/domain/__init__.py backend/app/modules/knowledge/domain/code_contracts.py backend/app/modules/knowledge/domain/code_json.py backend/app/modules/knowledge/domain/code_answers.py backend/app/modules/knowledge/domain/code_text.py backend/app/modules/knowledge/domain/code_operation_errors.py backend/app/modules/knowledge/domain/models.py backend/app/modules/knowledge/domain/normalization.py backend/app/modules/knowledge/domain/identity.py /app/backend/app/modules/knowledge/domain/
COPY backend/app/modules/knowledge/infrastructure/__init__.py backend/app/modules/knowledge/infrastructure/code_source.py backend/app/modules/knowledge/infrastructure/code_checkout_identity.py backend/app/modules/knowledge/infrastructure/code_checkout_reader.py backend/app/modules/knowledge/infrastructure/code_source_index.py /app/backend/app/modules/knowledge/infrastructure/
COPY backend/app/modules/model_connection/__init__.py /app/backend/app/modules/model_connection/
COPY backend/app/modules/model_connection/domain /app/backend/app/modules/model_connection/domain
COPY backend/app/modules/model_connection/infrastructure/__init__.py backend/app/modules/model_connection/infrastructure/repository.py /app/backend/app/modules/model_connection/infrastructure/
COPY backend/app/modules/platform_config/__init__.py /app/backend/app/modules/platform_config/
COPY backend/app/modules/platform_config/domain /app/backend/app/modules/platform_config/domain
COPY backend/app/modules/platform_config/application/__init__.py backend/app/modules/platform_config/application/secrets.py backend/app/modules/platform_config/application/validation.py /app/backend/app/modules/platform_config/application/
COPY backend/app/modules/platform_config/infrastructure/__init__.py backend/app/modules/platform_config/infrastructure/repository.py /app/backend/app/modules/platform_config/infrastructure/
COPY contracts/agent-runtime/v1.4 /app/contracts/agent-runtime/v1.4
COPY contracts/agent-runtime/v1.5 /app/contracts/agent-runtime/v1.5
RUN python -m app.shared.check_source_fts
RUN groupadd --system --gid 10002 python-runtime \
    && useradd --system --uid 10002 --gid 10002 --no-create-home python-runtime \
    && python -c "import app.python_runtime; import app.python_runtime.file_principal; import app.python_runtime.file_transfer_http; import app.python_runtime.code_source_mount; import app.modules.agent.infrastructure.runtime_protocol; from app.modules.mcp_tool_runtime.manifest import MCP_TOOL_MANIFEST; from mcp import types; from app.python_runtime.claude_client import claude_cli_version, claude_sdk_version; from app.python_runtime.file_mcp_bridge import _mcp_list_tools_next_cursor, _mcp_tool_input_schema; assert MCP_TOOL_MANIFEST; assert claude_sdk_version() != 'unknown'; assert claude_cli_version() not in {'unknown', 'unavailable'}; assert _mcp_tool_input_schema(types.Tool(name='probe', inputSchema={})) == {}; assert _mcp_list_tools_next_cursor(types.ListToolsResult(tools=[])) == ''"
USER 10002:10002
CMD ["python", "-m", "uvicorn", "app.python_runtime.service:create_app", "--factory", "--workers", "1", "--host", "0.0.0.0", "--port", "8091"]

FROM api-server AS tool-mcp
USER root
ARG DEBIAN_MIRROR=https://mirrors.aliyun.com/debian
ARG DEBIAN_SECURITY_MIRROR=https://mirrors.aliyun.com/debian-security
ENV DEBIAN_MIRROR=${DEBIAN_MIRROR}
ENV DEBIAN_SECURITY_MIRROR=${DEBIAN_SECURITY_MIRROR}
ENV ORACLE_CLIENT_LIB_DIR=/opt/oracle/instantclient
COPY backend/vendor/oracle/ /tmp/oracle-vendor/
COPY backend/docker/setup_oracle_client.sh /tmp/setup_oracle_client.sh
COPY backend/docker/verify_oracle_client.py /tmp/verify_oracle_client.py
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/base.txt -r /tmp/platform-requirements/database.txt \
        -r /tmp/platform-requirements/tool-mcp.txt \
    && pip check \
    && sed -i 's/\r$//' /tmp/setup_oracle_client.sh /tmp/verify_oracle_client.py \
    && ORACLE_VENDOR_DIR=/tmp/oracle-vendor bash /tmp/setup_oracle_client.sh \
    && rm -f /tmp/setup_oracle_client.sh /tmp/verify_oracle_client.py \
    && groupadd --system --gid 10001 tool-mcp \
    && useradd --system --uid 10001 --gid 10001 --no-create-home tool-mcp
ENV LD_LIBRARY_PATH=/opt/oracle/instantclient
COPY backend/app/services /app/backend/app/services
RUN python -c "import app.services.tool_mcp"
USER 10001:10001
CMD ["python", "-m", "uvicorn", "app.services.tool_mcp:create_default_app", "--factory", "--host", "0.0.0.0", "--port", "9103"]

FROM python-deps AS knowledge-mcp
COPY backend/app/__init__.py /app/backend/app/
COPY backend/app/shared /app/backend/app/shared
COPY backend/app/modules /app/backend/app/modules
COPY backend/migrations /app/backend/migrations
COPY services/__init__.py /app/services/
COPY services/knowledge_mcp_server /app/services/knowledge_mcp_server
ENV PYTHONPATH=/app/backend:/app PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/base.txt -r /tmp/platform-requirements/knowledge-mcp.txt \
    && pip check \
    && groupadd --system --gid 10008 knowledge-mcp \
    && useradd --system --uid 10008 --gid 10008 --no-create-home knowledge-mcp \
    && python -c "import services.knowledge_mcp_server.bootstrap; import services.knowledge_mcp_server.app"
USER 10008:10008
CMD ["python", "-m", "services.knowledge_mcp_server.app"]

FROM api-server AS ones-mcp
USER root
ARG TARGETARCH
RUN --mount=type=cache,id=ones-mcp-apt-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    sed -i 's|http://deb.debian.org/|https://deb.debian.org/|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update --error-on=any \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends subversion \
    && svn --version --quiet
COPY services /app/services
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/base.txt -r /tmp/platform-requirements/database.txt \
        -r /tmp/platform-requirements/ones-mcp.txt \
    && pip check \
    && groupadd --system --gid 10003 ones-mcp \
    && useradd --system --uid 10003 --gid 10003 --no-create-home ones-mcp \
    && python -c "import services.ones_mcp_server.app"
USER 10003:10003
CMD ["python", "-m", "services.ones_mcp_server"]

FROM ones-mcp AS knowledge-sync
USER root
ARG TARGETARCH
RUN --mount=type=cache,id=ones-mcp-apt-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get -o Acquire::Retries=3 update --error-on=any \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends universal-ctags=5.9.20210829.0-2 \
    && /usr/bin/ctags-universal --options=NONE --list-features | grep -q '^json' \
    && test -x /usr/bin/prlimit \
    && python -m app.shared.check_source_fts
USER 10003:10003

FROM api-server AS dingtalk-mcp
USER root
COPY services /app/services
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/base.txt -r /tmp/platform-requirements/database.txt \
        -r /tmp/platform-requirements/dingtalk-mcp.txt \
    && pip check \
    && groupadd --system --gid 10007 dingtalk-mcp \
    && useradd --system --uid 10007 --gid 10007 --no-create-home dingtalk-mcp \
    && python -c "import services.dingtalk_mcp_server.app; import services.dingtalk_mcp_server.worker; from services.ones_mcp_server.task_update_catalog import TaskUpdateFieldCatalog; from services.ones_mcp_server.bug_create_catalog import BugCreateFieldCatalog; TaskUpdateFieldCatalog.load(); BugCreateFieldCatalog.load()"
USER 10007:10007
CMD ["python", "-m", "services.dingtalk_mcp_server"]

FROM api-server AS file-service
USER root
COPY services /app/services
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/platform-requirements/base.txt -r /tmp/platform-requirements/database.txt \
        -r /tmp/platform-requirements/file-service.txt \
    && pip check \
    && groupadd --system --gid 10005 file-service \
    && useradd --system --uid 10005 --gid 10005 --no-create-home file-service \
    && python -c "import services.file_service.app"
USER 10005:10005
CMD ["python", "-m", "services.file_service"]

FROM ones-mcp AS knowledge-ops-controller
USER root
COPY --from=knowledge-docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=knowledge-docker-cli /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
COPY backend/docker/knowledge_ops_entrypoint.sh /usr/local/bin/knowledge-ops-entrypoint
RUN chmod 0555 /usr/local/bin/knowledge-ops-entrypoint
ENTRYPOINT ["/usr/local/bin/knowledge-ops-entrypoint"]
CMD ["python", "-m", "app.cli.knowledge_ops_controller"]
