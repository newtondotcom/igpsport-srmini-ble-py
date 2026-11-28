"""Async Bleak client for finding and sending commands to an SR Mini."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path

from bleak import BleakClient, BleakScanner

from .radar import SERVICE_RADAR, build_radar_broadcast_frame, decode_radar_payload

UART_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
UART_RX_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
UART_TX_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

# Torqano HCI snoop (Android): NUS write-without-response startup.
# Last frame alone starts the 0x68 keepalive / radar stream; earlier GETs
# match the phone app handshake used by the known-good macOS recorder.
STARTUP_FRAMES = [
    bytes.fromhex("01651fff02ffff00065301ffffffffffffffff3008651002181f"),
    bytes.fromhex("018301ff02ffff00073c01ffffffffffffffff8808830110021801"),
    bytes.fromhex("017903ff02ffff00063001ffffffffffffffff09087910021803"),
    bytes.fromhex("016a02ff02ffff00065c01ffffffffffffffff72086a10021802"),
    bytes.fromhex("016a05ff02ffff0006df01ffffffffffffffffa6086a10021805"),
    bytes.fromhex("016607ff01ffff000c9801fffffffffffffffff70866100118072a0422020801"),
]


async def discover(timeout: float = 8.0):
    """Discover nearby BLE devices; callers can filter the results."""
    return await BleakScanner.discover(timeout=timeout, return_adv=True)


async def find_srmini(timeout: float = 8.0):
    """Return (BLEDevice, AdvertisementData) pairs whose name looks like SR Mini."""
    found = await discover(timeout)
    matches = []
    for device, advertisement in found.values():
        name = advertisement.local_name or device.name or ""
        if "sr mini" in name.lower() or "srmini" in name.lower():
            matches.append((device, advertisement))
    return matches


async def _write_nus(client: BleakClient, frame: bytes) -> None:
    """Write a NUS frame the same way the working recorder does.

    Prefer write-without-response (Torqano/Android path); fall back to a
    response write if the characteristic rejects it.
    """
    chunk_size = max(1, client.mtu_size - 3)
    for offset in range(0, len(frame), chunk_size):
        chunk = frame[offset : offset + chunk_size]
        try:
            await client.write_gatt_char(UART_RX_UUID, chunk, response=False)
        except Exception:
            await client.write_gatt_char(UART_RX_UUID, chunk, response=True)


async def send_frame(
    address: str,
    frame: bytes,
    *,
    notification_callback: Callable[[bytes], None] | None = None,
    listen_seconds: float = 0.5,
    expected_reply: tuple[int, int, int] | None = None,
    reply_timeout: float = 2.0,
) -> int | None:
    """Connect and write a frame; optionally return the app-protocol status."""
    packets: asyncio.Queue[bytes] = asyncio.Queue()

    def on_notification(_characteristic, data: bytearray) -> None:
        packets.put_nowait(bytes(data))
        if notification_callback:
            notification_callback(bytes(data))

    async with BleakClient(address) as client:
        if notification_callback:
            await client.start_notify(UART_TX_UUID, on_notification)
        await _write_nus(client, frame)
        if expected_reply is not None:
            service, subtype, operation = expected_reply
            deadline = asyncio.get_running_loop().time() + reply_timeout
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return None
                try:
                    packet = await asyncio.wait_for(packets.get(), remaining)
                except asyncio.TimeoutError:
                    return None
                if (
                    len(packet) >= 20
                    and packet[0] == 2
                    and packet[1] == service
                    and packet[2] == subtype
                    and packet[4] == operation
                ):
                    # The Ride app's isCommandStatusSuccess checks header[7].
                    return packet[7]
        if notification_callback and listen_seconds > 0:
            await asyncio.sleep(listen_seconds)
    return None


async def stream_radar(
    address: str,
    on_targets: Callable[[list[dict[str, int]]], None],
    *,
    raw_log: Path | str | None = None,
    on_raw: Callable[[bytes], None] | None = None,
    wake_every: float = 8.0,
    heartbeat: bool = False,
) -> None:
    """Enable radar data broadcast and decode target frames until cancelled.

    Matches the known-good macOS recorder: notify first, then Torqano NUS
    startup (write-without-response), with periodic re-enable if silent.
    Optionally append every raw NUS notification hex line to ``raw_log``.
    """
    packets: asyncio.Queue[bytes] = asyncio.Queue()
    notify_count = 0
    last_notify_at = 0.0
    log_fh = None
    if raw_log is not None:
        log_fh = Path(raw_log).expanduser().open("a", buffering=1)

    def on_notification(_characteristic, data: bytearray) -> None:
        nonlocal notify_count, last_notify_at
        payload = bytes(data)
        notify_count += 1
        last_notify_at = time.monotonic()
        packets.put_nowait(payload)
        if on_raw is not None:
            on_raw(payload)
        if log_fh is not None:
            log_fh.write(
                f"n={notify_count} len={len(payload)} hex={payload.hex()}\n"
            )

    async def write_startup(client: BleakClient, *, enable_only: bool = False) -> None:
        frames = (
            [build_radar_broadcast_frame(True)] if enable_only else STARTUP_FRAMES
        )
        for frame in frames:
            await _write_nus(client, frame)
            await asyncio.sleep(0.15)

    try:
        async with BleakClient(address) as client:
            await client.start_notify(UART_TX_UUID, on_notification)
            await write_startup(client)
            buffer = bytearray()
            last_wake = time.monotonic()
            last_count = 0
            last_heartbeat = last_wake
            try:
                while True:
                    try:
                        chunk = await asyncio.wait_for(packets.get(), timeout=1.0)
                    except asyncio.TimeoutError:
                        chunk = None

                    now = time.monotonic()
                    if chunk is not None:
                        buffer.extend(chunk)
                        while len(buffer) >= 20:
                            # Notifications sometimes start mid-stream; resync
                            # on a plausible app-protocol header byte.
                            if buffer[0] not in (0x01, 0x02):
                                del buffer[0]
                                continue
                            payload_size = int.from_bytes(buffer[7:9], "big")
                            if payload_size > 4096:
                                del buffer[0]
                                continue
                            frame_size = 20 + payload_size
                            if len(buffer) < frame_size:
                                break
                            frame = bytes(buffer[:frame_size])
                            del buffer[:frame_size]
                            # Device radar frames use service 104 with subtype
                            # 0xFF (captured traffic); do not require
                            # PHO_RADAR_TARGET in the header subtype byte.
                            if frame[1] != SERVICE_RADAR:
                                continue
                            try:
                                targets = decode_radar_payload(frame[20:])
                            except ValueError:
                                continue
                            on_targets(targets)

                    if (
                        wake_every > 0
                        and notify_count == last_count
                        and now - last_wake >= wake_every
                    ):
                        await write_startup(client, enable_only=True)
                        last_wake = now
                        last_count = notify_count

                    if heartbeat and now - last_heartbeat >= 5.0:
                        idle = (
                            f", last notify {now - last_notify_at:.1f}s ago"
                            if notify_count
                            else ", no notifications yet"
                        )
                        print(
                            f"# heartbeat notifies={notify_count}{idle}",
                            flush=True,
                        )
                        last_heartbeat = now
            finally:
                try:
                    await _write_nus(client, build_radar_broadcast_frame(False))
                finally:
                    await client.stop_notify(UART_TX_UUID)
    finally:
        if log_fh is not None:
            log_fh.close()
