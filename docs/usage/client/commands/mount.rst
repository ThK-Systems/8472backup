mount
=====

Browse published snapshots through a read-only FUSE mount. See :doc:`/recovery`
for dependencies and unmount instructions.

.. code-block:: text

   8472backup mount MOUNTPOINT [--server SERVER] [--set NAME] [--snapshot UUID]
       [--foreground] [--absolute-path] [--help]

* ``MOUNTPOINT`` is an existing directory where the snapshots will be mounted.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` shows only the named backup set. The default is all sets.
* ``--snapshot UUID`` opens a single published snapshot at the mount point.
* ``--foreground`` keeps the mount process attached to the terminal. The
  default is a detached mount.
* ``--absolute-path`` displays full archived source paths inside each snapshot.
  The default is paths relative to the common parent of the source roots.
* ``-h``, ``--help`` shows command help.
