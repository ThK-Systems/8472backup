Server
======

Configure the backup server and run local administration commands on the backup
host.
See :doc:`installation` to install the server package.

.. rst-class:: chapter-links

:doc:`server-config/common`
   See how systemd runs the server and which protections its unit applies.
:doc:`server-config/ssh`
   Configure the backup SSH listener and authorize client keys under the
   dedicated service account.
:doc:`server-config/config-file`
   Set the storage paths, snapshot protection, and resource limits in
   ``server.toml``. The reference lists each setting and its default.
:doc:`server-config/administration`
   Use ``8472backup-admin`` to check the local configuration or rebuild
   the location indexes of a client repository.

.. toctree::
   :hidden:
   :maxdepth: 1

   server-config/common
   server-config/ssh
   server-config/config-file
   server-config/administration
