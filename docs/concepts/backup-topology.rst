Backup Topology
===============

What each level controls
------------------------

A client registration identifies one repository on a backup server. The
client UUID identifies that repository independently of the source host's
name or address. Several clients can use one server, each with its own
repository. One client can register on several servers.

A backup set selects which source paths go together and gives them their own
snapshot history and retention rule. A key domain determines which sets within
a client repository share key material. Sets in the same domain can share
stored objects when they also use the same object ID hash. An unlocked domain
key covers the sets assigned to that domain. See :doc:`encryption` and
:doc:`deduplication`.

Example with two servers
------------------------

On a workstation, ``Home`` and ``Photos`` can share a key domain while keeping
separate histories and retention rules. Identical images present in both sets
can then share storage. A ``Work`` set can use a separate domain with its own
key. A second client that backs up a ``Database`` set has a separate repository,
even on the same server. See the diagram in :doc:`/index`.

The workstation can send all three sets to a nearby server and also send
``Work`` to an off-site server. Each destination receives its own backup runs
and maintains its own history. Schedule and check both destinations to track
which recovery points are available. With multiple registrations on a client,
use ``--server`` to select the destination for backups, checks, and recovery.
Server-specific configuration can set different retention rules, exclusions,
and other supported options. See :doc:`/usage/config-files` and
:doc:`/disaster-recovery` for preserving each registration's recovery material.
