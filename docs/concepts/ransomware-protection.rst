Ransomware Protection
=====================

Why protection is built in
--------------------------

Ransomware on a client can change or encrypt files before the next backup. It
may also have access to the client's backup credentials. 8472backup enforces a
minimum protection period on the backup server so that a compromised client
cannot delete a protected recovery point through the backup service. The
default period is seven days from snapshot commit.

What the server protects
------------------------

The server keeps each committed snapshot available for recovery during its
protection period. This protection depends on the backup server and storage
remaining under the administrator's control. The server preserves all objects
needed to restore the snapshot, including chunks shared with older snapshots.
The same deadline applies to pruning, explicit snapshot removal, and deletion
of snapshots in retired backup sets or repositories.

The server stores a deadline at commit and enforces it using
:doc:`nts`. Increasing ``[protection].minimum_protection`` can extend protection
for existing snapshots. Reducing the setting leaves the stored deadlines in
effect. See :doc:`/server-config/config-file`.

Protection and retention
------------------------

Pruning requires both an expired protection period and a retention rule that
allows the snapshot to be removed. An explicit snapshot removal can remove an
expired snapshot that pruning would keep. Retiring a backup set or repository
blocks new backups there while protected snapshots remain available for
recovery. Compaction reclaims storage that retained snapshots no longer need.

Recovery after an incident
--------------------------

If the next backup commits files already encrypted by ransomware, they go into
a separate snapshot. Earlier protected snapshots remain available. Choose a
known-good snapshot from before the incident and restore it from a clean client.
See :doc:`/recovery` for the commands and :doc:`/disaster-recovery` for recovery
from a replacement client.
