check
=====

Check repository integrity, snapshot metadata, and the presence of referenced
file data.

.. code-block:: text

   8472backup check [--server SERVER] [--repository-only | --verify-data]
       [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--repository-only`` runs only the server-side repository check.
* ``--verify-data`` also reads and authenticates all referenced file chunks.
* ``-h``, ``--help`` shows command help.
