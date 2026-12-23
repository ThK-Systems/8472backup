Installation
============

8472backup runs on Linux and requires Python 3.14 or later. The Debian and
Fedora packages let the package manager handle runtime dependencies. Debian
Forky is the reference distribution for runtime dependencies.

GitHub release assets
---------------------

Download the Debian (``.deb``) or Fedora (``.rpm``) packages for your Linux
distribution and architecture from `GitHub Releases
<https://github.com/ThK-Systems/8472backup/releases>`_. Use the same release for
the client and server. Replace the example filenames below with the names of
the downloaded files.

On the backup host, install ``8472backup-server`` with the package manager for
your distribution.

.. code-block:: console

   $ sudo apt install ./8472backup-server.deb

.. code-block:: console

   $ sudo dnf install ./8472backup-server.rpm

On each machine you want to back up, install ``8472backup-client``.

.. code-block:: console

   $ sudo apt install ./8472backup-client.deb

.. code-block:: console

   $ sudo dnf install ./8472backup-client.rpm

ThK-Systems APT repository
--------------------------

On Debian Forky, the ThK-Systems APT repository provides the beta packages in
its ``unstable`` distribution. On each Debian host where you want to install
8472backup, run the repository installer. It configures the APT source and its
signing key, then refreshes the package index.

.. code-block:: console

   $ curl -fsSL https://debian.thk-systems.net/repo-install.sh | sudo sh -s -- unstable

On the backup host, install the server package.

.. code-block:: console

   $ sudo apt install 8472backup-server

On each machine you want to back up, install the client package.

.. code-block:: console

   $ sudo apt install 8472backup-client

Server
------

The Debian package asks where to store backups on first installation. It
creates the directory if needed and saves the selected path, including the
default ``/srv/8472backup``, in ``/etc/8472backup/server.toml``. Unattended
installation uses the default or a preseeded Debconf value. Upgrades keep
the existing configuration. The Fedora package sets up the default path
automatically.

Both packages prepare the ``backup`` service account. If an existing account
uses ``nologin`` or ``false``, the installer announces the change to
``/bin/bash`` so SSH can run the connector. Debian shows a notice during
interactive setup. Both packages report the change in the installation output.

On a systemd host the packages install and start ``8472backupd.service``.
The server needs working NTS time sources to start.

Client and server need OpenSSH 10.6 or later with hybrid key exchange and
signatures. Configure the reachable :ref:`backup-sshd` and authorize the
hybrid client key for the ``backup`` account when registering the client.

See :doc:`server-config` for service operation and configuration options.

Client
------

The client packages include tab completion for Bash and Zsh. Bash loads it
through ``bash-completion``, and Zsh loads it when ``compinit`` is enabled.

Run client commands as the account that will perform the backups. Continue
with the :doc:`quick-start` to configure the first backup set and register it
with the server.

We recommend using Ansible to manage 8472backup clients. See the
:doc:`Ansible integration guide <integrations/ansible>`.
