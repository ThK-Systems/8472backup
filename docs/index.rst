8472backup
==========

.. image:: images/backup-topology.png
   :class: backup-topology
   :align: right
   :alt: Two clients connect to two servers over SSH. Home and Photos on Server 1 share a key domain. Other sets use separate domains.

8472backup is a client/server backup system for Linux. It is designed to keep
earlier versions of your files recoverable even if the machine being backed up
is compromised. The client encrypts backup data before sending it to the
server. The server stores the encrypted data and controls how long committed
backups are kept.

Clients and servers
-------------------

A **client** is a machine whose files you want to back up. Its stable client
ID identifies its backup history independently of its hostname or network
address. You can register a client with more than one server, for example to
keep one copy nearby and another off-site.

In **pull mode**, the server starts a backup on the client according to its
schedule. In **push mode**, the client starts the backup and connects to the
server. Both modes use SSH. The server applies the same snapshot protection
and retention rules in either mode.

Backup sets and snapshots
-------------------------

A **backup set** groups a selection of files and its backup history. For
example, you might keep home directories and application data in separate sets
because you back them up on different schedules or keep their snapshots for
different periods.

Each successful backup creates a **snapshot** of the selected files. You can
choose a snapshot by the point in time you want to recover and restore files
directly from it. Snapshots can share stored data, so unchanged content can be
reused across successive backups.

Encryption and retention
------------------------

A **key domain** defines which backup sets share encryption key material and
can deduplicate data with one another. A client can use one key domain for all
its sets or separate key domains for individual sets. The server manages the
stored backups while the data decryption keys remain on the client side.

The server enforces a minimum protection period for committed snapshots. This
is designed to preserve earlier recovery points if a source machine is
compromised. After that period, the server can remove snapshots according to
the configured retention rules.

Browsing and restoring backups
------------------------------

You can list published snapshots, inspect the files in a snapshot, or compare
two snapshots of the same backup set. You can recover an individual file or
directory, restore all source locations from a snapshot, or browse snapshots
through a read-only filesystem mount on Linux.

Project status
--------------

8472backup is currently in active development. Commands, configuration, and
repository formats may change during development. Treat this documentation as
a guide to the current development version and keep a separate, tested backup
for important data.
