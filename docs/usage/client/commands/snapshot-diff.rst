snapshot-diff
=============

Compare two published snapshots of the same backup set.

.. code-block:: text

   8472backup snapshot-diff OLD-SNAPSHOT-UUID NEW-SNAPSHOT-UUID
       [--server SERVER] [--help]

* ``OLD-SNAPSHOT-UUID`` identifies the comparison's starting snapshot.
* ``NEW-SNAPSHOT-UUID`` identifies the snapshot to compare it with.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.
