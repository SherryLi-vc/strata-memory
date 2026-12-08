# Offline backup and safe isolated recovery

This administrator tool supports schema 5 project databases when the **current authoritative source database remains available**. Stop all HTTP, stdio and direct writers and drain requests first. `--maintenance-confirmed` records the operator's acknowledgement; it does not stop services or prove that writers are absent.

Do not restore a raw old database over a running palace. That can resurrect deleted facts, old idempotent requests and revoked credentials. The supported tool combines the selected snapshot with current deletion records, including deleted request keys for facts created after the backup.

## Create a backup

From an installed Strata environment or repository checkout:

```sh
python -m strata_memory.ops.recovery backup \
  --registry /absolute/current/access.db --binding project-a \
  --destination /absolute/backups/new-snapshot \
  --maintenance-confirmed
```

The destination must not exist. The package contains `truth.db` and `manifest.json`; it contains private memory data, not just metadata. Keep it access-restricted and out of Git. It excludes credentials, external vector indexes, Markdown projections and projection registration paths. SQLite's backup API includes committed WAL data. The manifest hash checks integrity, not authenticity, approval or freshness.

## Restore to a new disabled destination

```sh
python -m strata_memory.ops.recovery restore \
  --registry /absolute/current/access.db --binding project-a \
  --backup-dir /absolute/backups/new-snapshot \
  --destination /absolute/recovery/new-instance \
  --maintenance-confirmed
```

Choose the **current authoritative registry**, not a registry restored from the old backup. The tool reads the current binding's source palace and deletion state using read-only connections. A missing source, inconsistent deletion state, conflicting ledger, wrong identity, damaged package, unsupported schema or changed binding fails closed. Inputs and their path chains cannot be symlinks. Inputs must be trusted local administrator files.

On success, the new destination contains:

- `palace/truth/strata.db`: restored surviving facts, merged tombstones and deleted request keys; deleted audit snapshots are redacted, deleted version links cleared.
- `access.db`: one binding pointing to the new palace, empty allowed operations and **zero credentials**.
- `report.json`: counts and `status=restored_disabled`.

Source files and old projections are not replaced or cleaned. Failure removes only the exclusively created destination. The restored database may intentionally lack legitimate writes made after the selected snapshot: review the recovery point before activation.

## Review and activate separately

Verify the report and surviving data in the isolated location. Keep the source stopped; later source deletions must not be missed between recovery and switching. Use the existing trusted administrator `ProjectAccessRegistry.set_policy` and `issue_credential` APIs to grant only needed operations and issue a fresh credential. Store that credential using a protected file or secret manager, not logs or command arguments. No historical token works against the new registry.

Point the remote service and host connection at the reviewed new instance manually. Rebuild derived indexes and Markdown into **new** output roots; do not copy an old projection registry containing absolute production paths. The recovery tool does not change Paperclip connections or user configuration.

This is not source-loss disaster recovery, online failover, complete physical erasure, or automatic rollback. If the current source/deletion state is unavailable, stop: an external durable deletion journal and trusted freshness protocol are needed before such recovery can safely open. Existing exports and historical backup packages are separate retained copies and are not erased by this operation.

The historical `scripts/pc10_baseline.py` deliberately demonstrates unsafe raw restoration and continues to report `gate_status=blocked`. Supported recovery behavior is tested separately in `tests/test_recovery.py`; neither script alone closes the complete PC-10/M1 release gate.
