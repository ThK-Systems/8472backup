# 8472backup

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[![Language](https://img.shields.io/badge/language-python-green)](#)
[![coverage](https://codecov.io/gh/ThK-Systems/8472backup/branch/master/graph/badge.svg)](https://codecov.io/gh/ThK-Systems/8472backup)

<p align="left">
  <img src="resources/8472backup-logo-1024x273.webp" alt="8472backup" height=100>
</p>

A planned client/server backup system with client-side encryption, deduplication, and server-enforced retention. It is inspired by BorgBackup2 with borgmatic.

## 🚧 Project status

8472backup is in the early design and development phase. No usable backup implementation is available yet.

---

## 🔐 Protecting backup history

The server enforces a minimum protection period for committed snapshots. This is intended to protect existing backup history if a source client is compromised.

Backup data is encrypted on the client. The server stores and manages the encrypted data without holding the client's data decryption keys.

---

## 📦 Snapshots and storage

Backups create complete snapshots for a client's backup set. Deduplication allows snapshots to share stored objects. Objects are grouped into packs for physical storage.

---

## 🔄 Backup modes

- **Pull** is the default. The server schedules and connects to the client.
- **Push** lets the client initiate the backup.

Both modes use SSH and the same server-side retention and protection rules.

---

## 🛠️ Technology

8472backup uses Python 3.14 or later. External runtime dependencies must be available as Debian Forky packages. The client uses `python3-blake3` for keyed BLAKE3 object IDs. The project aims to keep dependencies small.

`8472backup mount` requires Linux FUSE, `python3-pyfuse3`, and `fusermount3`. Run `8472backup mount /mnt/backup` to browse sets and their published snapshots. The command returns when the background mount is ready. With `--set daily`, the snapshot directories appear directly at the mountpoint. Add `--snapshot UUID` to open the archived tree directly. Unmount with `fusermount3 -u /mnt/backup`. Use `--foreground` to keep the mount and its diagnostics attached to the terminal, then press Ctrl+C to unmount.

---

See [the project page](https://www.thk-systems.net/8472backup/) for details.
