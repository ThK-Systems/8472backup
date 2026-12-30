Command Line Arguments
======================

Run the client with a command or one of the standalone options below.
Square brackets mark optional arguments. A vertical bar separates alternatives.

.. code-block:: text

   8472backup COMMAND [ARGUMENTS] [OPTIONS]
   8472backup -h | --help
   8472backup --version

* ``-h``, ``--help`` shows the available commands. Run
  ``8472backup COMMAND --help`` for the syntax of one command.
* ``--version`` prints the local client version. Use :ref:`server-version <client-command-server-version>`
  to query the server version.

Commands that connect to a registered server use ``--server`` to select it by
saved name or IP address. Omit the option when exactly one server is
registered. Use :ref:`server-list <client-command-server-list>` to see the
saved addresses. ``init`` takes the server address as a positional argument.
If local client state is missing, run ``8472backup init`` for a new repository
or :doc:`restore the existing client state </disaster-recovery>`.

For scheduled runs, use ``--quiet`` after ``backup``, ``check``, ``prune``,
``cleanup``, or ``compact``. A successful run leaves stdout and stderr empty.
Errors and any SSH or backup hook output from a failed run go to stderr. Exit
codes stay the same.

Use your own server address, backup-set names, and snapshot UUIDs in the
examples below. To find snapshot UUIDs, use :ref:`list <client-command-list>`.

.. _client-command-server-list:

server-list
^^^^^^^^^^^

List the locally registered backup servers, including repositories marked
for deletion. Each row shows the saved FQDN or IP address.

.. code-block:: text

   8472backup server-list [--help]

* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup server-list
   SERVER  FQDN OR IP
   1       192.0.2.42
   2       backup.example.net

.. _client-command-server-version:

server-version
^^^^^^^^^^^^^^

Print the version of the selected backup server over SSH.

.. code-block:: text

   8472backup server-version [--server SERVER] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup server-version
   $ 8472backup server-version --server backup.example.net

show-set-config
^^^^^^^^^^^^^^^

Print the merged settings from the local ``client.toml`` and ``SET.toml`` as
TOML. The preview includes only explicitly configured values. See
:doc:`config-files` for supported settings and defaults.

.. code-block:: text

   8472backup show-set-config SET [--server SERVER] [--help]

* ``SET`` is the backup-set configuration filename without ``.toml``.
* ``--server SERVER`` applies local overrides for the given server name or IP
  address. Omit it to preview the configuration without server overrides.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup show-set-config Documents
   $ 8472backup show-set-config Documents --server backup.example.net

init
^^^^

Initialize a repository on the server and register the client for push backups.
See :doc:`/quick-start` for the setup steps.

.. code-block:: text

   8472backup init SERVER [[--sets NAMES]... | --path PATH]
       [--hash {sha256,blake3}] [--passphrase PASSPHRASE]
       [--argon2id MEMORYM,PASSES,LANES] [--uuid UUID]
       [--skip-ssh] [--unattended] [--help]

* ``SERVER`` is the backup server's hostname or IP address.
* ``--sets NAMES`` selects existing backup sets by name. Separate names with
  commas or repeat the option. By default, all valid configured sets are used.
* ``--path PATH`` creates and registers a set for an existing source path.
  Use this option or ``--sets``.
* ``--hash {sha256,blake3}`` chooses the object ID hash for the new sets.
  The default is ``blake3``.
* ``--passphrase PASSPHRASE`` supplies the passphrase for the shared backup
  key domain. The client generates a passphrase by default.
* ``--argon2id MEMORYM,PASSES,LANES`` sets the Argon2id costs for the new
  registration. For example, ``--argon2id 256M,3,4`` uses 256 MiB of
  memory, three passes and four lanes. The default and minimum in each
  field are ``128M,3,4``. If any field is below the minimum, the client logs
  a warning and ignores the entire option. A fresh registration then uses
  the defaults. A retry reuses its saved costs. Budget the selected memory
  for each simultaneous key unlock on the backup or recovery client.
* ``--uuid UUID`` supplies the client UUID for SSH setup and registration.
* ``--skip-ssh`` uses an already authorized SSH identity. Pass the UUID from
  the server's forced connector command with ``--uuid``. If you omit
  ``--uuid``, the client reads ``P8472BACKUP_CLIENT_ID``.
* ``--unattended`` skips interactive prompts and implies ``--skip-ssh``.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup init backup.example.net --path "$HOME/Documents"
   $ 8472backup init backup.example.net --sets Documents,Photos
   $ 8472backup init backup.example.net --sets Documents --argon2id 256M,3,4

.. _client-init-ssh:

SSH setup and automation
""""""""""""""""""""""""

For managed SSH, ``init`` pins the confirmed host key in
``~/.ssh/known_hosts`` under the server name on port 22 or
``[hostname]:port`` on other ports. If the SSH destination differs from the
saved server name, the client uses a registration-specific UUID alias to
retain the original destination. An existing UUID alias takes precedence
over the server and port entry.

For scripted initialization, provision the client SSH identity and host trust
before running ``init --unattended``. Authorize the client key in the server's
``_8472backup`` account with the restricted connector command. Pass the UUID from
that command with ``--uuid``. Use ``--skip-ssh`` for interactive registration
with the same prepared SSH settings.

See :doc:`../integrations/ansible` for the collection and a playbook that
prepares SSH access for multiple backup servers.

add-set
^^^^^^^

Register an existing backup-set configuration on the selected server.

.. code-block:: text

   8472backup add-set NAME [--server SERVER] [--hash {sha256,blake3}]
       [--key-domain UUID | --new-key-domain] [--help]

* ``NAME`` is the backup-set configuration filename without ``.toml``.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--hash {sha256,blake3}`` chooses the object ID hash. The default for a
  new set is ``blake3``.
* ``--key-domain UUID`` selects an existing key domain. The repository's
  default key domain is used if neither key-domain option is given.
* ``--new-key-domain`` creates a separate key domain for this set.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup add-set Photos
   $ 8472backup add-set Photos --new-key-domain

list-state
^^^^^^^^^^

Show the client, backup set, and key domain IDs recorded in local state,
along with the repository and backup-set statuses. A set individually marked
for deletion shows ``marked for deletion``. Other sets show ``inactive`` once
the repository is marked for deletion.

.. code-block:: text

   8472backup list-state [--server SERVER] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup list-state --server backup.example.net

repo-info
^^^^^^^^^

Show the repository status, details, and pack storage usage reported by the server.

.. code-block:: text

   8472backup repo-info [--server SERVER] [--set NAME] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` shows information for one registered backup set. The default
  is the repository summary.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup repo-info
   $ 8472backup repo-info --set Documents

remove-set
^^^^^^^^^^

Retire a backup set on the server. Its protected snapshots remain subject to
their existing protection deadlines. The client uses the locally saved set
UUID when available. You can repeat the command after a lost reply, even after
server maintenance finishes removing that set.

.. code-block:: text

   8472backup remove-set NAME [--server SERVER] [--help]

* ``NAME`` is the registered backup set to retire.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup remove-set Photos --server backup.example.net

remove-repo
^^^^^^^^^^^

Retire the client's repository on the selected server. Its protected
snapshots remain subject to their existing protection deadlines.

.. code-block:: text

   8472backup remove-repo [--server SERVER] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup remove-repo --server backup.example.net

remove-snapshot
^^^^^^^^^^^^^^^

Remove one published snapshot after its protection expires.

.. code-block:: text

   8472backup remove-snapshot SNAPSHOT-UUID [--server SERVER] [--help]

* ``SNAPSHOT-UUID`` is the UUID of the snapshot to remove.
  Use :ref:`list <client-command-list>` to find it.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup remove-snapshot 2a99d589-b4d3-4f5c-b1aa-c02c907e6484 \
       --server backup.example.net

backup
^^^^^^

Run a push backup on the selected server. The client reports the committed
snapshot UUID for each successful set on stderr. If a mount holds the
repository lock during key retrieval or backup startup, the server allows
up to :ref:`the mount idle timeout <server-mount-settings>` plus 30 seconds
for the mount to release the lock. At that limit the backup fails. For other busy replies
before the upload starts, the client retries after the ``retry_timeout``
delay in the :doc:`client configuration <config-files>`. When an interrupted run
blocks a backup, the error shows the cleanup command for that set and server.

If pruning after commit fails or is deferred because server memory is busy,
the client confirms the snapshot and reports a warning. A pruning issue alone
leaves the backup exit status at 0. To retry pruning with the saved retention
rule, use ``8472backup prune --set NAME`` on the same server. ``--quiet`` also
suppresses this warning. The server logs the reason with the snapshot UUID.

.. code-block:: text

   8472backup backup [NAME] [--server SERVER] [--comment TEXT] [--files-cache=disabled] [--quiet] [--help]

* ``NAME`` selects a configured backup set. On an initialized client, the
  command registers a new named set on the selected server before backing it
  up. It uses BLAKE3 and the repository's default key domain. To choose another
  hash or key domain, use ``add-set`` first. Omit ``NAME`` to back up all
  active registered sets.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--comment TEXT`` stores a comment of up to 40 characters in each snapshot
  created by the command. The backup server can read the comment and displays
  it in ``list``.
* ``--files-cache=disabled`` reads and chunks all selected file contents. The
  server requests only missing objects.
* ``--quiet`` suppresses output on success.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup backup
   $ 8472backup backup Documents --server backup.example.net
   $ 8472backup backup Documents --files-cache=disabled
   $ 8472backup backup --comment "Before upgrade"
   $ 8472backup backup --quiet

.. _client-command-backup-all:

backup-all
^^^^^^^^^^

Run a push backup on each server registered to the current user, in order by
saved name or IP address. Each server gets its active backup sets with its
effective configuration. Repositories marked for deletion are skipped.

If a backup fails, the client reports it and still tries the other servers.
The command exits with status 1 if any backup fails or if there are no active
repository registrations.

.. code-block:: text

   8472backup backup-all [--comment TEXT] [--files-cache=disabled] [--quiet] [--help]

* ``--comment TEXT`` stores a comment of up to 40 characters in each snapshot
  created by the run.
* ``--files-cache=disabled`` reads and chunks all selected file contents for
  every active set in the run. The servers request only missing objects.
* ``--quiet`` suppresses routine output across the run.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup backup-all --quiet

.. _client-command-list:

list
^^^^

List published snapshots and their UUIDs. ``AGE`` shows the time since commit
according to the server's UTC clock, using up to two units such as ``12m``,
``7d 4h``, or ``2y 4mo``. Months and years follow the UTC calendar.
Entries whose metadata cannot be read show ``metadata unavailable`` in the
commit-time column, ``—`` in the age column, and ``unknown`` in the protection
column. These entries also appear with ``--newest`` because their commit time
is unavailable.

.. code-block:: text

   8472backup list [--server SERVER] [--set NAME] [--newest WINDOW] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits the listing to one registered backup set. The default
  is all backup sets in the repository.
* ``--newest WINDOW`` limits the results to a window measured back from each
  set's newest snapshot. Use a positive integer and one unit, such as ``7d``.
  Units are ``h`` (hours), ``d`` (days), ``w`` (weeks), ``M`` (months), ``q``
  (quarters), and ``y`` (years). The default is the full available history.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup list
   $ 8472backup list --set Documents --newest 7d

Example output at 12:00 UTC on 27 December 2026.

.. code-block:: text

   # Repository  backup.example.net:8472backup/b3e4479f-223e-42e5-b2cc-0fc0c624f240

   ## Backup set  Documents (c1748414-3c92-49b0-b928-d7370380cce2)
   SNAPSHOT ID                           COMMITTED AT (UTC)         AGE         PROTECTED
   2a99d589-b4d3-4f5c-b1aa-c02c907e6484  2026-12-27 11:48:00 (Sun)  12m         true
   d178df42-a989-47a0-b190-c230ab9c5e08  2024-08-27 12:00:00 (Tue)  2y 4mo      false

list-paths
^^^^^^^^^^

List the archived paths in a published snapshot.

.. code-block:: text

   8472backup list-paths SNAPSHOT-UUID [--server SERVER] [--set NAME] [--help]

* ``SNAPSHOT-UUID`` identifies the snapshot. Use :ref:`list <client-command-list>` to find it.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` restricts the snapshot lookup to one registered backup set.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup list-paths 2a99d589-b4d3-4f5c-b1aa-c02c907e6484 --set Documents

snapshot-info
^^^^^^^^^^^^^

Show the sizes of a published snapshot. ``Logical size`` is the sum of the
archived regular-file sizes, including sparse holes and counting each hardlink
path. ``Exclusive stored size`` sums the stored object records referenced by
this snapshot alone. The server checks other published snapshots in the same
key domain, including those in other backup sets. This value excludes shared
objects and pack-level overhead. Deleting the snapshot makes its exclusive
objects eligible for reclamation when the affected packs are compacted.

.. code-block:: text

   8472backup snapshot-info SNAPSHOT-UUID [--server SERVER] [--help]

* ``SNAPSHOT-UUID`` identifies the snapshot. Use :ref:`list <client-command-list>` to find it.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

snapshot-diff
^^^^^^^^^^^^^

Compare two published snapshots of the same backup set.

.. code-block:: text

   8472backup snapshot-diff OLD-SNAPSHOT-UUID NEW-SNAPSHOT-UUID
       [--server SERVER] [--help]

* ``OLD-SNAPSHOT-UUID`` identifies the comparison's starting snapshot.
* ``NEW-SNAPSHOT-UUID`` identifies the snapshot to compare it with.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup snapshot-diff 2a99d589-b4d3-4f5c-b1aa-c02c907e6484 \
       aa9fdc44-084e-4d5f-aa27-5d06fbee6fbc

prune
^^^^^

Apply the server's saved retention rules to snapshots eligible for removal.
The client reports the number of removals on stderr when the server supplies
maintenance results.

.. code-block:: text

   8472backup prune [--server SERVER] [--set NAME] [--dry-run | --quiet] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits pruning to one active backup set. The default is all
  active sets in the repository.
* ``--dry-run`` writes candidate UUIDs to stdout and the candidate count to
  stderr. It leaves snapshots intact.
* ``--quiet`` suppresses output on success and is mutually exclusive with
  ``--dry-run``.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup prune --set Documents --dry-run

cleanup
^^^^^^^

Clean up interrupted backup runs on the server. The client reports the number
of cleared runs on stderr when the server supplies maintenance results.

.. code-block:: text

   8472backup cleanup [--server SERVER] [--set NAME] [--quiet] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits cleanup to one active backup set. The default is all
  active sets in the repository.
* ``--quiet`` suppresses output on success.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup cleanup --set Documents

compact
^^^^^^^

Reclaim unused pack space in the repository on the selected server. The client
reports the net change in pack size on stderr.

.. code-block:: text

   8472backup compact [--server SERVER] [--quiet] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--quiet`` suppresses output on success.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup compact --server backup.example.net

check
^^^^^

Check repository integrity, snapshot metadata, and the presence of referenced
file data. On success, the client reports what it checked on stderr.

.. code-block:: text

   8472backup check [--server SERVER] [--repository-only | --verify-data]
       [--quiet] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--repository-only`` runs only the server-side repository check.
* ``--verify-data`` also reads and authenticates the file chunks referenced by
  the snapshots being checked.
* ``--quiet`` suppresses output on success.
* ``-h``, ``--help`` shows command help.

Use :ref:`check.last_snapshots <client-check-settings>` in ``client.toml`` to
limit the client-side check to the newest snapshots per backup set.

.. code-block:: console

   $ 8472backup check
   $ 8472backup check --verify-data

recover
^^^^^^^

Recover one file or directory under the current directory. See :doc:`/recovery`
for examples of archive paths.

.. code-block:: text

   8472backup recover PATH [--server SERVER] [--set NAME] [--snapshot UUID]
       [--force] [--strip-components N] [--help]

* ``PATH`` is a relative or full archive path to the file or directory.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` selects a registered backup set. Specify it if the repository
  has several sets and you omit ``--snapshot``.
* ``--snapshot UUID`` selects a published snapshot. The default is the
  newest snapshot in the selected set.
* ``--force`` overwrites existing entries without prompting.
* ``--strip-components N`` removes leading components from the local
  destination path. Use a nonnegative integer. The default is ``0``.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup recover Documents/report.pdf --set Documents
   $ 8472backup recover /home/alex/Documents/report.pdf --set Documents \
       --strip-components 2

restore
^^^^^^^

Restore all source roots from a snapshot under the current directory.

.. code-block:: text

   8472backup restore [--server SERVER] [--set NAME] [--snapshot UUID]
       [--force] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` selects a registered backup set. Specify it if the repository
  has several sets and you omit ``--snapshot``.
* ``--snapshot UUID`` selects a published snapshot. The default is the
  newest snapshot in the selected set.
* ``--force`` overwrites existing entries without prompting.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup restore --set Documents --snapshot aa9fdc44-084e-4d5f-aa27-5d06fbee6fbc

mount
^^^^^

Browse published snapshots through a read-only FUSE mount. See :doc:`/recovery`
for dependencies, unmount instructions, and an ``/etc/fstab`` example.

.. code-block:: text

   8472backup mount MOUNTPOINT [--server SERVER] [--set NAME] [--snapshot UUID]
       [--foreground] [--absolute-path] [-o OPTIONS] [--help]

* ``MOUNTPOINT`` is an existing directory where the snapshots will be mounted.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` shows only the named backup set. The default is all sets.
* ``--snapshot UUID`` opens a single published snapshot at the mount point.
* ``--foreground`` keeps the mount process attached to the terminal. The
  default is a detached mount.
* ``--absolute-path`` displays full archived source paths inside each snapshot.
  The default is paths relative to the common parent of the source roots.
* ``-o OPTIONS`` accepts the comma-separated options passed by ``mount.fuse``.
  The mount always applies ``ro,nodev,nosuid,noexec`` and rejects other options.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup mount /mnt/backup --set Documents
   $ 8472backup mount /mnt/backup --set Documents --absolute-path

keygen-recovery
^^^^^^^^^^^^^^^

Create a hybrid post-quantum recovery key pair using ML-KEM-768 and X25519
(X-Wing). Use offline keys with ``export-state`` and ``import-state`` as an
alternative to Ansible Vault for saving and restoring client state. See
:ref:`other ways to save your state <pqc-state-export>`.

Run this command on a trusted offline machine. Keep the private key in
encrypted offline storage. Copy the public key to the backup client and record
the printed SHA-256 fingerprint separately. You can run the command again with
the same private key and a new public-key path to re-create the public key.

.. code-block:: text

   8472backup keygen-recovery PRIVATE-KEY PUBLIC-KEY [--help]

* ``PRIVATE-KEY`` is the path for the private key, or to an existing one.
* ``PUBLIC-KEY`` is the output path for the public key. Use a new path.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup keygen-recovery recovery.key recovery.pub

export-state
^^^^^^^^^^^^

Encrypt the local client state for one server. This saves the registration,
including the client ID, backup-set assignments, and original passphrase. The
export uses the public recovery key, so the private key can stay offline.

.. code-block:: text

   8472backup export-state [--server SERVER] --recipient PUBLIC-KEY
       --fingerprint SHA256 EXPORT [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
  Omit it if there is exactly one local registration.
* ``--recipient PUBLIC-KEY`` selects the public key created by ``keygen-recovery``.
* ``--fingerprint SHA256`` supplies the fingerprint recorded on the offline
  machine. The command checks it against the public key before writing the export.
* ``EXPORT`` is the path for the new encrypted export file.
* ``-h``, ``--help`` shows command help.

Replace ``VERIFIED_SHA256`` with the fingerprint you recorded.

.. code-block:: console

   $ 8472backup export-state --server backup.example.net \
       --recipient recovery.pub --fingerprint VERIFIED_SHA256 backup.example.net.state

import-state
^^^^^^^^^^^^

Use the matching private recovery key to decrypt a saved export into a new
state TOML. On a replacement client, first
:ref:`prepare the state directory <manual-replacement-client>` and use the
original state filename to recover the existing registration.

.. code-block:: text

   8472backup import-state --private-key PRIVATE-KEY EXPORT STATE-TOML [--help]

* ``--private-key PRIVATE-KEY`` selects the private key created by ``keygen-recovery``.
* ``EXPORT`` is the encrypted file created by ``export-state``.
* ``STATE-TOML`` is the output path for the recovered state. Use a new path.
* ``-h``, ``--help`` shows command help.

.. code-block:: console

   $ 8472backup import-state --private-key /mnt/offline/recovery.key \
       backup.example.net.state ~/.local/state/8472backup/backup.example.net.toml

For backups run as ``root``, use ``/var/lib/8472backup/state/`` as the destination directory.
