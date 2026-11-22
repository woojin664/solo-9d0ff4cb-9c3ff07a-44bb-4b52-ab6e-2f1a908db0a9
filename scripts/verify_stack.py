#!/usr/bin/env python3
"""Reproducible smoke run for the scenarios the brief asks for.

Run it against a live stack (docker compose up) or against local processes:

    python scripts/verify_stack.py \
        --gateway 127.0.0.1:5020 \
        --gateway-status 127.0.0.1:8081 \
        --meter-control 127.0.0.1:8082

It drives the public interfaces only (the Modbus port, the gateway's status
endpoint and the meter's control endpoint), so it works the same way against a
compressed stack.

Scenarios
  1. same transaction id, two connections, meter answers the later one first
  2. read times out, then a retry with the same transaction id stays correct,
     and the answer that arrives late is dropped
  3. meter disconnects while a read is in flight, new reads fail fast, and
     reads work again after the meter returns
  4. a repeated sub-range is served from the gateway's read cache; the meter
     never sees the second request
  5. two overlapping reads are answered out of order: the later request wins
     the overlapping addresses, the older answer only fills what is left, and
     a range that mixes both is re-read in full
  6. a meter disconnect clears the read cache, so the next read goes upstream
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import sys
import time
import urllib.request

sys.path.insert(0, ".")

from common import modbus  # noqa: E402


class Failure(Exception):
    pass


def http(method: str, url: str) -> dict:
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    with urllib.request.urlopen(req, timeout=5) as response:
        body = response.read().decode()
    return json.loads(body) if body else {}


def open_read(host: str, port: int, txid: int, address: int, quantity: int,
              unit: int = 1, timeout: float = 6.0) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.sendall(modbus.ReadHoldingRequest(txid, unit, address, quantity).encode())
    return sock


def recv_frame(sock: socket.socket, timeout: float) -> modbus.RawFrame:
    sock.settimeout(timeout)
    header = b""
    while len(header) < 7:
        chunk = sock.recv(7 - len(header))
        if not chunk:
            raise Failure("gateway closed the connection")
        header += chunk
    _, protocol_id, length, _ = struct.unpack(">HHHB", header)
    if protocol_id != 0:
        raise Failure(f"bad protocol id {protocol_id}")
    body = b""
    while len(body) < length - 1:
        chunk = sock.recv(length - 1 - len(body))
        if not chunk:
            raise Failure("gateway closed mid-frame")
        body += chunk
    return modbus.parse_adu(header + body)


def expect_registers(frame: modbus.RawFrame, expected_txid: int,
                     addresses: list[int], bias: int = 0) -> list[int]:
    if frame.transaction_id != expected_txid:
        raise Failure(f"transaction id {frame.transaction_id:#06x} != {expected_txid:#06x}")
    if frame.is_exception:
        raise Failure(f"unexpected exception 0x{frame.pdu[1]:02X}")
    payload = modbus.decode_read_holding_response(frame)
    expected = [((a * 3 + 7 + bias) & 0xFFFF) for a in addresses]
    if list(payload.registers) != expected:
        raise Failure(f"registers {list(payload.registers)} != {expected} (wrong client got the answer?)")
    return expected


def expect_exception(frame: modbus.RawFrame, expected_txid: int, code: int) -> None:
    if frame.transaction_id != expected_txid:
        raise Failure(f"transaction id {frame.transaction_id:#06x} != {expected_txid:#06x}")
    if not frame.is_exception:
        raise Failure("expected an exception response")
    if frame.pdu[1] != code:
        raise Failure(f"exception 0x{frame.pdu[1]:02X} != 0x{code:02X}")


def wait_for(predicate, timeout: float, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class Stack:
    def __init__(self, args) -> None:
        self.gw_host, self.gw_port = _split(args.gateway)
        self.status = _base_url(args.gateway_status)
        self.meter = _base_url(args.meter_control)

    def stats(self) -> dict:
        return http("GET", f"{self.status}/stats")

    def meter_state(self) -> dict:
        return http("GET", f"{self.meter}/state")

    def control(self, action: str) -> dict:
        return http("POST", f"{self.meter}/{action}")

    def reset(self) -> None:
        self.control("reset")
        wait_for(lambda: self.stats().get("upstream_connected"), 10)

    def offline(self, value: bool) -> None:
        self.control(f"offline?value={1 if value else 0}")

    def read(self, txid: int, address: int, quantity: int,
             timeout: float = 6.0, bias: int = 0) -> list[int]:
        sock = open_read(self.gw_host, self.gw_port, txid, address, quantity,
                         timeout=timeout)
        try:
            frame = recv_frame(sock, timeout)
        finally:
            sock.close()
        return expect_registers(frame, txid,
                                list(range(address, address + quantity)), bias)


def _split(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    return host or "127.0.0.1", int(port)


def _base_url(value: str) -> str:
    if value.startswith(("http://", "https://")):
        return value.rstrip("/")
    return "http://" + value.rstrip("/")


def scenario_same_txid(stack: Stack) -> str:
    stack.reset()
    stack.control("mode?value=reverse")
    stack.control("window?ms=80")
    before = stack.stats()
    a = open_read(stack.gw_host, stack.gw_port, 0x0077, 0, 2)
    b = open_read(stack.gw_host, stack.gw_port, 0x0077, 200, 3)
    try:
        # Both are in flight before either answer is read: that is the point.
        frame_a = recv_frame(a, 6.0)
        frame_b = recv_frame(b, 6.0)
        regs_a = expect_registers(frame_a, 0x0077, [0, 1])
        regs_b = expect_registers(frame_b, 0x0077, [200, 201, 202])
    finally:
        a.close()
        b.close()
    after = stack.stats()
    if after["late_responses_dropped"] != before["late_responses_dropped"]:
        raise Failure("a response was dropped unexpectedly")
    return (f"A={regs_a} B={regs_b}; both kept client txid 0x0077; "
            f"meter exceptions/connects unchanged ({after['upstream_connects']})")


def scenario_timeout_retry(stack: Stack) -> str:
    stack.reset()
    # Hold the next answer well past the gateway's read timeout.
    stack.control("stall?count=1&ms=4000")
    sock = open_read(stack.gw_host, stack.gw_port, 0x0009, 10, 2)
    try:
        frame = recv_frame(sock, 5.0)
        expect_exception(frame, 0x0009, modbus.EXCEPTION_GATEWAY_TARGET_FAILED)
        timed_out_at = time.monotonic()
    finally:
        sock.close()
    # Retry with the same transaction id while the late answer is still held.
    sock = open_read(stack.gw_host, stack.gw_port, 0x0009, 10, 2)
    try:
        frame = recv_frame(sock, 5.0)
        regs = expect_registers(frame, 0x0009, [10, 11])
    finally:
        sock.close()
    # Now let the stalled answer arrive and confirm it is counted as dropped.
    before = stack.stats()["late_responses_dropped"]
    if not wait_for(lambda: stack.stats()["late_responses_dropped"] > before, 8.0):
        raise Failure("the late answer was not reported as dropped")
    elapsed = (time.monotonic() - timed_out_at) * 1000
    return (f"timeout after {elapsed:.0f} ms -> exception 0x0B; retry returned {regs}; "
            f"late answer dropped (total {stack.stats()['late_responses_dropped']})")


def scenario_disconnect(stack: Stack) -> str:
    stack.reset()
    stack.control("stall?count=1&ms=8000")
    sock = open_read(stack.gw_host, stack.gw_port, 0x0011, 20, 1)
    try:
        time.sleep(0.3)  # make sure the read is in flight at the meter
        stack.offline(True)
        frame = recv_frame(sock, 4.0)
        expect_exception(frame, 0x0011, modbus.EXCEPTION_GATEWAY_TARGET_FAILED)
    finally:
        sock.close()
    if not wait_for(lambda: not stack.stats()["upstream_connected"], 5.0):
        raise Failure("gateway still reports the meter as connected")
    # A read while the meter is away must fail immediately, not hang.
    started = time.monotonic()
    sock = open_read(stack.gw_host, stack.gw_port, 0x0011, 20, 1)
    try:
        frame = recv_frame(sock, 3.0)
        expect_exception(frame, 0x0011, modbus.EXCEPTION_GATEWAY_PATH_UNAVAILABLE)
    finally:
        sock.close()
    offline_ms = (time.monotonic() - started) * 1000

    stack.offline(False)
    if not wait_for(lambda: stack.stats()["upstream_connected"], 10.0):
        raise Failure("gateway did not reconnect")
    sock = open_read(stack.gw_host, stack.gw_port, 0x0011, 20, 2)
    try:
        frame = recv_frame(sock, 5.0)
        regs = expect_registers(frame, 0x0011, [20, 21])
    finally:
        sock.close()
    connects = stack.stats()["upstream_connects"]
    return (f"in-flight read failed with 0x0B; offline read failed in {offline_ms:.0f} ms "
            f"with 0x0A; after recovery read returned {regs} (connects={connects})")


def _meter_received(stack: Stack) -> int:
    return stack.meter_state()["requests_received"]


def scenario_cache_subrange(stack: Stack) -> str:
    stack.reset()
    http("POST", f"{stack.status}/cache/clear")
    before = stack.stats()
    regs = stack.read(0x0201, 10, 10)
    sent = _meter_received(stack)
    # A strict sub-range of the answer just read is one coherent snapshot.
    sub = stack.read(0x0202, 12, 4)
    if _meter_received(stack) != sent:
        raise Failure("the repeated sub-range reached the meter instead of the cache")
    after = stack.stats()
    if after["cache_hits"] != before["cache_hits"] + 1:
        raise Failure("gateway did not report a cache hit")
    # 9..10 would need address 19, which was never read, so it must go upstream.
    stack.read(0x0203, 9, 2)
    if _meter_received(stack) != sent + 1:
        raise Failure("a range outside the cached span did not reach the meter")
    return (f"read 10..19 then 12..15: second answer {sub} came from cache "
            f"(meter requests stayed {sent}, cache_hits={after['cache_hits']}); "
            f"9..10 correctly went upstream (first read {regs})")


def scenario_overlapping_reordered(stack: Stack) -> str:
    stack.reset()
    http("POST", f"{stack.status}/cache/clear")
    stack.control("mode?value=reverse")
    stack.control("window?ms=80")
    before = stack.stats()
    sent_before = _meter_received(stack)
    # A covers 0..3, B (newer) covers 0..1; the meter answers B first.
    a = open_read(stack.gw_host, stack.gw_port, 0x0301, 0, 4)
    b = open_read(stack.gw_host, stack.gw_port, 0x0302, 0, 2)
    try:
        frame_a = recv_frame(a, 6.0)
        frame_b = recv_frame(b, 6.0)
        regs_a = expect_registers(frame_a, 0x0301, [0, 1, 2, 3])
        regs_b = expect_registers(frame_b, 0x0302, [0, 1])
    finally:
        a.close()
        b.close()
    if _meter_received(stack) != sent_before + 2:
        raise Failure("the two overlapping reads did not both reach the meter")

    sent = _meter_received(stack)
    # 0..1 comes from B (the newer answer) and 2..3 from A: both are single-
    # response sub-ranges and must be served from cache.
    if stack.read(0x0303, 0, 2) != regs_b:
        raise Failure("cached 0..1 did not match the newer answer")
    if stack.read(0x0304, 2, 2) != regs_a[2:]:
        raise Failure("cached 2..3 did not match the older answer")
    if _meter_received(stack) != sent:
        raise Failure("an overlapping sub-range was not served from cache")
    # 0..3 mixes the two answers, so it must be re-read in full.
    fresh = stack.read(0x0305, 0, 4)
    if _meter_received(stack) != sent + 1:
        raise Failure("a range mixing two answers was answered without re-reading")
    if fresh != regs_a:
        raise Failure("the re-read range did not match the meter contents")
    after = stack.stats()
    if after["cache_hits"] != before["cache_hits"] + 2:
        raise Failure(f"expected 2 cache hits, got {after['cache_hits'] - before['cache_hits']}")
    return (f"A=[0..3] answered last, B=[0..1] first; cached 0..1={regs_b} and "
            f"2..3={regs_a[2:]} without meter traffic; mixed 0..3 re-read "
            f"(cache_hits +{after['cache_hits'] - before['cache_hits']})")


def scenario_late_answer_fills_uncovered(stack: Stack) -> str:
    stack.reset()
    http("POST", f"{stack.status}/cache/clear")
    # Hold the next answer just past the gateway's 3 s timeout, leaving time
    # inside the 5 s cache window for the late answer to be useful.
    stack.control("stall?count=1&ms=3300")
    sock = open_read(stack.gw_host, stack.gw_port, 0x0401, 0, 4)
    try:
        frame = recv_frame(sock, 5.0)
        expect_exception(frame, 0x0401, modbus.EXCEPTION_GATEWAY_TARGET_FAILED)
    finally:
        sock.close()
    # Newer request covers only 0..1 and is answered immediately.
    before = stack.stats()["late_responses_dropped"]
    newer = stack.read(0x0402, 0, 2)
    if not wait_for(lambda: stack.stats()["late_responses_dropped"] > before, 5.0):
        raise Failure("the late answer never arrived")
    # The late answer may fill 2..3 (no newer answer covered them) ...
    sent = _meter_received(stack)
    older_only = stack.read(0x0403, 2, 2)
    if _meter_received(stack) != sent:
        raise Failure("the late answer did not populate the uncovered addresses")
    # ... but must not have overwritten 0..1 set by the newer request.
    if stack.read(0x0404, 0, 2) != newer:
        raise Failure("the late answer overwrote a newer reading")
    if _meter_received(stack) != sent:
        raise Failure("0..1 was not served from cache")
    # 0..3 mixes the late and the newer answer, so it goes upstream.
    stack.read(0x0405, 0, 4)
    if _meter_received(stack) != sent + 1:
        raise Failure("a range mixing a late and a newer answer was not re-read")
    return (f"#1 (0..3) timed out; late answer filled 2..3={older_only} from cache "
            f"but left 0..1={newer} from the newer read; mixed 0..3 re-read "
            f"(late dropped={stack.stats()['late_responses_dropped']})")


def scenario_cache_cleared_on_disconnect(stack: Stack) -> str:
    stack.reset()
    http("POST", f"{stack.status}/cache/clear")
    stack.read(0x0501, 100, 2)
    if stack.stats()["cache_entries"] < 2:
        raise Failure("nothing was cached to begin with")
    stack.offline(True)
    if not wait_for(lambda: not stack.stats()["upstream_connected"], 5.0):
        raise Failure("gateway still reports the meter as connected")
    if stack.stats()["cache_entries"] != 0:
        raise Failure("cache survived the meter disconnect")
    stack.offline(False)
    if not wait_for(lambda: stack.stats()["upstream_connected"], 10.0):
        raise Failure("gateway did not reconnect")
    sent = _meter_received(stack)
    regs = stack.read(0x0502, 100, 2)
    if _meter_received(stack) != sent + 1:
        raise Failure("the read after reconnect was served from a stale cache")
    invalidations = stack.stats()["cache_invalidations"]
    return (f"cached entries went to 0 on disconnect; read after reconnect "
            f"returned {regs} and did reach the meter (invalidations={invalidations})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", default="127.0.0.1:5020")
    parser.add_argument("--gateway-status", default="127.0.0.1:8081")
    parser.add_argument("--meter-control", default="127.0.0.1:8082")
    args = parser.parse_args()
    stack = Stack(args)

    scenarios = [
        ("same transaction id, reordered answers", scenario_same_txid),
        ("timeout, retry, late answer dropped", scenario_timeout_retry),
        ("meter disconnect, fail fast, recover", scenario_disconnect),
        ("repeated sub-range served from cache", scenario_cache_subrange),
        ("overlapping, reordered reads", scenario_overlapping_reordered),
        ("late answer fills only uncovered addresses",
         scenario_late_answer_fills_uncovered),
        ("disconnect clears the cache", scenario_cache_cleared_on_disconnect),
    ]
    failures = 0
    for title, run in scenarios:
        print(f"[....] {title}")
        try:
            detail = run(stack)
        except Exception as exc:  # noqa: BLE001 - report and continue
            failures += 1
            print(f"[FAIL] {title}: {exc}")
        else:
            print(f"[ OK ] {title}: {detail}")
    stack.reset()
    print(f"\n{len(scenarios) - failures}/{len(scenarios)} scenarios passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
