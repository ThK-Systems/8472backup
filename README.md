# 8472backup

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[![Language: Python/Cython](https://img.shields.io/badge/language-Python%2FCython-green)](#)
[![Test](https://github.com/ThK-Systems/8472backup/actions/workflows/test.yml/badge.svg?branch=master)](https://github.com/ThK-Systems/8472backup/actions/workflows/test.yml)
[![Lint](https://github.com/ThK-Systems/8472backup/actions/workflows/lint.yml/badge.svg?branch=master)](https://github.com/ThK-Systems/8472backup/actions/workflows/lint.yml)
[![PQC: hybrid](https://img.shields.io/badge/PQC-hybrid-blue)](https://8472backup.readthedocs.io/en/latest/concepts/encryption.html#ssh-client-authentication)
[![coverage](https://codecov.io/gh/ThK-Systems/8472backup/branch/master/graph/badge.svg)](https://codecov.io/gh/ThK-Systems/8472backup)
[![Release](https://img.shields.io/github/v/release/ThK-Systems/8472backup?include_prereleases)](https://github.com/ThK-Systems/8472backup/releases)

<img src="resources/8472backup-logo-1024x273.webp" alt="8472backup" height="100">

[Project website](https://www.8472backup.org/) ·
[Read the Docs](https://8472backup.readthedocs.io/en/latest/) ·

8472backup is a self-hosted backup system for Linux. It combines client-side
encryption, deduplicated storage, and automatic ransomware protection enforced
by the backup server.

**Beta `1.0.0-beta.8` is for testing only. Testers and feedback are welcome.**

## 🧭 Essentials

- **Backup over SSH.** Clients start push backups and can register with
  multiple servers. (Pull mode planned).
- **Complete snapshots.** Deduplication reuses unchanged data across snapshots
  within the same key domain. Compression is configurable per backup set.
- **Built-in ransomware protection.** The server protects committed snapshots
  for a configurable minimum period of seven days by default. This preserves
  recovery points if a client is compromised while the backup server and its
  storage remain under your control.
- **Recovery.** Recover individual files by relative path, restore entire source
  trees, or browse snapshots by commit time through a read-only FUSE mount.

## 🚀 Installation

Separate Debian (`.deb`) and Fedora (`.rpm`) packages provide the client and
server, with runtime dependencies handled by the package manager. Install
`8472backup-client` on the machines you want to back up and `8472backup-server`
on the backup host.

Both packages contain native code. Choose the architecture of each host
(`amd64` or `arm64` on Debian, `x86_64` or `aarch64` on Fedora) when
downloading from
[GitHub Releases](https://github.com/ThK-Systems/8472backup/releases).
On Debian Forky you can also use the
[ThK-Systems APT repository](https://8472backup.readthedocs.io/en/latest/installation.html#thk-systems-apt-repository).
Use the same release for the client and server.

The client packages include Bash and Zsh tab completion.

On first installation, the Debian server package asks where to store backups
and creates the selected directory if needed. The default is `/srv/8472backup`.
Both server packages prepare the `_8472backup` service account and start the
systemd service. Example configuration files are included.

After installation, configure your source paths and SSH access, then register
the client with the server. See the [installation guide on Read the Docs](https://8472backup.readthedocs.io/en/latest/installation.html).

We recommend using Ansible to manage 8472backup clients.
See the [Ansible integration guide](https://8472backup.readthedocs.io/en/latest/integrations/ansible.html).

## ⚡ Quick Start

See the [Quick Start on Read the Docs](https://8472backup.readthedocs.io/en/latest/quick-start.html) for the full setup.

Run these commands on the client after installing the backup server. Replace
`backup-server.example.net` with your server's address.
Use OpenSSH 10.6 or later on both ends and [configure the backup SSH listener](https://8472backup.readthedocs.io/en/latest/server-config/ssh.html#backup-sshd).

### 1. Initialize the client

```bash
8472backup init backup-server.example.net --path "$HOME/Documents"
```

If prompted, verify the SSH host key fingerprint against the server console and
confirm it. By default, the client creates `Documents.toml` in `/etc/8472backup`
for `root` and in `$HOME/.config/8472backup` for other users. Then authorize the
client key on the server. Initialization registers the backup set and saves the
client state.

### 2. Run the backup

```bash
8472backup backup
```

The client backs up all active backup sets on the selected server. In this
example, it encrypts and transfers the data from `Documents`. Deduplication
avoids uploading chunks already stored in the same key domain. The server
then publishes the completed snapshot.

### 3. Test a restore

Install the [FUSE dependencies](https://8472backup.readthedocs.io/en/latest/recovery.html#mount-snapshots-read-only)
and mount the snapshots at an existing mount point you can use.

```bash
8472backup mount /mnt/backup
```

Copy a file from the read-only mount to an empty directory and check that it
opens. While you browse, the server holds the repository lock. By default it
releases the lock after five minutes without a server request. The mount stays
available. Unmount when finished to release the lock immediately.

```bash
umount /mnt/backup
```

From a new, empty directory, restore the newest snapshot of `Documents`.

```bash
8472backup restore --set Documents
```

See the [recovery guide](https://8472backup.readthedocs.io/en/latest/recovery.html)
for more options.

## 🔗 Project resources

- [Project website](https://www.8472backup.org/)
- [Read the Docs](https://8472backup.readthedocs.io/en/latest/)
- [Changelog](CHANGELOG.md)
- [Contributing guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)

## 📄 License and copyright

8472backup is licensed under the [GNU Affero General Public License, version 3](LICENSE).

Copyright 2026-2027 by Thomas Kuhlmann & Partners.
