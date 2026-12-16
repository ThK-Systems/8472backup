Pruning and Retention
=====================

Retention defines which recovery points to keep over time. Configure counts
for UTC calendar periods such as days, weeks, and months in ``[retention]``.
For each selected period containing snapshots, pruning keeps the newest one.
Shorter periods are selected first. Coarser periods are selected from further
back in the history. An empty rule, or one with every count set to zero,
keeps every published snapshot during pruning.

The client sends the effective rule with the backup and the server saves it
for that set. The server applies it after committing the snapshot, and
``8472backup prune`` applies the saved rule on demand. A snapshot can be
pruned only when the rule leaves it unselected and its minimum protection
period has expired. See :doc:`ransomware-protection`.

Use ``8472backup prune --set Documents --dry-run`` to list the UUIDs that would
be removed under the current saved rule. Pruning removes snapshots from the
published history. :doc:`compaction` can then reclaim space for objects that
have no remaining references. See :doc:`/usage/config-files` and
:doc:`/usage/index`.
