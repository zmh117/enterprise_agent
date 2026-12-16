import {
  conversationDetailSchema,
  fileOperationsSchema,
  agentRunAuditFieldPageSchema,
  modelCallPageSchema,
  runtimeJobDetailSchema,
  runtimeJobPageSchema,
  type AgentRunAuditField,
} from "@/contexts/operations/domain/runtime-record"
import { ApiError, apiRequest } from "@/shared/api/api-client"

export interface RuntimeJobFilters {
  start?: string
  end?: string
  username?: string
  applicationName?: string
}

export async function listRuntimeJobs(filters: RuntimeJobFilters = {}, cursor = "") {
  const params = new URLSearchParams({ limit: "50" })
  if (cursor) params.set("cursor", cursor)
  const values: Array<[keyof RuntimeJobFilters, string]> = [
    ["username", "username"],
    ["applicationName", "application_name"],
  ]
  for (const [key, queryKey] of values) {
    const value = filters[key]?.trim()
    if (value) params.set(queryKey, value)
  }
  for (const key of ["start", "end"] as const) {
    const value = filters[key]?.trim()
    if (value) params.set(key, apiTimestamp(value))
  }
  return runtimeJobPageSchema.parse(
    await apiRequest(`/api/admin/jobs?${params.toString()}`)
  )
}

function apiTimestamp(value: string): string {
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? value : parsed.toISOString()
}

export async function getRuntimeJob(jobId: string) {
  const payload = await apiRequest(
    `/api/admin/jobs/${encodeURIComponent(jobId)}`
  )
  const parsed = runtimeJobDetailSchema.safeParse(payload)
  if (!parsed.success) {
    throw new ApiError({
      status: 0,
      code: "admin_evidence_invalid",
      message: "任务证据无法展示。控制面返回了当前页面尚未识别的字段。",
    })
  }
  return parsed.data
}

export async function getRuntimeJobAuditField(
  jobId: string,
  auditId: string,
  field: AgentRunAuditField,
  cursor = ""
) {
  const params = new URLSearchParams()
  if (cursor) params.set("cursor", cursor)
  const query = params.size ? `?${params.toString()}` : ""
  return agentRunAuditFieldPageSchema.parse(
    await apiRequest(
      `/api/admin/jobs/${encodeURIComponent(jobId)}/run-audits/${encodeURIComponent(auditId)}/fields/${encodeURIComponent(field)}${query}`
    )
  )
}

export async function listRuntimeJobModelCalls(
  jobId: string,
  cursor: string,
  limit = 50
) {
  const params = new URLSearchParams({ limit: String(limit) })
  if (cursor) params.set("cursor", cursor)
  return modelCallPageSchema.parse(
    await apiRequest(
      `/api/agent/jobs/${encodeURIComponent(jobId)}/model-calls?${params.toString()}`
    )
  )
}

export async function getConversation(sessionId: string) {
  return conversationDetailSchema.parse(
    await apiRequest(
      `/api/admin/conversations/${encodeURIComponent(sessionId)}`
    )
  )
}

export async function getFileOperations() {
  const parsed = fileOperationsSchema.safeParse(
    await apiRequest("/api/admin/file-operations")
  )
  if (!parsed.success) {
    throw new ApiError({
      status: 0,
      code: "file_operations_invalid",
      message:
        "文件运维数据格式异常，请重新加载。若问题持续，请检查前后端版本是否一致。",
    })
  }
  return parsed.data
}
