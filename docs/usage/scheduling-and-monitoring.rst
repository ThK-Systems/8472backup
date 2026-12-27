Scheduling and Monitoring
=========================

Schedule a push backup on the client and monitor both the exit status of the
job and the age of the latest published snapshot. A failed job and a job that
never started show up in different checks.

Schedule a backup
-----------------

This example backs up the ``Documents`` set to ``backup.example.net`` every
day at 02:15 local time. Replace ``alex`` with the client account that can
read the source files and already has the registration, client configuration,
and unattended SSH access. If that account uses a custom configuration
directory, set ``P8472BACKUP_CONFIG_DIR`` in both job services. Save the unit
files under ``/etc/systemd/system``.

Save ``8472backup-documents.service``.

.. code-block:: ini

   [Unit]
   Description=Back up Documents with 8472backup
   Wants=network-online.target
   After=network-online.target
   OnFailure=8472backup-alert@%n.service

   [Service]
   Type=oneshot
   User=alex
   ExecStart=/usr/bin/8472backup backup Documents --server backup.example.net --quiet

Save ``8472backup-documents.timer``.

.. code-block:: ini

   [Unit]
   Description=Daily Documents backup

   [Timer]
   OnCalendar=*-*-* 02:15:00
   Persistent=true

   [Install]
   WantedBy=timers.target

``Persistent=true`` lets systemd catch up after the timer was inactive at its
scheduled time. See the `systemd.timer manual
<https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html>`__.

Report failed jobs
------------------

Save ``8472backup-alert@.service``. This example writes an error to the journal
with the failed unit name. Route events tagged ``8472backup-alert`` to your
monitoring system for notifications.

.. code-block:: ini

   [Unit]
   Description=Report failure of %i

   [Service]
   Type=oneshot
   ExecStart=/usr/bin/logger -p daemon.err -t 8472backup-alert "Unit %i failed. Inspect its journal."

Both jobs use ``OnFailure=`` to invoke this handler on failure. Use the job's
own journal for the underlying error. See the `systemd.unit manual
<https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html>`__.

Check snapshot freshness independently
--------------------------------------

For each expected set and server, compare the latest published snapshot's
``COMMITTED AT (UTC)`` timestamp with the monitor's current UTC time. Run the
check on a host with a synchronized clock. The example uses ``--newest 1h``
to narrow the listing around the latest snapshot, then calculates its age
against the current time.

Save this example as ``/usr/local/libexec/8472backup-documents-freshness.py``.
It reads the current text output of ``list`` and allows 30 hours between
published snapshots for the daily job above. A failed listing, an empty
history, or a stale snapshot makes the service fail. Adjust the deadline to
your backup schedule and recovery requirements.

.. code-block:: python

   import re
   import subprocess
   from datetime import UTC, datetime, timedelta


   server = "backup.example.net"
   backup_set = "Documents"
   max_age = timedelta(hours=30)
   command = [
       "/usr/bin/8472backup", "list", "--server", server, "--set", backup_set, "--newest", "1h"
   ]
   snapshot_row = re.compile(
       r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}  "
       r"(?:.*  )?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"
       r" \([A-Z][a-z]{2}\)  .+  (?:true|false)$",
       re.MULTILINE,
   )

   try:
       listing = subprocess.run(command, capture_output=True, text=True, check=True, timeout=60)
   except subprocess.CalledProcessError as error:
       raise SystemExit(error.stderr.strip() or str(error)) from error
   except (OSError, subprocess.TimeoutExpired) as error:
       raise SystemExit(str(error)) from error

   commits = [
       datetime.fromisoformat(value).replace(tzinfo=UTC)
       for value in snapshot_row.findall(listing.stdout)
   ]
   if not commits:
       raise SystemExit(f"No published snapshot timestamp found for {backup_set} on {server}")
   latest = max(commits)
   if datetime.now(UTC) - latest > max_age:
       raise SystemExit(f"Latest snapshot for {backup_set} on {server} is stale: {latest.isoformat()}")
   print(f"Latest snapshot for {backup_set} on {server}: {latest.isoformat()}")

Save ``8472backup-documents-freshness.service``.

.. code-block:: ini

   [Unit]
   Description=Check for a recent Documents snapshot
   Wants=network-online.target
   After=network-online.target
   OnFailure=8472backup-alert@%n.service

   [Service]
   Type=oneshot
   User=alex
   ExecStart=/usr/bin/python3 /usr/local/libexec/8472backup-documents-freshness.py

Save ``8472backup-documents-freshness.timer``.

.. code-block:: ini

   [Unit]
   Description=Hourly Documents snapshot freshness check

   [Timer]
   OnCalendar=hourly

   [Install]
   WantedBy=timers.target

Start the services once to verify the account and registration before enabling
the timers.

.. code-block:: console

   $ sudo systemctl daemon-reload
   $ sudo systemctl start 8472backup-documents.service
   $ sudo systemctl start 8472backup-documents-freshness.service
   $ sudo systemctl enable --now 8472backup-documents.timer 8472backup-documents-freshness.timer
   $ journalctl -u 8472backup-documents.service -u 8472backup-documents-freshness.service

Have external monitoring also track whether the freshness check continues to
report, so it can alert if the client goes offline. See :doc:`index` for the
backup and listing commands and :doc:`/concepts/integrity-and-verification`
for checks that verify the data in a published snapshot.

See :doc:`/monitoring` for the backup server's Prometheus metrics.
