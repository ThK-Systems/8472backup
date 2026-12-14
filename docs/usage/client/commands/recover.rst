recover
=======

Recover one file or directory under the current directory. See :doc:`/recovery`
for examples of archive paths.

.. code-block:: text

   8472backup recover PATH [--server SERVER] [--set NAME] [--snapshot UUID]
       [--force] [--strip-components N] [--help]

* ``PATH`` is a relative or full archive path to the file or directory.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` selects a registered backup set. Specify it if the repository
  has several sets and you omit ``--snapshot``.
* ``--snapshot UUID`` selects a published snapshot. The default is the
  newest snapshot in the selected set.
* ``--force`` overwrites existing entries without prompting.
* ``--strip-components N`` removes leading components from the local
  destination path. Use a nonnegative integer. The default is ``0``.
* ``-h``, ``--help`` shows command help.
