### [Unreleased]

- Add a Grafana dashboard with server selection and a sample Prometheus scrape configuration.
- Fix `snapshot-diff` reporting a busy repository when comparing two snapshots of the same backup set.
- Speed up directory listings and shell completion in FUSE mounts. The first directory fetches only its own metadata. Each subsequent directory can advance the catalogue scan by at most 4,096 positions or 2 MiB.
- Reuse the verified snapshot reader during active FUSE access. The server releases the exclusive repository lock after 300 idle seconds by default. Configure `[mount].idle_timeout` in `server.toml` from 1 to 1,800 seconds. Backups wait up to 30 seconds longer for a mount to release the lock. Update the server and client together.

### [1.0.0-beta.8]

- Publish the website image to GitHub Container Registry with the release version and `latest` tags.
- Raise the default shared server memory budget from 128 to 256 MiB. Existing explicit `limits.memory_budget_mib` settings remain in effect.
- Use Cython for metadata decoding, FUSE attributes, snapshot index lookups and catalogue scans. Read pack locations from verified pages when the index exceeds the memory budget.
- Install the server package for the host architecture, just like the client. Releases include Debian `amd64` and `arm64` packages and Fedora `x86_64` and `aarch64` RPMs. Update custom systemd units that set `PYTHONPATH` to the old server directory. The new paths are `/usr/lib/8472backup-server` on Debian and `/usr/lib64/8472backup-server` on Fedora.
- Speed up directory scans and small-file copies in `mount`. Index encrypted metadata in temporary storage, release the repository lock before sending each scan section and batch reads across adjacent directories. Update the server and client together.
- Batch metadata and file data across directories in `restore` and `recover`, with up to four outstanding data requests when client memory permits. Update the server and client together.
- Use one SSH connection per `restore`, `recover`, `list-paths` or `mount` operation, including key retrieval. Update the server and client together.
- Keep the current pack open across consecutive reads in `restore`, `recover`, `check` and individual `mount` requests.
- Add `check.last_snapshots` to `client.toml` to limit client-side verification to the newest snapshots per backup set. Update the client and server together to use the limit.
- Speed up `8472backup check` by batching metadata reads and file chunk presence requests. Update the client and server together.
- Exclude entries at or after the newest freshly read file change time from the file cache and add `--files-cache=disabled` to `backup` and `backup-all`.
- Report unknown client commands with a short error and a hint to run `--help`.
- Cache chunk IDs on the client to avoid reading unchanged files again on subsequent backups.
- Register new configured backup sets automatically when named in `8472backup backup NAME` on an initialized client.
- Prefer `/etc/8472backup` when creating or looking up backup sets as root.
- Provision new Debian and Fedora service accounts for SSH public-key login with `UsePAM no`.
- Create the service account's empty `authorized_keys` on server startup when it is missing.
- Name managed client SSH keys `id_8472backup-client` and label each public key with the local user and client FQDN.
- Prepare the hybrid SSH host key on server startup and report missing SSH listener settings in the service journal.
- Point to the server firewall and the `_8472backup` SSH account when `init` cannot connect to the server over SSH.
- Explain how to create a backup set when `init` finds none.
- Add `8472backup snapshot-info` to show the logical and exclusive stored sizes of a published snapshot with aligned size and byte-count columns.
- Log the negotiated TLS group and server certificate key algorithm for accepted NTS samples.
- Require a saved client registration for `server-version` and explain how to initialize or restore missing client state.
- Enforce private backup and recovery directories on the server. Repair modes on service-owned directories and request approval before the Debian installer takes ownership of an existing directory.

### [1.0.0-beta.7]

- Add `8472backup backup-all` to back up all active sets on the client's registered servers.
- Store client registrations per local user, resolve `client.toml` independently of backup sets, and ship the shared configuration directory with the client packages.
- Limit non-root clients to backup sets they own and install `server.toml` with mode `0600` for the service account.
- Use the dedicated `_8472backup` account for the daemon and restricted SSH connector on fresh installations. Both packages create the account with `/bin/bash` and its own group.
- Document the SSH listener setup in Read the Docs and remove the packaged `sshd_config` example.
- Make Overview a regular link in the Read the Docs sidebar and explain each entry on the chapter overview pages.
- Show a human-readable snapshot age in `8472backup list`.
- Add a Quality Assurance page to Read the Docs with test coverage, manual validation, and CI checks.
- Simplify the top-level client help so it lists each command once, with its description.
- Add the story behind 8472backup to Read the Docs, with links to the original article and the project's Borg inspiration.
- Adopt protocol version 4. Update the client, connector, and server together. Remove the `~/.8472backup` configuration path and `8472BACKUP_CONFIG_DIR` alias, automatic initialization of missing repository recovery metadata, and the short form of pending backup-set registrations. Version 2 protected-key records are now required, including at the default Argon2id costs. Use an earlier release to restore repositories with version 1 key records.
- Explain BorgBackup's influence on 8472backup, how to start fresh from Borg, and how to propose features on Read the Docs.
- Condense Disaster Recovery into one page focused on backing up client state, with Ansible Vault as the recommended method.
- Rename `recovery-keygen` to `keygen-recovery` and group the client-state recovery commands at the end of the CLI help, man page, and documentation.

### [1.0.0-beta.4]

- Require hybrid post-quantum SSH key exchange and authentication. Before upgrading, prepare both SSH endpoints with OpenSSH 10.6 or later, authorize hybrid client keys for the existing UUIDs, and verify the new host keys before updating their pins.
- Update the Ansible SSH setup example to use hybrid keys in collection 1.0.1.
- Allow new registrations to set Argon2id costs with `init --argon2id MEMORYM,PASSES,LANES` and ignore values below the default minimum.
- Add an HPKE recovery-state export and import for an offline hybrid recipient key.
- Attempt post-quantum NTS authentication first and log when a source requires the standard verified TLS profile.
- Report the destination path when a restored directory cannot be installed and use one format for NTS synchronization results.
- Link to package downloads in the README and show how to test mount and restore in the Quick Start.

### [1.0.0-beta.3]

- Check the Ansible Vault for missing client state before changing backup sets or registering a client.
- Use the saved backup set UUID for `remove-set` so retries succeed after the server finishes removing the set.
- Account for server upload buffers in the shared memory budget and use temporary files when memory is unavailable.
- Flush backup batches during long runs of identical chunks to prevent an idle connection timeout.
- Report pruning failures and deferrals separately from the committed backup snapshot. Update the client and server together for protocol version 3.
- Retry backup key retrieval and startup when the repository is busy.
- Reject snapshot sources below archived symbolic links and detect the conflict before a full restore writes to the destination.
- List and resolve snapshot UUIDs for recovery even when another snapshot's metadata is damaged.
- Add an Ansible task to restore client state from Vault with a dated local backup.
- Preserve the Ansible recovery Vault when a previously saved client state file is missing.
- Reject retired Ansible `init` backup sets before writing client configuration.
- Ship `samples.exclude` with common Linux path exclusions in the client packages.
- Add `backup --comment TEXT` to record a comment of up to 40 characters on each snapshot created by the command.
- Show unquoted backup set names in `list-state` and align Unicode snapshot comments in `list` by terminal width.
- Add `8472backup server-list` to list locally registered backup servers by FQDN or IP address.
- Document the `8472backup-admin` commands and link to them from the server configuration and repository internals pages on Read the Docs.
- Rename the server version query from `8472backup version` to `8472backup server-version`. Update scripts that query the server version.
- Add `8472backup-admin test` to validate the local server configuration before restarting the service.
- Add an Ansible task to retire backup sets on selected servers and save client state to Ansible Vault.
- Build and release the Ansible collection as Debian, Fedora RPM, and Galaxy packages.
- Add the `thksystems.p8472backup` Ansible collection for client registration, backup sets, and encrypted recovery state.
- Pin SSH host keys by server and port when possible, and honor existing UUID aliases.
- Add `init --uuid` to supply the client UUID for SSH setup and repository registration.

### [1.0.0-beta.2]
- Update the Quick Start to reflect that `init --path` is available in the beta release.
- Add an optional Prometheus endpoint on port 8472 for backup, repository, maintenance, and trusted-time metrics. The endpoint is disabled by default.
- Explain Python, Cython, and performance, show how to monitor scheduled backups, and document recovery after server loss in Read the Docs.
- Document chunking, object hashing, restore fidelity, and source selection in Read the Docs.
- Explain backup consistency, backup topology, integrity checks, and repository internals in Read the Docs.
- Document incremental backups, deduplication, encryption, compression, padding, retention, cleanup, compaction, and recovery in Read the Docs.
- Explain Network Time Security and ransomware protection in a new Read the Docs Concepts section.
- Announce the shell change for existing backup accounts configured with nologin or false, and preserve other shells.
- Document binary package installation from GitHub Releases and the ThK-Systems APT repository.

### [1.0.0-beta.1]
- Support NTS verification with system trust stores that load CA certificates on demand.
- Replace the global `--show-set-config` option with the `show-set-config SET [--server SERVER]` command.
- Add `--quiet` to `backup`, `check`, `prune`, `cleanup`, and `compact` for scheduled runs that should only produce output on failure.
- Allow mounting snapshots via `/etc/fstab` using the generic `fuse` type.
- Show the cleanup command for the affected backup set and server when an interrupted run blocks a backup.
- Report successful backups, integrity checks, registration, and removal on stderr. Show the confirmed results of pruning, cleanup, and compaction.
- Show the repository status in `list-state` and `repo-info` and distinguish inactive sets from sets individually marked for deletion.
- Add a Read the Docs client reference with syntax, arguments, options, and examples for every command.
- Document client and backup-set configuration options and defaults on a dedicated Read the Docs page.
- Fix the sample client configuration by placing the memory target under `[common]`.
- Document the server's systemd unit, hardening, and TOML configuration on Read the Docs.
- Document how to recover files on a replacement client after losing the original client.

### [1.0.0-alpha.2]
- Limit `--show-set-config` to settings supplied by the backup-set and client configuration files.
- Accept paths from the default mount view in `recover`, with paths inside the source directory as a shorthand for single-directory snapshots.
- Align the columns in `list-state` output for backup sets of different name lengths.
- Name mounted snapshots by UTC commit time, show relative source paths by default, and add `mount --absolute-path` for full source paths.
- Show snapshot commit times on virtual mount directories.
- Verify the SSH host key before writing client state or creating a backup set during `init`.
- Make `init --unattended` imply `--skip-ssh` and use the prepared SSH identity and client UUID.
- Confirm the local client account before initializing a backup repository interactively.
- Register clients for push backups with `init` and use the server's `backup` SSH account with a pinned host key. Schedule repository maintenance daily at 04:00 Europe/Berlin by default.
- Prevent backups and repository maintenance from overlapping across the server. Keep scheduled maintenance due when capacity is busy.
- Show the destination server and SSH login account in the SSH authorization prompt.
- Confirm and save new remote SSH host keys during `init`. Replace `init --skip-confirmation` with `--unattended` for scripts using verified host trust.
- Ship Bash and Zsh tab completion for the Debian and Fedora client packages.
- Ask for the backup storage directory on first installation of the Debian server package and save the selected path in the server configuration.
- Add `init --path` to create a backup set for a single source path on first use.
- Back up all active sets on the selected server when `backup` is run without a set name.
- Condense the README and include installation and first-backup instructions from the website.
- Document the availability of Fedora RPM packages in the README.
- Enable weekly Dependabot version updates for GitHub Actions and documentation dependencies.
- Add Read the Docs guides for installation, the first backup, and recovery, and document snapshot protection and pruning previews.
- Add an Ownership page explaining AI assistance, human code review, and project responsibility.

### [1.0.0-alpha.1]
- Initial release
