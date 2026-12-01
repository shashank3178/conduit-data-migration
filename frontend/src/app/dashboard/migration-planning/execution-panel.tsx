"use client";

import { useCallback, useEffect, useState } from "react";
import {
  cancelMigrationRun,
  downloadMigrationRunCsv,
  getMigrationRun,
  getMigrationRunPipeline,
  getMigrationRunReport,
  getMigrationRunValidation,
  listMigrationRuns,
  resumeMigrationRun,
  startMigrationRun,
} from "./execution-actions";
import { getMigrationPlanMetrics } from "./execution-actions";

type Run = {
  id: string;
  status: string;
  pipeline_version: string;
  stage: string;
  validation_status: string;
  source_size_bytes: number;
  archive_size_bytes: number;
  restored_size_bytes: number;
  dump_duration_ms: number;
  restore_duration_ms: number;
  dump_throughput_mib_s: number | null;
  restore_throughput_mib_s: number | null;
  heartbeat_at?: string | null;
  worker_id?: string | null;
  error_message?: string | null;
  created_at: string;
};

function formatBytes(value?: number | null) {
  if (value == null) return "—";
  if (value < 1024) return `${value} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let amount = value / 1024;
  let index = 0;
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024;
    index += 1;
  }
  return `${amount.toFixed(2)} ${units[index]}`;
}

function formatDuration(value?: number | null) {
  if (value == null || value <= 0) return "—";
  const seconds = value / 1000;
  return seconds < 60 ? `${seconds.toFixed(1)} s` : `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
}

function StageStatus({ stage }: { stage: any }) {
  const color = stage.status === "completed" ? "bg-emerald-100 text-emerald-800"
    : stage.status === "running" ? "bg-blue-100 text-blue-800"
    : stage.status === "failed" ? "bg-red-100 text-red-800"
    : stage.status === "cancelled" ? "bg-slate-200 text-slate-700"
    : "bg-amber-100 text-amber-800";
  return <span className={`rounded-full px-2 py-1 text-[11px] font-semibold ${color}`}>{stage.status}</span>;
}

export default function ExecutionPanel({ projectId, planId, planStatus }: {
  projectId: string;
  planId: string;
  planStatus: string;
}) {
  const [runs, setRuns] = useState<Run[]>([]);
  const [selected, setSelected] = useState<Run | null>(null);
  const [pipeline, setPipeline] = useState<any>(null);
  const [validationReport, setValidationReport] = useState<any>(null);
  const [planMetrics, setPlanMetrics] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [engine, setEngine] = useState<"pg_dump_restore_v1" | "pgcopydb_stream_v1">("pg_dump_restore_v1");
  const [tableJobs, setTableJobs] = useState(0);
  const [indexJobs, setIndexJobs] = useState(0);
  const [splitThreshold, setSplitThreshold] = useState(10);
  const [conflictPolicy, setConflictPolicy] = useState<"fail" | "replace">("fail");
  const [ownershipMode, setOwnershipMode] = useState<"current_user" | "preserve">("current_user");
  const [privilegeMode, setPrivilegeMode] = useState<"omit" | "preserve">("omit");

  const refresh = useCallback(async (preferredId?: string) => {
    setError("");
    const latest = await listMigrationRuns(projectId, planId);
    setRuns(latest);
    const chosen = latest.find((item) => item.id === (preferredId ?? selected?.id)) ?? latest[0];
    if (!chosen) {
      setSelected(null);
      setPipeline(null);
      return;
    }
    const [detail, stageInfo, validationInfo] = await Promise.all([
      getMigrationRun(projectId, planId, chosen.id),
      getMigrationRunPipeline(projectId, planId, chosen.id),
      getMigrationRunValidation(projectId, planId, chosen.id),
    ]);
    setSelected(detail);
    setPipeline(stageInfo);
    setValidationReport(validationInfo);
  }, [projectId, planId, selected?.id]);

  useEffect(() => {
    let active = true;
    Promise.all([
      listMigrationRuns(projectId, planId),
      getMigrationPlanMetrics(projectId, planId),
    ]).then(async ([latest, metrics]) => {
      if (!active) return;
      setRuns(latest);
      setPlanMetrics(metrics);
      if (latest[0]) {
        const [detail, stageInfo, validationInfo] = await Promise.all([
          getMigrationRun(projectId, planId, latest[0].id),
          getMigrationRunPipeline(projectId, planId, latest[0].id),
          getMigrationRunValidation(projectId, planId, latest[0].id),
        ]);
        if (active) {
          setSelected(detail);
          setPipeline(stageInfo);
          setValidationReport(validationInfo);
        }
      }
    }).catch((cause) => {
      if (active) setError(cause instanceof Error ? cause.message : "Could not load migration state.");
    });
    return () => { active = false; };
  }, [projectId, planId]);

  useEffect(() => {
    if (!selected || (!["queued", "running", "cancel_requested"].includes(selected.status) && !["pending", "running", "error"].includes(selected.validation_status))) return;
    const timer = window.setInterval(() => {
      refresh(selected.id).catch((cause) => setError(
        cause instanceof Error ? cause.message : "Could not refresh pipeline status."
      ));
    }, 3000);
    return () => window.clearInterval(timer);
  }, [selected?.id, selected?.status, selected?.validation_status, refresh]);

  async function start() {
    setBusy(true);
    try {
      const run = await startMigrationRun(projectId, planId, {
        conflict_policy: conflictPolicy,
        ownership_mode: ownershipMode,
        privilege_mode: privilegeMode,
      });
      await refresh(run.id);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not queue native migration.");
    } finally {
      setBusy(false);
    }
  }

  async function cancel() {
    if (!selected) return;
    setBusy(true);
    try {
      await cancelMigrationRun(projectId, planId, selected.id);
      await refresh(selected.id);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not cancel migration.");
    } finally {
      setBusy(false);
    }
  }

  async function resume() {
    if (!selected) return;
    setBusy(true);
    try {
      await resumeMigrationRun(projectId, planId, selected.id);
      await refresh(selected.id);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not resume migration.");
    } finally {
      setBusy(false);
    }
  }

  async function exportReport(format: "json" | "csv") {
    if (!selected) return;
    try {
      const body = format === "json"
        ? JSON.stringify(await getMigrationRunReport(projectId, planId, selected.id), null, 2)
        : await downloadMigrationRunCsv(projectId, planId, selected.id);
      const blob = new Blob([body], { type: format === "json" ? "application/json" : "text/csv" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `conduit-run-${selected.id}.${format}`;
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not export migration report.");
    }
  }

  const sourceDatabaseBytes = planMetrics?.source?.physical_bytes ?? 0;
  const preflightMetrics = pipeline?.stages?.find((stage: any) => ["preflight", "pgcopydb_preflight"].includes(stage.stage) && stage.status === "completed")?.metrics;
  const pgcopydbStage = pipeline?.stages?.find((stage: any) => stage.stage === "pgcopydb_clone");

  return <section className="space-y-5 rounded-xl border bg-white p-6 shadow-sm">
    <div>
      <p className="text-xs font-semibold uppercase tracking-wide text-blue-700">Native PostgreSQL execution</p>
      <h2 className="mt-1 text-lg font-semibold">5. Native migration execution and validation</h2>
      <p className="mt-1 text-sm text-slate-600">
        The worker runs parallel pg_dump for the complete database into a directory archive, verifies and persists the artifact,
        then restores it with bounded pg_restore parallelism. A completed dump is reused when restore is retried. Restore cleanup is scoped to archive objects and catalog validation follows restore.
      </p>
    </div>

    <div className="grid gap-3 sm:grid-cols-3">
      <div className="rounded-lg border p-3">
        <p className="text-xs text-slate-500">Source database footprint</p>
        <p className="mt-1 text-xl font-semibold">{formatBytes(sourceDatabaseBytes)}</p>
        <p className="text-[11px] text-slate-500">Physical database footprint; archive bytes are measured separately</p>
      </div>
      <div className="rounded-lg border p-3">
        <p className="text-xs text-slate-500">Selected tables</p>
        <p className="mt-1 text-xl font-semibold">{planMetrics?.summary?.selected_tables ?? 0}</p>
        <p className="text-[11px] text-slate-500">Planning metadata; native engines cover the full database</p>
      </div>
      <div className="rounded-lg border p-3">
        <p className="text-xs text-slate-500">Destination footprint</p>
        <p className="mt-1 text-xl font-semibold">{formatBytes(planMetrics?.destination?.physical_bytes)}</p>
        <p className="text-[11px] text-slate-500">Existing objects follow the selected conflict policy</p>
      </div>
    </div>

    <div className="grid gap-3 rounded-lg border p-4 sm:grid-cols-3">
      <label className="block text-xs font-medium text-slate-700">Destination conflicts
        <select value={conflictPolicy} onChange={(event) => setConflictPolicy(event.target.value as "fail" | "replace")}
          className="mt-1 w-full rounded-md border p-2 text-sm">
          <option value="fail">Fail on same-name objects</option>
          <option value="replace">Replace source objects</option>
        </select>
      </label>
      <label className="block text-xs font-medium text-slate-700">Object ownership
        <select value={ownershipMode} onChange={(event) => setOwnershipMode(event.target.value as "current_user" | "preserve")}
          className="mt-1 w-full rounded-md border p-2 text-sm">
          <option value="current_user">Use destination account</option>
          <option value="preserve">Preserve source owners</option>
        </select>
      </label>
      <label className="block text-xs font-medium text-slate-700">Privileges / ACLs
        <select value={privilegeMode} onChange={(event) => setPrivilegeMode(event.target.value as "omit" | "preserve")}
          className="mt-1 w-full rounded-md border p-2 text-sm">
          <option value="omit">Omit source grants</option>
          <option value="preserve">Preserve source grants</option>
        </select>
      </label>
      {engine === "pgcopydb_stream_v1" && <div className="sm:col-span-3 grid gap-3 rounded-md bg-slate-50 p-3 sm:grid-cols-3">
        <label className="text-xs font-medium text-slate-700">Table COPY jobs (0 = adaptive)
          <input type="number" min="0" max="64" value={tableJobs} onChange={(event) => setTableJobs(Number(event.target.value))} className="mt-1 w-full rounded-md border p-2 text-sm" />
        </label>
        <label className="text-xs font-medium text-slate-700">Index jobs (0 = adaptive)
          <input type="number" min="0" max="64" value={indexJobs} onChange={(event) => setIndexJobs(Number(event.target.value))} className="mt-1 w-full rounded-md border p-2 text-sm" />
        </label>
        <label className="text-xs font-medium text-slate-700">Split tables larger than (GiB)
          <input type="number" min="0" max="1024" step="1" value={splitThreshold} onChange={(event) => setSplitThreshold(Number(event.target.value))} className="mt-1 w-full rounded-md border p-2 text-sm" />
        </label>
        <p className="sm:col-span-3 text-xs text-slate-600">pgcopydb streams table data directly between servers, creates indexes concurrently and splits oversized tables into independent COPY ranges. A zero split threshold disables same-table splitting.</p>
      </div>}
      {conflictPolicy === "replace" && <p className="sm:col-span-3 rounded-md bg-amber-50 p-2 text-xs text-amber-800">
        Replace is destructive: the selected engine may drop destination objects before copying. Back up the destination first.
      </p>}
      {(ownershipMode === "preserve" || privilegeMode === "preserve") && <p className="sm:col-span-3 text-xs text-slate-600">
        Preservation requires referenced source roles to exist on the destination and the destination account to have sufficient ownership and grant privileges.
      </p>}
    </div>

    <div className="flex flex-wrap items-center gap-2">
      <button disabled={busy || planStatus !== "ready"} onClick={start}
        className="rounded-lg bg-blue-700 px-4 py-2.5 text-sm font-semibold text-white disabled:opacity-40">
        Queue native migration
      </button>
      <button disabled={busy} onClick={() => refresh()} className="rounded-lg border px-4 py-2.5 text-sm">
        Refresh status
      </button>
      {selected && ["queued", "running", "cancel_requested"].includes(selected.status) &&
        <button disabled={busy || selected.status === "cancel_requested"} onClick={cancel}
          className="rounded-lg border border-red-300 px-4 py-2.5 text-sm text-red-700">Cancel</button>}
      {selected && ["failed", "cancelled"].includes(selected.status) &&
        <button disabled={busy} onClick={resume} className="rounded-lg border px-4 py-2.5 text-sm">
          {selected.pipeline_version === "pgcopydb_stream_v1" ? "Resume from saved work directory" : "Resume from saved artifact"}
        </button>}
      {selected && <button onClick={() => exportReport("json")} className="rounded-lg border px-4 py-2.5 text-sm">Export JSON</button>}
      {selected && <button onClick={() => exportReport("csv")} className="rounded-lg border px-4 py-2.5 text-sm">Export CSV</button>}
    </div>

    {error && <p role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700">{error}</p>}
    {planStatus !== "ready" &&
      <p className="text-sm text-amber-700">Validate the migration plan before queueing. The native archive migrates the complete database; destination conflicts are handled by the selected policy.</p>}

    {selected && <div className="space-y-4 rounded-xl border p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-xs text-slate-500">Run {selected.id}</p>
          <h3 className="text-base font-semibold capitalize">{selected.stage?.replaceAll("_", " ") ?? selected.status}</h3>
        </div>
        <span className="rounded-full bg-slate-100 px-3 py-1 text-xs font-semibold">{selected.status.replaceAll("_", " ")}</span>
      </div>

      <div className="grid gap-3 sm:grid-cols-4">
        <Metric label="Source database size" value={formatBytes(selected.source_size_bytes)} />
        <Metric label="Archive size" value={formatBytes(selected.archive_size_bytes)} />
        <Metric label="Restored database size" value={formatBytes(selected.restored_size_bytes)} />
        <Metric label="Artifact state" value={pipeline?.artifact?.state ?? "Not created"} />
        <Metric label="Dump duration" value={formatDuration(selected.dump_duration_ms)} />
        <Metric label="Dump throughput" value={selected.dump_throughput_mib_s == null ? "—" : `${selected.dump_throughput_mib_s.toFixed(2)} MiB/s`} />
        <Metric label="Restore duration" value={formatDuration(selected.restore_duration_ms)} />
        <Metric label="Restore throughput" value={selected.restore_throughput_mib_s == null ? "—" : `${selected.restore_throughput_mib_s.toFixed(2)} MiB/s`} />
        <Metric label="Archive / source footprint" value={selected.source_size_bytes > 0 && selected.archive_size_bytes > 0 ? `${((selected.archive_size_bytes / selected.source_size_bytes) * 100).toFixed(1)}% (approx.)` : "—"} />
      </div>

      {preflightMetrics && <div className="rounded-lg border p-3 text-xs text-slate-600">
        <p className="font-semibold text-slate-800">{selected.pipeline_version === "pgcopydb_stream_v1" ? "pgcopydb runtime compatibility" : "Selected PostgreSQL client toolchain"}</p>
        {selected.pipeline_version === "pgcopydb_stream_v1" ? <p className="mt-1">{preflightMetrics.pgcopydb_version ?? "—"} · {preflightMetrics.compatibility ?? "version check pending"}</p> : <><p className="mt-1">pg_dump {preflightMetrics.pg_dump_version ?? "—"} · pg_restore {preflightMetrics.pg_restore_version ?? "—"}</p><p>Effective parallel jobs: dump {preflightMetrics.effective_dump_jobs ?? "—"} · restore {preflightMetrics.effective_restore_jobs ?? "—"}</p></>}
        {(preflightMetrics.extensions ?? []).filter((extension: any) => extension.status === "version-mismatch").map((extension: any) => <p key={extension.name} className="mt-1 text-amber-700">Extension {extension.name}: source {extension.source_version}, destination {extension.destination_version}; verify provider compatibility.</p>)}
        {(preflightMetrics.compatibility_warnings ?? []).map((warning: string, index: number) =>
          <p key={index} className="mt-1 text-amber-700">{warning}</p>)}
        <p className="mt-1">Conflict policy: {pipeline?.conflict_policy ?? "fail"} · Ownership: {pipeline?.ownership_mode ?? "current_user"} · ACLs: {pipeline?.privilege_mode ?? "omit"}</p>
      </div>}
      {selected.pipeline_version === "pgcopydb_stream_v1" && <div className="rounded-lg border p-3 text-xs text-slate-600">
        <p className="font-semibold text-slate-800">pgcopydb streaming execution</p>
        <p className="mt-1">Stage: {pgcopydbStage?.status ?? "queued"} · Table COPY jobs: {pgcopydbStage?.metrics?.table_jobs ?? "adaptive"} · Index jobs: {pgcopydbStage?.metrics?.index_jobs ?? "adaptive"}</p>
        <p>Split threshold: {formatBytes(pgcopydbStage?.metrics?.split_tables_larger_than_bytes)}</p>
        <p>Elapsed: {pgcopydbStage?.metrics?.elapsed_seconds != null ? `${pgcopydbStage.metrics.elapsed_seconds}s` : "—"} · Last reported rows: {pgcopydbStage?.metrics?.reported_rows ?? "—"}</p>
        {pgcopydbStage?.error_message && <p className="mt-1 text-red-700">{pgcopydbStage.error_message}</p>}
      </div>}
      {pipeline?.artifact && <div className="rounded-lg bg-slate-50 p-3 text-xs">
        <p className="font-semibold text-slate-700">Immutable directory archive</p>
        <p className="mt-1 break-all text-slate-600">SHA-256: {pipeline.artifact.checksum_sha256 ?? "Pending"}</p>
        <p className="mt-1 text-slate-500">{pipeline.artifact.manifest?.file_count ?? 0} files · {formatBytes(pipeline.artifact.bytes)}</p>
      </div>}

      <div className="rounded-lg border p-3">
        <h4 className="text-sm font-semibold">Independent validation</h4>
        <p className="mt-1 text-xs text-slate-600">
          Relations, columns, constraints, routines and types are checked after restore without scanning table data.
        </p>
        <div className="mt-3 grid gap-3 sm:grid-cols-4">
          <Metric label="Validation status" value={validationReport?.status ?? selected.validation_status ?? "pending"} />
          <Metric label="Relations in source" value={String(validationReport?.report?.source_object_counts?.relations ?? "—")} />
          <Metric label="Columns in source" value={String(validationReport?.report?.source_object_counts?.columns ?? "—")} />
          <Metric label="Missing catalog objects" value={String(Object.values(validationReport?.report?.missing_object_counts ?? {}).reduce((sum: number, count: any) => sum + Number(count), 0))} />
        </div>
        {validationReport?.report && <div className="mt-3 space-y-1 text-xs text-slate-600">
          <p>Structural validation: {validationReport.report.structural_validation ?? "pending"}</p>
          <p>Source catalog counts: {Object.entries(validationReport.report.source_object_counts ?? {}).map(([name, count]) => `${name}: ${count}`).join(" · ")}</p>
          <p>Missing objects: {Object.entries(validationReport.report.missing_object_counts ?? {}).filter(([, count]) => Number(count) > 0).map(([name, count]) => `${name}: ${count}`).join(" · ") || "None"}</p>
        </div>}
        {validationReport?.last_error?.message && <p className="mt-2 text-xs text-red-700">{validationReport.last_error.message}</p>}
      </div>

      <div>
        <h4 className="mb-2 text-sm font-semibold">Pipeline stage history</h4>
        <div className="space-y-2">
          {(pipeline?.stages ?? []).map((stage: any) => <div key={stage.id}
            className="flex flex-wrap items-center justify-between gap-3 rounded-lg border p-3">
            <div>
              <p className="text-sm font-medium capitalize">{stage.stage.replaceAll("_", " ")}</p>
              <p className="text-[11px] text-slate-500">
                Attempt {stage.attempt} · {stage.started_at ? new Date(stage.started_at).toLocaleString() : "Not started"}
                {stage.finished_at ? ` · ${formatDuration(new Date(stage.finished_at).getTime() - new Date(stage.started_at).getTime())}` : ""}
              </p>
              {stage.error_message && <p className="mt-1 text-xs text-red-700">{stage.error_message}</p>}
            </div>
            <StageStatus stage={stage} />
          </div>)}
          {!pipeline?.stages?.length && <p className="text-xs text-slate-500">Waiting for a worker to claim this run.</p>}
        </div>
      </div>

      {selected.status === "queued" &&
        <p className="rounded-lg bg-amber-50 p-3 text-xs text-amber-800">
          Run queued. Ensure the backend worker is running and can access the configured artifact directory.
        </p>}
      {selected.status === "running" &&
        <p className="text-xs text-slate-500">Worker {selected.worker_id ?? "claiming"} · Last heartbeat {selected.heartbeat_at ? new Date(selected.heartbeat_at).toLocaleString() : "pending"}</p>}
      {selected.error_message && <p className="rounded-lg bg-red-50 p-3 text-sm text-red-700">{selected.error_message}</p>}
    </div>}

    {runs.length > 1 && <label className="block text-sm">
      Previous runs
      <select value={selected?.id ?? ""} onChange={(event) => refresh(event.target.value)}
        className="ml-2 rounded border p-2">
        {runs.map((run) => <option key={run.id} value={run.id}>{run.created_at} · {run.status}</option>)}
      </select>
    </label>}

    <p className="text-xs text-slate-500">
      Compatible PostgreSQL client binaries must be available on every worker. The worker selects a compatible pg_dump/pg_restore pair. All workers
      processing the same queue must share CONDUIT_ARTIFACT_ROOT, or use a mounted shared filesystem.
    </p>
  </section>;
}

function Metric({ label, value }: { label: string; value: string }) {
  return <div className="rounded-lg border bg-white p-3">
    <p className="text-[10px] text-slate-500">{label}</p>
    <p className="mt-1 text-sm font-semibold text-slate-800">{value}</p>
  </div>;
}
