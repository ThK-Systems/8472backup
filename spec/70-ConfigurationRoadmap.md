# Configuration Roadmap

Status: medium-term inventory, 2026-11-13. The [main specification](10-8472backup-Spec.md) remains authoritative. This document records settings to design incrementally; it does not define a configuration schema or request implementation.

**Planned** means configurability is already agreed. **Candidate** means a possible setting derived from an unresolved design or operations topic; it is not yet a requirement. Names below describe concepts, not final configuration keys. Configuration file locations and syntax remain open.

## Client configuration

| Setting | Status | Scope and current direction |
| --- | --- | --- |
| Backup mode | Init and switching implemented | Persisted in the client state for each server and shared by all sets on that server. `init` defaults to `pull`. Pass `--push` to select `push`. `set-mode` updates the client state after the server acknowledges the change. |
| Push retry interval | Planned | Client waits before retrying a push request when the server's concurrent backup-set limit is reached. Default: 60 seconds. Retry limits and cancellation remain open. |
| Backup sets and source selection | Planned | One TOML file per set for selected paths, exclusions, and other set settings. Capture and validate one description per run. Later edits affect subsequent runs. |
| Requested retention | Planned | Per set. Select UTC calendar periods from hours through years under [chapter 12](10c-SnapshotsCommitAndRetention.md#12-retention-minimum-protection-and-garbage-collection). Server minimum protection always applies. |
| `auto-cleanup` | Local server support | Per set, default `false`. Enabled backups clean up interrupted runs. Connect the client setting to the server's `auto_cleanup` input. |
| Server connection | Candidate | Client connection settings for the server address, SSH identity, and host-key verification. Exact options and their interaction with system SSH configuration remain open. Host-key verification stays mandatory. |
| Key-domain scope | Planned | During host/set setup: one domain per host or independent domains per set. Register the scope with the server. Changing an existing scope needs a reviewed key/history transition. No cross-host deduplication. |
| Unattended unlocking and Argon2id parameters | Candidate | Local client key protection. Secure input, resource parameters, and unattended operation need review. Passphrases and decryption keys must not enter the operational configuration sent to the server. |
| Restore and mount options | Candidate | Local operation options such as destination, overwrite policy, and read-only mount settings. Exact supported options and metadata-fidelity rules remain open. |
| Logging verbosity | Candidate | Local diagnostics suitable for CLI use and automation. Never include secrets or unintended file contents. |

## Server configuration

| Setting | Status | Scope and current direction |
| --- | --- | --- |
| Minimum protection duration | Default in use | The façade and scheduled maintenance use seven days by default. Effective expiry is the later of the stored deadline and the commit time plus the configured interval. Retention may delete a snapshot only after this deadline. Server TOML and per-repository configuration are planned. |
| Chunk sizes | Planned | Server-defined minimum, target, and maximum, communicated to the source before chunking. Initial defaults: 512 KiB, approximately 2 MiB, and 8 MiB. Larger configurations are possible within supported implementation and stored-object limits. Host/set configuration scope and validation remain open. |
| Pull schedule | Planned | Start the daily server batch at 02:00 UTC by default. Run registered pull jobs one at a time, with a configurable pause of five minutes by default between jobs. Push hosts use an external client-side scheduler. Configuration syntax and restart behavior remain open. |
| Cron expressions for pull schedules | Candidate | If schedules per host or backup set need cron expressions, consider Debian Trixie's `python3-croniter` for calculating run times from UTC timestamps supplied by the trusted clock. The server scheduler remains responsible for starting jobs. |
| Concurrent backup-set operations | Default in use | The common backup entry point allows up to three active backups per server process. The scheduler waits for capacity before dispatching a pull. The push wait response is part of client transport. |
| Repository and service locations | Candidate | Server repository roots with explicit service-account and access rules. Exact deployment options remain open. |
| Unix socket path | Default in use | The local listener uses `/run/user/<uid>/8472backup.sock`, where `<uid>` is the effective server user ID. Configuration in the server TOML is planned. |
| Target pack size | Planned | The server controls the target size of new packs. The default is 50 MB (50,000,000 bytes). Close the pack after the complete record that reaches or exceeds the target. The target is independent of chunk-size limits. |
| Pack buffering | Candidate | Buffering limits remain open within the shared memory budget. |
| Admission and resource limits | Candidate | Host/repository quotas and server concurrency/resource bounds. Reaching a limit must reject or delay new work rather than evict protected history. |
| Concurrent repository operations | Default in use | The server allows up to ten active repository operations per process, including readers and maintenance. Backups also use a backup slot. |
| Shared memory budget | Default in use | Active server operations share 128 MiB in reservations for working data, including index buffers, catalogues, and processing workspace. Index loads and buffer growth reserve before allocating. A temporary shortage reports busy, while an operation exceeding the whole budget reports a size error. Reservations estimate working memory and exclude process RSS overhead and caller-owned data. TOML configuration is planned. |
| Server state directory | Default in use | `/var/lib/8472backup` holds local server state, including snapshot metadata recovery under `recovery/`. TOML configuration is planned. |
| Timeouts and retries | Candidate | Pull connection attempts and operation failure handling. Define bounded retries and commit acknowledgement semantics before choosing options. |
| Compaction threshold | Default in use | A pack qualifies when its reclaimable share reaches the threshold, which defaults to 25 percent. Server TOML configuration is planned. |
| Compact start | Implemented in the scheduler | Default `0` schedules maintenance 30 minutes after the daily pull batch. A fixed daily UTC start is also supported. Maintenance starts when repository capacity is available and no backups are active. |
| Maintenance scheduling | Implemented for local repositories | Retired-scope cleanup and due compaction share operation capacity and the memory budget. They run asynchronously under each repository's exclusive lock. Contended repositories can retry in a later maintenance window. |
| Logging verbosity | Candidate | Service diagnostics suitable for systemd/journald. Report completion, failure, and maintenance outcomes accurately. |
| Trusted time sources and clock parameters | Candidate | Configure the HTTPS time-source list and trusted-clock parameters, including timeout, quorum spread, refresh interval, correction limit, suspend tolerance, and protection uncertainty margin. Initial defaults are defined centrally in Python; TOML integration is deferred. Validate source availability, freshness, accuracy, and infrastructure independence before production acceptance. The proposed correction limit, suspend detection, and protection margin require architectural review. |

## Settings requiring a shared client/server decision

| Setting | Status | Scope and current direction |
| --- | --- | --- |
| Compression algorithm and level | Candidate | LZ4 and Zstandard are candidates. The source performs compression. Selection ownership, supported levels, defaults, and the policy for incompressible content remain open. Stored objects must remain decodable after settings change. |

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
