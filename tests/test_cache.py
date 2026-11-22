"""Read-cache behaviour: unit tests plus real-socket integration tests."""

from __future__ import annotations

import asyncio

import pytest

from common import modbus
from gateway.cache import ReadingCache
from gateway.core import GatewayConfig, ModbusGateway
from simulator.meter import MeterSimulator, register_value
from tests.test_gateway import Client


def test_cache_requires_a_single_response_to_cover_the_whole_range():
    cache = ReadingCache()
    cache.store(1, 0, (10, 11), sequence=1, expires_at=100.0, now=0.0)
    cache.store(1, 2, (12, 13), sequence=2, expires_at=100.0, now=0.0)
    # 0..2 mixes sequence 1 and 2, so the gateway must not answer from cache.
    assert cache.lookup(1, 0, 3, now=1.0) is None
    # 0..1 comes from one response and is a valid hit.
    assert cache.lookup(1, 0, 2, now=1.0) == (10, 11)
    # 2..3 likewise.
    assert cache.lookup(1, 2, 2, now=1.0) == (12, 13)


def test_cache_newer_sequence_wins_and_older_does_not_overwrite():
    cache = ReadingCache()
    cache.store(1, 0, (100, 101), sequence=1, expires_at=100.0, now=0.0)
    # Sequence 2 arrives first and covers addresses 0 and 1.
    cache.store(1, 0, (200, 201), sequence=2, expires_at=100.0, now=0.0)
    # A stale answer for sequence 1 arrives late and also covers address 2,
    # which no newer answer touched: that one address may be filled, but 0 and
    # 1 must stay at the newer values.
    written = cache.store(1, 0, (999, 999, 999), sequence=1,
                          expires_at=100.0, now=0.0)
    assert written == 1
    assert cache.lookup(1, 0, 2, now=1.0) == (200, 201)
    assert cache.lookup(1, 2, 1, now=1.0) == (999,)


def test_cache_is_per_unit_and_expires_on_send_clock():
    cache = ReadingCache()
    cache.store(1, 0, (5,), sequence=1, expires_at=10.0, now=0.0)
    assert cache.lookup(1, 0, 1, now=9.9) == (5,)
    assert cache.lookup(1, 0, 1, now=10.0) is None
    assert cache.lookup(2, 0, 1, now=1.0) is None
    # An answer that arrives after its own cache window has passed must not
    # resurrect the reading.
    assert cache.store(1, 0, (5,), sequence=3, expires_at=10.0, now=11.0) == 0


class CacheRig:
    def __init__(self, cache_ttl: float = 5.0,
                 late_response_quarantine: float = 10.0) -> None:
        self.cache_ttl = cache_ttl
        self.late_response_quarantine = late_response_quarantine

    async def __aenter__(self):
        self.meter = MeterSimulator(host="127.0.0.1", port=0, request_window=0.05)
        await self.meter.start()
        self.gateway = ModbusGateway(GatewayConfig(
            meter_host="127.0.0.1",
            meter_port=self.meter.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            request_timeout=1.0,
            connect_timeout=1.0,
            reconnect_delay=0.1,
            late_response_quarantine=self.late_response_quarantine,
            cache_ttl=self.cache_ttl,
        ))
        await self.gateway.start()
        for _ in range(100):
            if self.gateway.upstream_connected:
                break
            await asyncio.sleep(0.02)
        assert self.gateway.upstream_connected
        return self

    async def __aexit__(self, *exc_info):
        await self.gateway.stop()
        await self.meter.stop()


async def _read(client: Client, txid: int, address: int, quantity: int,
                unit_id: int = 1):
    client.send_read(txid, address, quantity, unit_id=unit_id)
    return await client.read_or_exception(timeout=4.0)


async def test_repeated_subrange_is_answered_from_cache():
    async with CacheRig() as rig:
        client = await Client.connect(rig.gateway.listen_port)
        try:
            response, code = await _read(client, 0x0101, 10, 10)
            assert code is None
            received = rig.meter.requests_received
            assert received == 1

            # A strict sub-range of the first answer is one coherent reading.
            response, code = await _read(client, 0x0102, 12, 4)
            assert code is None
            assert response.transaction_id == 0x0102
            assert response.registers == tuple(register_value(a) for a in range(12, 16))
            assert code is None
            assert rig.meter.requests_received == received, \
                "cache hit must not reach the meter"
            assert rig.gateway.stats.cache_hits == 1
            assert rig.gateway.stats.cache_misses == 1
        finally:
            await client.close()


async def test_other_unit_is_not_served_from_cache():
    async with CacheRig() as rig:
        client = await Client.connect(rig.gateway.listen_port)
        try:
            _, code = await _read(client, 1, 0, 2)
            assert code is None
            sent = rig.meter.requests_received
            _, code = await _read(client, 2, 0, 2, unit_id=2)  # unit 2 is a different device
            assert code is None
            assert rig.meter.requests_received == sent + 1
            assert rig.gateway.stats.cache_hits == 0
        finally:
            await client.close()


async def test_overlap_from_two_answers_is_missed_and_refetched():
    async with CacheRig() as rig:
        client = await Client.connect(rig.gateway.listen_port)
        try:
            _, code = await _read(client, 1, 0, 2)
            assert code is None
            await rig.meter.apply(reading_bias=1000)
            _, code = await _read(client, 2, 2, 2)
            assert code is None
            assert rig.meter.requests_received == 2

            # 0..3 would mix values from two responses / two readings, so the
            # gateway must read the whole range again.
            sent = rig.meter.requests_received
            response, code = await _read(client, 3, 0, 4)
            assert code is None
            assert rig.meter.requests_received == sent + 1
            assert rig.gateway.stats.cache_misses >= 2
            # The fresh answer is coherent and reflects the current reading.
            expected = tuple((register_value(a) + 1000) & 0xFFFF for a in range(4))
            assert response.registers == expected
        finally:
            await client.close()


async def test_late_response_fills_only_addresses_a_newer_read_did_not_cover():
    async with CacheRig(late_response_quarantine=10.0) as rig:
        await rig.meter.apply(stall_next=1, stall_ms=1600)
        client = await Client.connect(rig.gateway.listen_port)
        try:
            # Request #1: addresses 0..3, answered far after the gateway timeout.
            client.send_read(0x0010, 0, 4)
            _, code = await client.read_or_exception(timeout=1.5)
            assert code == modbus.EXCEPTION_GATEWAY_TARGET_FAILED

            # Request #2 (newer) covers 0..1 only.
            await asyncio.sleep(0.1)
            response, code = await _read(client, 0x0011, 0, 2)
            assert code is None
            assert response.registers == (register_value(0), register_value(1))

            # The late answer for #1 now lands.  It must not overwrite 0..1...
            await asyncio.sleep(0.6)
            assert rig.gateway.stats.late_responses_dropped == 1
            # ...but addresses 2..3 were never superseded, so they are cached.
            sent = rig.meter.requests_received
            response, code = await _read(client, 0x0012, 2, 2)
            assert code is None
            assert response.registers == (register_value(2), register_value(3))
            assert rig.meter.requests_received == sent, \
                "late answer should have populated the uncovered addresses"

            # A read spanning 0..3 mixes two responses, so it must go upstream.
            sent = rig.meter.requests_received
            response, code = await _read(client, 0x0013, 0, 4)
            assert code is None
            assert rig.meter.requests_received == sent + 1
        finally:
            await client.close()


async def test_disconnect_clears_the_cache():
    async with CacheRig() as rig:
        client = await Client.connect(rig.gateway.listen_port)
        try:
            _, code = await _read(client, 1, 0, 2)
            assert code is None
            assert rig.gateway.stats_snapshot()["cache_entries"] == 2

            await rig.meter.set_offline(True)
            for _ in range(100):
                if not rig.gateway.upstream_connected:
                    break
                await asyncio.sleep(0.02)
            assert not rig.gateway.upstream_connected
            assert rig.gateway.stats_snapshot()["cache_entries"] == 0

            await rig.meter.set_offline(False)
            for _ in range(100):
                if rig.gateway.upstream_connected:
                    break
                await asyncio.sleep(0.05)
            assert rig.gateway.upstream_connected

            sent = rig.meter.requests_received
            response, code = await _read(client, 2, 0, 2)
            assert code is None
            assert rig.meter.requests_received == sent + 1, \
                "cache must not survive a meter disconnect"
            assert rig.gateway.stats.cache_invalidations >= 1
        finally:
            await client.close()


async def test_cache_entries_expire():
    async with CacheRig(cache_ttl=0.4) as rig:
        client = await Client.connect(rig.gateway.listen_port)
        try:
            _, code = await _read(client, 1, 5, 2)
            assert code is None
            await asyncio.sleep(0.55)
            sent = rig.meter.requests_received
            _, code = await _read(client, 2, 5, 2)
            assert code is None
            assert rig.meter.requests_received == sent + 1
            assert rig.gateway.stats.cache_hits == 0
        finally:
            await client.close()


async def test_meter_freezes_the_reading_when_the_request_arrives():
    async with CacheRig(cache_ttl=0.0) as rig:  # cache off: every read is real
        await rig.meter.apply(delay_ms=500)
        client = await Client.connect(rig.gateway.listen_port)
        try:
            # The request is answered from the reading sampled on arrival; the
            # bias change while it is in flight must not leak into this answer.
            client.send_read(1, 0, 1)
            await asyncio.sleep(0.2)
            await rig.meter.apply(reading_bias=777)
            response, code = await client.read_or_exception(timeout=3.0)
            assert code is None
            assert response.registers == (register_value(0),)

            # The next request samples the new reading.
            response, code = await _read(client, 2, 0, 1)
            assert code is None
            assert response.registers == ((register_value(0) + 777) & 0xFFFF,)
        finally:
            await client.close()
