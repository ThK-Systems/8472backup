Obfuscation (Padding)
=====================

An encrypted object's stored length can reveal information about how much data
it contains. With padding enabled, the client uses Padmé to round the object
body length, including encryption overhead, up to a size class. Several
different input lengths can then produce the same stored length. See the
`Padmé paper <https://petsymposium.org/popets/2019/popets-2019-0056.php>`__.

The client adds the padding after :doc:`compression` and encrypts it together
with the object. It removes the padding when reading the object. Padding may
increase storage and transfer size. The server can still see the resulting
size class and which snapshots reference the same object.

Set ``[compression].padding = true`` to enable it. Padding is off by default
and works with any compression setting. The client calculates the content ID
before adding padding, so it can also reuse objects stored without padding. See
:doc:`/usage/config-files` and :doc:`encryption`.
