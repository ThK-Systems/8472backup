Source Selection
================

Where traversal starts
----------------------

``[common].paths`` in a backup-set TOML lists the source files and directories.
Relative source paths start at the configuration directory. The client walks
each selected source directory, applying selection rules as it goes. A
symbolic link encountered during traversal is archived as a link to its target
path. See :doc:`/usage/config-files` and :doc:`restore-fidelity`.

If the backup also selects a source below an archived symbolic link, the client
reports the conflict before publishing the snapshot. Select the target under
its real path when you want to save both the link and its contents.

How rules decide what to keep
-----------------------------

The first matching glob rule wins. Inline rules are checked before rules from
``exclusions_files``. A pattern such as ``*.tmp`` matches a basename at any
depth. A relative path such as ``build/manifest.txt`` starts at each source
root. A trailing slash limits a rule to directories. Put an explicit include
before the exclusion it should take precedence over.

Directories with a regular file named in ``exclude_if_present`` are skipped
with their contents. With ``one_file_system = true``, the client skips nested
mount points. List a mounted directory explicitly in ``paths`` to back it up
as a source of its own. Both traversal boundaries take precedence over glob
includes.

Example with a nested mount
---------------------------

.. code-block:: toml

   [common]
   paths = ["/srv/project"]
   one_file_system = true

   [exclusions]
   exclusions = ["+ build/manifest.txt", "- build/", "*.tmp"]
   exclude_if_present = [".nobackup"]

The rules keep ``build/manifest.txt`` and the parent directory needed to store
it. Other entries under ``build/`` and entries matching ``*.tmp`` are skipped.
A directory containing a regular ``.nobackup`` file is skipped entirely. If
``/srv/project/shared`` is a separate mount, traversal also skips it.

Use ``8472backup show-set-config SET --server SERVER`` to inspect the
file-derived configuration for a destination. To confirm which paths made it
into a completed backup, use ``8472backup list-paths SNAPSHOT-UUID``. See
:doc:`/usage/index`.
