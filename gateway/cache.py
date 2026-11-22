"""Short-lived, per-register read cache for FC03.

The cache exists so that repeated inspection of registers the gateway has just
read can be answered without another trip to the meter.  Two rules make the
reuse safe:

* An answer may only be served from cache when *every* register in the
  requested range was last written by the same meter response.  Mixing
  registers from different responses could hand the caller a snapshot that
  never existed on the device.
* Register values are keyed by ``(unit_id, address)`` and carry the sequence
  number of the request that produced them.  Requests are numbered when they
  are sent to the meter, not when their answers arrive, so a late answer from
  an older request can only fill addresses that a newer request has not
  already covered.

Entries expire ``ttl`` seconds after the request that produced them was sent
to the meter -- not after the answer arrived.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class _Entry:
    value: int
    sequence: int
    expires_at: float


class ReadingCache:
    """Register values from successful FC03 answers, keyed by unit + address."""

    def __init__(self) -> None:
        self._entries: dict[tuple[int, int], _Entry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: tuple[int, int]) -> bool:
        return key in self._entries

    def size(self, now: float) -> int:
        """Number of live entries, discarding anything already expired."""
        self._purge_expired(now)
        return len(self._entries)

    def clear(self) -> int:
        """Drop everything and return how many register entries were removed."""
        count = len(self._entries)
        self._entries.clear()
        return count

    def lookup(self, unit_id: int, start_address: int, quantity: int,
               now: float) -> tuple[int, ...] | None:
        """Return the whole range or ``None``.

        A range is a hit only when every address is present, unexpired and was
        written by the same response (same sequence number).
        """
        sequence: int | None = None
        values: list[int] = []
        for address in range(start_address, start_address + quantity):
            entry = self._entries.get((unit_id, address))
            if entry is None or entry.expires_at <= now:
                return None
            if sequence is None:
                sequence = entry.sequence
            elif entry.sequence != sequence:
                return None
            values.append(entry.value)
        if sequence is None:
            return None
        return tuple(values)

    def store(self, unit_id: int, start_address: int, registers: tuple[int, ...],
              sequence: int, expires_at: float, now: float) -> int:
        """Record one successful answer, returning how many entries were written.

        Per address, the answer only wins when it is newer (by request sequence)
        than what is already cached, or when the old entry has expired.  This is
        what keeps a late answer for an older request from overwriting values
        produced by a request issued after it.
        """
        if expires_at <= now:
            return 0
        self._purge_expired(now)
        written = 0
        for offset, value in enumerate(registers):
            address = start_address + offset
            if address > 0xFFFF:
                break
            key = (unit_id, address)
            existing = self._entries.get(key)
            if existing is None or existing.expires_at <= now or sequence > existing.sequence:
                self._entries[key] = _Entry(value=value, sequence=sequence,
                                            expires_at=expires_at)
                written += 1
        return written

    def _purge_expired(self, now: float) -> None:
        expired = [key for key, entry in self._entries.items()
                   if entry.expires_at <= now]
        for key in expired:
            del self._entries[key]
