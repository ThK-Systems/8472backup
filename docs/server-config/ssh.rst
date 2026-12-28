.. _backup-sshd:

SSH for backups
===============

OpenSSH starts the restricted ``8472backup-connector`` under the same
``_8472backup`` account as ``8472backupd``. The connector passes client
requests to the daemon over its private Unix socket. Both server packages
create the system user and group as needed. The account uses ``/bin/bash`` and
the home directory ``/var/lib/8472backup-server``.

Backup listener
---------------

Use OpenSSH 10.6 or later on both hosts. For a dedicated backup listener,
choose a separate port, such as 2222, and use that port in the client SSH
configuration. If the listeners use PID files, give each one its own path.
Restrict the backup listener to the service account by adding this line to
its configuration above any ``Match`` blocks.

.. code-block:: text

   AllowUsers _8472backup

The Debian and Fedora packages create new service accounts with ``*`` in
the shadow password field. These accounts support SSH public-key
authentication with ``UsePAM no``. Require public-key authentication and
disable password and keyboard-interactive authentication.
Keep administrative SSH access in its own listener configuration.

The packaged systemd service creates ``/etc/ssh/ssh_host_mldsa44_ed25519_key``
at startup if the default SSH configuration has no usable hybrid key and the
file is missing. It reuses existing keys and logs configuration problems in
the service journal. Reload a running SSH listener after provisioning its
key. For a manually configured listener, ``sudo ssh-keygen -A`` generates
missing default host keys. Select the key's path with ``HostKey``. Allow
``mlkem768x25519-sha256`` in ``KexAlgorithms`` and ``ssh-mldsa44-ed25519`` in
both ``HostKeyAlgorithms`` and ``PubkeyAcceptedAlgorithms``. Validate the
listener's configuration with ``sudo sshd -t -f PATH`` before starting or
reloading it.

Client authorization
--------------------

When running as ``_8472backup``, the daemon creates an empty
``~_8472backup/.ssh/authorized_keys`` with mode ``0600`` on startup if the
file is missing. The home and ``.ssh`` directories have mode ``0700``.
Authorize each client's hybrid key with ``restrict`` and the forced command
``8472backup-connector CLIENT-UUID``. See :doc:`/quick-start` for the entry
printed during registration.

When rotating a client key, authorize the replacement for the same client
UUID. For managed SSH, install the replacement on the client as
``~/.ssh/id_8472backup-client``. Verify a new server host fingerprint independently
before updating its pin. Keep the endpoint name and registration alias when
updating the entry. Check ``8472backup server-version`` over the configured
connection before relying on scheduled backups.
