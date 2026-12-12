# 8472backup — Communication, Configuration, and Operations

Specification version: 0.75 — Define Read the Docs as the primary documentation, 2026-12-12

requirements and agreed architectural direction; early design phase. No production-ready implementation is implied.

## 13. Communication, execution, and protocol

### 13.1 Backup modes and scheduled pull

The client records the backup mode as `mode` in the `[server]` table of the state TOML. The `init` command selects `pull` by default and `push` with `--push`. The setting applies uniformly to all backup sets on that server. Both modes use the same server-side authorization, snapshot commit, retention, minimum protection, and safe garbage-collection rules.

At initial registration the client transmits the required operational configuration to the server, including identity/set associations, mode, and applicable scheduling inputs. The client sends the current retention rule at the start of each backup run, as described in section 13.5. The complete backup description, including source paths and exclusions, stays client-side and is stored client-encrypted with each snapshot. The server validates the host mode and records it as part of registration. A host registered with `mode = "push"` is never added to pull scheduling and is not contacted for pull backups; an omitted mode defaults to `pull` and the server schedules it. Once registered in push mode, switching to pull requires the dedicated client command described below. Registration must not expose backup decryption keys or passphrases to the server. Exact serialization, validation and operational fields remain OPEN.

In pull mode the server schedules one SSH trigger per client registration with active sets. It rechecks eligibility after waiting for capacity. The source client checks the selected registration's mode and runs all its active sets in sequence. It keeps processing the other sets after a set fails and reports a nonzero exit status for a failed run.

Use `8472backup set-mode <push|pull> [--server <name|ip>]` to change the mode. The client selects the only existing state file automatically. With multiple state files, the operator selects a server by its saved name or address. If the requested mode matches the state, the command prints a message and exits successfully. Otherwise the client uses its established SSH identity to request the change. To switch to pull, the client installs the server's restricted pull key and the server pins or verifies the client's SSH host key before persisting the mode. Missing, invalid, or unreadable state prevents a change.

The local server service façade persists the requested mode for the whole client under the repository lock. Discovery and dispatch read the current repository mode.

Section 11 defines the local server record for the backup mode. The server acknowledges the request after persisting the mode. The client then updates the state TOML atomically. If the acknowledgement is lost, the operator can retry the same target mode. Handling of already-running pull sessions remains OPEN.

For each pull client, the server account's OpenSSH configuration maps `Host <client-uuid>` to the source machine using `HostName` and, as needed, `User` and `Port`. The client host key is pinned under the same UUID. The scheduler requests the literal SSH command `pull` and waits for it to finish. The client's authorized key forces `8472backup pull <backup-server>`, which selects the local state for that server and checks `SSH_ORIGINAL_COMMAND=pull` and the SSH connection environment.

The server's SSH private key remains on the server. Its public key is installed in the client's `authorized_keys` with a forced command and restrictions on unrelated SSH facilities.

The client need not run a permanent backup daemon. It can be invoked through SSH or by a local user.

### 13.2 Push backups and client-initiated operations

In push mode the backup client initiates a backup over SSH to the server and sends encrypted objects and the protocol metadata needed to create a snapshot. The operator arranges invocation through a client-side scheduler such as cron or a systemd timer. The setting alone does not install or configure a scheduler, and no permanent client daemon is required.

The server admits and authorizes the operation and remains responsible for its authoritative snapshot record, commit timestamp, minimum protection, retention and garbage collection. A push client can create snapshots only through the authorized backup protocol; it cannot overwrite committed history, shorten protection, or obtain unrestricted repository access. After a successful backup, retention is evaluated subject to server protection just as in pull mode. Apply the same host/set isolation, encryption, failure handling and durability guarantees in both modes.

OPEN: exact backup CLI, scheduler integration, and handling overlapping invocations or in-flight mode changes. Do not silently grant additional deletion or maintenance privileges to push credentials.

The client can also connect to the server through SSH for init, set registration, restore, mount, and other explicitly authorized CLI operations.

A client SSH key is separately authorized on the server through a restricted entry. Having a client-to-server key must not grant an arbitrary repository write API or deletion authority.

Pull uses server-side scheduling and push uses client-side scheduling. The authenticated connector accepts the same upload for either mode. The `backup` CLI selects push-mode registrations, and the restricted pull entry selects pull-mode registrations. Repository admission and protection apply to both.

The server admits up to ten concurrent repository operations and up to three concurrent backups per server process. Each backup uses one slot from both limits. Repository operations reserve their capacity before acquiring the exclusive repository lock. The operation releases capacity after closing the reader or finishing its storage work, including on failure. Maintenance uses the same repository capacity and starts while no backups hold slots. The limits use code defaults until server configuration is available.

The local façade reports capacity exhaustion as `ServerBusyError`. The scheduler waits for capacity before dispatching a pull job and retries on this error if a competing operation claimed a slot first. If capacity is unavailable at `BACKUP START`, the server replies with `WAIT`. The client closes that connection and retries silently after `[backup].retry_timeout`, which defaults to `"1m"`. Further `WAIT` replies use the same delay. Queue ordering across remote jobs remains open.

### 13.3 Client SSH access to the server service

The intended access path for client-initiated operations, including push, registration, restore, mount, and mode changes, is:

```text
backup client <-> SSH <-> server sshd <-> restricted 8472backup SSH command
                                      <-> local Unix-domain socket <-> 8472backup server service
```

The systemd-managed server service is a separate long-running process. On SSH authentication, `sshd` starts a restricted per-connection command; the command exchanges the common framed binary protocol with the client over standard input/output and relays requests and responses over the local Unix-domain socket to the server service. SSH provides the network transport; a separate TCP listener or SSH TCP port-forwarding tunnel is not required by this design. Prevent PTY allocation and unneeded forwarding on restricted keys. Keep protocol output separate from diagnostics.

The local `8472backup-connector` executable relays bytes between standard input/output and the server's default Unix socket. Input EOF closes the socket's write side so the server can finish its response. Socket EOF ends the connector. Diagnostics go to standard error.

The server service owns authorization, repository state, snapshot publication, retention, and protection. It must bind every operation to the authenticated host and applicable permissions. The SSH gateway must convey the authenticated identity using a server-controlled, trustworthy mapping from the accepted key or equivalent credential. A client-asserted UUID, hostname, request field, or untrusted `SSH_ORIGINAL_COMMAND` is not proof of identity. Restrict and protect the socket and the gateway-to-service trust boundary; do not assume a Unix socket or its shared OS account automatically authenticates individual SSH keys. The detailed identity mapping, local peer authorization, framing, and deployment remain OPEN and must be reviewed before implementation. Do not grant clients direct general-purpose access to the socket or repository.

For pull, the running server service initiates SSH to the client and invokes the restricted client command. That direction also does not require an additional TCP tunnel. This section specifies the intended design, not a claim that it is implemented.

### 13.4 Protocol requirements

Use a common framed binary request/response protocol for client/server operations over SSH standard input/output, following the Borg 1.4 transport approach. HTTP is not the client/server application protocol. This adopts the transport principle, not Borg protocol compatibility or a particular serialization library. Serialization for structured payloads remains open. Later HTTP(S) connections to an S3 or similar backend belong to the separate storage-backend path in the server process.

`8472backup version` selects the server from the registered client state and always starts `8472backup-connector` on that server over SSH. A single registered server is selected automatically. With multiple registered servers, `--server <fqdn-or-ip>` is required. Protocol version 1 uses an 18-byte header in network byte order. Its fields, in order, are protocol version (`uint16`), action (`uint16`), sub-action (`uint16`), request ID (`uint32`), and payload length (`uint64`). Action `1` is `VERSION` and sub-action `0` indicates a single request. The client generates a random 32-bit request ID on each invocation. The request has an empty payload. The reply echoes the version, action, sub-action, and request ID and carries the server version as at most 256 UTF-8 bytes. The server then closes the connection. The client prints the version as one line. Both commands send logs to stderr in every logging mode so stdout remains available for command output or protocol frames.

Action `3` is `SET_MODE` and uses sub-action `0`. The client sends a UTF-8 JSON object with `mode`. A pull request over SSH also carries `client_host_key`. The server uses the connector's authenticated client UUID. A local development request carries `client_id` and `mode`. The reply echoes the frame identifiers and carries an empty payload on success or a UTF-8 error message on failure.

`8472backup add-set <name> [--hash {sha256,blake3}] [--server <fqdn-or-ip>]` validates the named backup-set TOML and uses the selected client's default key domain. The hash defaults to `blake3`. Action `4` (`ADD_SET`) with sub-action `0` sends a UTF-8 JSON object containing `name` and `key_id`. Local development requests also carry `client_id`. The successful reply contains the 16-byte set UUID. An error reply uses sub-action `3` and contains a UTF-8 error message. A retry matches a single active set by name and key domain under the repository lock and returns its existing UUID. Retention is sent with the backup.

Before requesting registration, the client records the selected hash under `[pending_backup_sets]` in its protected local state. A retry must match that selection. After receiving the set UUID, the client writes the confirmed set entry with `id`, `key_id`, and `hash` and clears the pending entry in the same atomic update. An explicit hash that differs from a registered set's hash is rejected.

`8472backup remove-set <name> [--server <fqdn-or-ip>]` sends action `5` (`REMOVE_SET`), sub-action `0`, and a UTF-8 JSON object with `name` over SSH. The server resolves the unique name in the authenticated client's repository under its lock, applies the existing snapshot protection rules, and replies with the 16-byte set UUID. After confirmation the client marks a matching state entry `deleted = true` and preserves its set UUID, key ID and passphrase. Entries without `deleted` are active. If the set is absent from the client state, the client warns and leaves the state as is. The set definition TOML is preserved. `add-set` rejects a deleted name recorded in the client state or still present as deleted on the server.

`8472backup remove-repo [--server <fqdn-or-ip>]` sends action `6` (`REMOVE_REPO`), sub-action `0`, and an empty payload over SSH. The server retires the authenticated client's repository under its lock and applies the existing snapshot protection rules. A successful response has an empty payload. An error response uses sub-action `3` and carries a UTF-8 message. After confirmation the client records `repository_deleted = true` in `[client]` and preserves the recovery information. The server rejects registration for the same client UUID until final deletion, including while its repository is detached for cleanup.

`8472backup remove-snapshot <snapshot-uuid> [--server <fqdn-or-ip>]` sends action `18` (`REMOVE_SNAPSHOT`), sub-action `0`, and the 16-byte snapshot UUID over SSH. The server resolves the UUID only in the authenticated client's repository. It enforces minimum protection and resumes an interrupted removal using the pending-deletion register. The response is empty on success. A protected snapshot returns its effective UTC protection deadline in an error response. An error response uses sub-action `3` and carries a UTF-8 message.

`8472backup list [--server <fqdn-or-ip>] [--set <name>] [--newest <window>]` sends action `7` (`LIST`), sub-action `0`, and a UTF-8 JSON object over SSH. An empty object requests all sets. The optional `name` selects a unique exact name in the authenticated repository under its lock. The optional `newest` is one positive count followed by `h`, `d`, `w`, `M`, `q`, or `y`. For each set, the server subtracts that window from its newest published UTC commit time and includes snapshots at or after the cutoff. One quarter (`1q`) spans three calendar months. Month, quarter, and year subtraction preserve the UTC time of day and clamp the day to the last day of the destination month. The server replies with the UTF-8 snapshot listing, including sets with no published snapshots. The request is limited to 4096 bytes and the listing to 4 MiB. An error response uses sub-action `3` and carries a UTF-8 message.

`8472backup repo-info [--set <name>] [--server <fqdn-or-ip>]` sends action `17` (`REPO_INFO`), sub-action `0`, and a UTF-8 JSON object of at most 4096 bytes over SSH. The optional `name` selects a unique registered set by its exact name in the authenticated client's repository. Under the repository lock, the server reports its name, the client UUID, backup mode, the count of registered sets and published snapshots, and the sum of finalized pack file sizes. Each key domain is counted once. With a selected set, the report shows its name, UUID, key-domain UUID, and published snapshot count. The reported pack size covers the entire key domain, including data shared with other sets. Pack sizes use binary units with the exact byte count in parentheses. The response is UTF-8 text of at most 4 MiB. An error response uses sub-action `3` and carries a UTF-8 message.

`8472backup list-paths <snapshot-uuid> [--server <fqdn-or-ip>] [--set <name>]` uses the `RECOVER` read session to authenticate and read the selected snapshot root and its entry metadata. It prints one absolute archived path per line, escaping non-printable paths, and reads no file data.

`8472backup snapshot-diff <old-snapshot-uuid> <new-snapshot-uuid> [--server <fqdn-or-ip>]` compares two published snapshots of the same backup set. It resolves both UUIDs with `RECOVER` selection, then uses read-only `MOUNT` requests to authenticate both snapshot roots and their metadata. Both snapshots must use the same object ID hash. The client prints one line per changed archived path, with `A` for added, `D` for deleted, or `M` for modified. Modified entries distinguish content changes from other archived attribute changes and can report both. Regular file content is compared by ordered chunk IDs. File data is not transferred. Identical trees produce no output.

Action `9` (`GET_PROTECTED_KEY`) uses sub-action `0` and sends the 16-byte backup-set UUID. The server resolves the registered set and its key domain under the authenticated client's repository lock. The reply returns the protected key record as at most 256 bytes of UTF-8 JSON. An error reply uses sub-action `3`. The client authenticates and unlocks the record in memory using its passphrase, client UUID, and expected key-domain UUID. A backup can retrieve and unlock the key before opening its write session.

`8472backup prune [--dry-run] [--set <name>] [--server <fqdn-or-ip>]` sends action `12` (`PRUNE`), sub-action `0`, and a UTF-8 JSON object of at most 4096 bytes over SSH. The optional `name` selects a unique active set by its exact name in the authenticated client's repository. Omitting `name` selects all active sets. The server applies each set's stored retention rule and enforces minimum protection. In an all-set request, a missing rule preserves all published snapshots in that set. A successful pruning response is empty and the client prints nothing. An error response uses sub-action `3` and carries a UTF-8 message.

`--dry-run` adds `"dry_run": true` to the request. The server performs the same candidate selection and retained-catalogue checks without changing the snapshot register or deleting files. It returns the UUIDs of published snapshots that would be removed, separated by newlines, with a 4 MiB limit. The client prints one UUID per line. An empty response means there are no deletion candidates.

`8472backup compact [--server <fqdn-or-ip>]` sends action `13` (`COMPACT`), sub-action `0`, and an empty payload over SSH. `ServerFacade.compact(client_id)` runs pack compaction for the authenticated client's repository under the maintenance admission limit and repository lock. It uses the server's compaction threshold and preserves objects referenced by published snapshots. A successful response is empty and the client prints nothing. An error response uses sub-action `3` and carries a UTF-8 message.

`8472backup cleanup [--set <name>] [--server <fqdn-or-ip>]` sends action `16` (`CLEANUP`), sub-action `0`, and a UTF-8 JSON object of at most 4096 bytes over SSH. The optional `name` selects a unique active set by its exact name in the authenticated client's repository. An empty object selects all active sets. The server cleans up stopped backup runs under the repository lock in either backup mode, independently of `auto-cleanup`. It logs the number of cleared run markers. A successful response is empty and the client prints nothing. An error response uses sub-action `3` and carries a UTF-8 message.

`8472backup check [--server <fqdn-or-ip>] [--repository-only | --verify-data]` checks the authenticated client's repository over SSH. Action `14` (`CHECK`) sub-action `0` runs only the server repository check. Sub-action `4` also returns the published snapshot IDs selected under that check's lock. Both requests have empty payloads. The response is UTF-8 JSON with a `findings` array of diagnostic strings and a `snapshots` array of set and snapshot UUID pairs, limited to 4 MiB. Repository findings are part of the report. Request or execution errors use sub-action `3`.

The client uses sub-actions `1` and `2` to open and read the selected snapshots as for recovery. It authenticates and decodes each snapshot root and its metadata. In a regular check, sub-action `5` sends up to 1024 referenced chunk IDs and returns one presence byte per ID in request order (`0` for absent, `1` for present in the snapshot catalogue). With `--verify-data`, the client reads and authenticates the chunks, verifies their IDs after decompression using the hash recorded in the root, and compares their total length with each archived file size. All modes are read-only. Findings and operational errors go to stderr with exit status `1`. Success is silent with exit status `0`.

On the local Unix socket, an authenticated connector prefixes the request with action `2` (`INIT`), sub-action `1` (`IDENTIFY`), and request ID `0`. The payload starts with the 16-byte client UUID. When OpenSSH supplies `SSH_CONNECTION`, the connector appends its client IP as 4 packed bytes for IPv4 or 16 for IPv6. The server logs that address as `client_ip` with the request. Authorization uses the authenticated client UUID.

- Version the protocol and negotiate supported capabilities.
- Define explicit operations and permission checks in both directions.
- Bound message lengths, allocation, object sizes, and concurrency.
- Batch object-existence queries and transfers to avoid one network round trip per chunk.
- Avoid unsafe deserialization and arbitrary client-controlled shell command execution.
- Verify SSH peer identity; do not disable host-key checking as a convenience default.
- Specify reconnect, abort, duplicate request, and commit acknowledgement behaviour.

`8472backup backup [<name>] [--server <fqdn-or-ip>]` opens a push backup for the named set. Without a name, the client backs up all active sets for the selected server in sequence. It tries the remaining sets after a failure and exits with status 1 if any set fails. For each set, the client retrieves the protected key before opening the write connection. All frames from `START` through commit use one SSH connection and action `8` (`BACKUP`). The connector relays the frames unchanged to the server socket. The server holds the repository lock for one façade `backup()` call.

| Sub-action | Request payload | Success reply |
| --- | --- | --- |
| `1` (`START`) | UTF-8 JSON with `backup_set_id`, `prune`, and `auto_cleanup`, up to 4096 bytes | Empty, after the server admits the run |
| `2` (`ANNOUNCE_OBJECTS`) | 1 to 1024 concatenated 32-byte object IDs | Concatenated IDs that the server requests for this run |
| `4` (`UPLOAD_OBJECTS`) | One or more requested encrypted data or metadata records, each with its complete object header and body | Empty, after accepting the batch |
| `5` (`FINISH`) | One complete encrypted snapshot root record, even when its ID is already indexed | 16-byte binary UUID of the committed snapshot |

Both existing and requested IDs join the snapshot membership. Each requested non-root record is sent once. The server requires all requested records before accepting the final snapshot root. An error reply uses sub-action `3` with a bounded UTF-8 message and the matching request ID. A broken connection before the complete root leaves the run unpublished, subject to the cleanup policy in chapter 11. An interrupted or missing completion reply can be checked against the list of published snapshots.

Sub-action `6` (`WAIT`) is an empty response to `START` with the matching request ID. It indicates that the server could not admit the backup. The client retries `START` on a new SSH connection only after this response. Errors or lost replies after admission require the usual failure handling.

The client uses pipelined groups of ID announcements and reads their replies in order before uploading the requested bodies. It charges pending plaintext by the uncompressed record length and caps each group at 32 MiB, allowing one larger record on its own. An upload frame can carry at most 32 MiB of records or a single larger record up to the object size limit. The server reads one body at a time in bounded blocks and uses a temporary file for bodies larger than the in-memory limit.

OPEN: capability negotiation.

### 13.5 Push/pull boundary and common backup sessions

The server service façade is the common entry point for operations between the server and its clients. It addresses each client by its stable `client_id` UUID and resolves the repository from the authorized server context. The Unix-socket handler and pull scheduler both call the façade. The socket handler is a separate entry point, and the SSH relay to that socket is a later increment. The scheduler supplies the registered client and set for a due pull job. Both callers use the common backup session and snapshot commit path.

The façade covers `init_repository`, `add_backup_set`, `remove_backup_set`, `remove_repository`, `backup`, `prune`, `compact`, `list`, `restore`, `recover`, `mount`, `set_mode`, `cleanup`, `check`, and `version`. Adding a set registers it in the existing repository under that client's mode. Chapter 12 defines prune, retirement, and reclamation.

`ServerFacade.list(client_id, *, backup_set_id=None)` returns a `SnapshotListing` for the verified client's repository. Under the repository lock it reads the published register entries and snapshot JSON for the requested sets. It reads trusted server time once and applies the effective protection rule from chapter 12 to each row. The façade requires a configured `server_fqdn` at construction. The result uses the address `<fqdn>:8472backup/<client_id>`.

The text form starts with a `# Repository` heading containing the repository address. Precede each `## Backup set` heading with a blank line and place the table header directly below it. Print the set name followed by its UUID in parentheses when a name is available. Use the UUID by itself for an unnamed set. Within a block, sort snapshots by UTC commit time with the newest first and include `SNAPSHOT ID`, `COMMENT`, `COMMITTED AT (UTC)`, and `PROTECTED` in that order. Append the three-letter English weekday in parentheses to each UTC commit timestamp, such as `(Thu)`. Show the comment column for a set with at least one comment. The exact remote permissions and wire encoding remain OPEN.

- `ServerFacade.check(client_id)` holds the regular exclusive repository lock and checks the repository read-only. It validates the repository metadata, the snapshot register, and the metadata and binary catalogues of published snapshots. It checks one registered key domain's location index at a time. It streams the catalogues and scans the headers of indexed packs in file order to verify the object IDs, offsets, lengths, and snapshot root types. It also reads the stored contents of every indexed pack and verifies its SHA-256 trailer. Authentication of encrypted payloads requires the client keys.
- By default, a successful façade check returns `None`. With `include_snapshots=True` it returns the checked snapshot-to-set UUID mapping. Independent findings are reported on separate lines in one `InconsistentStateError`. A missing or invalid register stops the check because it defines the set of published snapshots. Pending deletions may have either or both snapshot files absent. Lock contention is reported immediately.
- `version` is a separate command backed by `ServerFacade.version()`. It returns the installed application version and requires neither a repository lookup nor a repository lock. Release builds derive the installed client and server versions from the same Git tag. Each executable reports its installed version with `--version`.
- `cleanup` is a command in the regular client CLI for the client administrator. It calls the façade for an authorized backup set in either mode, following chapter 11.3.

Push/pull MUST have its own small, explicit boundary for mode-specific scheduling and invocation, connection establishment, and handoff to the common backup session:

- Push: the source CLI starts SSH to the server. The restricted server-side helper relays the common protocol in both directions over the local Unix-domain socket to the running server service. The server requests data over the same SSH session.
- Pull (default): the running server service starts SSH to the source host to trigger a backup. The source CLI opens its own authenticated upload connection for each set using the same connector as push.
- Both paths use the authenticated connector for a bidirectional backup session and a server-validated host/set authorization context. The trigger connection carries the remote command's run result.
- At the start of the common backup session, the client sends the required operational fields extracted from the run's captured, validated configuration to the server. This exchange and server validation precede object-existence queries and source-data transfer in both push and pull. The complete backup description, including source paths and exclusions, stays client-side and is archived client-encrypted with the snapshot. The run uses the same fixed configuration version as specified in chapter 15.
- Pass the selected backup set's prune rule as an explicit argument to the façade's `backup()` call in both modes. The server validates and stores the rule before accepting the objects. Both post-commit prune and the explicit `prune` command apply the latest accepted rule for that set.
- Send the selected backup set's `auto-cleanup` setting with the other operational fields at backup start. The server applies the interrupted-run cleanup rules in chapter 11.3.
- The source client always reads, chunks, compresses, and encrypts source data. The server always controls admission, repository state, snapshot publication, retention, and cleanup. Starting the SSH connection does not exchange those application roles or grant additional permissions.
- Object-existence queries, transfer, membership submission, commit, and failure handling MUST use the same semantics and common implementation in both modes. Archive and repository code must not branch on which side started SSH.

Keep this boundary explicit in Python and limited to the concrete push/pull paths. The storage-backend boundary is separate: server-side `file` operations and any future backend HTTP(S) calls do not depend on who initiated the backup connection.

### 13.6 Asynchronous communication architecture

Use Python's standard-library `asyncio` for asynchronous communication and connection concurrency. Connection handling MUST NOT use threads or thread pools. Use lightweight `asyncio.Task` instances, preferably managed through `asyncio.TaskGroup`, and `asyncio.Queue`, `Lock`, and `Semaphore` where appropriate. Bound concurrency and apply backpressure.

- Pull: the server initiates OpenSSH to the client, which starts the restricted client program. Use `asyncio.create_subprocess_exec()` with asynchronous stdin/stdout communication. A permanent client daemon is not required.
- Push: the client initiates OpenSSH to the server, which starts the restricted gateway/helper process. The gateway communicates with the running server service through a Unix-domain socket using `asyncio.open_unix_connection()`; the service accepts connections using `asyncio.start_unix_server()`. Keep the gateway lightweight; authorization and repository operations belong to the server service.
- Do not add a TCP listener or SSH tunneling.
- Do not block the event loop with synchronous I/O or CPU-intensive work. Evaluate blocking filesystem operations and CPU-intensive processing separately; do not introduce thread pools as an implicit workaround.
- Preserve existing SSH authentication, authorization, retention, and transaction guarantees.

These requirements define the concurrency architecture. Implementation details remain subject to architectural review.
## 14. Initialization, registration, and identity recovery

The intended user workflow is:

1. Install the Linux server. On its first regular startup, the server creates its Ed25519 SSH key pair if needed and reuses it on later starts. The files are `~/.ssh/8472backup-server` and `~/.ssh/8472backup-server.pub` in the service account. The public file uses the comment `8472backup-server@<fqdn>`.
2. Install the client and run `8472backup init <server>` with at least one valid backup-set configuration and any encryption-passphrase input. For a remote server, install its verified SSH host key in `known_hosts` first. Pass `--push` to select push mode. The optional `--hash {sha256,blake3}` fixes the object ID algorithm for every set registered by this invocation and defaults to `blake3`. The client aborts before SSH setup if the server already has a final state file.
3. Generate a stable client UUID and an independent key-domain UUID for each initial set. Use the first selected set's domain as the repository default. Select one passphrase to protect the domain keys. Save these values, the backup mode, and the `hash` for each initial backup set in a `<server>.toml.pending` file named after the server's FQDN or IP address. Reuse this state on a retry with matching options. Store the file under `/var/lib/8472backup/state/` on Linux. Require mode `0700` for the project state directories and mode `0600` for the state files and private SSH identity.
4. Ask the operator to choose a managed key pair or a custom SSH configuration. For the managed choice, generate or reuse the client account's key pair under `~/.ssh/8472backup-client` and `~/.ssh/8472backup-client.pub`. Generate keys without a passphrase for unattended operations. The public file uses the comment `8472backup-<client-id>@<fqdn>` for the current registration. Require mode `0600` for the private key. For a custom configuration, ask for the file path and require that it exists before proceeding.
5. Display instructions for installing that public key on the server with the restricted command.
6. For server-initiated pull, install the server's public SSH key and its comment in the client's `authorized_keys` with the corresponding restricted command. Push-only operation does not itself require a server-to-client SSH connection; bootstrap details remain OPEN.
7. Authenticate to the server and request repository initialization with the client mode, the protected key for each initial key domain, and the required operational fields for all valid sets. The client reports invalid set configurations individually. The server validates the submitted fields and registers all accepted sets together. Pull scheduling starts after successful registration for a client in pull mode. Omitted mode defaults to pull.
8. After receiving confirmation from the server, atomically rename `<server>.toml.pending` to `<server>.toml`. Other commands use only the final state file.
9. After successful initialization, tell the user to back up the contents of `/var/lib/8472backup` regularly because it holds the client IDs and passphrases needed for recovery. Include the separate SSH identity when the managed pair is used. Ask the user to confirm the backup with the single letter `Y` or `y` and repeat the same question for other inputs.

With `--skip-ssh`, initialization uses preconfigured SSH. Set `P8472BACKUP_CLIENT_ID` to the UUID in the server's forced connector command. State creation and repository registration follow the same workflow. Independently, `--skip-confirmation` omits the state backup notice and confirmation.

`init --path <path>` creates and registers a single backup set. It ignores trailing slashes and takes the part of the last supplied path component before its first dot as the set name. If that leaves no usable name, for example with a final `..` component or a dotfile, it uses `backupset.toml`. The client resolves a relative source from the current working directory, writes only a `[common]` table with the absolute path in the `paths` array, and reports the created file. An identical existing set file can be reused. A conflicting file is rejected. This option is mutually exclusive with `--sets`. It uses the configured or default managed SSH setup without prompting for an SSH configuration or creating `client.toml`.

`add-set` uses the repository's default key domain unless `--key-domain=<UUID>` selects another existing domain or `--new-key-domain` requests a new one. The options are mutually exclusive. For a new domain the client sends the set UUID and the protected domain key with the registration. The server writes the key and its recovery copy before publishing the set. A retry uses the saved pending registration. `list-state` reads local state and displays the server, client UUID, default domain and the names, UUIDs, domain UUIDs and deletion status of the sets. Its server selection follows the usual `--server` rules.

Registration must be bound to approved authentication credentials, not self-asserted UUID/hostname/IP values. The bootstrap trust exchange must be documented; do not silently auto-enrol arbitrary clients.

Each SSH account stores verified peer host keys in its own `~/.ssh/known_hosts`. When the client enrolls a server host key, it records the SSH destination and the alias `8472backup-server-<client-id>` on one OpenSSH entry. For authenticated pull registration, the client sends the public host key from `/etc/ssh/ssh_host_ed25519_key.pub`. The server stores it under the authenticated client UUID before publishing repository metadata. The future pull connection uses that UUID as `HostKeyAlias` and verifies the key strictly. Replacing a pinned host key requires a separate administrative operation. Push and local development registration omit the client host key.

The client starts `init_repository` in both modes. Repository creation is a create-once operation on server storage. If a confirmation is lost, the server can confirm an existing active registration when the client UUID, mode, set IDs, set names, key domain IDs, and any required pull host key match and the existing protected key records are present and well formed. It preserves those records when confirming a retry. A conflicting registration fails. Chapter 11 defines local initialization.

The user may supply a passphrase through the CLI. Exact secure input mechanisms remain OPEN; prevent accidental secret exposure in logs and avoid argv exposure as the only input mechanism.

Passphrase protection and wrapping are defined in chapter 7. OPEN: unattended unlocking, address updates, host reinstallation, recovery/re-enrolment, and authentication-key rotation.

Switch the server's SSH authentication key to a post-quantum signature key once a suitable algorithm is supported by the OpenSSH versions on both peers. An ML-DSA-based key is a candidate. Hybrid SSH key exchange with ML-KEM, the standard derived from Kyber, is evaluated separately under [the quantum security review](10b-CryptographyObjectsAndPacks.md#76-quantum-security-review).
## 15. Backup descriptions and configuration

The client uses `client.toml` in the selected configuration directory for SSH connection settings. The default `[ssh]` table can specify `config`, the path passed to `ssh -F`. Relative paths are resolved from the client configuration directory. The table `[ssh.server."<fqdn-or-ip>"]` replaces the default for that server. An empty table selects the managed key pair. The `init` command records the SSH choice for the server when it differs from the effective setting. Subsequent SSH commands such as `set-mode` use that choice. The client continues to use the saved server IP address and strict host key verification.

The optional `client.toml` setting `[backup].max_in_flight_batches` limits the number of outstanding backup object ID announcements. It is a positive integer with a default of 2. A value of 1 waits for each reply before sending another batch. The upload byte budget can further reduce the number of outstanding batches.

The optional `client.toml` setting `[backup].retry_timeout` is the pause between backup admission attempts. It accepts a positive integer followed by `s`, `m`, `h`, or `d` in a quoted string and defaults to `"1m"`.

`[common].max_rss` in `client.toml` sets a soft resident memory target in MiB. It accepts a positive integer and defaults to 128. The client uses its estimated headroom after unlocking the key to size backup batches and decide whether to read ahead during recovery. Key derivation and processing a single object can exceed this target.

Each backup set has its own local TOML file defining source selections, exclusions, and requested retention. Client backup-set discovery skips the reserved names `client.toml` and `server.toml`. Sections other than `[common]` can use `[section.server."<fqdn-or-ip>"]` to replace that section's defaults for a server. The remaining schema details are OPEN.

Both files may define `[common].one_file_system`, `[cleanup].auto-cleanup`, and `[compression]`. Resolve server overrides within each file, preferring the saved FQDN over the saved IP address. Then apply the set values over the client defaults per key. A set's `[exclusions]` or `[retention]` table replaces the corresponding client table in full, including when the set table is empty. Source paths belong to the backup-set file.

`[common].one_file_system` defaults to `false`. When enabled, recursion skips nested mounts in the current Linux mount namespace. An explicitly selected mount starts a separate source. `[exclusions].exclude_if_present` lists marker file names. A directory containing a regular marker file is excluded with its contents.

`[compression].algorithm` accepts `none`, `lz4`, or `zstd` and defaults to `zstd`. It selects the preferred algorithm for newly written chunks, metadata blocks, and snapshot descriptions. Each stores the actual algorithm so it can be decoded after the preference changes. `[compression].padding` defaults to `false` and enables padding after the compression step for all three object types, including with `algorithm = "none"`.

The `[scripts]` table in either local file accepts ordered lists of executable paths. Relative paths start at the configuration directory. The source client runs `before-backup` before reading sources, first from `client.toml`, then from the set. It runs `after-backup` in the reverse order, including after a failed attempt. On failure it then runs `on-error` in the same order as cleanup. The first failure determines the run's result. Script output goes to stderr, and the client reports the snapshot ID if cleanup fails after a confirmed commit.

- Descriptions can change between runs.
- Read and validate one fixed configuration version per run.
- Changes during a run take effect on the next run.
- New includes affect future snapshots; exclusions do not rewrite previous snapshots.
- Retention changes may affect older snapshots, subject to server protection.
- Save the used description encrypted as part of the snapshot for reproducibility.
- The set identity groups runs whose configuration may differ. Each snapshot preserves its own captured configuration inside the client-encrypted snapshot description; later edits do not replace that historical configuration.
- Pass the server the validated operational retention metadata needed to evaluate policy without decrypting the description.
- An invalid description fails the run and cannot become an empty/default deletion policy.
- The client's state for each server holds the backup mode shared by all sets on that server.

The supported retention rules and their calendar semantics are defined in chapter 12. The client sends positive counts from the effective `[retention]` table as a compact prune rule, for example `days = 2` and `months = 1` become `2d1M`. It sends the effective `[cleanup].auto-cleanup` Boolean at backup start. Additional TOML settings and scheduling remain open.

The server does not need a separate readable copy of the complete backup description. The pre-run exchange exposes only required operational fields; source paths and exclusions are evaluated locally and retained in the client-encrypted snapshot description. The exact operational field schema remains OPEN.

See the [configuration roadmap](70-ConfigurationRoadmap.md) for planned settings, their authority and scope, and candidates that still need a decision.
## 16. Restore and read-only mounting

- Restore is initiated on a client with the required recovery keys.
- `restore` restores a complete snapshot to a client-side destination. `recover` restores a selected file or a complete directory tree without mounting. The client resolves the selected path using decrypted metadata.
- The local façade methods `restore()`, `recover()`, and `mount()` take the client, backup-set, and snapshot UUIDs and provide a `SnapshotReader` under the repository lock for the lifetime of the context. The reader checks catalogue membership and the stored record's ID and length before streaming its body.
- The server returns encrypted metadata and objects; the client decrypts and verifies them locally.
- `8472backup recover <path> [--snapshot <uuid>] [--set <name>] [--server <fqdn-or-ip>] [--force] [--strip-components <n>]` restores the selected archive path. `8472backup restore [--snapshot <uuid>] [--set <name>] [--server <fqdn-or-ip>] [--force]` restores all archived source roots. Both write paths relative to the current directory. For example, `/srv/docs/report.pdf` is written to `./srv/docs/report.pdf`. Select a published snapshot explicitly or use the latest published snapshot in the selected set. When several sets are registered, supply a set name or a snapshot UUID. A supplied set and snapshot must agree.
- For `recover`, `--strip-components <n>` removes the first `n` components from the local destination path before checking for an overwrite. Snapshot path resolution still uses the full archived path. The default is zero. Negative counts and counts that remove the entire destination path are rejected.
- The snapshot's source roots and directory entries record the selection produced by its original include and exclude rules. Both commands follow those authenticated entries independently of the current backup configuration and exclusion files.
- An existing destination prompts once. `--force` applies that confirmation automatically. Within an existing directory, install archived entries and keep unrelated files. Follow no symlinks in destination directories. Verify each tree in a private staging directory before installing it. Recreate symlink entries as links and restore ordinary permission bits and modification times on newly installed entries.
- Actions `10` (`RECOVER`) and `11` (`RESTORE`) share the same sub-actions. Sub-action `0` selects a published snapshot. Its request is a bounded UTF-8 JSON object with optional `name` and `snapshot` fields. The response is the set UUID followed by the snapshot UUID. After unlocking the set key, sub-action `1` opens that UUID pair and returns the 32-byte root ID. Sub-action `2` reads one 32-byte catalogue object ID on the same connection. It returns the object header followed by its encrypted body. The client closes input to end the session. Paths are resolved entirely on the client.
- Sub-action `4` requests 1 to 16 metadata IDs in a single frame, with a response limit of 64 KiB. Sub-action `5` (`DATA_BATCH`) requests 1 to 16 data IDs, with a response limit of 1 MiB. Both replies contain the ordered prefix that fits, with a header and encrypted body per record. During tree traversal, the client can batch consecutive small single-chunk files from the same directory and fetches any remaining IDs individually. It retains up to 1 MiB of metadata batch responses and one data batch response. Each record requires the same catalogue, ID, and content verification as an individual read.
- `8472backup mount <mountpoint> [--set <name>] [--snapshot <uuid>] [--server <fqdn-or-ip>] [--foreground]` runs on Linux with the optional `python3-pyfuse3` package. The command returns after the background mount is ready. Startup failures go to stderr and return a nonzero exit code. Use `--foreground` to keep the mount running at the terminal and Ctrl+C to unmount it. `fusermount3 -u` unmounts either mode and ends the SSH connection.
- By default, the mountpoint contains all set directories, then published snapshot UUIDs, then paths relative to the archived filesystem root. `--set` puts the selected set's snapshot UUIDs at the mountpoint. `--snapshot` puts the snapshot's archived paths at the mountpoint. When `--set` is given, that snapshot must belong to the selected set. Multiple archived roots share their original path prefixes.
- The server supplies the set and snapshot listing at mount startup. Mount reads use the archived paths and metadata, loading file contents on demand. Absolute symlink targets are relative to the containing snapshot's archived root. Parent traversal in a symlink is confined to that same snapshot. Targets missing from the snapshot remain dangling. The mounting user can read archived entries.
- Action `15` (`MOUNT`) keeps an SSH connection open across requests. Sub-action `0` takes no payload and returns JSON rows `[set_uuid, name, [snapshot_uuid, ...]]`. Sub-actions `1`, `2`, `4`, and `5` start with the set and snapshot UUIDs. Sub-action `1` returns the encrypted root record. Sub-action `2` accepts one object ID and returns its encrypted record. Sub-action `4` uses the same bounded metadata batch as restore. The server checks publication and catalogue membership for the requested snapshot. A connection can reuse its most recent index lookup table after reading and verifying the same checkpoint. It can reuse its last snapshot's membership bitmap when both freshly verified checksums match the index and catalogue used to build it. The server releases the repository lock between requests.
- Sub-action `5` (`DATA_BATCH`) uses the same bounded data batch as restore. The mount may request the current chunk and read ahead within an already listed group when a second small single-chunk file in the directory is read. It authenticates every record against the requested ID before placing it in the bounded chunk cache.
- Pruning can unpublish a mounted snapshot. A subsequent server read for it reports `ESTALE`. Cached data can remain readable. A busy repository reports `EAGAIN`, and an interrupted mount connection makes uncached reads fail with `EIO` until the user remounts.
- Specify overwrite behaviour, path traversal protection, symlink handling, integrity failures, interruption, and metadata fidelity.
- Recovery must not require the original source host to remain available.
- Cached indexes and acceleration state SHOULD be rebuildable; distinguish them from indispensable recovery secrets.

Import of Borg history through a mount was discussed as feasible but is not committed to version 1.0. Import must distinguish original archive date from server commit time. Borg/restic format compatibility is not required.
## 17. Operations and observability

- Explicit CLI commands, useful exit codes, and logs suitable for systemd/journald and automation.
- `P8472BACKUP_ENV` selects the server's logging mode. The client and SSH connector send diagnostics to stderr.
- Log the first complete request header of each server connection at INFO, with protocol version, action name, and request ID. Use `UNKNOWN(<code>)` for unrecognized action codes. Subsequent sub-actions do not repeat the connection log.
- Report completed, failed, partial, and protected/pruned states accurately.
- Never log passwords, key material, or unintended plaintext file contents.
- Bound client consumption of server resources; quotas or equivalent admission limits must not evict protected history.
- Handle unreachable hosts, overlapping jobs, retries, interruption, and disk-full conditions predictably.
- Keep normal configuration and deployment small. No web UI, SaaS dependency, or enterprise orchestration framework is required.

OPEN: privilege model, service accounts, source filesystem privileges, schedules, retry limits, quotas, metrics, and package formats.

### 17.1 Local server administration

The planned `8472backup-admin` CLI runs locally on the backup server. Its entry point belongs in `src/p8472backup/server/admin.py`. The only admin command planned for version 1.0 is `8472backup-admin rebuild-index <client-id>`.

The command holds the exclusive repository lock for the entire operation. It rebuilds the location index from finalized packs once for each distinct key domain registered in the client's repository, including domains shared by several sets or used only by retired sets. Each rebuild follows the [location index recovery procedure](10c-SnapshotsCommitAndRetention.md#location-index-recovery).

Repository listing (`list`), integrity checking (`check`), and `recover` are deferred for the admin CLI. The scope of `recover` remains open. It could repair snapshot metadata from the server's recovery copy or restore selected files and directories on the server host using client recovery keys.
