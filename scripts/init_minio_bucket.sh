#!/bin/sh
set -eu
# mc can include identities and generated credentials in success and error output.
exec 3>&2 >/dev/null 2>&1
stage=校验部署参数
trap 'if [ "$?" -ne 0 ]; then echo "MinIO 初始化失败（$stage）。" >&3; fi' EXIT
umask 077
export MC_CONFIG_DIR=/tmp/mc
case "${APP_ENV:-local}" in
  local|test|testing|development) ;;
  *)
    if [ -z "${MINIO_ROOT_USER:-}" ] || [ -z "${MINIO_ROOT_PASSWORD:-}" ] ||
       [ "${MINIO_ROOT_USER}" = "enterprise_agent" ] ||
       [ "${MINIO_ROOT_PASSWORD}" = "enterprise_agent_change_me" ] ||
       [ "${MINIO_ROOT_PASSWORD}" = "replace-with-a-strong-object-storage-secret" ]; then
      echo "unsafe MinIO credentials for non-local APP_ENV" >&2
      exit 1
    fi
    ;;
esac
file_id=$(cat /run/secrets/file_storage_bootstrap_access_key)
case "$FILE_STORAGE_BUCKET" in
  ''|browser-evidence|*[!a-z0-9.-]*) exit 1 ;;
esac

load_evidence_identity() {
  if [ -n "${AWS_ACCESS_KEY_ID:-}" ] || [ -n "${AWS_SECRET_ACCESS_KEY:-}" ]; then
    access=${AWS_ACCESS_KEY_ID:?}
    secret=${AWS_SECRET_ACCESS_KEY:?}
    return
  fi
  credentials=/run/evidence-identity/credentials
  if [ ! -f "$credentials" ]; then
    access=$(od -An -N10 -tx1 /dev/urandom | tr -d '[:space:]')
    secret=$(od -An -N20 -tx1 /dev/urandom | tr -d '[:space:]')
    [ "${#access}" -eq 20 ] && [ "${#secret}" -eq 40 ] || exit 1
    candidate=$(mktemp /run/evidence-identity/.credentials.XXXXXX)
    printf '[default]\naws_access_key_id=%s\naws_secret_access_key=%s\n' "$access" "$secret" > "$candidate"
    chmod 0400 "$candidate"
    chown 10001 "$candidate"
    # Concurrent initializers use the first complete file published for the Loki user.
    ln "$candidate" "$credentials" || [ -f "$credentials" ] || exit 1
    rm -f "$candidate"
  fi
  {
    IFS= read -r profile
    IFS='=' read -r access_field access
    IFS='=' read -r secret_field secret
  } < "$credentials"
  [ "$profile" = '[default]' ] && [ "$access_field" = aws_access_key_id ] &&
    [ "$secret_field" = aws_secret_access_key ] || exit 1
}

digest=/run/file-storage-identity/access.sha256
digest_matches() {
  [ ! -L "$digest" ] && [ -f "$digest" ] &&
    [ "$(wc -c < "$digest")" -le 65 ] &&
    [ "$(cat "$digest")" = "$expected" ]
}

mode=${2:-}
[ "$#" -le 2 ] || exit 1
case "$1" in
  files)
    bucket=$FILE_STORAGE_BUCKET
    access=$file_id
    secret=$(cat /run/secrets/file_storage_bootstrap_secret_key)
    case "$mode" in
      ''|--repair-identity|--provision-existing-bucket) ;;
      *) exit 1 ;;
    esac
    stage='文件桶身份冲突，请核对 PLATFORM_SECRETS_DIR 并恢复原密钥对，切勿自动轮换'
    expected=$(printf %s "$access" | sha256sum | cut -d' ' -f1)
    [ "${#expected}" -eq 64 ] && [ ! -L "$digest" ] || exit 1
    if [ -e "$digest" ]; then
      [ -f "$digest" ] || exit 1
      [ "$mode" = --repair-identity ] || digest_matches || exit 1
    fi
    ;;
  evidence)
    [ -z "$mode" ] || exit 1
    [ "${FILE_STORAGE_ENDPOINT_URL:?}" = "http://minio:9000" ] || exit 1
    bucket=browser-evidence
    stage=准备证据桶身份
    load_evidence_identity
    [ "$access" != "$file_id" ] && [ "$file_id" != "$MINIO_ROOT_USER" ] || exit 1
    ;;
  *) exit 1 ;;
esac
[ "${#access}" -ge 3 ] && [ "${#access}" -le 20 ] && [ "$access" != "$MINIO_ROOT_USER" ] || exit 1
[ "${#secret}" -ge 8 ] && [ "${#secret}" -le 40 ] && [ "$secret" != "$MINIO_ROOT_PASSWORD" ] || exit 1
stage=连接对象存储
mc alias set admin http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD"

if [ "$1" = evidence ]; then
  stage=创建私有桶
  mc mb --ignore-existing "admin/$bucket"
fi

cat > /tmp/bucket-policy.json <<EOF
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":["s3:ListBucket","s3:GetBucketLocation","s3:ListBucketMultipartUploads"],"Resource":["arn:aws:s3:::$bucket"]},
  {"Effect":"Allow","Action":["s3:GetObject","s3:PutObject","s3:DeleteObject","s3:AbortMultipartUpload","s3:ListMultipartUploadParts"],"Resource":["arn:aws:s3:::$bucket/*"]}
]}
EOF
managed_name="enterprise-agent-$1"
stage=核对受管身份
if mc admin accesskey info --json admin "$access" > /tmp/identity.json; then
  stage=核对既有身份用途
  case "$(tr -d '[:space:]' < /tmp/identity.json)" in
    *'"name":"'"$managed_name"'"'*) ;;
    *) exit 1 ;;
  esac
  # Authenticate the existing key before reconciling its policy. Never rotate on retry.
  stage='验证既有身份，请核对原密钥对'
  mc alias set scoped http://minio:9000 "$access" "$secret"
  stage='核对身份归属和桶访问权限，请检查原密钥对和桶配置'
  mc stat "scoped/$bucket"
  stage=更新桶权限
  mc admin accesskey edit admin "$access" --policy /tmp/bucket-policy.json
else
  if [ "$1" = files ]; then
    stage='无法核实原文件桶身份，请恢复原密钥对和 MinIO 数据'
    [ ! -e "$digest" ] && [ "$mode" != --repair-identity ] || exit 1
    if [ "$mode" = --provision-existing-bucket ]; then
      mc stat "admin/$bucket"
    else
      # 仅全新桶允许自动创建身份。还原已有桶但缺少登记时不能用新目录接管。
      stage='已有文件桶或无法创建新桶，请核对原密钥目录，旧版升级请参阅部署手册'
      if mc stat "admin/$bucket"; then exit 1; fi
      mc mb "admin/$bucket"
    fi
  fi
  stage=创建受限身份
  mc admin accesskey create admin/ --name "$managed_name" --access-key "$access" --secret-key "$secret" --policy /tmp/bucket-policy.json
  stage=验证新建身份
  mc alias set scoped http://minio:9000 "$access" "$secret"
  mc stat "scoped/$bucket"
fi
stage=关闭匿名访问
mc anonymous set none "admin/$bucket"
if [ "$1" = evidence ]; then
  stage=配置证据桶配额
  mc quota set "admin/$bucket" --size "${EVIDENCE_QUOTA:?}"
elif digest_matches; then
  # 手工恢复的摘要可能仅 root 可读。此卷只存摘要，绝不放入密钥或令牌。
  stage=恢复文件服务对已验证摘要的读取权限
  chmod 0444 "$digest"
else
  stage=登记文件桶身份
  candidate=$(mktemp "$digest.XXXXXX")
  printf '%s\n' "$expected" > "$candidate"
  chmod 0444 "$candidate"
  if [ "$mode" = --repair-identity ]; then
    mv -fT "$candidate" "$digest"
  else
    # 同卷原子登记。并发启动时仅接受完全相同的既有身份。
    ln -T "$candidate" "$digest" || digest_matches || exit 1
    rm -f "$candidate"
  fi
fi
