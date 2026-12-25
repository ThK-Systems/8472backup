Overview
========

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

In **push mode**, the client starts the backup and connects to the server over
SSH. In **pull mode** (\*planned), the server would start the backup on the
client according to its schedule.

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
Content-defined chunking and deduplication let backups reuse identical data
within a client key domain when the backup sets use the same object ID hash
algorithm. Each retained snapshot describes a complete backup state and can
be restored directly.

Each backup set can use Zstandard (the default), LZ4, or no compression.
The client uses the compressed representation only when it is smaller.

.. _retention:

Encryption and retention
------------------------

A **key domain** defines which backup sets share encryption key material and
can deduplicate data with one another. A client can use one key domain for all
its sets or separate key domains for individual sets. The server manages the
stored backups while the data decryption keys remain on the client side.

The client encrypts file contents and filesystem metadata, including file names
and directory structure. The server keeps the management metadata it needs to
track snapshots, object references, and storage. Deduplication stays within a
client's key domain. Optional Padmé padding rounds encrypted object sizes into
size classes without changing deduplication identities. It is disabled by
default and can be enabled per backup set.

The server stores retention rules for each backup set. Those rules determine
which snapshots are kept once their minimum protection period ends.
Run ``8472backup prune --dry-run`` on the client to list the UUIDs of snapshots
that the current rules would remove. The preview leaves snapshots intact.

Automatic ransomware protection
-------------------------------

.. image:: images/ransomware-protection.png
   :align: right
   :width: 500px
   :alt: The server protects a snapshot from commit through its protection
         deadline. A compromised client cannot delete it during this period.
         After protection expires, retention rules determine what is kept.

8472backup automatically protects each committed snapshot for a minimum period
of seven days by default. The server uses its own clock to enforce the configured
deadline during pruning, direct snapshot removal, and cleanup of retired backup
sets or repositories. Protection covers the data and metadata needed to restore
the snapshot, including unchanged chunks reused from earlier backups.

If ransomware compromises a client, you have a window to recover files from
protected snapshots taken before the attack. This protection depends on the
backup server and its storage remaining under your control. Newly backed-up
files can already be compromised.

See :doc:`concepts/ransomware-protection` for how the server enforces this
protection and how it works with retention.

Indeed I never actually intended to write a backup tool myself. However, I know quite
a few people who have suffered significant damage from ransomware attacks,
including on Linux systems.

For me, ransomware protection should therefore be an integral part of a backup
solution, built into its architecture and working entirely automatically,
rather than relying on append-only mode or similar mechanisms.

That is why I decided to develop 8472 Backup.

Browsing and restoring backups
------------------------------

You can list published snapshots, inspect the files in a snapshot, or compare
two snapshots of the same backup set. You can recover an individual file or
directory, restore all source locations from a snapshot, or browse snapshots
through a read-only filesystem mount on Linux.
See :doc:`recovery` for the available commands and a mount example.

Project status
--------------

8472backup is currently in active development. Commands, configuration, and
repository formats may change during development. Treat this documentation as
a guide to the current development version and keep a separate, tested backup
for important data.

Version ``1.0.0-beta.4`` is beta software for testing only. Do not use it in
production. Testers and feedback are welcome.

.. toctree::
   :hidden:

   story-behind-8472backup
   installation
   quick-start
   recovery
   usage
   server-config
   disaster-recovery
   monitoring
   integrations/index
   concepts
   borgbackup
   quality-assurance

.. only:: not latex

   .. toctree::
      :hidden:

      license
      ownership
