cleanup
=======

Clean up interrupted backup runs on the server.

.. code-block:: text

   8472backup cleanup [--server SERVER] [--set NAME] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits cleanup to one active backup set. The default is all
  active sets in the repository.
* ``-h``, ``--help`` shows command help.
