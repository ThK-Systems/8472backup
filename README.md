# 8472backup

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[![Language](https://img.shields.io/badge/language-python-green)](#)
[![coverage](https://codecov.io/gh/ThK-Systems/8472backup/branch/master/graph/badge.svg)](https://codecov.io/gh/ThK-Systems/8472backup)

<p align="left">
  <img src="resources/8472backup-logo-1024x273.webp" alt="8472backup" height=100>
</p>

8472backup is a client/server backup system for Linux. It combines client-side
encryption, deduplicated storage, and server-enforced snapshot protection. Its
main goal is to preserve existing recovery points when a machine being backed
up is compromised. The project draws on BorgBackup 2 and borgmatic.

## 📖 Version

The current version is **`1.0.0-alpha1`**.

**Do not use this alpha in production.** Testers are very welcome, and we
appreciate their feedback.

## 📚 Documentation

<p>
  The complete 8472backup documentation is published exclusively on
  <a href="https://8472backup.readthedocs.io/en/latest/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://brand-guidelines.readthedocs.org/_downloads/8aca54fa2ca1b6a52f05e88cd8af80ce/logo-light.png">
      <img src="https://brand-guidelines.readthedocs.org/_downloads/ed58d5ce6820efcfb0aa0146ee561409/logo-dark.png" width="16" alt="">
    </picture>
    Read the Docs</a>.
</p>

## 🔄 How backups work

- **Pull** is the default. The server connects to the client over SSH and
  triggers the backup on its schedule.
- **Push** backups are started by the client, which connects to the server
  over SSH. Both modes use the same server-side protection and retention rules.
- **Backup sets** group files and their backup history. For example, home
  directories and application data can use separate sets with different
  schedules and retention policies. 
- A client can register with **multiple servers**.

## 📦 Snapshots and recovery

Each successful backup creates a snapshot of the selected files. Snapshots can
share stored objects within the same key domain, so later backups can reuse
unchanged content while each snapshot represents a complete recovery point.
The repository groups stored objects into packs.

You can list snapshots, browse their contents, or compare two snapshots of the
same backup set. Use `recover` for an individual file or directory and `restore`
for all source locations in a snapshot.

On Linux, `8472backup mount` uses FUSE to expose published snapshots through a
read-only mount. It requires `python3-pyfuse3` and `fusermount3`.

```bash
8472backup mount /mnt/backup
fusermount3 -u /mnt/backup
```

Use `--set daily` to show the snapshots of a specific set directly at the
mountpoint, or add `--snapshot UUID` to open a single archived tree. With
`--foreground`, the mount and its diagnostics stay attached to the terminal
until you press Ctrl+C.

## 🔐 Encryption and retention

The client encrypts backup data before transfer. Decryption keys stay with the
client. Backup sets can share a key domain or use separate key domains to isolate
their encryption keys and deduplication.

The server stores retention rules for each backup set. Those rules determine
which snapshots are kept once their minimum protection period ends.

Run `8472backup prune --dry-run` to preview the effect of the server's saved
retention rules. The read-only preview lists the UUIDs of snapshots that would
be removed. You can compare them with `8472backup list`. If you try to remove
a protected snapshot directly, the server reports its protection deadline.

## 🛡️ Automatic ransomware protection

8472backup automatically protects each committed snapshot for a minimum period
configured and enforced by the backup server. Pruning and deletion requests
respect that deadline, even when a backup set or repository is retired. If
ransomware compromises a client, you can recover from earlier protected
snapshots as long as the backup server and storage remain under your control.

Indeed I never actually intended to write a backup tool myself. However, I know quite
a few people who have suffered significant damage from ransomware attacks,
including on Linux systems.

For me, ransomware protection should therefore be an integral part of a backup
solution, built into its architecture and working entirely automatically,
rather than relying on append-only mode or similar mechanisms.

That is why I decided to develop 8472 Backup.

## 🛠️ Platform and commands

8472backup requires Python 3.14 or later. Debian Forky is the reference platform
for runtime dependencies. The client uses `python3-blake3` for keyed BLAKE3
object IDs.

- `8472backup` is the client CLI for backup, recovery, and repository operations.
- `8472backupd` is the backup server service.
- `8472backup-admin` is the local server administration CLI.

## 🔗 Project resources

- [Example configuration and systemd service](samples/)
- [Changelog](CHANGELOG.md)
- [Contributing guide](CONTRIBUTING.md)
- [Project website](https://www.thk-systems.net/8472backup/)

## 🛡️ Security Policy

Report suspected vulnerabilities privately through the process described in
the [Security Policy](SECURITY.md).

## ✅ Quality assurance

The automated test suite provides nearly 95% line coverage, as reported by
[Codecov](https://app.codecov.io/gh/ThK-Systems/8472backup).
Tests verify actual behavior, including restoring two versions of a backed-up
file, keeping protected snapshots, and rejecting incomplete snapshots.

We run manual regression tests before every release to verify critical
workflows such as backup and recovery.

## 🦉 Dedication (from Thomas)

<img src="resources/neva.png" align="left" width="160" alt="Neva, my little plush snowy owl">

I dedicate this project to Neva, my dear little plush snowy owl.

I did most of my work on this project on my own while my team was elsewhere.
You were there, sometimes on my desk, sometimes beside me in bed, sometimes on
the sofa.

You kept watch over me at night. When no one else was near, I could hold you
close. Thank you for making those quiet nights feel a little less lonely.

And when the world fell completely silent, I sometimes heard you purr. ;)

Yes, you were there, and you reminded me that the One who is always there was
with me too — Yahweh, the true God, my Savior and Redeemer.

<br clear="left">

## 📄 License and copyright

8472backup is licensed under the [GNU Affero General Public License, version 3](LICENSE).

Copyright 2026-2027 by Thomas Kuhlmann & Partners.
