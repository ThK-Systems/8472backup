list
====

List published snapshots and their UUIDs.

.. code-block:: text

   8472backup list [--server SERVER] [--set NAME] [--newest WINDOW] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits the listing to one registered backup set. The default
  is all backup sets in the repository.
* ``--newest WINDOW`` limits the results to a window measured back from each
  set's newest snapshot. Use a positive integer and one unit, such as ``7d``.
  Units are ``h`` (hours), ``d`` (days), ``w`` (weeks), ``M`` (months), ``q``
  (quarters), and ``y`` (years). The default is the full available history.
* ``-h``, ``--help`` shows command help.
