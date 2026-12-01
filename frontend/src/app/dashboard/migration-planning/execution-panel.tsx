"use client";

import { useCallback, useEffect, useState } from "react";
import {
  cancelMigrationRun,
  downloadMigrationRunCsv,
  getMigrationRun,
  getMigrationRunPipeline,
  getMigrationRunReport,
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
  const [planMetrics, setPlanMetrics] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const refresh = useCallback(async (preferredId?: string) => {
    setError("");
    const [latest, metrics] = await Promise.all([
      listMigrationRuns(projectId, planId),
      getMigrationPlanMetrics(projectId, planId),
    ]);
    setRuns(latest);
    setPlanMetrics(metrics);
    const chosen = latest.find((item) => item.id === (preferredId ?? selected?.id)) ?? latest[0];
    if (!chosen) {
      setSelected(null);
      setPipeline(null);
      return;
    }
    const [detail, stageInfo] = await Promise.all([
      getMigrationRun(projectId, planId, chosen.id),
      getMigrationRunPipeline(projectId, planId, chosen.id),
    ]);
    setSelected(detail);
    setPipeline(stageInfo);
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
        const [detail, stageInfo] = await Promise.all([
          getMigrationRun(projectId, planId, latest[0].id),
          getMigrationRunPipeline(projectId, planId, latest[0].id),
        ]);
        if (active) {
          setSelected(detail);
          setPipeline(stageInfo);
        }
      }
    }).catch((cause) => {
      if (active) setError(cause instanceof Error ? cause.message : "Could not load migration state.");
    });
    return () => { active = false; };
  }, [projectId, planId]);

  useEffect(() => {
    if (!selected || !["queued", "running", "cancel_requested"].includes(selected.status)) return;
    const timer = window.setInterval(() => {
      refresh(selected.id).catch((cause) => setError(
        cause instanceof Error ? cause.message : "Could not refresh pipeline status."
      ));
    }, 3000);
    return () => window.clearInterval(timer);
  }, [selected?.id, selected?.status, refresh]);

  async function start() {
    setBusy(true);
    try {
      const run = await startMigrationRun(projectId, planId, 1000, "INSERT_ONLY");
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

  const selectedFootprint = (planMetrics?.tables ?? [])
    .filter((table: any) => table.selected)
    .reduce((sum: number, table: any) => sum + (table.source_physical_bytes ?? 0), 0);

  return <section className="space-y-5 rounded-xl border bg-white p-6 shadow-sm">
    <div>
      <p className="text-xs font-semibold uppercase tracking-wide text-blue-700">Native PostgreSQL execution</p>
      <h2 className="mt-1 text-lg font-semibold">5. Dump, artifact and restore</h2>
      <p className="mt-1 text-sm text-slate-600">
        The worker runs parallel pg_dump into a directory archive, verifies and persists the artifact,
        then restores it with bounded pg_restore parallelism. A completed dump is reused when restore is retried.
      </p>
    </div>

    <div className="grid gap-3 sm:grid-cols-3">
      <div className="rounded-lg border p-3">
        <p className="text-xs text-slate-500">Selected source footprint</p>
        <p className="mt-1 text-xl font-semibold">{formatBytes(selectedFootprint)}</p>
        <p className="text-[11px] text-slate-500">Physical table size incl. indexes / TOAST</p>
      </div>
      <div className="rounded-lg border p-3">
        <p className="text-xs text-slate-500">Selected tables</p>
        <p className="mt-1 text-xl font-semibold">{planMetrics?.summary?.selected_tables ?? 0}</p>
        <p className="text-[11px] text-slate-500">From the saved migration plan</p>
      </div>
      <div className="rounded-lg border p-3">
        <p className="text-xs text-slate-500">Destination footprint</p>
        <p className="mt-1 text-xl font-semibold">{formatBytes(planMetrics?.destination?.physical_bytes)}</p>
        <p className="text-[11px] text-slate-500">Target must be a fresh, empty database</p>
      </div>
    </div>

    <div className="flex flex-wrap items-center gap-2">
      <button disabled={busy || !["ready", "schema_prepared"].includes(planStatus)} onClick={start}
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
          Resume from saved artifact
        </button>}
      {selected && <button onClick={() => exportReport("json")} className="rounded-lg border px-4 py-2.5 text-sm">Export JSON</button>}
      {selected && <button onClick={() => exportReport("csv")} className="rounded-lg border px-4 py-2.5 text-sm">Export CSV</button>}
    </div>

    {error && <p role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700">{error}</p>}
    {!["ready", "schema_prepared"].includes(planStatus) &&
      <p className="text-sm text-amber-700">Validate the selected tables and keep the destination database empty before queueing.</p>}

    {selected && <div className="space-y-4 rounded-xl border p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-xs text-slate-500">Run {selected.id}</p>
          <h3 className="text-base font-semibold capitalize">{selected.stage?.replaceAll("_", " ") ?? selected.status}</h3>
        </div>
        <span className="rounded-full bg-slate-100 px-3 py-1 text-xs font-semibold">{selected.status.replaceAll("_", " ")}</span>
      </div>

      <div className="grid gap-3 sm:grid-cols-4">
        <Metric label="Source selected size" value={formatBytes(selected.source_size_bytes)} />
        <Metric label="Archive size" value={formatBytes(selected.archive_size_bytes)} />
        <Metric label="Restored database size" value={formatBytes(selected.restored_size_bytes)} />
        <Metric label="Artifact state" value={pipeline?.artifact?.state ?? "Not created"} />
        <Metric label="Dump duration" value={formatDuration(selected.dump_duration_ms)} />
        <Metric label="Dump throughput" value={selected.dump_throughput_mib_s == null ? "—" : `${selected.dump_throughput_mib_s.toFixed(2)} MiB/s`} />
        <Metric label="Restore duration" value={formatDuration(selected.restore_duration_ms)} />
        <Metric label="Restore throughput" value={selected.restore_throughput_mib_s == null ? "—" : `${selected.restore_throughput_mib_s.toFixed(2)} MiB/s`} />
      </div>

      {pipeline?.artifact && <div className="rounded-lg bg-slate-50 p-3 text-xs">
        <p className="font-semibold text-slate-700">Immutable directory archive</p>
        <p className="mt-1 break-all text-slate-600">SHA-256: {pipeline.artifact.checksum_sha256 ?? "Pending"}</p>
        <p className="mt-1 text-slate-500">{pipeline.artifact.manifest?.file_count ?? 0} files · {formatBytes(pipeline.artifact.bytes)}</p>
      </div>}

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
      PostgreSQL client tools (pg_dump and pg_restore) must be installed on every worker. All workers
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
