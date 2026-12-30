Monitoring
==========

The backup server can expose Prometheus metrics over HTTP. Client job
monitoring covers events that happen before the client reaches the server,
such as a skipped timer or failed SSH connection. See
:doc:`usage/scheduling-and-monitoring` for the client-side checks.

Enable the metrics listener
---------------------------

Add the following section to ``server.toml`` and restart the backup service.
The metrics listener is disabled by default. See
:doc:`server-config/config-file` for the configuration location and defaults.

.. code-block:: toml

   [metrics]
   enabled = true
   address = "127.0.0.1"
   port = 8472

From the backup server, check that the endpoint responds.

.. code-block:: console

   $ curl --fail http://127.0.0.1:8472/metrics

Configure Prometheus to scrape ``/metrics`` on port ``8472``. For a scraper on
another host, use a protected monitoring address or proxy. The listener serves
plain HTTP and exposes client IDs and backup-set IDs to callers that reach it.
The packaged server includes the Prometheus Python client. For a source
installation, install the project's ``metrics`` extra or your distribution's
Prometheus Python client package.

Scrape configuration and Grafana dashboard
------------------------------------------

Use the :download:`sample scrape configuration <../samples/prometheus/scrape.yml>`
with Prometheus, single-node VictoriaMetrics, or vmagent. Replace the example
target with the address of each backup server and add the ``8472backup`` job
to your existing ``scrape_configs`` list. The sample scrapes every 30 seconds.

Import the :download:`Grafana dashboard <../samples/grafana/8472backup-grafana-dashboard.json>`
and select the Prometheus data source that reads the 8472backup metrics. The
**Server** menu lists servers from the ``instance`` label of the ``8472backup``
job and filters every panel.

Exported metrics
----------------

Each name in the table has the prefix ``p8472backup_``. Counters start over
when the daemon restarts. A timestamp is a Unix time in seconds. Client and
backup-set labels identify registrations by UUID.

.. list-table::
   :header-rows: 1
   :widths: 42 13 45

   * - Metric suffix
     - Type
     - Meaning
   * - ``last_snapshot_commit_timestamp_seconds``
     - Gauge
     - Latest published snapshot per active set. Zero means the set has no published snapshot.
   * - ``snapshots``
     - Gauge
     - Published snapshot count per active set and protection status (``protected`` or ``unprotected``).
   * - ``interrupted_backup_runs``
     - Gauge
     - Backup run markers requiring cleanup per active set.
   * - ``operations_total``
     - Counter
     - Completed server operations by operation and result (``success`` or ``error``).
   * - ``operation_duration_seconds``
     - Histogram
     - Server-side elapsed time by operation.
   * - ``backup_jobs_active``
     - Gauge
     - Currently admitted backup jobs.
   * - ``backup_jobs_limit``
     - Gauge
     - Configured maximum number of concurrent backup jobs.
   * - ``backup_admission_waits_total``
     - Counter
     - Backup start attempts the server asks the client to retry. These attempts do not count as completed backups.
   * - ``workspace_memory_reserved_bytes``
     - Gauge
     - Workspace memory reserved by current server operations.
   * - ``workspace_memory_budget_bytes``
     - Gauge
     - Configured budget for server workspace reservations.
   * - ``backup_received_bytes_total``
     - Counter
     - Payload bytes in fully processed upload frames, including object headers.
   * - ``backup_reused_objects_total``
     - Counter
     - Distinct announced objects already stored for the backup, counted once per run.
   * - ``repository_pack_bytes``
     - Gauge
     - Sum of finalized pack file sizes per repository.
   * - ``compaction_pending``
     - Gauge
     - One when a repository is marked for compaction analysis, otherwise zero.
   * - ``compaction_last_net_reclaimed_bytes``
     - Gauge
     - Net bytes reclaimed by the most recent compaction of a repository in this daemon run. A negative value represents growth.
   * - ``trusted_time_last_sync_timestamp_seconds``
     - Gauge
     - Time of the last successful synchronization of the trusted clock.
   * - ``trusted_time_agreeing_sources``
     - Gauge
     - Number of sources that agreed at that synchronization.

Repository metrics are refreshed in the background, with a minute between
refresh passes. The collector reads published records without taking a
repository lock or reserving an operation slot. If the records change during
collection, the last complete readings remain visible. Scrapes read that
cache and the in-memory counters. Upload counters are updated at backup
completion using sums accumulated at frame boundaries.

Alert on stale snapshots
------------------------

Compare the commit timestamp with the monitoring system's current time. For a
daily backup with a 30-hour freshness limit, an example expression is

.. code-block:: text

   time() - p8472backup_last_snapshot_commit_timestamp_seconds > 30 * 60 * 60

Use the timestamp of a published snapshot to determine freshness. A backup
can publish its snapshot and then report an error during subsequent pruning.
Alert on loss of the scrape target or an expected set's metric separately.
See :doc:`concepts/integrity-and-verification` for verifying the data in a
published snapshot.
