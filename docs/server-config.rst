Server
======

Configure the backup server and run local administration commands on the backup
host.
See :doc:`installation` to install the server package.

.. rst-class:: chapter-links

:doc:`server-config/common`
   See how systemd runs the server, which protections its unit applies, and
   how SSH passes client requests to the daemon.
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
   server-config/config-file
   server-config/administration
