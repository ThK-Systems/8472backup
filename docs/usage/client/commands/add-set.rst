add-set
=======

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
