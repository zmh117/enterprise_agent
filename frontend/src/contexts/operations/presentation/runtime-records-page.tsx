import {
  ListEmpty,
  ListPage,
  ListPager,
  ListResults,
  ListSearch,
  RefreshList,
} from "@/shared/presentation/list-page"
import {
  useListNavigation,
  useListReturn,
} from "@/shared/presentation/list-navigation"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  ChevronDownIcon,
  ArrowLeftIcon,
  MessagesSquareIcon,
} from "lucide-react"
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom"
import { type ReactNode, useEffect, useState } from "react"

import { Badge } from "@/components/ui/badge"
import { Button, buttonVariants } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { Input } from "@/components/ui/input"
import {
  useConversation,
  useFileOperations,
  useRuntimeJob,
  useRuntimeJobAuditField,
  useRuntimeJobs,
} from "@/contexts/operations/application/runtime-record-queries"
import {
  DOCUMENT_RUNTIME_FILE_FORMATS,
  TEXT_RUNTIME_FILE_FORMATS,
  type AgentRunAudit,
  type AgentRunAuditField,
  type DeliveryAttempt,
  type DeliveryChunk,
  type DeliveryEvent,
  type ExecutionSummary,
  type FileOperations,
  type FileWorkspaceEvidence,
  type ModelCall,
  type ModelCallPage,
  type RuntimeJob,
  type ToolContractEvidence,
} from "@/contexts/operations/domain/runtime-record"
import { listRuntimeJobModelCalls } from "@/contexts/operations/infrastructure/runtime-record-api"
import { ApplicationState } from "@/contexts/applications/presentation/application-state"
import { ApiError } from "@/shared/api/api-client"

const DAY_MS = 24 * 60 * 60 * 1000

function timeWindowError(start: string, end: string) {
  const from = new Date(start).getTime()
  const to = new Date(end).getTime()
  if (!Number.isFinite(from) || !Number.isFinite(to))
    return "请选择开始和结束时间"
  if (from >= to) return "开始时间必须早于结束时间"
  if (to - from > 31 * DAY_MS) return "查询时间范围不能超过 31 天"
  if (to > Date.now() + 5 * 60_000) return "结束时间不能晚于当前时间"
  return ""
}

export function RuntimeRecordsPage() {
  const list = useListNavigation()
  const [params, setParams] = useSearchParams()
  const [now] = useState(() => localDateTimeInput(new Date()))
  const end = params.get("end") ?? now
  const range = params.get("range") ?? "day"
  const endTime = new Date(end).getTime()
  const start =
    range === "custom"
      ? (params.get("start") ?? "")
      : Number.isFinite(endTime)
        ? localDateTimeInput(
            new Date(endTime - (range === "week" ? 7 : 1) * DAY_MS)
          )
        : ""
  const username = params.get("user") ?? ""
  const applicationName = params.get("app") ?? ""
  const files = params.get("tab") === "files"
  const [editingDates, setEditingDates] = useState(false)
  const [dates, setDates] = useState({ start, end })
  const invalid = timeWindowError(start, end)
  const draftError = timeWindowError(dates.start, dates.end)
  const filtered = !!(username || applicationName || range !== "day")
  const query = useRuntimeJobs(
    { start, end, username, applicationName },
    params.get("after") ?? "",
    !files && !invalid
  )
  const fileOperations = useFileOperations(files)
  useEffect(() => {
    if (!params.has("end")) {
      const next = new URLSearchParams(params)
      next.set("end", now)
      setParams(next, { replace: true })
    }
  }, [now, params, setParams])

  function reset() {
    setEditingDates(false)
    list.filter({
      start: "",
      end: localDateTimeInput(new Date()),
      range: "",
      user: "",
      app: "",
    })
  }
  function selectRange(value: string) {
    if (value === "custom") {
      setDates({ start, end })
      setEditingDates(true)
    } else {
      setEditingDates(false)
      list.filter({
        range: value === "week" ? "week" : "",
        start: "",
        end: localDateTimeInput(new Date()),
      })
    }
  }
  function refresh() {
    if (files) void fileOperations.refetch()
    else if (invalid) reset()
    else if (range === "custom" || list.page > 1) void query.refetch()
    else {
      const freshEnd = localDateTimeInput(new Date())
      if (freshEnd === end) void query.refetch()
      else list.filter({ end: freshEnd })
    }
  }
  return (
    <ListPage
      title="Agent 运行记录"
      actions={
        <RefreshList
          refresh={refresh}
          busy={files ? fileOperations.isFetching : query.isFetching}
        />
      }
    >
      <Tabs
        value={files ? "files" : "records"}
        onValueChange={(value) => {
          const next = new URLSearchParams(params)
          if (value === "files") next.set("tab", "files")
          else next.delete("tab")
          setParams(next, {
            replace: true,
            state: { pageTrail: list.detailState.pageTrail },
          })
        }}
        className="min-w-0 gap-4"
      >
        <TabsList
          variant="line"
          aria-label="运行中心视图"
          className="w-full justify-start border-b"
        >
          <TabsTrigger value="records" className="flex-none px-3">
            运行记录
          </TabsTrigger>
          <TabsTrigger value="files" className="flex-none px-3">
            文件运维
          </TabsTrigger>
        </TabsList>
        <TabsContent value="records" className="grid min-w-0 gap-4">
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="时间范围"
              className="h-8 rounded-lg border border-input bg-background px-2 text-sm"
              value={editingDates ? "custom" : range}
              onChange={(e) => selectRange(e.target.value)}
            >
              <option value="day">最近 24 小时</option>
              <option value="week">最近 7 天</option>
              <option value="custom">自定义时间</option>
            </select>
            {range === "custom" && !editingDates && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => selectRange("custom")}
              >
                {start.replace("T", " ")} 至 {end.replace("T", " ")}
              </Button>
            )}
            <ListSearch
              label="用户名"
              placeholder="用户名或显示名称"
              value={username}
              onCommit={(user) => list.filter({ user })}
            />
            <ListSearch
              label="应用名"
              placeholder="应用名称或编码"
              value={applicationName}
              onCommit={(app) => list.filter({ app })}
            />
            {(filtered || invalid) && (
              <Button variant="ghost" size="sm" onClick={reset}>
                重置
              </Button>
            )}
          </div>
          {editingDates && (
            <form
              aria-label="自定义时间范围"
              className="flex flex-wrap items-end gap-3 rounded-lg border bg-card p-3"
              onSubmit={(e) => {
                e.preventDefault()
                if (!draftError) {
                  list.filter({ range: "custom", ...dates })
                  setEditingDates(false)
                }
              }}
            >
              <label className="grid gap-1 text-xs">
                开始时间
                <Input
                  type="datetime-local"
                  step="1"
                  value={dates.start}
                  onChange={(e) =>
                    setDates({ ...dates, start: e.target.value })
                  }
                />
              </label>
              <label className="grid gap-1 text-xs">
                结束时间
                <Input
                  type="datetime-local"
                  step="1"
                  value={dates.end}
                  onChange={(e) => setDates({ ...dates, end: e.target.value })}
                />
              </label>
              <Button type="submit" disabled={!!draftError}>
                应用时间范围
              </Button>
              <Button
                type="button"
                variant="ghost"
                onClick={() => setEditingDates(false)}
              >
                取消
              </Button>
              {draftError && (
                <p role="alert" className="w-full text-sm text-destructive">
                  {draftError}
                </p>
              )}
            </form>
          )}
          {invalid && (
            <p role="alert" className="text-destructive">
              {invalid}
            </p>
          )}
          {query.isLoading && (
            <Skeleton className="h-48" aria-label="正在加载运行记录" />
          )}
          {query.isError && (
            <div
              role="alert"
              className="space-y-2 rounded-xl border bg-card p-4"
            >
              <p>
                {query.error instanceof ApiError
                  ? query.error.message
                  : "运行记录加载失败"}
              </p>
              {query.error instanceof ApiError &&
              query.error.code === "invalid_time_window" ? (
                <Button variant="outline" onClick={reset}>
                  恢复最近 24 小时
                </Button>
              ) : (
                <Button variant="outline" onClick={() => void query.refetch()}>
                  重新加载
                </Button>
              )}
            </div>
          )}
          {query.data && (
            <ListResults>
              {query.data.items.length ? (
                <Table aria-label="运行记录列表">
                  <TableHeader>
                    <TableRow>
                      <TableHead>应用 / 任务</TableHead>
                      <TableHead>执行状态</TableHead>
                      <TableHead>投递状态</TableHead>
                      <TableHead className="hidden md:table-cell">
                        用户
                      </TableHead>
                      <TableHead className="hidden lg:table-cell">
                        创建时间
                      </TableHead>
                      <TableHead className="hidden md:table-cell">
                        总耗时
                      </TableHead>
                      <TableHead className="hidden xl:table-cell">
                        工具契约
                      </TableHead>
                      <TableHead>
                        <span className="sr-only">运行摘要</span>
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {query.data.items.map((job) => (
                      <JobRow
                        key={job.id}
                        job={job}
                        detailState={list.detailState}
                      />
                    ))}
                  </TableBody>
                </Table>
              ) : (
                <ListEmpty
                  title={
                    filtered
                      ? "没有符合条件的运行记录"
                      : "当前时间窗口没有任务。"
                  }
                  clear={filtered ? reset : undefined}
                />
              )}
              <ListPager
                count={`本页 ${query.data.items.length} 条记录`}
                page={list.page}
                previous={list.previous}
                previousLabel={list.previousLabel}
                next={
                  query.data.page.has_more && query.data.page.next_cursor
                    ? () => list.next(query.data.page.next_cursor!)
                    : undefined
                }
              />
            </ListResults>
          )}
        </TabsContent>
        <TabsContent value="files">
          {fileOperations.isLoading && (
            <Skeleton className="h-48" aria-label="正在加载文件运维" />
          )}
          {fileOperations.isError && (
            <div role="alert" className="space-y-2">
              <p>{fileOperations.error.message}</p>
              <Button
                variant="outline"
                onClick={() => void fileOperations.refetch()}
              >
                重新加载
              </Button>
            </div>
          )}
          {fileOperations.data && (
            <FileOperationsPanel value={fileOperations.data} />
          )}
        </TabsContent>
      </Tabs>
    </ListPage>
  )
}

function FileOperationsPanel({ value }: { value: FileOperations }) {
  const queue = value.file_worker.attachment_queue
  const documentProcessing = value.document_processing
  const worker = documentProcessing.file_processing_worker
  const processingQueues = documentProcessing.queues
  const processingOperations = documentProcessing.operations
  const backlog = value.backlog
  return (
    <Card className="shadow-none">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2 text-base">
          文件工作区运行状态
          <Badge
            variant={value.file_service.ready ? "secondary" : "destructive"}
          >
            File Service {value.file_service.ready ? "就绪" : "不可用"}
          </Badge>
          <Badge
            variant={value.file_worker.ready ? "secondary" : "destructive"}
          >
            File Worker {value.file_worker.ready ? "就绪" : "不可用"}
          </Badge>
          <Badge
            variant={documentProcessing.ready ? "secondary" : "destructive"}
          >
            文档解析/OCR {documentProcessing.ready ? "就绪" : "不可用"}
          </Badge>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4 text-sm">
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <Metric
            label="附件队列"
            value={`ready ${queue.ready ?? "-"} · unacked ${queue.unacked ?? "-"} · consumer ${queue.consumers ?? "-"}`}
          />
          <Metric
            label="文档处理队列"
            value={`ready ${processingQueues.processing.ready ?? "-"} · unacked ${processingQueues.processing.unacked ?? "-"} · consumer ${processingQueues.processing.consumers ?? "-"}`}
          />
          <Metric
            label="文档处理重试 / DLQ"
            value={`retry ${processingQueues.retry.ready ?? "-"} · dead ${processingQueues.dead.ready ?? "-"}`}
          />
          {"components" in worker ? (
            <Metric
              label="文档处理依赖"
              value={`RabbitMQ ${formatDependencyState(worker.components.rabbitmq)} · File Service ${formatDependencyState(worker.components.file_service)} · Docling ${formatDependencyState(worker.components.docling)}`}
            />
          ) : (
            <>
              <Metric
                label="文档处理进程"
                value={`在线 ${worker.active_workers} · 符合条件 ${worker.eligible_workers} · 预期 ${worker.expected_workers}`}
              />
              <Metric
                label="Docling 槽位"
                value={`占用 ${worker.slots_occupied} / ${worker.slots_total} · 已隔离 ${worker.slots_quarantined}`}
              />
            </>
          )}
          <Metric
            label="清理积压"
            value={`总计 ${backlog.cleanup} · staging ${backlog.staging} · 附件 ${backlog.attachment}`}
          />
          <Metric
            label="生命周期积压"
            value={`工作区 ${backlog.workspace} · 保留 ${backlog.retained} · 冲突 ${backlog.conflict} · 事件 ${backlog.domain_outbox}`}
          />
          <Metric
            label="最近清理结果"
            value={
              value.recent_cleanup
                ? `${value.recent_cleanup.status} · ${formatDate(value.recent_cleanup.updated_at)}`
                : "暂无记录"
            }
          />
        </div>
        <div className="grid gap-4 xl:grid-cols-3">
          <DocumentProcessingList title="处理分组">
            {processingOperations.groups.slice(0, 8).map((group) => (
              <li
                key={`${group.tenant_id}:${group.application_id}:${group.profile_code}:${group.status}`}
              >
                <p className="font-medium">
                  {group.application_code ||
                    group.application_id ||
                    "未归因应用"}{" "}
                  · {group.profile_code} · {group.status}
                </p>
                <p className="text-xs text-muted-foreground">
                  tenant {group.tenant_id} · {group.count} 个 · attempt{" "}
                  {group.total_attempts} · 输入{" "}
                  {formatFileBytes(group.source_size_bytes)} · 输出{" "}
                  {formatFileBytes(group.output_size_bytes)}
                </p>
              </li>
            ))}
            {!processingOperations.groups.length ? (
              <li className="text-muted-foreground">暂无处理运行</li>
            ) : null}
          </DocumentProcessingList>
          <DocumentProcessingList title="最近失败">
            {processingOperations.recent_failures.slice(0, 6).map((run) => (
              <li key={run.run_id}>
                <p className="font-mono text-xs">{run.run_id}</p>
                <p className="text-xs text-muted-foreground">
                  {run.application_code || "未归因应用"} ·{" "}
                  {run.error_code || "unknown"} · attempt {run.attempt}
                </p>
              </li>
            ))}
            {!processingOperations.recent_failures.length ? (
              <li className="text-muted-foreground">暂无失败</li>
            ) : null}
          </DocumentProcessingList>
          <DocumentProcessingList title="source → run → representation → Job">
            {processingOperations.traces.slice(0, 6).map((trace) => (
              <li key={trace.run_id}>
                <p className="font-mono text-xs">{trace.source_version_id}</p>
                <p className="font-mono text-xs text-muted-foreground">
                  {trace.run_id} → {trace.representations.length} representation
                  {trace.job_id ? " → " : ""}
                  {trace.job_id ? (
                    <Link
                      className="hover:underline"
                      to={`/operations/jobs/${encodeURIComponent(trace.job_id)}`}
                    >
                      {trace.job_id}
                    </Link>
                  ) : (
                    ""
                  )}
                </p>
              </li>
            ))}
            {!processingOperations.traces.length ? (
              <li className="text-muted-foreground">暂无血缘记录</li>
            ) : null}
          </DocumentProcessingList>
        </div>
      </CardContent>
    </Card>
  )
}

function DocumentProcessingList({
  title,
  children,
}: {
  title: string
  children: ReactNode
}) {
  return (
    <section className="rounded-md border p-3">
      <h3 className="mb-2 font-medium">{title}</h3>
      <ul className="space-y-2">{children}</ul>
    </section>
  )
}

function formatFileBytes(value: number) {
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`
  return `${(value / (1024 * 1024)).toFixed(1)} MiB`
}

function formatDependencyState(value: "ready" | "unavailable") {
  return value === "ready" ? "就绪" : "不可用"
}

function JobRow({
  job,
  detailState,
}: {
  job: RuntimeJob
  detailState: ReturnType<typeof useListNavigation>["detailState"]
}) {
  const [open, setOpen] = useState(false)
  const summary = job.execution_summary
  const execution =
    summary.execution_status === "UNKNOWN"
      ? job.status
      : summary.execution_status
  const delivery = summary.delivery_status
  return (
    <>
      <TableRow>
        <TableCell>
          <Link
            state={detailState}
            to={`/operations/jobs/${encodeURIComponent(job.id)}`}
            className="block max-w-[clamp(5.25rem,calc(100vw-16.5rem),9rem)] hover:underline sm:max-w-52"
            title={job.id}
          >
            <span className="block truncate font-medium">
              {job.business_application_name ||
                job.business_application_code ||
                "历史任务"}
            </span>
            <span className="mt-1 block truncate font-mono text-xs text-muted-foreground">
              {job.id}
            </span>
          </Link>
        </TableCell>
        <TableCell>
          <Badge
            variant={
              ["FAILED", "TIMEOUT"].includes(execution)
                ? "destructive"
                : "secondary"
            }
          >
            {jobStatusLabel(execution)}
          </Badge>
        </TableCell>
        <TableCell>
          <Badge
            variant={
              delivery === "SUCCEEDED"
                ? "outline"
                : deliveryBadgeVariant(delivery)
            }
            className={
              delivery === "SUCCEEDED"
                ? "border-emerald-200 text-emerald-700 dark:border-emerald-800 dark:text-emerald-300"
                : undefined
            }
          >
            {deliveryStatusLabel(delivery)}
          </Badge>
        </TableCell>
        <TableCell className="hidden md:table-cell">
          {job.user_display_name || runtimeUserLabel(job)}
        </TableCell>
        <TableCell className="hidden text-muted-foreground lg:table-cell">
          {formatDate(job.created_at)}
        </TableCell>
        <TableCell className="hidden tabular-nums md:table-cell">
          {formatDuration(summary.total_duration_ms)}
        </TableCell>
        <TableCell className="hidden xl:table-cell">
          <ToolContractStatusBadge status={job.tool_contract.status} />
        </TableCell>
        <TableCell>
          <Button
            size="icon-sm"
            variant="ghost"
            aria-label={`${open ? "收起" : "展开"} ${job.id} 运行摘要`}
            aria-expanded={open}
            onClick={() => setOpen(!open)}
          >
            <ChevronDownIcon className={open ? "rotate-180" : ""} />
          </Button>
        </TableCell>
      </TableRow>
      {open && (
        <TableRow>
          <TableCell colSpan={8} className="bg-muted/20 whitespace-normal">
            <div className="grid gap-2 text-xs sm:grid-cols-2">
              <p>
                {job.business_application_id
                  ? runtimeApplicationLabel(job)
                  : "历史兼容任务（无业务应用归因）"}{" "}
                ·{" "}
                {job.business_application_publication_id ||
                  job.business_application_runtime_status}
              </p>
              <p>
                用户 {runtimeUserLabel(job)} · {job.source_channel} ·{" "}
                {runtimeStatusLabel(job.business_application_runtime_status)}
              </p>
              <p className="lg:hidden">创建时间 {formatDate(job.created_at)}</p>
              <div className="xl:hidden">
                工具契约{" "}
                <ToolContractStatusBadge status={job.tool_contract.status} />
              </div>
              <p>
                Agent {job.agent_code || "未知"} ·{" "}
                {summary.models.join("、") || "模型未知"} ·{" "}
                {accountingStatusLabel(summary.accounting_status)}
              </p>
              <p>
                总耗时 {formatDuration(summary.total_duration_ms)} · API{" "}
                {formatDuration(summary.total_api_duration_ms)} · 工具{" "}
                {job.tool_call_count} 次
              </p>
              <p>
                输入 {formatCounter(summary.input_tokens)} · 输出{" "}
                {formatCounter(summary.output_tokens)} · 缓存创建{" "}
                {formatCounter(summary.cache_creation_input_tokens)} · 缓存读取{" "}
                {formatCounter(summary.cache_read_input_tokens)}
              </p>
              <p>
                模型轮次{" "}
                {summary.accounting_status === "UNAVAILABLE"
                  ? "未采集"
                  : summary.observed_model_turn_count}{" "}
                · 估算成本 {formatCost(summary.estimated_cost_usd)}
              </p>
              {summary.display_failure_stage && (
                <p className="text-destructive">
                  失败位置 {failureStageLabel(summary.display_failure_stage)} ·{" "}
                  {summary.failure_code || job.last_error_code}{" "}
                  {summary.failure_summary || job.error_summary}
                </p>
              )}
            </div>
          </TableCell>
        </TableRow>
      )}
    </>
  )
}

export function RuntimeJobDetailPage() {
  const { state } = useLocation()
  const jobId = useParams().jobId ?? ""
  const query = useRuntimeJob(jobId)
  if (query.isLoading) return <PageSkeleton />
  if (query.isError || !query.data) {
    return (
      <PageFrame>
        <ApplicationState
          error={query.error}
          retry={() => void query.refetch()}
        />
      </PageFrame>
    )
  }
  const job = query.data.job
  return (
    <PageFrame>
      <PageBack />
      <h1 className="text-2xl font-semibold">任务运行归因</h1>
      <p className="mt-1 font-mono text-xs text-muted-foreground">{job.id}</p>
      <div className="mt-5 grid gap-4 xl:grid-cols-2">
        <FactCard
          title="固定版本"
          rows={[
            [
              "业务应用",
              job.business_application_code || "legacy_unattributed",
            ],
            ["业务应用 ID", job.business_application_id || "未归因"],
            ["发布版本", job.business_application_publication_id || "未归因"],
            ["部署 ID", job.business_application_deployment_id || "未归因"],
            ["路由 ID", job.business_application_route_id || "未归因"],
            [
              "运行状态",
              runtimeStatusLabel(job.business_application_runtime_status),
            ],
          ]}
        />
        <FactCard
          title="执行关联"
          rows={[
            ["状态", jobStatusLabel(job.status)],
            ["Agent", job.agent_code],
            ["关联 ID", job.correlation_id || "无"],
            ["来源", job.source_channel],
            ["连接器", sourceConnectorLabel(job)],
            ["创建时间", formatDate(job.created_at)],
          ]}
        />
        <FactCard
          title="固定执行策略"
          rows={[
            ["结构版本", `v${job.execution_policy.schema_version}`],
            ["请求限制", policyText(job.execution_policy.requested)],
            ["实际限制", policyText(job.execution_policy.effective)],
            [
              "Agent 发布版本",
              job.execution_policy.sources.agent_publication_id || "运行时默认",
            ],
            ["实际工具调用", String(job.tool_call_count)],
            [
              "策略耗尽",
              job.execution_policy_exhausted
                ? `是（${job.last_error_code}）`
                : "否",
            ],
          ]}
        />
      </div>
      <ExecutionAccountingPanel summary={query.data.execution_summary} />
      <ExecutionEvidenceTimeline
        job={job}
        dispatch={query.data.dispatch}
        steps={query.data.steps}
        toolCalls={query.data.tool_calls}
        mcpOperationLinks={query.data.mcp_operation_links}
      />
      <DeliveryTimeline
        jobStatus={job.status}
        events={query.data.deliveries.events}
        attempts={query.data.deliveries.attempts}
        chunks={query.data.deliveries.chunks}
      />
      <details className="mt-4 min-w-0 rounded-xl border p-4">
        <summary className="cursor-pointer font-medium">
          运行诊断与审计{" "}
          <ToolContractStatusBadge status={job.tool_contract.status} />
        </summary>
        <AgentRunAuditPanel jobId={job.id} audits={query.data.run_audits} />
        <ToolContractPanel value={query.data.tool_contract} />
        <FileWorkspacePolicyPanel value={query.data.file_workspace} />
        <ModelCallsPanel
          key={job.id}
          jobId={job.id}
          initialPage={query.data.model_calls}
        />
      </details>
      <Card className="mt-4 shadow-none">
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <MessagesSquareIcon className="size-4" aria-hidden="true" />
            会话
          </CardTitle>
        </CardHeader>
        <CardContent>
          <Link
            className={buttonVariants({ variant: "outline" })}
            state={state}
            to={`/operations/conversations/${encodeURIComponent(job.session_id)}`}
          >
            查看会话与同会话任务
          </Link>
        </CardContent>
      </Card>
    </PageFrame>
  )
}

function AgentRunAuditPanel({
  jobId,
  audits,
}: {
  jobId: string
  audits: AgentRunAudit[]
}) {
  const summary = summarizeRunAudits(audits)
  return (
    <Card className="mt-4 shadow-none">
      <CardHeader>
        <CardTitle>上下文与原始运行审计</CardTitle>
        <p className="text-sm text-muted-foreground">展开后分段加载正文。</p>
      </CardHeader>
      <CardContent className="space-y-4">
        {!audits.length ? (
          <p className="rounded-md border border-dashed p-4 text-sm text-muted-foreground">
            此历史 Job 没有上下文审计记录；不据此推断当时的
            Prompt、工具或模型响应。
          </p>
        ) : (
          <>
            <dl className="grid gap-3 text-sm sm:grid-cols-2 xl:grid-cols-5">
              <Metric label="Runtime 调用" value={`${audits.length} 次`} />
              <Metric
                label="模型请求"
                value={`${summary.modelRequestCount} 次`}
              />
              <Metric
                label="峰值请求上下文"
                value={`${formatCounter(summary.maxRequestContextTokens)} tokens`}
              />
              <Metric
                label="累计输入 / 输出"
                value={`${formatCounter(summary.cumulativeInputTokens)} / ${formatCounter(summary.cumulativeOutputTokens)}`}
              />
              <Metric
                label="缓存创建 / 读取"
                value={`${formatCounter(summary.cacheCreationInputTokens)} / ${formatCounter(summary.cacheReadInputTokens)}`}
              />
              <Metric
                label="累计成本"
                value={formatCost(String(summary.totalCostUsd))}
              />
              <Metric
                label="注册工具峰值"
                value={`${summary.registeredToolCount} 个`}
              />
              <Metric
                label="加载工具峰值"
                value={`${summary.maxLoadedToolCount} 个`}
              />
              <Metric
                label="无需确认工具峰值"
                value={`${summary.autoApprovedToolCount} 个`}
              />
              <Metric
                label="实际工具调用"
                value={`${summary.toolCallCount} 次`}
              />
              <Metric
                label="单次最多不同工具"
                value={`${summary.distinctToolCount} 个`}
              />
            </dl>
            <div className="space-y-3">
              {audits.map((audit) => (
                <RunAuditInvocation
                  key={audit.id}
                  jobId={jobId}
                  audit={audit}
                />
              ))}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  )
}

function RunAuditInvocation({
  jobId,
  audit,
}: {
  jobId: string
  audit: AgentRunAudit
}) {
  return (
    <section className="space-y-3 rounded-lg border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
        <div>
          <p className="font-medium">
            Runtime 调用 #{audit.attempt_no} · {audit.status}
          </p>
          <p className="mt-1 font-mono text-xs text-muted-foreground">
            {audit.invocation_id}
          </p>
        </div>
        <p className="text-xs text-muted-foreground">
          {formatDate(audit.started_at)} → {formatDate(audit.finished_at)}
        </p>
      </div>
      <RunAuditDisclosure title="完整上下文与 Prompt">
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="context_manifest"
          label="上下文清单"
        />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="system_prompt"
          label="System Prompt"
        />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="user_prompt"
          label="User Prompt / 会话正文"
        />
      </RunAuditDisclosure>
      <RunAuditDisclosure title="模型请求与原始响应">
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="model_requests"
          label="逐请求上下文"
        />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="api_requests"
          label="原始 API 请求体"
        />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="api_responses"
          label="原始 API 响应体"
        />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="sdk_messages"
          label="SDK 原始消息流"
        />
      </RunAuditDisclosure>
      <RunAuditDisclosure title="工具定义、权限与执行原文">
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="tool_definitions"
          label="注册 / 加载工具定义"
        />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="permission_snapshot"
          label="权限快照"
        />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="tool_executions"
          label="工具输入与结果"
        />
      </RunAuditDisclosure>
      <RunAuditDisclosure title="Token、成本与审计元数据">
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="usage"
          label="Usage 原文"
        />
        <AuditJson label="调优摘要" value={audit.summary} />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="init_snapshot"
          label="SDK Init 快照"
        />
        <AuditFieldViewer
          jobId={jobId}
          auditId={audit.id}
          field="error"
          label="错误原文"
        />
        <AuditJson
          label="审计身份"
          value={{
            request_digest: audit.request_digest,
            audit_sha256: audit.audit_sha256,
            raw_api_capture_status: audit.raw_api_capture_status,
            provider_thinking_disclosure: audit.provider_thinking_disclosure,
          }}
        />
      </RunAuditDisclosure>
    </section>
  )
}

function RunAuditDisclosure({
  title,
  children,
}: {
  title: string
  children: ReactNode
}) {
  const [open, setOpen] = useState(false)
  return (
    <details
      className="group rounded-md border bg-muted/10"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary className="cursor-pointer px-3 py-2 text-sm font-medium select-none">
        {title}
      </summary>
      {open ? <div className="space-y-3 border-t p-3">{children}</div> : null}
    </details>
  )
}

function AuditFieldViewer({
  jobId,
  auditId,
  field,
  label,
}: {
  jobId: string
  auditId: string
  field: AgentRunAuditField
  label: string
}) {
  const [cursors, setCursors] = useState([""])
  const cursor = cursors.at(-1) ?? ""
  const query = useRuntimeJobAuditField(jobId, auditId, field, cursor, true)
  const page = query.data

  return (
    <section className="space-y-2" data-audit-field={field}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-xs font-medium text-muted-foreground">{label}</h4>
        {page ? (
          <span className="text-xs text-muted-foreground">
            {auditFieldRange(page.start_offset, page.end_offset)}，共{" "}
            {page.total_chars} 字符
          </span>
        ) : null}
      </div>
      {query.isLoading ? <Skeleton className="h-28 w-full" /> : null}
      {query.isError ? (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 p-3 text-xs text-destructive">
          <span>正文加载失败，请重试。</span>
          <Button
            size="sm"
            variant="outline"
            onClick={() => void query.refetch()}
          >
            重试
          </Button>
        </div>
      ) : null}
      {page ? (
        <>
          <pre className="max-h-[32rem] overflow-auto rounded-md bg-muted/50 p-3 text-xs break-words whitespace-pre-wrap">
            {page.content || "（空）"}
          </pre>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs text-muted-foreground">
              内容格式：{page.content_type === "json" ? "JSON" : "文本"}
            </span>
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                aria-label={`${label}上一段`}
                disabled={cursors.length === 1 || query.isFetching}
                onClick={() =>
                  setCursors((current) =>
                    current.length > 1 ? current.slice(0, -1) : current
                  )
                }
              >
                上一段
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                aria-label={`${label}下一段`}
                disabled={
                  !page.has_more || !page.next_cursor || query.isFetching
                }
                onClick={() => {
                  if (page.next_cursor) {
                    setCursors((current) => [
                      ...current,
                      page.next_cursor ?? "",
                    ])
                  }
                }}
              >
                下一段
              </Button>
            </div>
          </div>
        </>
      ) : null}
    </section>
  )
}

function auditFieldRange(startOffset: number, endOffset: number) {
  if (endOffset <= startOffset) return "0 字符"
  return `第 ${startOffset + 1}–${endOffset} 字符`
}

function AuditDisclosure({
  title,
  children,
}: {
  title: string
  children: ReactNode
}) {
  return (
    <details className="group rounded-md border bg-muted/10">
      <summary className="cursor-pointer px-3 py-2 text-sm font-medium select-none">
        {title}
      </summary>
      <div className="space-y-3 border-t p-3">{children}</div>
    </details>
  )
}

function AuditJson({ label, value }: { label: string; value: unknown }) {
  return <AuditText label={label} value={JSON.stringify(value, null, 2)} />
}

function AuditText({ label, value }: { label: string; value: string }) {
  return (
    <section className="space-y-1">
      <h4 className="text-xs font-medium text-muted-foreground">{label}</h4>
      <pre className="max-h-[32rem] overflow-auto rounded-md bg-muted/50 p-3 text-xs break-words whitespace-pre-wrap">
        {value || "（空）"}
      </pre>
    </section>
  )
}

function summarizeRunAudits(audits: AgentRunAudit[]) {
  return audits.reduce(
    (total, audit) => ({
      modelRequestCount:
        total.modelRequestCount + audit.summary.model_request_count,
      maxRequestContextTokens: Math.max(
        total.maxRequestContextTokens,
        audit.summary.max_request_context_tokens
      ),
      cumulativeInputTokens:
        total.cumulativeInputTokens + audit.summary.cumulative_input_tokens,
      cumulativeOutputTokens:
        total.cumulativeOutputTokens + audit.summary.cumulative_output_tokens,
      cacheCreationInputTokens:
        total.cacheCreationInputTokens +
        audit.summary.cache_creation_input_tokens,
      cacheReadInputTokens:
        total.cacheReadInputTokens + audit.summary.cache_read_input_tokens,
      totalCostUsd: total.totalCostUsd + audit.summary.total_cost_usd,
      registeredToolCount: Math.max(
        total.registeredToolCount,
        audit.summary.registered_tool_count
      ),
      maxLoadedToolCount: Math.max(
        total.maxLoadedToolCount,
        audit.summary.max_loaded_tool_count
      ),
      autoApprovedToolCount: Math.max(
        total.autoApprovedToolCount,
        audit.summary.auto_approved_tool_count
      ),
      toolCallCount: total.toolCallCount + audit.summary.tool_call_count,
      distinctToolCount: Math.max(
        total.distinctToolCount,
        audit.summary.distinct_tool_count
      ),
    }),
    {
      modelRequestCount: 0,
      maxRequestContextTokens: 0,
      cumulativeInputTokens: 0,
      cumulativeOutputTokens: 0,
      cacheCreationInputTokens: 0,
      cacheReadInputTokens: 0,
      totalCostUsd: 0,
      registeredToolCount: 0,
      maxLoadedToolCount: 0,
      autoApprovedToolCount: 0,
      toolCallCount: 0,
      distinctToolCount: 0,
    }
  )
}

function ToolContractPanel({ value }: { value: ToolContractEvidence }) {
  return (
    <Card className="mt-4 shadow-none" data-testid="tool-contract-panel">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2">
          工具契约对账
          <ToolContractStatusBadge status={value.summary.status} />
        </CardTitle>
        <p className="text-sm text-muted-foreground">{value.notice}</p>
      </CardHeader>
      <CardContent className="space-y-4">
        <dl className="grid gap-3 text-sm sm:grid-cols-2 xl:grid-cols-4">
          <Metric
            label="最后观测 Invocation"
            value={value.summary.last_invocation_id || "未观测"}
          />
          <Metric
            label="Prompt 模板"
            value={value.summary.prompt_template_version || "未观测"}
          />
          <LongCopyMetric
            label="观测 Hash"
            value={value.summary.observation_hash}
          />
          <LongCopyMetric
            label="Prompt Contract Hash"
            value={value.summary.prompt_contract_hash}
          />
        </dl>
        <AuditDisclosure title="Job Frozen Snapshot">
          {value.snapshot ? (
            <div className="space-y-2 text-xs">
              <LongCopyMetric
                label={`Snapshot v${value.snapshot.schema_version}`}
                value={value.snapshot.snapshot_hash}
              />
              <ToolNameList
                items={value.snapshot.tools.map((tool) => ({
                  key: `${tool.server_code}:${tool.tool_name}`,
                  name: `${tool.server_code} / ${tool.tool_name}`,
                  detail: tool.schema_hash,
                }))}
                empty="冻结快照中没有工具。"
              />
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">
              此 Job 没有 MCP Tool Snapshot。
            </p>
          )}
        </AuditDisclosure>
        <div className="space-y-3">
          {value.observations.map((observation) => (
            <article
              key={`${observation.invocation_id}:${observation.sequence}`}
              className="space-y-3 rounded-lg border p-3"
            >
              <header className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <p className="font-mono text-xs font-medium break-all">
                    {observation.invocation_id}
                  </p>
                  <p className="mt-1 text-xs text-muted-foreground">
                    {formatDate(observation.created_at)} · event sequence{" "}
                    {observation.sequence}
                  </p>
                </div>
                <ToolContractStatusBadge status={observation.status} />
              </header>
              <dl className="grid gap-3 text-sm sm:grid-cols-2 xl:grid-cols-3">
                <LongCopyMetric
                  label="Observation Hash"
                  value={observation.observation_hash}
                />
                <LongCopyMetric
                  label="Snapshot Hash"
                  value={observation.snapshot_hash}
                />
                <LongCopyMetric
                  label="Request Digest"
                  value={observation.request_digest}
                />
              </dl>
              <AuditDisclosure title="组件构建身份">
                <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-4">
                  {observation.component_build_identities.map((identity) => (
                    <div
                      key={identity.component}
                      className="rounded-md bg-muted/40 p-2 text-xs"
                    >
                      <p className="font-medium">{identity.component}</p>
                      <p className="mt-1 break-all text-muted-foreground">
                        revision {identity.source_revision} · build{" "}
                        {identity.build_id}
                      </p>
                      <p className="break-all text-muted-foreground">
                        {identity.platform}
                      </p>
                      {identity.image_digest ? (
                        <LongCopyValue value={identity.image_digest} />
                      ) : null}
                    </div>
                  ))}
                </div>
              </AuditDisclosure>
              <AuditDisclosure title="A. Job frozen">
                <ToolNameList
                  items={observation.job_frozen.map((tool) => ({
                    key: `${tool.server_code}:${tool.tool_name}`,
                    name: `${tool.server_code} / ${tool.tool_name}`,
                    detail: tool.schema_hash,
                  }))}
                  empty="无冻结工具"
                />
              </AuditDisclosure>
              <AuditDisclosure title="B. File MCP live">
                <p className="mb-2 text-xs text-muted-foreground">
                  {observation.file_mcp_live.status}
                </p>
                <LongCopyMetric
                  label="Live toolset hash"
                  value={observation.file_mcp_live.toolset_hash}
                />
                <ToolNameList
                  items={observation.file_mcp_live.tools.map((tool) => ({
                    key: `${tool.server_code}:${tool.tool_name}`,
                    name: `${tool.server_code} / ${tool.tool_name}`,
                    detail: `${tool.status} · ${tool.schema_hash}`,
                  }))}
                  empty="未取得 File MCP live tools/list"
                />
              </AuditDisclosure>
              <AuditDisclosure title="C. Runtime effective">
                <ToolNameList
                  items={observation.runtime_effective.map((tool) => ({
                    key: tool.sdk_tool_name,
                    name: tool.sdk_tool_name,
                    detail: `${toolContractOriginLabel(tool.origin)} · ${tool.authorization_status} · ${tool.schema_hash}`,
                  }))}
                  empty="无有效工具"
                />
              </AuditDisclosure>
              <AuditDisclosure title="D. Prompt declaration">
                <p className="text-xs text-muted-foreground">
                  模板 {observation.prompt.template_version || "未知"}
                </p>
                <LongCopyMetric
                  label="Contract hash"
                  value={observation.prompt.contract_hash}
                />
                <ToolNameList
                  items={observation.prompt.declared_tools.map((name) => ({
                    key: name,
                    name,
                    detail: "Prompt declared callable",
                  }))}
                  empty="Prompt 未声明可调用工具"
                />
              </AuditDisclosure>
              <AuditDisclosure title="逐工具状态矩阵">
                {observation.matrix.length ? (
                  <div className="overflow-x-auto">
                    <table className="w-full min-w-[560px] text-left text-xs">
                      <thead className="border-b text-muted-foreground">
                        <tr>
                          <th className="pb-2 font-medium">服务</th>
                          <th className="pb-2 font-medium">工具</th>
                          <th className="pb-2 font-medium">状态</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y">
                        {observation.matrix.map((row) => (
                          <tr
                            key={`${row.server_code}:${row.tool_name}:${row.status}`}
                          >
                            <td className="py-2 pr-3">{row.server_code}</td>
                            <td className="py-2 pr-3 font-mono break-all">
                              {row.tool_name}
                            </td>
                            <td className="py-2">
                              <Badge
                                variant={
                                  row.status === "MATCH" ||
                                  row.status === "RUNTIME_DERIVED"
                                    ? "secondary"
                                    : row.status === "EXTRA_REMOTE_IGNORED"
                                      ? "outline"
                                      : "destructive"
                                }
                              >
                                {row.status}
                              </Badge>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p className="mt-2 text-xs text-muted-foreground">
                    无逐工具状态。
                  </p>
                )}
              </AuditDisclosure>
            </article>
          ))}
        </div>
      </CardContent>
    </Card>
  )
}

function ToolNameList({
  items,
  empty,
}: {
  items: Array<{ key: string; name: string; detail: string }>
  empty: string
}) {
  if (!items.length) {
    return <p className="text-xs text-muted-foreground">{empty}</p>
  }
  return (
    <ul className="mt-2 space-y-2">
      {items.map((item) => (
        <li key={item.key} className="min-w-0 text-xs">
          <LongCopyValue value={item.name} />
          <p
            className="mt-1 font-mono break-all text-muted-foreground"
            title={item.detail}
          >
            {boundedValue(item.detail)}
          </p>
        </li>
      ))}
    </ul>
  )
}

function LongCopyMetric({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="mt-1">
        <LongCopyValue value={value} />
      </dd>
    </div>
  )
}

function LongCopyValue({ value }: { value: string }) {
  const [copied, setCopied] = useState(false)
  if (!value)
    return <span className="text-xs text-muted-foreground">未观测</span>
  return (
    <span className="flex min-w-0 items-center gap-2">
      <span className="min-w-0 truncate font-mono text-xs" title={value}>
        {boundedValue(value)}
      </span>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-6 shrink-0 px-2 text-xs"
        aria-label={`复制 ${value}`}
        onClick={() => {
          void navigator.clipboard?.writeText(value).then(() => {
            setCopied(true)
            window.setTimeout(() => setCopied(false), 1200)
          })
        }}
      >
        {copied ? "已复制" : "复制"}
      </Button>
    </span>
  )
}

function ToolContractStatusBadge({
  status,
}: {
  status: "MATCH" | "DRIFT" | "NOT_OBSERVED"
}) {
  return (
    <Badge
      variant={
        status === "MATCH"
          ? "secondary"
          : status === "DRIFT"
            ? "destructive"
            : "outline"
      }
    >
      {status === "MATCH"
        ? "MATCH"
        : status === "DRIFT"
          ? "DRIFT"
          : "NOT_OBSERVED（不等于健康）"}
    </Badge>
  )
}

function toolContractOriginLabel(
  value: "frozen_mcp" | "runtime_derived" | "sdk_builtin"
) {
  if (value === "runtime_derived") return "Runtime 派生"
  if (value === "sdk_builtin") return "SDK 内建"
  return "冻结 MCP"
}

function boundedValue(value: string) {
  return value.length > 72 ? `${value.slice(0, 34)}…${value.slice(-24)}` : value
}

function FileWorkspacePolicyPanel({ value }: { value: FileWorkspaceEvidence }) {
  const frozen = new Map(value.formats.map((item) => [item.format_code, item]))
  const matrix = [
    ["TXT", "读取、创建、编辑、提交、发送"],
    ["LOG", "只读并发送既有精确版本"],
    ["MARKDOWN", "读取、创建、编辑、提交、发送；不渲染正文"],
  ]
  const documentFormats = DOCUMENT_RUNTIME_FILE_FORMATS.filter((format) =>
    frozen.has(format)
  )
  const otherFormats = value.formats.filter(
    (item) =>
      !(TEXT_RUNTIME_FILE_FORMATS as readonly string[]).includes(
        item.format_code
      ) &&
      !(DOCUMENT_RUNTIME_FILE_FORMATS as readonly string[]).includes(
        item.format_code
      )
  )
  return (
    <Card className="mt-4 shadow-none">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2">
          文件规则
          <Badge variant="outline">平台固定</Badge>
          <Badge variant={value.enabled ? "secondary" : "outline"}>
            {value.enabled ? "已冻结 Job Manifest" : "未创建文件清单"}
          </Badge>
        </CardTitle>
        <p className="text-sm text-muted-foreground">
          来源 当前平台规则
          {value.manifest_schema_version
            ? ` · Manifest v${value.manifest_schema_version}`
            : ""}
          。这里只展示格式和操作摘要，不读取或渲染文件正文。
        </p>
      </CardHeader>
      <CardContent className="space-y-3">
        <dl className="grid gap-3 text-sm lg:grid-cols-3">
          {matrix.map(([format, capability]) => {
            const item = frozen.get(format)
            return (
              <div key={format} className="rounded-lg border p-3">
                <dt className="font-medium">{format}</dt>
                <dd className="mt-1 text-xs text-muted-foreground">
                  {capability}
                </dd>
                <dd className="mt-2 text-xs">
                  输入 Manifest {item?.file_count ?? 0} 个文件
                  {item?.allowed_actions.length
                    ? ` · ${item.allowed_actions.join(" / ")}`
                    : ""}
                </dd>
              </div>
            )
          })}
        </dl>
        {documentFormats.length ? (
          <dl className="grid gap-3 text-sm lg:grid-cols-3">
            {documentFormats.map((format) => {
              const item = frozen.get(format)
              return (
                <div key={format} className="rounded-lg border p-3">
                  <dt className="font-medium">{format}</dt>
                  <dd className="mt-1 text-xs text-muted-foreground">
                    元数据、保留、发送原件；可读正文只走 Markdown
                    表示，原件不进沙盒
                  </dd>
                  <dd className="mt-2 text-xs">
                    输入 Manifest {item?.file_count ?? 0} 个文件
                    {item?.allowed_actions.length
                      ? ` · ${item.allowed_actions.join(" / ")}`
                      : ""}
                  </dd>
                </div>
              )
            })}
          </dl>
        ) : null}
        {otherFormats.length ? (
          <dl className="grid gap-3 text-sm lg:grid-cols-3">
            {otherFormats.map((item) => (
              <div key={item.format_code} className="rounded-lg border p-3">
                <dt className="font-medium">{item.format_code}</dt>
                <dd className="mt-1 text-xs text-muted-foreground">
                  清单已冻结该格式，页面仅展示计数和允许动作。
                </dd>
                <dd className="mt-2 text-xs">
                  输入 Manifest {item.file_count} 个文件
                  {item.allowed_actions.length
                    ? ` · ${item.allowed_actions.join(" / ")}`
                    : ""}
                </dd>
              </div>
            ))}
          </dl>
        ) : null}
        {value.output_commits.length ? (
          <div className="rounded-lg border p-3 text-sm">
            <p className="font-medium">本 Job 输出提交</p>
            <dl className="mt-2 space-y-1 text-xs">
              {value.output_commits.map((item) => (
                <div
                  key={`${item.format_code}:${item.status}`}
                  className="flex flex-wrap items-center gap-1"
                >
                  <dt>{item.format_code}</dt>
                  <dd>
                    · {item.commit_count} 个 · {item.status}
                  </dd>
                </div>
              ))}
            </dl>
            <p className="mt-2 text-xs text-muted-foreground">
              来源：文件提交记录。
            </p>
          </div>
        ) : null}
      </CardContent>
    </Card>
  )
}

function ExecutionAccountingPanel({ summary }: { summary: ExecutionSummary }) {
  return (
    <Card className="mt-4 shadow-none">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2">
          执行核算
          <Badge variant="outline">
            {accountingStatusLabel(summary.accounting_status)}
          </Badge>
        </CardTitle>
        <p className="text-sm text-muted-foreground">
          Agent 执行 {summary.execution_status} · Delivery{" "}
          {summary.delivery_status}
        </p>
      </CardHeader>
      <CardContent>
        <dl className="grid gap-3 text-sm sm:grid-cols-2 xl:grid-cols-4">
          <Metric
            label="总耗时"
            value={formatDuration(summary.total_duration_ms)}
          />
          <Metric
            label="模型 API 耗时"
            value={formatDuration(summary.total_api_duration_ms)}
          />
          <Metric
            label="输入 Token"
            value={formatCounter(summary.input_tokens)}
          />
          <Metric
            label="输出 Token"
            value={formatCounter(summary.output_tokens)}
          />
          <Metric
            label="缓存创建 Token"
            value={formatCounter(summary.cache_creation_input_tokens)}
          />
          <Metric
            label="缓存读取 Token"
            value={formatCounter(summary.cache_read_input_tokens)}
          />
          <Metric
            label="估算成本"
            value={formatCost(summary.estimated_cost_usd)}
          />
          <Metric
            label="模型轮次 / Runtime 调用"
            value={`${summary.observed_model_turn_count} 次 / ${summary.runtime_invocation_count} 次`}
          />
        </dl>
        <p className="mt-4 text-xs text-muted-foreground">
          <span>{summary.api_retry_count} 次 API 重试</span>
          {summary.display_failure_stage
            ? ` · 失败位置 ${failureStageLabel(summary.display_failure_stage)}`
            : " · 未定位到执行失败"}
          {summary.retry_exhausted ? " · Job 重试已耗尽" : ""}
        </p>
        {summary.failure_code || summary.failure_summary ? (
          <div className="mt-3 text-sm break-words text-destructive">
            <p className="font-medium">执行失败原因</p>
            {summary.failure_code ? <p>{summary.failure_code}</p> : null}
            {summary.failure_summary ? <p>{summary.failure_summary}</p> : null}
          </div>
        ) : null}
      </CardContent>
    </Card>
  )
}

function ModelCallsPanel({
  jobId,
  initialPage,
}: {
  jobId: string
  initialPage: ModelCallPage
}) {
  const [calls, setCalls] = useState<ModelCall[]>(initialPage.items)
  const [hasMore, setHasMore] = useState(initialPage.has_more)
  const [cursor, setCursor] = useState(initialPage.next_cursor)
  const [isLoadingMore, setIsLoadingMore] = useState(false)
  const [loadError, setLoadError] = useState("")

  async function loadMore() {
    if (!cursor || isLoadingMore) return
    setIsLoadingMore(true)
    setLoadError("")
    try {
      const page = await listRuntimeJobModelCalls(
        jobId,
        cursor,
        initialPage.limit
      )
      setCalls((current) => {
        const knownIds = new Set(current.map((call) => call.id))
        return [
          ...current,
          ...page.items.filter((call) => !knownIds.has(call.id)),
        ]
      })
      setHasMore(page.has_more)
      setCursor(page.next_cursor)
    } catch {
      setLoadError("加载更多模型请求失败，请重试。")
    } finally {
      setIsLoadingMore(false)
    }
  }

  return (
    <Card className="mt-4 shadow-none">
      <CardHeader>
        <CardTitle>模型请求</CardTitle>
        <p className="text-sm text-muted-foreground">
          按模型轮次展示 SDK 标识和用量。
        </p>
      </CardHeader>
      <CardContent>
        {calls.length ? (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[900px] text-left text-sm">
              <thead className="border-b text-xs text-muted-foreground">
                <tr>
                  <th className="pb-2 font-medium">模型 / 标识</th>
                  <th className="pb-2 font-medium">状态</th>
                  <th className="pb-2 font-medium">耗时</th>
                  <th className="pb-2 font-medium">Token</th>
                  <th className="pb-2 font-medium">停止 / 错误</th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {calls.map((call) => (
                  <tr key={call.id}>
                    <td className="py-3 pr-4">
                      <p className="font-medium">{call.model_id}</p>
                      {call.provider_request_id ? (
                        <p className="mt-1 font-mono text-xs text-muted-foreground">
                          Request {call.provider_request_id}
                        </p>
                      ) : null}
                      {call.provider_message_id ? (
                        <p className="font-mono text-xs text-muted-foreground">
                          Message {call.provider_message_id}
                        </p>
                      ) : null}
                      {!call.provider_request_id &&
                      !call.provider_message_id ? (
                        <p className="mt-1 text-xs text-muted-foreground">
                          标识不可用
                        </p>
                      ) : null}
                    </td>
                    <td className="py-3 pr-4">{call.status}</td>
                    <td className="py-3 pr-4">
                      {call.duration_source === "SDK_OBSERVED"
                        ? `SDK 观测 · ${formatDuration(call.duration_ms)}`
                        : "不可用（SDK 未提供请求起点）"}
                    </td>
                    <td className="py-3 pr-4 text-xs">
                      <p>
                        输入 {formatCounter(call.input_tokens)} · 输出{" "}
                        {formatCounter(call.output_tokens)}
                      </p>
                      <p className="mt-1 text-muted-foreground">
                        缓存创建{" "}
                        {formatCounter(call.cache_creation_input_tokens)} ·
                        缓存读取 {formatCounter(call.cache_read_input_tokens)}
                      </p>
                    </td>
                    <td className="py-3 text-xs">
                      {[
                        call.stop_reason ? `停止 ${call.stop_reason}` : "",
                        call.error_code ? `错误 ${call.error_code}` : "",
                        call.error_summary || "",
                      ]
                        .filter(Boolean)
                        .join(" · ") || "未知"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">
            没有可用的模型轮次统计。
          </p>
        )}
        {loadError ? (
          <p className="mt-3 text-xs text-destructive" role="alert">
            {loadError}
          </p>
        ) : null}
        {hasMore && cursor ? (
          <Button
            className="mt-3"
            type="button"
            variant="outline"
            size="sm"
            disabled={isLoadingMore}
            onClick={() => void loadMore()}
          >
            {isLoadingMore ? "加载中…" : "加载更多模型请求"}
          </Button>
        ) : null}
      </CardContent>
    </Card>
  )
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="mt-1 min-w-0 font-medium [overflow-wrap:anywhere]">
        {value}
      </dd>
    </div>
  )
}

function ExecutionEvidenceTimeline({
  job,
  dispatch,
  steps,
  toolCalls,
  mcpOperationLinks,
}: {
  job: RuntimeJob
  dispatch: Record<string, unknown> | null | undefined
  steps: Array<Record<string, unknown>>
  toolCalls: Array<Record<string, unknown>>
  mcpOperationLinks: Array<Record<string, string>>
}) {
  return (
    <div className="mt-4 grid gap-4 xl:grid-cols-3">
      <Card className="shadow-none">
        <CardHeader>
          <CardTitle>Agent 时间线</CardTitle>
        </CardHeader>
        <CardContent>
          <ol className="space-y-3" aria-label="Agent 执行时间线">
            <TimelineItem label="Job 创建" value={formatDate(job.created_at)} />
            {job.started_at ? (
              <TimelineItem
                label="开始执行"
                value={formatDate(job.started_at)}
              />
            ) : null}
            {steps.map((step, index) => (
              <TimelineItem
                key={String(step.id ?? index)}
                label={String(step.title ?? step.step_type ?? "执行步骤")}
                value={String(step.content ?? "")}
              />
            ))}
            {job.finished_at ? (
              <TimelineItem
                label="执行结束"
                value={formatDate(job.finished_at)}
              />
            ) : null}
          </ol>
        </CardContent>
      </Card>
      <Card className="shadow-none">
        <CardHeader>
          <CardTitle>Dispatch 时间线</CardTitle>
        </CardHeader>
        <CardContent>
          {dispatch ? (
            <dl className="grid gap-2 text-sm sm:grid-cols-[7rem_1fr]">
              <dt className="text-muted-foreground">状态</dt>
              <dd>{String(dispatch.status ?? "")}</dd>
              <dt className="text-muted-foreground">尝试</dt>
              <dd>
                {String(dispatch.attempt_count ?? 0)} /{" "}
                {String(dispatch.max_attempts ?? 0)}
              </dd>
              <dt className="text-muted-foreground">重放</dt>
              <dd>{String(dispatch.replay_count ?? 0)}</dd>
              <dt className="text-muted-foreground">下次处理</dt>
              <dd>{formatDate(String(dispatch.next_attempt_at ?? ""))}</dd>
              {dispatch.last_error_code || dispatch.last_error_summary ? (
                <>
                  <dt className="text-muted-foreground">安全错误</dt>
                  <dd className="break-all text-destructive">
                    {[dispatch.last_error_code, dispatch.last_error_summary]
                      .filter(Boolean)
                      .map(String)
                      .join(" · ")}
                  </dd>
                </>
              ) : null}
            </dl>
          ) : (
            <p className="text-sm text-muted-foreground">
              尚未找到 Job Dispatch Outbox 事件。
            </p>
          )}
        </CardContent>
      </Card>
      <Card className="shadow-none">
        <CardHeader>
          <CardTitle>Tool Call 时间线</CardTitle>
        </CardHeader>
        <CardContent>
          {toolCalls.length ? (
            <ol className="space-y-3" aria-label="工具调用时间线">
              {toolCalls.map((toolCall, index) => (
                <TimelineItem
                  key={String(toolCall.id ?? index)}
                  label={`${String(toolCall.tool_name ?? "tool")} · ${String(toolCall.status ?? "")}`}
                  value={formatToolResponseSummary(
                    toolCall.response_summary,
                    String(toolCall.tool_name ?? ""),
                    String(toolCall.status ?? "")
                  )}
                />
              ))}
            </ol>
          ) : (
            <p className="text-sm text-muted-foreground">尚无工具调用。</p>
          )}
        </CardContent>
      </Card>
      <Card className="shadow-none">
        <CardHeader>
          <CardTitle>MCP 审计关联</CardTitle>
        </CardHeader>
        <CardContent>
          {mcpOperationLinks.length ? (
            <ol className="space-y-3" aria-label="MCP 审计关联列表">
              {mcpOperationLinks.map((link, index) => (
                <TimelineItem
                  key={`${link.agent_tool_call_id}:${link.mcp_call_id}:${index}`}
                  label={`${link.server_code || "MCP"} · ${link.mcp_call_id}`}
                  value={`Tool Call ${link.agent_tool_call_id}`}
                />
              ))}
            </ol>
          ) : (
            <p className="text-sm text-muted-foreground">尚无 MCP 审计关联。</p>
          )}
        </CardContent>
      </Card>
    </div>
  )
}

function TimelineItem({ label, value }: { label: string; value: string }) {
  return (
    <li className="border-l-2 pl-3">
      <p className="text-sm font-medium">{label}</p>
      <p className="mt-1 line-clamp-4 text-xs whitespace-pre-wrap text-muted-foreground">
        {value || "无摘要"}
      </p>
    </li>
  )
}

function DeliveryTimeline({
  jobStatus,
  events,
  attempts,
  chunks,
}: {
  jobStatus: string
  events: DeliveryEvent[]
  attempts: DeliveryAttempt[]
  chunks: DeliveryChunk[]
}) {
  const jobFinished = ["SUCCEEDED", "FAILED", "TIMEOUT"].includes(jobStatus)
  return (
    <Card className="mt-4 shadow-none">
      <CardHeader>
        <CardTitle>投递时间线</CardTitle>
        <p className="text-sm text-muted-foreground">
          投递成功表示结果已送达。
        </p>
      </CardHeader>
      <CardContent>
        {events.length ? (
          <ol className="space-y-4" aria-label="投递事件时间线">
            {events.map((event) => {
              const eventAttempts = attempts.filter(
                (attempt) => attempt.delivery_outbox_id === event.id
              )
              return (
                <li key={event.id} className="rounded-lg border p-4">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0">
                      <p className="font-mono text-xs break-all">{event.id}</p>
                      <p className="mt-1 text-sm font-medium">
                        {deliveryOutcomeText(jobStatus, event.status)}
                      </p>
                    </div>
                    <Badge variant={deliveryBadgeVariant(event.status)}>
                      {deliveryStatusLabel(event.status)}
                    </Badge>
                  </div>
                  <dl className="mt-4 grid gap-2 text-xs sm:grid-cols-[minmax(7rem,9rem)_minmax(0,1fr)]">
                    <dt className="text-muted-foreground">路由</dt>
                    <dd className="break-all">
                      {event.route_type}
                      {event.connector_id ? ` · ${event.connector_id}` : ""}
                    </dd>
                    <dt className="text-muted-foreground">尝试次数</dt>
                    <dd>
                      {event.attempt_count} / {event.max_attempts}
                    </dd>
                    <dt className="text-muted-foreground">重放次数</dt>
                    <dd>
                      {event.replay_count} / {event.max_replay_count}
                    </dd>
                    {["PENDING", "RETRY_WAIT"].includes(event.status) ? (
                      <>
                        <dt className="text-muted-foreground">下次处理</dt>
                        <dd>{formatDate(event.next_attempt_at)}</dd>
                      </>
                    ) : null}
                    {event.last_error_code || event.last_error_summary ? (
                      <>
                        <dt className="text-muted-foreground">安全错误</dt>
                        <dd className="break-all text-destructive">
                          {[event.last_error_code, event.last_error_summary]
                            .filter(Boolean)
                            .join(" · ")}
                        </dd>
                      </>
                    ) : null}
                  </dl>
                  <AttemptTimeline attempts={eventAttempts} chunks={chunks} />
                </li>
              )
            })}
          </ol>
        ) : (
          <p className="rounded-lg border border-dashed p-5 text-sm text-muted-foreground">
            {jobFinished
              ? "任务已结束，但缺少对应的投递事件；请检查事务与 Dispatcher。"
              : "Agent 尚未结束，暂未生成投递事件。"}
          </p>
        )}
      </CardContent>
    </Card>
  )
}

function AttemptTimeline({
  attempts,
  chunks,
}: {
  attempts: DeliveryAttempt[]
  chunks: DeliveryChunk[]
}) {
  if (!attempts.length) {
    return (
      <p className="mt-4 border-t pt-3 text-xs text-muted-foreground">
        尚无投递尝试。
      </p>
    )
  }
  return (
    <ol className="mt-4 space-y-3 border-t pt-3" aria-label="投递尝试时间线">
      {attempts.map((attempt) => {
        const attemptChunks = chunks.filter(
          (chunk) => chunk.attempt_id === attempt.id
        )
        return (
          <li key={attempt.id} className="text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium">
                {attempt.replay_no
                  ? `重放 ${attempt.replay_no} · 尝试 ${attempt.attempt_no}`
                  : `尝试 ${attempt.attempt_no}`}
              </span>
              <Badge variant={deliveryBadgeVariant(attempt.status)}>
                {deliveryAttemptStatusLabel(attempt.status)}
              </Badge>
              <span className="text-muted-foreground">
                {formatDate(attempt.created_at)}
              </span>
            </div>
            {attempt.error_code || attempt.error_message ? (
              <p className="mt-1 break-all text-destructive">
                {[attempt.error_code, attempt.error_message]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
            ) : null}
            {attemptChunks.length ? (
              <ul className="mt-2 flex flex-wrap gap-2" aria-label="投递分片">
                {attemptChunks.map((chunk) => (
                  <li key={chunk.id}>
                    <Badge variant={deliveryBadgeVariant(chunk.status)}>
                      分片 {chunk.chunk_index}/{chunk.chunk_count} ·{" "}
                      {deliveryChunkStatusLabel(chunk.status)}
                    </Badge>
                  </li>
                ))}
              </ul>
            ) : null}
          </li>
        )
      })}
    </ol>
  )
}

export function ConversationDetailPage() {
  const sessionId = useParams().sessionId ?? ""
  const query = useConversation(sessionId)
  if (query.isLoading) return <PageSkeleton />
  if (query.isError || !query.data) {
    return (
      <PageFrame>
        <ApplicationState
          error={query.error}
          retry={() => void query.refetch()}
        />
      </PageFrame>
    )
  }
  const session = query.data.session
  return (
    <PageFrame>
      <PageBack />
      <header className="min-w-0">
        <h1 className="text-2xl font-semibold">会话归因</h1>
        <p className="mt-1 font-mono text-xs break-all text-muted-foreground">
          {session.id}
        </p>
      </header>
      <div className="mt-5 grid gap-4 2xl:grid-cols-[minmax(18rem,0.72fr)_minmax(0,1.28fr)] 2xl:items-start">
        <FactCard
          title="会话策略"
          rows={[
            ["业务应用", session.business_application_code || "legacy"],
            ["业务应用 ID", session.business_application_id || "未归因"],
            ["会话模式", conversationModeLabel(session.conversation_mode)],
            [
              "最近消息上限",
              String(session.recent_message_limit ?? "使用兼容默认值"),
            ],
            ["来源", session.source_channel],
            ["请求人", session.requester_id],
          ]}
        />
        <Card className="min-w-0 overflow-hidden shadow-none">
          <CardHeader className="flex flex-row items-center justify-between gap-3">
            <CardTitle>会话内任务</CardTitle>
            <Badge variant="secondary">{query.data.jobs.length} 个</Badge>
          </CardHeader>
          <CardContent className="p-0">
            {query.data.jobs.length ? (
              <ul className="divide-y" aria-label="会话内任务列表">
                {query.data.jobs.map((job) => (
                  <li key={job.id}>
                    <ConversationJobRow job={job} />
                  </li>
                ))}
              </ul>
            ) : (
              <p className="px-5 py-10 text-center text-sm text-muted-foreground">
                当前会话还没有任务。
              </p>
            )}
          </CardContent>
        </Card>
      </div>
    </PageFrame>
  )
}

function ConversationJobRow({ job }: { job: RuntimeJob }) {
  const { state } = useLocation()
  const attributed = Boolean(job.business_application_id)
  return (
    <article className="min-w-0 px-5 py-4 text-sm">
      <div className="flex min-w-0 flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <Link
            state={state}
            to={`/operations/jobs/${encodeURIComponent(job.id)}`}
            title={job.id}
            className="block truncate font-mono text-xs font-medium hover:underline"
          >
            {job.id}
          </Link>
          <p className="mt-1 text-xs text-muted-foreground">
            {job.source_channel} · {job.agent_code} ·{" "}
            {formatDate(job.created_at)}
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap gap-2 sm:justify-end">
          <Badge variant="secondary">{jobStatusLabel(job.status)}</Badge>
          <Badge variant="outline">
            {runtimeStatusLabel(job.business_application_runtime_status)}
          </Badge>
        </div>
      </div>
      <dl className="mt-3 grid min-w-0 gap-2 border-t pt-3 text-xs sm:grid-cols-[minmax(7rem,9rem)_minmax(0,1fr)]">
        <dt className="text-muted-foreground">业务应用</dt>
        <dd className="min-w-0 font-medium break-all">
          {attributed
            ? job.business_application_code
            : "历史兼容任务（无业务应用归因）"}
        </dd>
        <dt className="text-muted-foreground">发布版本</dt>
        <dd className="min-w-0 font-mono break-all text-muted-foreground">
          {attributed
            ? job.business_application_publication_id
            : "legacy_unattributed"}
        </dd>
      </dl>
    </article>
  )
}

function FactCard({
  title,
  rows,
}: {
  title: string
  rows: Array<[string, string]>
}) {
  return (
    <Card className="shadow-none">
      <CardHeader>
        <CardTitle>{title}</CardTitle>
      </CardHeader>
      <CardContent>
        <dl className="space-y-3 text-sm">
          {rows.map(([label, value]) => (
            <div
              key={label}
              className="grid min-w-0 gap-1 sm:grid-cols-[minmax(7rem,9rem)_minmax(0,1fr)]"
            >
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="min-w-0 font-medium break-all">{value}</dd>
            </div>
          ))}
        </dl>
      </CardContent>
    </Card>
  )
}

const jobStatusLabels: Record<string, string> = {
  CANCELLED: "已取消",
  WAITING_INPUT: "等待输入",
  PENDING: "等待执行",
  RUNNING: "执行中",
  RETRY_WAIT: "等待重试",
  SUCCEEDED: "已成功",
  FAILED: "已失败",
  TIMEOUT: "已超时",
}

const runtimeStatusLabels: Record<string, string> = {
  not_wired: "未接管",
  partially_wired: "部分接管",
  wired: "已接管",
  blocked: "已阻塞",
  legacy_unattributed: "旧版记录（未归因）",
}

const conversationModeLabels: Record<string, string> = {
  channel: "按渠道会话",
  actor: "按当前主体",
  application: "按业务应用",
  legacy: "旧版兼容模式",
}

const deliveryStatusLabels: Record<string, string> = {
  NOT_REQUESTED: "未请求投递",
  PENDING: "投递待处理",
  RUNNING: "投递中",
  RETRY_WAIT: "投递等待重试",
  SUCCEEDED: "已送达",
  FAILED: "投递失败",
  DEAD: "投递已耗尽",
  SKIPPED: "无需投递",
}

const deliveryAttemptStatusLabels: Record<string, string> = {
  RUNNING: "处理中",
  SUCCEEDED: "尝试成功",
  FAILED: "尝试失败",
  SKIPPED: "已跳过",
}

const deliveryChunkStatusLabels: Record<string, string> = {
  RUNNING: "处理中",
  SUCCEEDED: "已送达",
  FAILED: "发送失败",
  SKIPPED: "已跳过",
}

const failureStageLabels: Record<string, string> = {
  RUNTIME_START: "Runtime 启动",
  RUNTIME_PROTOCOL: "Runtime 协议",
  MCP_CONNECTION: "MCP 连接",
  MODEL_API: "模型 API",
  TOOL_PERMISSION: "工具权限",
  TOOL_EXECUTION: "工具执行",
  DELIVERY: "结果投递",
  UNKNOWN: "未知位置",
}

function jobStatusLabel(status: string): string {
  return jobStatusLabels[status] ?? status
}

function runtimeStatusLabel(status: string): string {
  return runtimeStatusLabels[status] ?? status
}

function sourceConnectorLabel(job: RuntimeJob): string {
  if (!job.source_connector_id) return "未记录"
  const identity = job.source_connector_name
    ? `${job.source_connector_name}（${job.source_connector_id}）`
    : job.source_connector_id
  return job.source_connector_availability === "UNAVAILABLE_HISTORICAL"
    ? `${identity} · 不可用历史来源`
    : identity
}

function runtimeUserLabel(job: RuntimeJob): string {
  const displayName = job.user_display_name.trim()
  const username = job.user_username.trim()
  if (displayName && username) return `${displayName}（@${username}）`
  if (displayName) return displayName
  if (username) return `@${username}`
  if (job.internal_user_id) return `历史用户（${job.internal_user_id}）`
  return "用户未知"
}

function runtimeApplicationLabel(job: RuntimeJob): string {
  const name = job.business_application_name.trim()
  const code = job.business_application_code.trim()
  if (name && code && name !== code) return `${name}（${code}）`
  return name || code || "历史应用"
}

function localDateTimeInput(value: Date): string {
  const local = new Date(value.getTime() - value.getTimezoneOffset() * 60_000)
  return local.toISOString().slice(0, 19)
}

function conversationModeLabel(mode: string): string {
  return conversationModeLabels[mode] ?? mode
}

function deliveryStatusLabel(status: string): string {
  return deliveryStatusLabels[status] ?? status
}

function deliveryAttemptStatusLabel(status: string): string {
  return deliveryAttemptStatusLabels[status] ?? status
}

function deliveryChunkStatusLabel(status: string): string {
  return deliveryChunkStatusLabels[status] ?? status
}

function accountingStatusLabel(status: string): string {
  if (status === "COMPLETE") return "统计完整"
  if (status === "PARTIAL") return "统计部分可用"
  return "统计不可用"
}

function failureStageLabel(stage: string): string {
  return failureStageLabels[stage] ?? stage
}

function deliveryOutcomeText(
  jobStatus: string,
  deliveryStatus: string
): string {
  const job =
    jobStatus === "SUCCEEDED" ? "Agent 已完成" : jobStatusLabel(jobStatus)
  return `${job} · ${deliveryStatusLabel(deliveryStatus)}`
}

function deliveryBadgeVariant(
  status: string
): "default" | "secondary" | "destructive" | "outline" {
  if (status === "SUCCEEDED") return "default"
  if (status === "FAILED" || status === "DEAD") return "destructive"
  if (status === "RUNNING" || status === "RETRY_WAIT") return "secondary"
  return "outline"
}

function PageFrame({ children }: { children: React.ReactNode }) {
  return (
    <div className="mx-auto w-full max-w-[1300px] px-4 py-5 sm:px-6 lg:px-8 lg:py-7">
      {children}
    </div>
  )
}

function PageBack() {
  const listReturn = useListReturn("/operations/jobs")
  return (
    <Link
      {...listReturn}
      className={buttonVariants({ variant: "ghost", size: "sm" })}
    >
      <ArrowLeftIcon aria-hidden="true" />
      返回运行记录
    </Link>
  )
}

function PageSkeleton() {
  return (
    <PageFrame>
      <Skeleton className="h-8 w-72" />
      <Skeleton className="mt-5 h-72 w-full" />
    </PageFrame>
  )
}

function formatDate(value: string | null | undefined) {
  if (!value) return "-"
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function formatDuration(value: number | null): string {
  return value === null ? "未知" : `${(value / 1000).toFixed(2)} 秒`
}

function formatCounter(value: number | null): string {
  return value === null ? "未知" : value.toLocaleString()
}

function formatToolResponseSummary(
  value: unknown,
  toolName: string,
  status: string
): string {
  const summary = structuredSummary(value) ?? {}
  const parts: string[] = []
  // These fields come from the backend's bounded, secret-filtered Tool Call
  // summary, not the raw provider response. Show them before success counters.
  const error =
    typeof summary.error === "string" ? summary.error.slice(0, 500) : ""
  const errorCode =
    typeof summary.error_code === "string"
      ? summary.error_code.slice(0, 128)
      : ""
  const operationState =
    typeof summary.operation_state === "string" ? summary.operation_state : ""
  const operationLabels: Record<string, string> = {
    queued: "后台 SVN 操作已排队",
    running: "后台 SVN 操作执行中",
    succeeded: "后台 SVN 操作已完成",
    failed: "后台 SVN 操作失败",
    cancelled: "后台 SVN 操作已取消",
    interrupted: "后台 SVN 操作已中断",
  }
  if (operationLabels[operationState]) {
    const reason =
      errorCode === "CODE_CHECKOUT_IDENTITY_CHANGED"
        ? "检出目录身份异常，需维护核验后再使用"
        : errorCode === "CODE_CHECKOUT_PERMISSION_DENIED"
          ? "检出目录权限不足，需检查共享读取权限"
          : error
    return [operationLabels[operationState], reason, errorCode]
      .filter(Boolean)
      .join(" · ")
  }
  if (error || errorCode)
    return [error || "工具调用失败", errorCode].filter(Boolean).join(" · ")
  if (status === "FAILED" || status === "DENIED" || summary.is_error === true)
    return "工具调用失败（无可用安全错误详情）"
  if (status === "STARTED") return "工具执行中"

  const fileAction =
    status === "SUCCEEDED" ? fileToolAction(toolName) : undefined
  if (fileAction) parts.push(fileAction)
  const returned = safeSummaryCount(summary.returned)
  const total = safeSummaryCount(summary.total)
  const count = returned ?? total ?? safeSummaryCount(summary.count)
  if (count !== null) parts.push(`返回 ${count.toLocaleString()} 项`)
  if (returned !== null && total !== null && returned !== total)
    parts.push(`总计 ${total.toLocaleString()} 项`)
  const cumulative = safeSummaryCount(summary.cumulative_returned)
  if (cumulative !== null && cumulative !== count)
    parts.push(`累计 ${cumulative.toLocaleString()} 项`)
  const size =
    safeSummaryCount(summary.size_bytes) ??
    safeSummaryCount(summary.content_bytes)
  if (size !== null) parts.push(`${size.toLocaleString()} 字节`)

  if (summary.complete === true) parts.push("结果完整")
  if (summary.complete === false) parts.push("结果不完整")
  if (summary.pagination_limit_reached === true) parts.push("已达查询条数上限")
  if (typeof summary.truncated === "boolean") {
    parts.push(summary.truncated ? "已截断" : "未截断")
  }
  if (summary.untrusted_data === true) {
    parts.push("含外部不受信任数据")
  }
  if (parts.length) return parts.join(" · ")

  return status === "SUCCEEDED"
    ? "操作已完成（未提供可展示元数据）"
    : "无可用安全摘要"
}

function fileToolAction(toolName: string): string | undefined {
  const actions: Record<string, string> = {
    Read: "已读取文件（正文不展示）",
    Write: "已写入 Job 沙盒（尚未提交）",
    Edit: "已修改 Job 沙盒（尚未提交）",
    Glob: "文件匹配完成（路径不展示）",
    Grep: "文件检索完成（正文不展示）",
    file_create_commit_intent: "已创建文件提交意图（尚未提交）",
    select_sandbox_output: "已选择沙盒输出（尚未提交）",
  }
  const name = toolName.split("__").at(-1) ?? ""
  return Object.hasOwn(actions, name) ? actions[name] : undefined
}

function structuredSummary(
  value: unknown,
  depth = 0
): Record<string, unknown> | null {
  if (depth >= 6) return null
  if (typeof value === "string") {
    if (value.length > 1_048_576) return null
    try {
      return structuredSummary(JSON.parse(value), depth + 1)
    } catch {
      return null
    }
  }
  if (Array.isArray(value)) {
    const block: unknown = value.length === 1 ? value[0] : null
    return isSummaryRecord(block) && block.type === "text"
      ? structuredSummary(block.text, depth + 1)
      : null
  }
  if (!isSummaryRecord(value)) return null
  for (const field of [
    "structuredContent",
    "structured_content",
    "runtime_file_bridge",
  ]) {
    if (field in value) return structuredSummary(value[field], depth + 1)
  }
  if ("payload" in value)
    return value.truncated === true
      ? null
      : structuredSummary(value.payload, depth + 1)
  if (Array.isArray(value.content))
    return structuredSummary(value.content, depth + 1)
  return value
}

function isSummaryRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function safeSummaryCount(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
    ? value
    : null
}

function formatCost(value: string | null): string {
  if (value === null) return "未知"
  const amount = Number(value)
  return Number.isFinite(amount) ? `$${amount.toFixed(6)}` : "未知"
}

function policyText(value: {
  max_turns: number
  timeout_seconds: number
  max_tool_calls: number
}) {
  return `${value.max_turns} 轮 · ${value.timeout_seconds} 秒 · ${value.max_tool_calls} 次工具调用`
}
