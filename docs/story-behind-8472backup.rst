Story behind 8472backup
=======================

A note by Thomas Kuhlmann, adapted from the `original article on ThK-Systems
<https://www.thk-systems.net/the-story-behind-8472backup/>`_.

Why I started
-------------

Writing a backup tool was never my plan. People I knew suffered ransomware
damage, including on Linux. I wanted existing recovery points to survive a
compromised client while routine maintenance could continue automatically.

From a Borg proposal to 8472backup
----------------------------------

I first wanted to contribute this to Borg. In October 2025 I proposed
protecting a fixed number of recent archives. Thomas Waldmann explained the
implications for Borg 1.4 and the repository changes underway in Borg 2. New
archives could fill the protected slots, so I looked at protection based on
time. My design would put the server in charge of enforcing deadlines, a
departure from Borg's trust model. Studying that difference led me to start
8472backup. See the
`original Borg discussion <https://github.com/borgbackup/borg/discussions/9098>`_.

Borgmatic influenced our configuration approach. :doc:`borgbackup` explains
which design ideas came from Borg itself.

How snapshot protection works
-----------------------------

The client encrypts the data and keeps the decryption keys. The server uses
its own clock to enforce a minimum protection period for each snapshot. New
backups leave existing deadlines intact. Retention rules apply once protection
expires. This assumes you retain control of the server and its storage. See
:doc:`concepts/ransomware-protection`.

Where the project stands
------------------------

8472backup is still in development. Keep a separate, tested backup for important
data while commands, settings, and repository formats can change.
