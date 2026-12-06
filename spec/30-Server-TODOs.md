# Server TODOs

See the [project specification](10-8472backup-Spec.md) and the [client backlog](31-Client-TODOs.md).

## 1. Server configuration and integration

Package the [sample systemd unit](../samples/8472backupd.service) with journal integration and its optional [strict drop-in](../samples/8472backupd.service.d/10-strict.conf). Add deployment version stamping with the full Git commit ID. Optional server TOML configuration is implemented. See the [configuration roadmap](70-ConfigurationRoadmap.md#server-configuration).

## 2. Scheduling and resource limits

`RepositoryService.list_pull_jobs()` selects active backup sets in registered pull repositories using repository metadata under lock. A busy or invalid repository is logged and skipped for that scan.

The scheduler groups discovery results per client and starts one SSH trigger per pull client. The backup protocol returns `WAIT` when admission capacity is unavailable at `START`. Define retries for pull jobs skipped during repository discovery. See the [configuration roadmap](70-ConfigurationRoadmap.md).

## 3. Client transport

Connect the façade to the Unix socket and SSH paths. Include server-side SSH setup from the [initialization spec](10d-CommunicationConfigurationAndOperations.md#14-initialization-registration-and-identity-recovery). Implement the identity and permission checks, request framing, batched object-ID exchange, and durable commit acknowledgement in the [communication spec](10d-CommunicationConfigurationAndOperations.md#134-protocol-requirements). Make the reserved snapshot UUID mandatory in the internal `create_snapshot()` call and test retries after a lost acknowledgement.
