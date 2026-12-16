Restore Fidelity
================

What the snapshot captures
--------------------------

The snapshot records file contents and Linux filesystem metadata. For each
selected entry it stores the numeric owner and group, permissions, timestamps,
and the extended attributes it can read, including POSIX ACLs. The client also
records supported inode flags, hardlink groups, symlink targets, and sparse hole
ranges when the source filesystem reports them. A named pipe or device node
is described by its type and, for a device, its device numbers. See
:doc:`source-selection` and :doc:`encryption`.

What the client recreates
-------------------------

During ``restore`` or ``recover``, the client writes verified file contents
and applies archived attributes where the destination filesystem and the
executing account permit them. Ownership is applied using the saved UID and
GID. On a replacement machine, those numeric IDs should map to the intended
accounts. See `chown(2) <https://man7.org/linux/man-pages/man2/chown.2.html>`__.

The client recreates symbolic links with their saved target paths. When
restoring entries together, it tries to link members of the same archived
hardlink group to one inode. For sparse files it skips writing recorded hole
ranges while preserving the logical size and contents. See
`lseek(2) <https://man7.org/linux/man-pages/man2/lseek.2.html>`__.

The client applies the saved access and modification times. The archive keeps
the original change time and, where available, birth time. The destination
filesystem assigns those times for the restored inode. When a restore merges
into an existing directory, that directory retains its existing ownership,
permissions, extended attributes, and inode flags. Use an empty destination
when checking how archived directory attributes are recreated.

How to read restore warnings
----------------------------

If the client cannot apply a filesystem attribute, it reports the path, the
attribute, and the reason. It continues with other entries where possible and
returns a nonzero exit status for the incomplete restore. Archive integrity
and file data errors stop the operation. For commands and recovery rehearsals,
see :doc:`/recovery` and :doc:`integrity-and-verification`.
