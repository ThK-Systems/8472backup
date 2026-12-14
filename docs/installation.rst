Installation
============

8472backup runs on Linux and requires Python 3.14 or later. The Debian and
Fedora packages let the package manager handle runtime dependencies. Debian
Forky is the reference distribution for runtime dependencies.

Download the Debian (``.deb``) or Fedora (``.rpm``) packages for your Linux
distribution and architecture from `GitHub Releases
<https://github.com/ThK-Systems/8472backup/releases>`_. Use the same release for
the client and server.

Server
------

Install ``8472backup-server`` on the backup host. Replace the filename in the
appropriate command with the name of the downloaded file.

.. code-block:: console

   $ sudo apt install ./8472backup-server.deb

.. code-block:: console

   $ sudo dnf install ./8472backup-server.rpm

The Debian package asks where to store backups on first installation. It
creates the directory if needed and saves the selected path, including the
default ``/srv/8472backup``, in ``/etc/8472backup/server.toml``. Unattended
installation uses the default or a preseeded Debconf value. Upgrades keep
the existing configuration. The Fedora package sets up the default path
automatically.

Both packages prepare the ``backup`` service account. On a systemd host they
install and start ``8472backupd.service``. The server needs working NTS time
sources to start.

The package includes example configuration files. Keep the SSH service
reachable from the client and make sure you can authorize the client key for
the ``backup`` account when you register the client.

See :doc:`server-config` for service operation and configuration options.

Client
------

Install ``8472backup-client`` on each machine you want to back up. Replace
the filename with the name of the downloaded file.

.. code-block:: console

   $ sudo apt install ./8472backup-client.deb

.. code-block:: console

   $ sudo dnf install ./8472backup-client.rpm

The client packages include tab completion for Bash and Zsh. Bash loads it
through ``bash-completion``, and Zsh loads it when ``compinit`` is enabled.

Run client commands as the account that will perform the backups. Continue
with the :doc:`quick-start` to configure the first backup set and register it
with the server.
