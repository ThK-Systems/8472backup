# Configuration Roadmap

Status: medium-term inventory, 2026-11-13. The [main specification](10-8472backup-Spec.md) remains authoritative. This document records settings to design incrementally; it does not define a configuration schema or request implementation.

**Planned** means configurability is already agreed. **Candidate** means a possible setting derived from an unresolved design or operations topic. The sample server configuration documents implemented keys and syntax.

## Client configuration

| Setting | Status | Scope and current direction |
| --- | --- | --- |
| Backup mode | Init and switching implemented | Persisted in the client state for each server and shared by all sets on that server. `init` defaults to `pull`. Pass `--push` to select `push`. `set-mode` updates the client state after the server acknowledges the change. |
| Push retry interval | Planned | Client waits before retrying a push request when the server's concurrent backup-set limit is reached. Default: 60 seconds. Retry limits and cancellation remain open. |
| Backup sets and source selection | Planned | One TOML file per set for selected paths, exclusions, and other set settings. Capture and validate one description per run. Later edits affect subsequent runs. |
| Data compression | Config and codec implemented | Per set with `[compression].algorithm`. Accept `none`, `lz4`, and `zstd` with a default of `zstd`. Store the smaller representation. Connect the setting to the upload path. |
| Requested retention | Planned | Per set. Select UTC calendar periods from hours through years under [chapter 12](10c-SnapshotsCommitAndRetention.md#12-retention-minimum-protection-and-garbage-collection). Server minimum protection always applies. |
| `auto-cleanup` | Local server support | Per set, default `false`. Enabled backups clean up interrupted runs. Connect the client setting to the server's `auto_cleanup` input. |
| Server connection | Init and mode switching implemented | The client uses the saved server IP and strict host-key verification. `client.toml` accepts a default SSH configuration file with server-specific overrides. |
| Key-domain scope | Planned | During host/set setup: one domain per host or independent domains per set. Register the scope with the server. Changing an existing scope needs a reviewed key/history transition. No cross-host deduplication. |
| Unattended unlocking and Argon2id parameters | Candidate | Local client key protection. Secure input, resource parameters, and unattended operation need review. Passphrases and decryption keys must not enter the operational configuration sent to the server. |
| Restore and mount options | Candidate | Local operation options such as destination, overwrite policy, and read-only mount settings. Exact supported options and metadata-fidelity rules remain open. |
| Logging verbosity | Candidate | Local diagnostics suitable for CLI use and automation. Never include secrets or unintended file contents. |

## Server configuration

`server.toml` is optional. The server and server-side SSH connector look for it in `P8472BACKUP_CONFIG_DIR` (with `8472BACKUP_CONFIG_DIR` as a compatibility alias), `~/.config/8472backup`, `~/.8472backup`, then `/etc/8472backup`. They use the first file found. Missing settings use their defaults. Invalid values stop startup. Relative paths start at the directory containing the file. The server derives its advertised FQDN from the system. See [the sample](../samples/server-config/server-config.toml) for all supported options.

`pull.start_time` and `maintenance.start_time` accept a string such as `"02:00:00 Europe/Berlin"`. Use `UTC` for a fixed UTC time or `CET` as an alias for `Europe/Berlin`. The running scheduler evaluates each schedule against trusted UTC and dispatches at most once per calendar day in the configured zone. When a forward transition skips the start time, the job is due as soon as the local clock passes it. When a backward transition repeats the start time, the job becomes due at the first occurrence.

| Setting | Status | Scope and current direction |
| --- | --- | --- |
| Minimum protection duration | Configurable | The façade and scheduled maintenance use seven days by default. Effective expiry is the later of the stored deadline and the commit time plus the configured interval. Retention may delete a snapshot only after this deadline. Per-repository configuration remains planned. |
| Chunk sizes | Planned | Server-defined minimum, target, and maximum, communicated to the source before chunking. Initial defaults: 512 KiB, approximately 2 MiB, and 8 MiB. Larger configurations are possible within supported implementation and stored-object limits. Host/set configuration scope and validation remain open. |
| Pull schedule | Configurable | Start the daily server batch at 02:00 UTC by default. Run registered pull jobs one at a time, with a configurable pause of five minutes by default between jobs. Push hosts use an external client-side scheduler. |
| Cron expressions for pull schedules | Candidate | If schedules per host or backup set need cron expressions, consider Debian Trixie's `python3-croniter` for calculating run times from UTC timestamps supplied by the trusted clock. The server scheduler remains responsible for starting jobs. |
| Concurrent backup-set operations | Configurable | The common backup entry point allows up to three active backups per server process by default. The scheduler waits for capacity before dispatching a pull. The push wait response is part of client transport. |
| Repository location | Configurable | `storage.storage_root` enables repository commands, pull discovery, and scheduled maintenance. The default server starts without a repository root and can answer version requests. |
| Unix socket path | Configurable | The local listener and SSH connector use `/run/user/<uid>/8472backup.sock` by default, where `<uid>` is the effective server user ID. |
| Target pack size | Configurable | Backup and compaction use 50 MB (50,000,000 bytes) by default. Close the pack after the complete record that reaches or exceeds the target. The target is independent of chunk-size limits. |
| Pack buffering | Candidate | Buffering limits remain open within the shared memory budget. |
| Admission and resource limits | Candidate | Host/repository quotas and server concurrency/resource bounds. Reaching a limit must reject or delay new work rather than evict protected history. |
| Concurrent repository operations | Configurable | The server allows up to ten active repository operations per process by default, including readers and maintenance. Backups also use a backup slot. |
| Shared memory budget | Configurable | Active server operations share 128 MiB by default in reservations for working data, including index buffers, catalogues, and processing workspace. Index loads and buffer growth reserve before allocating. A temporary shortage reports busy, while an operation exceeding the whole budget reports a size error. Reservations estimate working memory and exclude process RSS overhead and caller-owned data. |
| Server state directory | Configurable | `/var/lib/8472backup` holds local server state by default, including snapshot metadata recovery under `recovery/`. |
| Timeouts and retries | Candidate | Pull connection attempts and operation failure handling. Define bounded retries and commit acknowledgement semantics before choosing options. |
| Compaction threshold | Configurable | A pack qualifies when its reclaimable share reaches the threshold, which defaults to 25 percent. |
| Compact start | Configurable | If enabled, maintenance starts 30 minutes after the daily pull batch by default. Use `maintenance.start_time` for a daily time in a specific zone. Maintenance starts when repository capacity is available and no backups are active. |
| Maintenance scheduling | Configurable | Retired-scope cleanup and due compaction share operation capacity and the memory budget. They run asynchronously under each repository's exclusive lock. Contended repositories can retry in a later maintenance window. |
| Logging verbosity | Candidate | Service diagnostics suitable for systemd/journald. Report completion, failure, and maintenance outcomes accurately. |
| Trusted time sources and refresh interval | Configurable | The server uses authenticated NTS and refreshes hourly by default. Validate source availability, freshness, accuracy, and infrastructure independence when changing the source list. Other trusted-clock settings remain centrally defined in Python. |

Do not turn every implementation constant into an option. Add a setting when its use case, authority, validation, default, and effect on existing backups are understood.

## Current decisions and change rules

- **During development, object IDs use HMAC-SHA-256 with 32-byte binary output. The algorithm is not configurable on either client or server.** An explicit code change before release, potentially to keyed BLAKE3, remains possible. Migration design and implementation are deferred. There is no user-facing hash-algorithm selection or ID-length field.
- The maximum stored object body is **16 GiB**, including any subheader and cryptographic envelope. This is a fixed upper bound, not a request for a size option.
- Snapshot membership, server commit time, and protection authority are server-owned state, not client configuration values.
- Capture the applicable configuration once per run and exchange validated operational configuration before object queries or data transfer. Preserve the used backup description encrypted with the snapshot.
- A configuration change must not mutate committed objects or silently reinterpret historical bytes. Review compatibility and recovery implications before making persistent or cryptographic choices configurable.
- Authentication, client-side encryption, server protection, and input validation are mandatory properties, not optional switches.

## Outside this medium-term list

Version 1.0 uses the server's `file` backend by default. Client selection among future backends, cloud credentials, S3/HTTPS settings, and other native remote storage backends remain deferred to much later, as described in the main specification.
