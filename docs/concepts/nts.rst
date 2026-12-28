NTS (Network Time Security)
===========================

Why the backup server needs trusted time
----------------------------------------

A snapshot's protection deadline is measured in UTC. If the backup server's
clock jumps ahead, it could treat a snapshot as expired too early. The server
uses its own authenticated time sources to decide when protection can expire.
It assigns the commit time itself, so a client timestamp cannot shorten the
protection period. See :doc:`ransomware-protection`.

How the server establishes time
-------------------------------

Network Time Security (NTS) extends the Network Time Protocol (NTP). The backup
server authenticates each time source over TLS and establishes keys for checking
subsequent NTP replies. An authenticated reply establishes who sent it and
protects its integrity. The backup server compares sources to check that they
agree on the time.
See `RFC 8915 <https://www.rfc-editor.org/rfc/rfc8915.html>`__.

For each source, the server first attempts TLS 1.3 with an ML-DSA server
signature. This connection also needs a hybrid ML-KEM key exchange and a
verified ML-DSA certificate path. If the TLS backend or source cannot
negotiate that profile, the server logs ``Trusted time NTS fallback`` with
the source and reason. The fallback uses standard TLS 1.3 with certificate
and hostname validation. Accepted samples log the TLS profile, the negotiated
key exchange group (``group``), and the server certificate's public key
algorithm (``cert_key``). For example, ``profile=tls1.3 group=X25519MLKEM768
cert_key=EC`` records a hybrid key exchange with an elliptic-curve certificate
in the fallback profile. The group is reported as ``unknown`` if the TLS
backend cannot expose it.

Each accepted reply contributes a range of plausible UTC times. The server
requires overlapping ranges from a majority of its configured sources and
rejects ambiguous agreement. Between synchronizations, it advances its UTC
estimate and bounds using a monotonic clock that measures elapsed time. The
service starts only after establishing trusted time. It stops if it loses that
reference or a refresh fails. The source list and refresh interval are described
in :doc:`/server-config/config-file`.

How the bounds protect snapshots
--------------------------------

At commit, the server adds the minimum protection period to the later of the
commit timestamp and the upper UTC bound and stores the result as the snapshot's
deadline. Later, the server checks that the lower UTC bound has passed the
effective deadline before it considers the snapshot eligible for deletion.
Both checks keep uncertainty in the clock estimate from shortening the
protection window.
