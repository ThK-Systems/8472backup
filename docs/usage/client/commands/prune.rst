prune
=====

Apply the server's saved retention rules to snapshots eligible for removal.

.. code-block:: text

   8472backup prune [--server SERVER] [--set NAME] [--dry-run] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits pruning to one active backup set. The default is all
  active sets in the repository.
* ``--dry-run`` lists the UUIDs that would be removed and leaves snapshots
  intact.
* ``-h``, ``--help`` shows command help.
