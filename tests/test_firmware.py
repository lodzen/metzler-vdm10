"""Firmware identity and SDK lifecycle tests; no device access."""

import struct

import pytest

from metzler import firmware
from metzler.firmware import FirmwareGeneration, parse_device_info, read_indoor_firmware


@pytest.mark.parametrize(
    ("model", "version", "expected"),
    [
        ("VDM10-IS-POE", "V2.0.24", FirmwareGeneration.V1),
        ("VDM10-IS-B-POE", "V2.0.25", FirmwareGeneration.V2),
        ("VDM10-IS-B-POE", "V2.1.54", FirmwareGeneration.V2),
        ("VDM10-IS-B-POE", "V2.2.100 build 251203", FirmwareGeneration.V2),
        ("VDM10-VM-POE", "V2.2.56", FirmwareGeneration.UNKNOWN),
        ("VDM10-ISFAKE", "V2.1.54", FirmwareGeneration.UNKNOWN),
        ("VDM10-IS-POE", "V3.0.0", FirmwareGeneration.UNKNOWN),
        ("VDM10-IS-POE", "V2.1", FirmwareGeneration.UNKNOWN),
    ],
)
def test_classification_requires_indoor_and_numeric_firmware(model, version, expected):
    xml = (
        '<DeviceInfo xmlns="http://www.isapi.org/ver20/XMLSchema">'
        f"<model>{model}</model><firmwareVersion>{version}</firmwareVersion></DeviceInfo>"
    ).encode()
    assert parse_device_info(xml).generation is expected


def test_malformed_device_info_is_an_error():
    with pytest.raises(ValueError, match="valid XML"):
        parse_device_info(b"<DeviceInfo>")
    with pytest.raises(ValueError, match="unexpected root"):
        parse_device_info(b"<ResponseStatus/>")


def test_sdk_detection_logs_out_even_if_payload_is_invalid(monkeypatch):
    commands = []
    monkeypatch.setattr(firmware, "_sdk_login", lambda *args: (b"1234", "127.0.0.1"))

    def command(host, ip, session, cmd, body, timeout):
        commands.append((cmd, body))
        return bytes(28) + b"<broken>" if cmd == 0x117000 else bytes(12)

    monkeypatch.setattr(firmware, "_sdk_command", command)
    with pytest.raises(ValueError, match="valid XML"):
        read_indoor_firmware("127.0.0.1", "admin", "password")
    assert [cmd for cmd, _ in commands] == [0x117000, 0x10100]
    length, text_length = struct.unpack_from(">II", commands[0][1])
    assert length == text_length + 12
    assert commands[0][1][12:] == b"GET /ISAPI/System/deviceInfo?format=json\r\n"


def test_sdk_detection_surfaces_logout_failure(monkeypatch):
    monkeypatch.setattr(firmware, "_sdk_login", lambda *args: (b"1234", "127.0.0.1"))

    def command(host, ip, session, cmd, body, timeout):
        if cmd == 0x10100:
            raise RuntimeError("logout failed")
        return (
            bytes(28)
            + b"<DeviceInfo><model>VDM10-IS-POE</model><firmwareVersion>V2.0.24</firmwareVersion></DeviceInfo>"
        )

    monkeypatch.setattr(firmware, "_sdk_command", command)
    with pytest.raises(RuntimeError, match="logout failed"):
        read_indoor_firmware("127.0.0.1", "admin", "password")


def test_sdk_command_handles_fragmented_response_and_checks_status(monkeypatch):
    class Socket:
        def __init__(self):
            self.writes = b""
            self.data = struct.pack(">III", 12, 0, 1)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            self.writes = data

        def recv(self, size):
            part, self.data = self.data[: min(size, 2)], self.data[min(size, 2) :]
            return part

    sock = Socket()
    monkeypatch.setattr(firmware.socket, "create_connection", lambda *args, **kwargs: sock)
    firmware._sdk_command("127.0.0.1", "127.0.0.1", b"1234", 0x10100, b"", 1)
    assert len(sock.writes) == 0x20
    assert struct.unpack_from(">I", sock.writes, 0x0C)[0] == 0x10100
    assert sock.writes[0x14:0x18] == b"1234"
