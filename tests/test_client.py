"""Тесты для модуля client."""

import hashlib
from pathlib import Path

import pytest

import client
from errors import (
    ProtocolError,
    FileReadError,
)


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("198.51.100.25:8000", ("198.51.100.25", 8000)),
        ("0.0.0.1:8000", ("0.0.0.1", 8000)),
        ("255.255.255.254:8000", ("255.255.255.254", 8000)),
        ("198.51.100.25:1", ("198.51.100.25", 1)),
        ("198.51.100.25:65535", ("198.51.100.25", 65535)),
    ]
)
def test_parse_address_ok(address, expected):
    assert client.parse_address(address) == expected


def test_parse_address_no_colon():
    with pytest.raises(ProtocolError):
        client.parse_address("198.51.100.25")


def test_parse_address_extra_colon():
    with pytest.raises(ProtocolError):
        client.parse_address("198.51.100.25:8000:8000")


@pytest.mark.parametrize(
    "address",
    [
        ":8000", "198.51.100.256:8000", "198.51.100.-1:8000",
        "198.51.100:8000", "198.51.100.x:8000", "198.51..25:8000",
        "198.51.100.025:8000", "198.51.100.25/24:8000", "localhost:8000"
    ]
)
def test_parse_address_invalid_host(address):
    with pytest.raises(ProtocolError):
        client.parse_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "198.51.100.25:", "198.51.100.25:abc", "198.51.100.25:0",
        "198.51.100.25:80000", "198.51.100.25: 8000", "198.51.100.25:+80",
        "198.51.100.25:8_000", "198.51.100.25:²",
        "198.51.100.25:" + "9" * 5000
    ]
)
def test_parse_address_invalid_port(address):
    with pytest.raises(ProtocolError):
        client.parse_address(address)


def test_file_sha256_ok(tmp_path):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    assert client.file_sha256(file) == hashlib.sha256(b"test").hexdigest()


def test_file_sha256_ok_str_path(tmp_path):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    file_str = str(file)
    assert client.file_sha256(file_str) == hashlib.sha256(b"test").hexdigest()


def test_file_sha256_large(tmp_path):
    data = b"x" * 200_000
    file = tmp_path / "file.txt"
    file.write_bytes(data)
    assert client.file_sha256(file) == hashlib.sha256(data).hexdigest()


def test_file_sha256_empty(tmp_path):
    data = b""
    file = tmp_path / "file.txt"
    file.write_bytes(data)
    assert client.file_sha256(file) == hashlib.sha256(data).hexdigest()


def test_file_sha256_missing(tmp_path):
    with pytest.raises(FileReadError):
        client.file_sha256(tmp_path / "nope.txt")


def test_file_sha256_directory(tmp_path):
    with pytest.raises(FileReadError):
        client.file_sha256(tmp_path)


def test_file_sha256_read_error(tmp_path, monkeypatch):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")

    def broken_open(self, *args, **kwargs):
        raise PermissionError(f"Отказано в доступе: {file}")

    monkeypatch.setattr(Path, "open", broken_open)

    with pytest.raises(FileReadError):
        client.file_sha256(file)


def test_parse_args_ok():
    args = client.parse_args(
        ["test1.txt", "test2.txt", "--to", "198.51.100.50:8000"]
    )
    assert args.files == [Path("test1.txt"), Path("test2.txt")]
    assert args.to == "198.51.100.50:8000"


def test_parse_args_missing_to():
    with pytest.raises(SystemExit):
        client.parse_args(["test.txt"])


def test_main_ok(tmp_path, capsys):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    code = client.main([str(file), "--to", "198.51.100.50:8000"])
    assert code == 0
    assert "file.txt" in capsys.readouterr().out


@pytest.mark.parametrize(
    "address",
    ["198.51.100.x:8000", "198.51.100.50:abc"]
)
def test_main_invalid_address(address, tmp_path, capsys):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    code = client.main([str(file), "--to", address])
    assert code == 1
    assert "Ошибка" in capsys.readouterr().err


def test_main_missing_file(tmp_path, capsys):
    file = tmp_path / "none.txt"
    code = client.main([str(file), "--to", "198.51.100.50:8000"])
    assert code == 1
    assert "Ошибка" in capsys.readouterr().err
