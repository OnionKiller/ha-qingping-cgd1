"""The library client, extended with the ringtone upload (protocol from clOwOck)."""

from __future__ import annotations

import asyncio
from typing import Final

from qingping_cgd1.client import QingpingCGD1Client
from qingping_cgd1.const import DATA_WRITE_UUID
from qingping_cgd1.exceptions import CommandError

from .audio import BLOCK_BYTES, MAX_AUDIO_BYTES
from .const import CUSTOM_SLOT_1, CUSTOM_SLOT_2, RINGTONES

CMD_AUDIO_INIT: Final = b"\x08\x10"
CMD_AUDIO_PACKET: Final = b"\x81\x08"
AUDIO_PACKET_BYTES: Final = 128
# Short gaps between packets keep the clock from falling behind.
_PACKET_DELAY: Final = 0.02


def pick_custom_slot(slot: str, current: bytes) -> bytes:
    """Signature for a custom slot; "auto" picks the one not currently active."""
    if slot == "auto":
        slot = CUSTOM_SLOT_2 if current == RINGTONES[CUSTOM_SLOT_1] else CUSTOM_SLOT_1
    return RINGTONES[slot]


class QingpingClient(QingpingCGD1Client):
    """QingpingCGD1Client plus custom ringtone upload."""

    async def upload_ringtone(self, audio: bytes, signature: bytes) -> None:
        """Store padded PCM audio on the clock under a 4-byte signature."""
        if not audio or len(audio) > MAX_AUDIO_BYTES or len(audio) % BLOCK_BYTES:
            msg = (
                f"audio must be 1-{MAX_AUDIO_BYTES} bytes in {BLOCK_BYTES}-byte blocks"
            )
            raise ValueError(msg)
        if len(signature) != 4:  # noqa: PLR2004 -- signature length
            msg = "signature must be 4 bytes"
            raise ValueError(msg)
        await self._run_command(lambda: self._upload(audio, signature))

    async def _upload(self, audio: bytes, signature: bytes) -> None:
        # Init ACK 09 is a link-length warning; the transfer is already active.
        init = CMD_AUDIO_INIT + len(audio).to_bytes(3, "little") + signature
        await self._write_with_ack(DATA_WRITE_UUID, init)
        client = self._require_client()
        loop = asyncio.get_running_loop()
        ack_cmd = CMD_AUDIO_PACKET[1]
        for block in range(0, len(audio), BLOCK_BYTES):
            # The clock ACKs every 4th packet; an early error ACK lands here too.
            fut: asyncio.Future[int] = loop.create_future()
            self._ack_futures[ack_cmd] = fut
            try:
                end = block + BLOCK_BYTES
                for offset in range(block, end, AUDIO_PACKET_BYTES):
                    packet = audio[offset : offset + AUDIO_PACKET_BYTES]
                    await client.write_gatt_char(
                        DATA_WRITE_UUID, CMD_AUDIO_PACKET + packet, response=True
                    )
                    if fut.done() and fut.result() != 0:
                        break
                    if offset + AUDIO_PACKET_BYTES < end:
                        await asyncio.sleep(_PACKET_DELAY)
                status = await asyncio.wait_for(fut, self._command_timeout)
            finally:
                self._ack_futures.pop(ack_cmd, None)
            if status != 0:
                msg = f"ringtone block at byte {block} failed with status {status:#04x}"
                raise CommandError(msg)
