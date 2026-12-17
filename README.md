# 8472backup

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[![Language](https://img.shields.io/badge/language-python-green)](#)
[![coverage](https://codecov.io/gh/ThK-Systems/8472backup/branch/master/graph/badge.svg)](https://codecov.io/gh/ThK-Systems/8472backup)

<img src="resources/8472backup-logo-1024x273.webp" alt="8472backup" height="100">

[Project website](https://www.8472backup.org/) ·
[Read the Docs](https://8472backup.readthedocs.io/en/latest/) ·

8472backup is a self-hosted backup system for Linux. It combines client-side
encryption, deduplicated storage, and automatic ransomware protection enforced
by the backup server.

**Beta `1.0.0-beta.2` is for testing only. Testers and feedback are welcome.**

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

The client packages include Bash and Zsh tab completion.

On first installation, the Debian server package asks where to store backups
and creates the selected directory if needed. The default is `/srv/8472backup`.
Both server packages prepare the service account and install and start the
systemd service. Example configuration files are included.

After installation, configure your source paths and SSH access, then register
the client with the server. See the [installation guide on Read the Docs](https://8472backup.readthedocs.io/en/latest/installation.html).

We recommend using Ansible to manage 8472backup clients.
See the [Ansible integration guide](https://8472backup.readthedocs.io/en/latest/integrations/ansible.html).

## ⚡ Quick Start

See the [Quick Start on Read the Docs](https://8472backup.readthedocs.io/en/latest/quick-start.html) for the full setup.

Run these commands on the client after installing the backup server. Replace
`backup-server.example.net` with your server's address.

### 1. Initialize the client

```bash
8472backup init backup-server.example.net --path "$HOME/Documents"
```

If prompted, verify the SSH host key fingerprint against the server console and
confirm it. On a fresh setup, the client then creates
`$HOME/.config/8472backup/Documents.toml` with the source path. Then authorize
the client key on the server. Initialization registers the backup set and saves
the client state.

### 2. Run the backup

```bash
8472backup backup
```

The client backs up all active backup sets on the selected server. In this
example, it encrypts and transfers the data from `Documents`. Deduplication
avoids uploading chunks already stored in the same key domain. The server
then publishes the completed snapshot. See the [recovery guide](https://8472backup.readthedocs.io/en/latest/recovery.html)
to browse or restore a file.

## 🔗 Project resources

- [Project website](https://www.8472backup.org/)
- [Read the Docs](https://8472backup.readthedocs.io/en/latest/)
- [Changelog](CHANGELOG.md)
- [Contributing guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)

## 📄 License and copyright

8472backup is licensed under the [GNU Affero General Public License, version 3](LICENSE).

Copyright 2026-2027 by Thomas Kuhlmann & Partners.
