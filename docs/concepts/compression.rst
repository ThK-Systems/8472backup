Compression
===========

The client compresses new data chunks, filesystem metadata, and snapshot
descriptions before encrypting them. It keeps the compressed form only when
it reduces the size. Each object records the codec actually used, so recovery
can read objects written with different settings.

Set ``[compression].algorithm`` to ``"zstd"`` (the default), ``"lz4"``, or
``"none"``. The setting controls how newly stored objects are encoded.
:doc:`deduplication` identifies objects from their underlying content, so an
object already stored with another codec can still be reused. See
:doc:`/usage/config-files`.

With :doc:`obfuscation` enabled, the client chooses the object's size class
after compression. Both steps happen on the client before :doc:`encryption`.
