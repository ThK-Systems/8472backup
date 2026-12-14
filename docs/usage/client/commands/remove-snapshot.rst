remove-snapshot
===============

Remove one published snapshot after its protection expires.

.. code-block:: text

   8472backup remove-snapshot SNAPSHOT-UUID [--server SERVER] [--help]

* ``SNAPSHOT-UUID`` is the UUID of the snapshot to remove.
  Use :doc:`list` to find it.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.
