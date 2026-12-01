# Independent validation and progressive pipeline benchmarks

## Validation stage

Every successful native restore is followed by a separate `validation` stage.
Restore success and validation success are intentionally distinct: the run's
migration status remains `completed`, while `validation_status` becomes
`passed`, `failed`, or `error`. A failed validation never gets reported as
a successful validation simply because `pg_restore` exited successfully.

The worker performs three independent checks:

1. **Object comparison** — compares user schemas' relations, columns, defaults,
   identity/generated attributes, constraints, indexes, views/materialized
   views, routines, enum labels, triggers, extensions and sequence definitions.
   It ignores owners and ACLs because the current archive restore deliberately
   omits them. Missing, unexpected and changed objects are separately reported.
2. **Partition-aware data fingerprints** — enumerates ordinary tables and
   physical leaf partitions, then streams canonical `to_jsonb(row)::text`
   values through bounded SHA-256 chunks. A primary key supplies deterministic
   ordering; tables without a primary key use canonical row text ordering.
   Each leaf partition has a row count and per-chunk digest, so mismatches are
   localized without retaining the table contents in worker memory.
3. **Sequence verification** — compares sequence definitions plus
   `last_value` and `is_called`, detecting missing, extra, structurally
   different, or out-of-sync sequences.

The report is persisted as a `validation_finished` run event, exposed directly
by `GET /projects/{project_id}/migration-plans/{plan_id}/runs/{run_id}/validation`,
and included in the existing run report JSON and CSV exports. The validation stage stores
duration, table/row counts, and mismatch counts in stage metrics. A worker
restart can discover completed restores that still have pending validation and
resume the independent check.

### Consistency requirements and limitations

For exact data and sequence comparisons, quiesce writes to the source database
before starting the migration and keep it read-only until validation completes.
The dump and the later validation are separate snapshots; writes made between
those operations are correctly surfaced as differences, not hidden. Tables
without primary keys require a canonical sort and can be I/O intensive on very
large heaps. Fingerprints are exact SHA-256 checks over canonical row JSON, not
sampling. Owners, ACLs, role/global objects and tablespace placement are not
validated by this first version because the native archive intentionally does
not migrate them. Unsupported external state (for example foreign data wrappers
and external service dependencies) is outside this validator's scope.

The chunk size is configurable with `CONDUIT_VALIDATION_CHUNK_ROWS` (default
100,000 rows). The streaming implementation has bounded application memory;
the database may still need sort work_mem/temp space for tables without a
primary key.

## Progressive benchmark harness

From `backend/`, run:

```bash
python scripts/benchmark_native_pipeline.py \
  --dsn "postgresql://postgres:password@localhost:5432/postgres" \
  --rows 100000,1000000,5000000 \
  --jobs 4 \
  --payload-bytes 512 \
  --chunk-rows 100000 \
  --output benchmark-results.json
```

The harness creates isolated source and empty destination databases for each
scale, seeds a range-partitioned table with a primary key, identity sequence,
index and view, then runs the production directory-format `pg_dump`, artifact
manifest/SHA-256 pass, parallel `pg_restore`, and independent validation.
Provisioning/seed time is reported separately and excluded from migration
throughput. It reports archive/database bytes, file count, dump/hash/restore/
validation durations, end-to-end duration, MiB/s and the complete validation
report. Temporary databases and artifacts are removed by default; pass
`--keep-databases` to retain the databases for inspection.


### Recorded CI benchmark baseline

The completed GitHub Actions run used PostgreSQL 18.7 on a hosted Linux runner,
four dump/restore jobs, 512-byte generated payloads, and 100,000-row fingerprint
chunks. Source and destination ran on the same host; seed time is excluded.

| Rows | Source DB size | Archive size | Dump | Restore | Validation | End-to-end |
|---:|---:|---:|---:|---:|---:|---:|
| 100,000 | 70.7 MB | 54.7 MB | 0.290 s | 0.335 s | 0.046 s | 0.814 s |
| 500,000 | 317.0 MB | 273.8 MB | 1.382 s | 2.047 s | 0.045 s | 3.682 s |
| 1,000,000 | 624.9 MB | 547.8 MB | 4.775 s | 3.866 s | 0.050 s | 8.999 s |

All three validation runs passed. These are repeatable smoke/scale-regression
measurements on a shared CI host, not a production SLA or a TB-scale claim;
they do not model separate source/destination hosts or a constrained WAN link.

The default scale ladder (100k, 1m, 5m rows with 512-byte payloads) can require
multiple gigabytes of free disk. Start with smaller values when testing locally.
Use a dedicated PostgreSQL host and storage volume for performance conclusions;
running source and destination on the same host is useful for repeatability but
does not model a network-separated migration.

GitHub Actions runs a progressive 100k/500k/1m-row benchmark and publishes the JSON
report as the `native-pipeline-benchmark` workflow artifact. It is a functional
regression check, not an enterprise-scale performance claim. Larger scale
results must be collected on the target infrastructure and compared with
hardware, PostgreSQL settings, client versions, network RTT, parallel job count,
and storage type recorded alongside the report.
