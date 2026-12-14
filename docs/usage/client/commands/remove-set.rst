remove-set
==========

Retire a backup set on the server. Its protected snapshots remain subject to
their existing protection deadlines.

.. code-block:: text

   8472backup remove-set NAME [--server SERVER] [--help]

* ``NAME`` is the registered backup set to retire.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.
