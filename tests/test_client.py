"""Тесты для модуля client."""

import hashlib
import json
from pathlib import Path

import pytest
import requests
import responses

import client
from errors import (
    ChecksumMismatchError,
    ConnectionLostError,
    FileReadError,
    InsufficientStorageError,
    ProtocolError,
    ServerError,
    TransferNotFoundError,
)

URL = "http://droplet.test/"
BASE_URL = "http://198.51.100.1:8000"


def fake_response(status: int, **kwargs) -> requests.Response:
    """Создаёт ответ сервера с заданным кодом и телом без обращения к сети.

    Запрос перехватывается библиотекой ``responses``, поэтому функция
    возвращает настоящий объект ``requests.Response``, как при работе
    с сервером.

    Args:
        status: HTTP-код ответа, например 200 или 404.
        **kwargs: Тело ответа для ``responses``: ``json=`` для JSON
            или ``body=`` для произвольного текста.

    Returns:
        Ответ сервера с указанными кодом и телом.
    """
    with responses.RequestsMock() as mock:
        mock.get(URL, status=status, **kwargs)
        return requests.get(URL)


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
        ":8000",
        "198.51.100.256:8000",
        "198.51.100.-1:8000",
        "198.51.100:8000",
        "198.51.100.x:8000",
        "198.51..25:8000",
        "198.51.100.025:8000",
        "198.51.100.25/24:8000",
        "localhost:8000",
    ]
)
def test_parse_address_invalid_host(address):
    with pytest.raises(ProtocolError):
        client.parse_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "198.51.100.25:",
        "198.51.100.25:abc",
        "198.51.100.25:0",
        "198.51.100.25:80000",
        "198.51.100.25: 8000",
        "198.51.100.25:+80",
        "198.51.100.25:8_000",
        "198.51.100.25:²",  # isdigit() считает «²» цифрой
        "198.51.100.25:" + "9" * 5000,  # защита от огромного int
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


def test_error_text_ok():
    response = fake_response(400, json={"error": "некорректное имя"})
    assert client.error_text(response) == "некорректное имя"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": "<html>"},
        {"body": ""},
        {"json": [1, 2]},
        {"json": {"error": 5}},
        {"json": {"error": "  "}},
        {"json": {}},
        {"json": None},
    ]
)
def test_error_text_invalid_body(kwargs):
    response = fake_response(500, **kwargs)
    assert "500" in client.error_text(response)


@pytest.mark.parametrize("status", [200, 201])
def test_check_response_ok(status):
    client.check_response(fake_response(status))


@pytest.mark.parametrize(
    ("status", "error_class"),
    [
        (404, TransferNotFoundError),
        (422, ChecksumMismatchError),
        (507, InsufficientStorageError),
    ]
)
def test_check_response_known_errors(status, error_class):
    with pytest.raises(error_class):
        client.check_response(fake_response(status))


def test_check_response_unknown_error():
    response = fake_response(400, json={"error": "некорректное имя"})
    with pytest.raises(ServerError) as exc_info:
        client.check_response(response)
    assert str(exc_info.value) == "некорректное имя"


def test_check_response_protocol_text():
    response = fake_response(
        422,
        json={"error": "Сумма SHA-256 отличается от заявки."}
    )
    with pytest.raises(ChecksumMismatchError) as exc_info:
        client.check_response(response)
    assert str(exc_info.value) == client.ERRORS_BY_STATUS[422][1]


@responses.activate
def test_create_transfer_ok(tmp_path):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    sha256 = "0" * 64
    responses.post(
        BASE_URL + "/transfers",
        status=201,
        json={},
        headers={"Location": "/transfers/abc"},
    )
    card_url = client.create_transfer(BASE_URL, file, sha256)
    assert card_url == BASE_URL + "/transfers/abc"

    sent = responses.calls[0].request
    assert json.loads(sent.body) == {
        "filename": "file.txt",
        "size": 4,
        "sha256": sha256,
    }
    assert sent.headers["Content-Type"] == "application/json"


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError,
        requests.exceptions.ConnectTimeout,
        requests.exceptions.ReadTimeout,
    ]
)
@responses.activate
def test_create_transfer_connection_error(error, tmp_path):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    responses.post(BASE_URL + "/transfers", body=error())
    with pytest.raises(ConnectionLostError):
        client.create_transfer(BASE_URL, file, "0" * 64)


@responses.activate
def test_create_transfer_server_error(tmp_path):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    responses.post(
        BASE_URL + "/transfers",
        status=507,
        json={"error": "недостаточно места на сервере"},
    )
    with pytest.raises(InsufficientStorageError):
        client.create_transfer(BASE_URL, file, "0" * 64)


@responses.activate
def test_create_transfer_no_location(tmp_path):
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    responses.post(BASE_URL + "/transfers", status=201, json={})
    with pytest.raises(ProtocolError):
        client.create_transfer(BASE_URL, file, "0" * 64)


@responses.activate
def test_create_transfer_missing_file(tmp_path):
    file = tmp_path / "none.txt"
    with pytest.raises(FileReadError):
        client.create_transfer(BASE_URL, file, "0" * 64)
