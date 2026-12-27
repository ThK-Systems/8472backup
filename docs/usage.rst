Client (Usage)
==============

Use ``8472backup`` on the client to register backup sets, run backups, and
work with snapshots. See :doc:`quick-start` for a first backup.

.. rst-class:: chapter-links

:doc:`usage/index`
   Look up client commands, their options, and examples for registering a
   client, running a backup, or restoring data.
:doc:`usage/config-files`
   Set client-wide defaults in ``client.toml`` and choose source paths,
   exclusions, and retention in each backup set's TOML file.
:doc:`usage/scheduling-and-monitoring`
   Schedule push backups on the client. Monitor both the job's exit status
   and the age of the latest committed snapshot.

.. toctree::
   :hidden:
   :maxdepth: 1

   usage/index
   usage/config-files
   usage/scheduling-and-monitoring
