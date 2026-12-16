"""Read and classify indoor-station firmware without registering a SIP identity."""

import hashlib
import hmac
import re
import socket
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from enum import Enum

_MAC = b"\x02\x03\x04\x05\x06\x07"
_SDK_VERSION = 0x0300209D
_LAST_V1 = (2, 0, 24)


class FirmwareGeneration(Enum):
    """Indoor hardware generation inferred from the owner's firmware rule."""

    UNKNOWN = "unknown"
    V1 = "v1"
    V2 = "v2"


@dataclass(frozen=True)
class FirmwareInfo:
    """Device-reported identity and the resulting generation hint."""

    model: str
    version: str
    generation: FirmwareGeneration


def parse_device_info(payload: bytes) -> FirmwareInfo:
    """Parse DeviceInfo XML and classify recognized indoor firmware versions."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise ValueError("device-info response is not valid XML") from exc
    if root.tag.rsplit("}", 1)[-1] != "DeviceInfo":
        raise ValueError("device-info response has an unexpected root")
    fields = {child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in root}
    model, version = fields.get("model", ""), fields.get("firmwareVersion", "")
    match = re.fullmatch(r"[vV](\d+)\.(\d+)\.(\d+)(?:\s+build\s+\d+)?", version)
    generation = FirmwareGeneration.UNKNOWN
    if re.match(r"^VDM10-IS(?:-|$)", model.upper()) and match:
        parts = tuple(int(part) for part in match.groups())
        if parts[0] == 2:
            generation = FirmwareGeneration.V1 if parts <= _LAST_V1 else FirmwareGeneration.V2
    return FirmwareInfo(model, version, generation)


def _read_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise RuntimeError(f"short SDK response: expected {size} bytes, got {len(data)}")
        data.extend(chunk)
    return bytes(data)


def _login_header(length: int, local_ip: str) -> bytearray:
    header = bytearray(0x20)
    struct.pack_into(">I", header, 0, length)
    header[4] = 0x5A
    struct.pack_into(">II", header, 0x0C, 0x10000, _SDK_VERSION)
    header[0x18:0x1C] = socket.inet_aton(local_ip)
    header[0x1C:0x20] = _MAC[:4]
    return header


def _sdk_login(host: str, user: str, password: str, timeout: float) -> tuple[bytes, str]:
    try:
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    except ImportError as exc:
        raise RuntimeError("SDK firmware detection requires the cryptography package") from exc
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    public = key.public_key().public_bytes(Encoding.DER, PublicFormat.PKCS1)
    with socket.create_connection((host, 8000), timeout=timeout) as sock:
        sock.settimeout(timeout)
        local_ip = sock.getsockname()[0]
        body = bytearray(0xC0)
        body[:2], body[2] = _MAC[4:], 0x0B
        body[0x34 : 0x34 + len(public)] = public
        sock.sendall(_login_header(0xE0, local_ip) + body)
        response = _read_exact(sock, 0x90)
        try:
            challenge = key.decrypt(response[0x10:0x90], padding.PKCS1v15()).rstrip(b"\x00")
        except ValueError as exc:
            raise RuntimeError("SDK login challenge could not be decrypted") from exc
        body = bytearray(0x34)
        body[:2], body[2] = _MAC[4:], 0x0B
        body[4:20] = hmac.new(challenge, user.encode(), hashlib.md5).digest()
        body[0x24:0x34] = hmac.new(challenge, password.encode(), hashlib.md5).digest()
        sock.sendall(_login_header(0x54, local_ip) + body)
        response = _read_exact(sock, 0x10C)
        status = struct.unpack_from(">I", response, 8)[0]
        if status != 1:
            raise RuntimeError(f"SDK login failed with status {status}")
        return response[0x10:0x14], local_ip


def _sdk_command(host: str, local_ip: str, session: bytes, command: int, body: bytes, timeout: float) -> bytes:
    header = bytearray(0x28 if command == 0x117000 else 0x20)
    struct.pack_into(">I", header, 0, len(header) + len(body))
    header[4] = 0x5A
    struct.pack_into(">I", header, 0x0C, command)
    header[0x10:0x14] = socket.inet_aton(local_ip)
    header[0x14:0x18] = session
    header[0x18:0x1E] = _MAC
    with socket.create_connection((host, 8000), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(header + body)
        first = _read_exact(sock, 4)
        total = struct.unpack(">I", first)[0]
        if not 12 <= total <= 0x100000:
            raise RuntimeError(f"invalid SDK response length {total}")
        response = first + _read_exact(sock, total - 4)
    status = struct.unpack_from(">I", response, 8)[0]
    if status != 1:
        raise RuntimeError(f"SDK command {command:#x} failed with status {status}")
    return response


def read_indoor_firmware(host: str, user: str, password: str, timeout: float = 5.0) -> FirmwareInfo:
    """Read DeviceInfo via an authenticated, read-only SDK tunnel.

    The zero checksum follows the previously verified fresh-session path.
    Unsupported authentication or firmware fails explicitly.
    """
    session, local_ip = _sdk_login(host, user, password, timeout)
    try:
        request = b"GET /ISAPI/System/deviceInfo?format=json\r\n"
        body = struct.pack(">II", len(request) + 12, len(request)) + bytes(4) + request
        response = _sdk_command(host, local_ip, session, 0x117000, body, timeout)
        if len(response) < 28:
            raise RuntimeError("short SDK device-info response")
        return parse_device_info(response[28:].rstrip(b"\x00"))
    finally:
        _sdk_command(host, local_ip, session, 0x10100, b"", timeout)
