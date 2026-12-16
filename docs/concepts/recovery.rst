Recovery
========

Choose a published snapshot from the backup set that contains what you need.
Its root leads to the complete file selection from that backup. The client
reads the required encrypted objects from the server, authenticates them, and
reassembles files from their chunks. See :doc:`always-incremental`,
:doc:`encryption`, and :doc:`restore-fidelity`.

Use ``recover`` for one file or directory, ``restore`` for all source roots
in the selected snapshot, or ``mount`` to browse snapshots through a read-only
filesystem. You can list archived paths or compare snapshots before choosing
a recovery point. See the :doc:`recovery guide </recovery>` for commands and
examples.

Recovery requires a surviving snapshot and its objects, authorized access to
the repository, and the key material to decrypt its contents. If you have lost
the original client, prepare a replacement with the saved client state and SSH
access for the same registration. See :doc:`/disaster-recovery` for what to
save and how to rehearse recovery.
