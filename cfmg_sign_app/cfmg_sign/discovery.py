"""Read-only Huidu identity and status probe for a single LAN address."""

import argparse
import asyncio
import json
import re
import socket
import struct
from dataclasses import asdict, replace

from .controller import ControllerError, HuiduController
from .sdk1 import SDK1_PORT, Sdk1Controller

_UDP_VERSION = 0x01000005
_SEARCH_REPLY = struct.Struct("<IH15sI")


async def query_udp_identity(host: str, port: int, timeout: float) -> dict[str, str | int]:
    """Send the vendor's read-only UDP search to one IP and accept replies from that peer."""
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.setblocking(False)
        try:
            async with asyncio.timeout(timeout):
                await loop.sock_connect(probe, (host, port))
                await loop.sock_sendall(probe, struct.pack("<IH", _UDP_VERSION, 0x1001))
                reply = await loop.sock_recv(probe, _SEARCH_REPLY.size + 1)
        except (TimeoutError, OSError):
            return {"error": "UDP discovery received no reply from the target peer."}
    if len(reply) == _SEARCH_REPLY.size:
        version, command, raw_id, counter = _SEARCH_REPLY.unpack(reply)
        device_id, _, padding = raw_id.partition(b"\0")
        if (
            version == _UDP_VERSION and command == 0x1002 and not padding.strip(b"\0")
            and re.fullmatch(rb"[A-Za-z0-9][A-Za-z0-9._-]{0,14}", device_id)
        ):
            return {"device_id": device_id.decode("ascii"), "config_change_counter": counter}
    return {"error": "UDP discovery reply did not match the documented identity format."}


async def _discover(args: argparse.Namespace) -> tuple[dict, bool]:
    controller_type = Sdk1Controller if args.protocol == "sdk1" else HuiduController
    controller = controller_type(args.host, args.port, timeout=args.timeout, retries=0)
    status = await controller.status()
    program_error = None
    if args.current_program and isinstance(controller, Sdk1Controller) and status.online:
        try:
            name = await controller.current_program_name()
            status = replace(
                status, current_program_name=name, read_queries=(*status.read_queries, "GetScreenInfo"),
            )
        except ControllerError as exc:
            program_error = str(exc)
    result = asdict(status)
    result["capabilities"] = sorted(status.capabilities)
    result["target"] = {"host": args.host, "port": args.port}
    if program_error:
        result["current_program_error"] = program_error
    if args.udp_identity:
        result["udp_identity"] = await query_udp_identity(args.host, args.port, min(args.timeout, 2.0))
    return result, status.online and program_error is None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Private LAN IPv4 address of your sign controller")
    parser.add_argument("--protocol", choices=("sdk1", "sdk2"), default="sdk2")
    parser.add_argument("--port", type=int, help="TCP port. Defaults to 9527 for SDK 1.0 or 10001 for SDK 2.0.")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--udp-identity", action="store_true", help="Also try a single unicast UDP identity query.")
    parser.add_argument(
        "--current-program", action="store_true", help="Also query the current program name in a separate SDK 1.0 session.",
    )
    args = parser.parse_args()
    if args.port is None:
        args.port = SDK1_PORT if args.protocol == "sdk1" else 10001
    if args.protocol == "sdk1" and args.udp_identity:
        parser.error("--udp-identity applies to SDK 2.0 only.")
    if args.protocol != "sdk1" and args.current_program:
        parser.error("--current-program applies to SDK 1.0 only.")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not 0 < args.timeout <= 60:
        parser.error("--timeout must be greater than zero and at most 60 seconds")
    result, success = asyncio.run(_discover(args))
    print(json.dumps(result, indent=2))
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
