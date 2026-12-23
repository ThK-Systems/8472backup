Inspired by BorgBackup
======================

BorgBackup, especially Borg 2, helped shape 8472backup. Our thanks go to Thomas
Waldmann and the Borg Collective for building Borg and sharing the design
behind it. 8472backup is an independent implementation with its own protocol
and repository format.

What we learned from Borg
-------------------------

We adopted content-defined chunking and deduplication so that unchanged data
can be reused even when it shifts within a file. Each snapshot describes a
complete backup state that can be restored directly, even though it shares
stored data with other snapshots. Borg 2 also inspired how we group stored
objects into pack files and use session keys for authenticated encryption.
See the `Borg 2 overview <https://www.borgbackup.org/releases/borg-2.0.html>`_.

How 8472backup works
--------------------

8472backup uses a dedicated backup service with a clear division of roles.
The client encrypts file contents and filesystem metadata before sending them
over SSH and keeps the keys it needs to decrypt the data. The server manages
repositories, publishes completed snapshots, and uses its own authenticated
clock to enforce a minimum protection period, seven days by default. This keeps
protected snapshots recoverable if a client is compromised, provided the backup
server and storage remain under the administrator's control. See
:doc:`concepts/ransomware-protection`.

A server can host separate repositories for several clients, and each client
can register with several servers. Backup sets have their own snapshot history
and retention rules. Key domains determine which sets can share encryption
keys and deduplicated objects. See :doc:`concepts/backup-topology`.

The server can expose :doc:`monitoring` metrics for Prometheus. The
:doc:`Ansible collection <integrations/ansible>` helps manage registrations,
backup sets, and recovery state.

Post-quantum cryptography
-------------------------

8472backup requires :ref:`hybrid post-quantum SSH <ssh-client-authentication>`
for key exchange and for both host and client authentication.
:ref:`Encrypted client-state exports <pqc-state-export>` also use hybrid
post-quantum cryptography for the offline recipient. For authenticated time,
the server prefers a post-quantum TLS profile and falls back to standard TLS 1.3
with certificate and hostname verification when needed. See :doc:`concepts/nts`.

Starting fresh from Borg 1 or Borg 2
------------------------------------

Set up a new 8472backup repository and start a fresh backup history using the
:doc:`quick-start`. Borg 1 and Borg 2 archives stay in their original
repositories. Keep those repositories and their keys so you can restore older
backups with Borg.

Feature requests and contributions
----------------------------------

BorgBackup 2 has a broader feature set. For 8472backup, we chose the features
we consider most useful for running, protecting, and restoring backups.

If you are missing a feature, feel free to open a `GitHub issue
<https://github.com/ThK-Systems/8472backup/issues>`_. Tell us what you are trying
to do and how the feature would help.

If you would like to implement it
yourself, please start a `GitHub Discussion
<https://github.com/ThK-Systems/8472backup/discussions>`_ before writing the
patch. That gives us a chance to agree on whether the feature fits the project
and how to implement it before you invest time in a pull request.
