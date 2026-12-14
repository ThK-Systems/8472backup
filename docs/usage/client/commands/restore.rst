restore
=======

Restore all source roots from a snapshot under the current directory.

.. code-block:: text

   8472backup restore [--server SERVER] [--set NAME] [--snapshot UUID]
       [--force] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` selects a registered backup set. Specify it if the repository
  has several sets and you omit ``--snapshot``.
* ``--snapshot UUID`` selects a published snapshot. The default is the
  newest snapshot in the selected set.
* ``--force`` overwrites existing entries without prompting.
* ``-h``, ``--help`` shows command help.
