"""RFC 2217 (Telnet Com Port Control) TCP server bridging to the remote agent."""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
from collections.abc import Awaitable, Callable
from typing import Any

from serial import rfc2217 as rfc

logger = logging.getLogger(__name__)

_IAC = ord(rfc.IAC)
_DO = ord(rfc.DO)
_DONT = ord(rfc.DONT)
_WILL = ord(rfc.WILL)
_WONT = ord(rfc.WONT)
_SB = ord(rfc.SB)
_SE = ord(rfc.SE)
_BINARY = ord(rfc.BINARY)
_ECHO = ord(rfc.ECHO)
_SGA = ord(rfc.SGA)
_COM_PORT = ord(rfc.COM_PORT_OPTION)

_CMD_SET_BAUDRATE = ord(rfc.SET_BAUDRATE)
_CMD_SET_DATASIZE = ord(rfc.SET_DATASIZE)
_CMD_SET_PARITY = ord(rfc.SET_PARITY)
_CMD_SET_STOPSIZE = ord(rfc.SET_STOPSIZE)
_CMD_SET_CONTROL = ord(rfc.SET_CONTROL)
_CMD_SET_LINESTATE_MASK = ord(rfc.SET_LINESTATE_MASK)
_CMD_SET_MODEMSTATE_MASK = ord(rfc.SET_MODEMSTATE_MASK)
_CMD_PURGE_DATA = ord(rfc.PURGE_DATA)

_SRV_OFFSET = 100


class BackendSessionProtocol:
    """Interface between Rfc2217Server and BridgeProxy."""

    async def open_rfc2217_session(self, session_id: int, on_rx: Callable[[bytes], Awaitable[None]]) -> tuple[bool, str]: ...

    async def close_rfc2217_session(self, session_id: int) -> None: ...

    async def send_serial_tx(self, session_id: int, data: bytes) -> None: ...

    async def set_serial_config(
        self,
        session_id: int,
        baud: int | None = None,
        data_bits: int | None = None,
        parity: str | None = None,
        stop_bits: float | None = None,
    ) -> dict[str, Any]: ...

    async def set_serial_control(
        self,
        session_id: int,
        dtr: bool | None = None,
        rts: bool | None = None,
        break_on: bool | None = None,
    ) -> dict[str, Any]: ...

    async def purge_serial(self, session_id: int, rx: bool, tx: bool) -> None: ...


def _escape_iac(data: bytes) -> bytes:
    return data.replace(b"\xff", b"\xff\xff")


class _Rfc2217ClientHandler:
    """Single RFC 2217 TCP client session."""

    def __init__(
        self,
        session_id: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        backend: BackendSessionProtocol,
    ) -> None:
        self.session_id = session_id
        self.reader = reader
        self.writer = writer
        self.backend = backend

        self._write_lock = asyncio.Lock()
        self._closed = False
        self._baud = 115200
        self._data_bits = 8
        self._parity = "N"
        self._stop_bits = 1.0
        self._dtr = False
        self._rts = False
        self._break = False
        self._flow = ord(rfc.SET_CONTROL_USE_NO_FLOW_CONTROL)
        self._linestate_mask = 0
        self._modemstate_mask = 0

        self._local_options: dict[int, bool] = {}
        self._remote_options: dict[int, bool] = {}

    async def _send_raw(self, data: bytes) -> None:
        if self._closed:
            return
        async with self._write_lock:
            if self._closed:
                return
            self.writer.write(data)
            await self.writer.drain()

    async def _send_subneg(self, cmd_code: int, payload: bytes) -> None:
        frame = bytes([_IAC, _SB, _COM_PORT, cmd_code]) + _escape_iac(payload) + bytes([_IAC, _SE])
        await self._send_raw(frame)

    async def _send_will(self, opt: int) -> None:
        if not self._local_options.get(opt):
            self._local_options[opt] = True
            await self._send_raw(bytes([_IAC, _WILL, opt]))

    async def _send_do(self, opt: int) -> None:
        if not self._remote_options.get(opt):
            self._remote_options[opt] = True
            await self._send_raw(bytes([_IAC, _DO, opt]))

    async def on_serial_rx(self, data: bytes) -> None:
        if data and not self._closed:
            try:
                await self._send_raw(_escape_iac(data))
            except Exception:
                pass

    async def run(self) -> None:
        sock = self.writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        ok, err = await self.backend.open_rfc2217_session(self.session_id, self.on_serial_rx)
        if not ok:
            logger.warning("Failed to open RFC2217 session %d: %s", self.session_id, err)
            await self.close()
            return

        try:
            await self._send_will(_BINARY)
            await self._send_do(_BINARY)
            await self._send_will(_SGA)
            await self._send_do(_SGA)
            await self._send_do(_COM_PORT)

            await self._parse_loop()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            logger.exception("RFC2217 session %d error", self.session_id)
        finally:
            await self.close()
            await self.backend.close_rfc2217_session(self.session_id)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass

    async def _parse_loop(self) -> None:
        state = "normal"
        cmd = 0
        sb_buf = bytearray()
        sb_iac = False

        while not self._closed:
            chunk = await self.reader.read(4096)
            if not chunk:
                break

            tx_out = bytearray()
            for byte in chunk:
                if state == "normal":
                    if byte == _IAC:
                        state = "iac"
                    else:
                        tx_out.append(byte)
                elif state == "iac":
                    if byte == _IAC:
                        tx_out.append(_IAC)
                        state = "normal"
                    elif byte in (_DO, _DONT, _WILL, _WONT):
                        cmd = byte
                        state = "opt"
                    elif byte == _SB:
                        sb_buf.clear()
                        sb_iac = False
                        state = "sb"
                    else:
                        state = "normal"
                elif state == "opt":
                    if tx_out:
                        await self.backend.send_serial_tx(self.session_id, bytes(tx_out))
                        tx_out.clear()
                    await self._handle_telnet_option(cmd, byte)
                    state = "normal"
                elif state == "sb":
                    if sb_iac:
                        sb_iac = False
                        if byte == _SE:
                            if tx_out:
                                await self.backend.send_serial_tx(self.session_id, bytes(tx_out))
                                tx_out.clear()
                            await self._handle_subnegotiation(bytes(sb_buf))
                            state = "normal"
                        elif byte == _IAC:
                            sb_buf.append(_IAC)
                        else:
                            sb_buf.append(byte)
                    elif byte == _IAC:
                        sb_iac = True
                    else:
                        sb_buf.append(byte)

            if tx_out:
                await self.backend.send_serial_tx(self.session_id, bytes(tx_out))

    async def _handle_telnet_option(self, cmd: int, opt: int) -> None:
        if cmd == _WILL:
            if opt in (_BINARY, _SGA, _COM_PORT):
                await self._send_do(opt)
            else:
                await self._send_raw(bytes([_IAC, _DONT, opt]))
        elif cmd == _DO:
            if opt in (_BINARY, _SGA, _ECHO):
                await self._send_will(opt)
            else:
                await self._send_raw(bytes([_IAC, _WONT, opt]))
        elif cmd == _WONT:
            self._remote_options[opt] = False
        elif cmd == _DONT:
            self._local_options[opt] = False

    async def _handle_subnegotiation(self, data: bytes) -> None:
        if len(data) < 2 or data[0] != _COM_PORT:
            return
        subcmd = data[1]
        arg = data[2:]

        if subcmd == _CMD_SET_BAUDRATE and len(arg) == 4:
            requested = struct.unpack("!I", arg)[0]
            if requested != 0:
                res = await self.backend.set_serial_config(self.session_id, baud=requested)
                if res.get("ok"):
                    self._baud = int(res.get("baud", requested))
            await self._send_subneg(_CMD_SET_BAUDRATE + _SRV_OFFSET, struct.pack("!I", self._baud))

        elif subcmd == _CMD_SET_DATASIZE and len(arg) == 1:
            val = arg[0]
            if val != 0:
                res = await self.backend.set_serial_config(self.session_id, data_bits=val)
                if res.get("ok"):
                    self._data_bits = int(res.get("data_bits", val))
            await self._send_subneg(_CMD_SET_DATASIZE + _SRV_OFFSET, bytes([self._data_bits]))

        elif subcmd == _CMD_SET_PARITY and len(arg) == 1:
            code = arg[0]
            if code != 0:
                parity_char = rfc.RFC2217_REVERSE_PARITY_MAP.get(code)
                if parity_char is not None:
                    res = await self.backend.set_serial_config(self.session_id, parity=parity_char)
                    if res.get("ok"):
                        self._parity = str(res.get("parity", parity_char))
            resp_code = int(rfc.RFC2217_PARITY_MAP.get(self._parity, 1))
            await self._send_subneg(_CMD_SET_PARITY + _SRV_OFFSET, bytes([resp_code]))

        elif subcmd == _CMD_SET_STOPSIZE and len(arg) == 1:
            code = arg[0]
            if code != 0:
                stop_val = rfc.RFC2217_REVERSE_STOPBIT_MAP.get(code)
                if stop_val is not None:
                    res = await self.backend.set_serial_config(self.session_id, stop_bits=float(stop_val))
                    if res.get("ok"):
                        self._stop_bits = float(res.get("stop_bits", stop_val))
            resp_code = int(rfc.RFC2217_STOPBIT_MAP.get(self._stop_bits, 1))
            await self._send_subneg(_CMD_SET_STOPSIZE + _SRV_OFFSET, bytes([resp_code]))

        elif subcmd == _CMD_SET_CONTROL and len(arg) == 1:
            ctrl = arg[0]
            reply = ctrl
            if ctrl == 0:
                reply = self._flow
            elif ctrl in (1, 2, 3):
                self._flow = ctrl
                reply = ctrl
            elif ctrl == 4:  # REQ_BREAK_STATE
                reply = 5 if self._break else 6
            elif ctrl == 5:  # BREAK_ON
                await self.backend.set_serial_control(self.session_id, break_on=True)
                self._break = True
                reply = 5
            elif ctrl == 6:  # BREAK_OFF
                await self.backend.set_serial_control(self.session_id, break_on=False)
                self._break = False
                reply = 6
            elif ctrl == 7:  # REQ_DTR
                reply = 8 if self._dtr else 9
            elif ctrl == 8:  # DTR_ON
                res = await self.backend.set_serial_control(self.session_id, dtr=True)
                if res.get("ok"):
                    self._dtr = True
                reply = 8 if self._dtr else 9
            elif ctrl == 9:  # DTR_OFF
                res = await self.backend.set_serial_control(self.session_id, dtr=False)
                if res.get("ok"):
                    self._dtr = False
                reply = 8 if self._dtr else 9
            elif ctrl == 10:  # REQ_RTS
                reply = 11 if self._rts else 12
            elif ctrl == 11:  # RTS_ON
                res = await self.backend.set_serial_control(self.session_id, rts=True)
                if res.get("ok"):
                    self._rts = True
                reply = 11 if self._rts else 12
            elif ctrl == 12:  # RTS_OFF
                res = await self.backend.set_serial_control(self.session_id, rts=False)
                if res.get("ok"):
                    self._rts = False
                reply = 11 if self._rts else 12
            await self._send_subneg(_CMD_SET_CONTROL + _SRV_OFFSET, bytes([reply]))

        elif subcmd == _CMD_SET_LINESTATE_MASK and len(arg) == 1:
            self._linestate_mask = arg[0]
            await self._send_subneg(_CMD_SET_LINESTATE_MASK + _SRV_OFFSET, bytes([self._linestate_mask]))

        elif subcmd == _CMD_SET_MODEMSTATE_MASK and len(arg) == 1:
            self._modemstate_mask = arg[0]
            await self._send_subneg(_CMD_SET_MODEMSTATE_MASK + _SRV_OFFSET, bytes([self._modemstate_mask]))

        elif subcmd == _CMD_PURGE_DATA and len(arg) == 1:
            val = arg[0]
            rx = val in (1, 3)
            tx = val in (2, 3)
            await self.backend.purge_serial(self.session_id, rx=rx, tx=tx)
            await self._send_subneg(_CMD_PURGE_DATA + _SRV_OFFSET, bytes([val]))


class Rfc2217Server:
    """Asyncio TCP server accepting RFC 2217 connections on localhost."""

    def __init__(self, host: str, port: int, backend: BackendSessionProtocol) -> None:
        self.host = host
        self.port = port
        self.backend = backend
        self._server: asyncio.AbstractServer | None = None
        self._bound_port: int | None = None
        self._next_session_id = 1
        self._clients: dict[int, _Rfc2217ClientHandler] = {}

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._on_client, self.host, self.port)
        sockets = self._server.sockets
        if sockets:
            self._bound_port = sockets[0].getsockname()[1]
        logger.info("RFC 2217 server listening on rfc2217://%s:%s", self.host, self._bound_port)

    async def close(self) -> None:
        for handler in list(self._clients.values()):
            await handler.close()
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session_id = self._next_session_id
        self._next_session_id += 1
        handler = _Rfc2217ClientHandler(session_id, reader, writer, self.backend)
        self._clients[session_id] = handler
        try:
            await handler.run()
        finally:
            self._clients.pop(session_id, None)
