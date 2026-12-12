# 8472backup

<img src="resources/8472backup-logo-1024x273.webp" alt="8472backup" height="100">

[Project website](https://www.8472backup.org/) ·
[Read the Docs](https://8472backup.readthedocs.io/en/latest/) ·

8472backup is a self-hosted backup system for Linux. It combines client-side
encryption, deduplicated storage, and automatic ransomware protection enforced
by the backup server.

**Alpha software for testing only. Testers and feedback are welcome.**

## 🧭 Essentials

- **Backup over SSH.** The server starts scheduled pull backups by default.
  Clients can also push backups and register with multiple servers.
- **Complete snapshots.** Deduplication reuses unchanged data across snapshots
  within the same key domain. Compression is configurable per backup set.
- **Built-in ransomware protection.** The server protects committed snapshots
  for a configurable minimum period of seven days by default. This preserves
  recovery points if a client is compromised while the backup server and its
  storage remain under your control.
- **Recovery.** Restore individual files or entire source trees, or browse
  snapshots through a read-only FUSE mount.

## 🚀 Installation

Separate Debian (`.deb`) and Fedora (`.rpm`) packages provide the client and
server, with runtime dependencies handled by the package manager. Install
`8472backup-client` on the machines you want to back up and `8472backup-server`
on the backup host.

The server package creates the service account, prepares the default storage
directory, and installs and starts the systemd service. Example configuration
files are included.

After installation, configure your source paths and SSH access, then register
the client with the server.

## ⚡ Quick Start

This example uses the development version. For a released version, see
the [documentation on Read the Docs](https://8472backup.readthedocs.io/en/latest/).

Run these commands on the client after installing the backup server. Replace
`backup-server.example.net` with your server's address.

### 1. Initialize the client

```bash
8472backup init backup-server.example.net --push --path "$HOME/Documents"
```

The client creates the backup set `$HOME/.config/8472backup/Documents.toml`
with the source path, sets up SSH access, registers the backup set on the
server, and saves the client state locally.

### 2. Run the backup

```bash
8472backup backup
```

The client backs up all active backup sets on the selected server. In this
example, it encrypts and transfers the data from `Documents`. Deduplication
avoids uploading chunks already stored in the same key domain. The server
then publishes the completed snapshot.

## 🔗 Project resources

- [Project website](https://www.8472backup.org/)
- [Read the Docs](https://8472backup.readthedocs.io/en/latest/)
- [Changelog](CHANGELOG.md)
- [Contributing guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)

## 📄 License and copyright

8472backup is licensed under the [GNU Affero General Public License, version 3](LICENSE).

Copyright 2026-2027 by Thomas Kuhlmann & Partners.
