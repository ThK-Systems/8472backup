Common
======

systemd service
---------------

The Debian and Fedora packages install ``8472backupd.service``. On a systemd
host, the package starts the service. The unit runs ``/usr/bin/8472backupd``
as user and group ``backup`` and starts it after ``network-online.target``.
The daemon synchronizes its trusted clock with NTS sources before opening
its Unix socket. The unit restarts the daemon after a failure with a delay
of ten seconds and sends its output to the journal.

The SSH service launches the restricted ``8472backup-connector`` under the same
``backup`` account. The connector passes client requests to the daemon over
the Unix socket. Keep the authorized keys and SSH settings under
``~backup/.ssh``. See :doc:`/quick-start` for client registration.

.. code-block:: console

   $ systemctl status 8472backupd.service
   $ sudo journalctl -u 8472backupd.service -b

See the `packaged unit on GitHub
<https://github.com/ThK-Systems/8472backup/blob/master/samples/systemd/8472backupd.service>`_.

Service hardening
-----------------

The sandbox settings in the unit apply to the daemon and processes it starts.

* ``NoNewPrivileges=yes`` prevents gaining privileges through program
  execution. The empty ``CapabilityBoundingSet`` removes Linux capabilities
  from the service's bounding set.
* ``ProtectSystem=full`` makes ``/usr``, the boot directories, and ``/etc``
  read-only inside the service. ``ProtectHome=yes`` hides ``/home``, ``/root``,
  and ``/run/user``. ``PrivateTmp=yes`` gives the service private temporary
  directories. ``PrivateDevices=yes`` gives it a minimal device tree.
* ``ProtectKernelTunables``, ``ProtectKernelModules``, ``ProtectKernelLogs``,
  and ``ProtectControlGroups`` restrict access to kernel settings, module
  loading, kernel logs, and control groups. ``ProtectClock=yes`` blocks writes
  to the system and hardware clocks.
* ``RestrictNamespaces``, ``RestrictRealtime``, ``RestrictSUIDSGID``, and
  ``LockPersonality`` restrict namespace operations, realtime scheduling,
  set-user-ID and set-group-ID bits, and changes to the execution domain.
  ``SystemCallArchitectures=native`` limits calls to the native architecture.
  ``SystemCallFilter=~@mount`` blocks mount-related calls and
  ``SystemCallErrorNumber=EPERM`` sets the error returned for blocked calls.
* ``RestrictAddressFamilies`` allows Unix, IPv4, IPv6, and netlink sockets.
* systemd creates ``/run/8472backup`` and ``/var/lib/8472backup-server`` with
  mode ``0700``. ``UMask=0077`` limits default file permissions to the owner.

The `systemd.exec manual
<https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html>`_
describes each directive in detail.

Optional strict drop-in
-----------------------

The packaged `10-strict.conf example
<https://github.com/ThK-Systems/8472backup/blob/master/samples/systemd/8472backupd.service.d/10-strict.conf>`_
sets ``ProtectSystem=strict``. This makes the filesystem read-only for the
service apart from writable exceptions and systemd-managed writable directories.
Place the drop-in under ``/etc/systemd/system/8472backupd.service.d/`` to enable
it. Match ``ReadWritePaths`` to the configured repository directory and the
SSH directory of the ``backup`` account. Add a custom recovery state directory
if it is outside the managed state directory. The account also needs filesystem
permissions for each writable path.

Keep the repository, socket, recovery state, and any SSH paths the daemon
needs outside the trees hidden by ``ProtectHome``. After installing or editing
the drop-in, reload systemd's unit definitions and restart the service.

.. code-block:: console

   $ sudo systemctl daemon-reload
   $ sudo systemctl restart 8472backupd.service

See :doc:`config-file` for the server paths and defaults.
