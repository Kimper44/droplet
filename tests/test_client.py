"""Тесты для модуля client."""

import hashlib
import io
import json
import threading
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
    NoResponseError,
    ProtocolError,
    ServerError,
    TransferCancelledError,
    TransferDeclinedError,
    TransferNotFoundError,
)

URL = "http://droplet.test/"
BASE_URL = "http://198.51.100.1:8000"
CARD_URL = BASE_URL + "/transfers/abc"


@pytest.fixture
def sample_file(tmp_path):
    """Создаёт временный файл file.txt с содержимым ``b"test"``.

    Args:
        tmp_path: Временная папка теста (встроенная фикстура pytest).

    Returns:
        Путь к созданному файлу.
    """
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    return file


@pytest.fixture
def sleeps(monkeypatch):
    """Подменяет ``time.sleep`` в клиенте, чтобы тесты не ждали.

    Args:
        monkeypatch: Встроенная фикстура pytest для подмены объектов.

    Returns:
        Список длительностей пауз, которые запросил клиент.
    """
    calls = []
    monkeypatch.setattr(client.time, "sleep", calls.append)
    return calls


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


def mock_offer(status: str) -> None:
    """Регистрирует ответы на создание заявки и запрос её статуса.

    Args:
        status: Статус, который вернёт ``GET`` заявки.
    """
    responses.post(
        BASE_URL + "/transfers",
        status=201,
        json={},
        headers={"Location": "/transfers/abc"},
    )
    responses.get(CARD_URL, json={"status": status})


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


def test_file_sha256_ok(sample_file):
    expected = hashlib.sha256(b"test").hexdigest()
    assert client.file_sha256(sample_file) == expected


def test_file_sha256_ok_str_path(sample_file):
    file_str = str(sample_file)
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


def test_file_sha256_read_error(sample_file, monkeypatch):
    def broken_open(self, *args, **kwargs):
        raise PermissionError(f"Отказано в доступе: {sample_file}")

    monkeypatch.setattr(Path, "open", broken_open)

    with pytest.raises(FileReadError):
        client.file_sha256(sample_file)


def test_parse_args_ok():
    args = client.parse_args(
        ["test1.txt", "test2.txt", "--to", "198.51.100.50:8000"]
    )
    assert args.files == [Path("test1.txt"), Path("test2.txt")]
    assert args.to == "198.51.100.50:8000"


def test_parse_args_missing_to():
    with pytest.raises(SystemExit):
        client.parse_args(["test.txt"])


def test_main_ok(sample_file, monkeypatch, capsys):
    calls = []

    def fake_send(base_url, path):
        calls.append((base_url, path))

    monkeypatch.setattr(client, "send_with_progress", fake_send)

    code = client.main(
        [str(sample_file), str(sample_file), "--to", "198.51.100.50:8000"]
    )
    assert code == 0
    assert calls == [("http://198.51.100.50:8000", sample_file)] * 2
    assert "Отправлено файлов: 2 из 2" in capsys.readouterr().out


@pytest.mark.parametrize(
    "address",
    ["198.51.100.x:8000", "198.51.100.50:abc"]
)
def test_main_invalid_address(address, sample_file, capsys):
    code = client.main([str(sample_file), "--to", address])
    assert code == 1
    assert "Ошибка" in capsys.readouterr().err


def test_main_missing_file(tmp_path, capsys):
    file = tmp_path / "none.txt"
    code = client.main([str(file), "--to", "198.51.100.50:8000"])
    assert code == 1
    assert "Ошибка" in capsys.readouterr().err


def test_main_one_file_failed(monkeypatch, capsys):
    def fake_send(base_url, path):
        if path.name == "bad.txt":
            raise TransferDeclinedError("получатель отклонил файл")

    monkeypatch.setattr(client, "send_with_progress", fake_send)

    code = client.main(
        ["bad.txt", "good.txt", "--to", "198.51.100.50:8000"]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "Ошибка: получатель отклонил файл" in captured.err
    assert "Отправлено файлов: 1 из 2" in captured.out


def test_main_interrupted(monkeypatch, capsys):
    calls = []

    def fake_send(base_url, path):
        calls.append(path.name)
        raise KeyboardInterrupt()

    monkeypatch.setattr(client, "send_with_progress", fake_send)

    code = client.main(["a.txt", "b.txt", "--to", "198.51.100.50:8000"])
    assert code == 1
    assert calls == ["a.txt"]
    assert "Отправка прервана" in capsys.readouterr().err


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
def test_create_transfer_ok(sample_file):
    sha256 = "0" * 64
    responses.post(
        BASE_URL + "/transfers",
        status=201,
        json={},
        headers={"Location": "/transfers/abc"},
    )
    card_url = client.create_transfer(BASE_URL, sample_file, sha256)
    assert card_url == CARD_URL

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
def test_create_transfer_connection_error(error, sample_file):
    responses.post(BASE_URL + "/transfers", body=error())
    with pytest.raises(ConnectionLostError):
        client.create_transfer(BASE_URL, sample_file, "0" * 64)


@responses.activate
def test_create_transfer_server_error(sample_file):
    responses.post(
        BASE_URL + "/transfers",
        status=507,
        json={"error": "недостаточно места на сервере"},
    )
    with pytest.raises(InsufficientStorageError):
        client.create_transfer(BASE_URL, sample_file, "0" * 64)


@responses.activate
def test_create_transfer_no_location(sample_file):
    responses.post(BASE_URL + "/transfers", status=201, json={})
    with pytest.raises(ProtocolError):
        client.create_transfer(BASE_URL, sample_file, "0" * 64)


@responses.activate
def test_create_transfer_missing_file(tmp_path):
    file = tmp_path / "none.txt"
    with pytest.raises(FileReadError):
        client.create_transfer(BASE_URL, file, "0" * 64)


def test_read_status_ok():
    response = fake_response(200, json={"status": "accepted"})
    assert client.read_status(response) == "accepted"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": "<html>"},
        {"body": ""},
        {"json": [1, 2]},
        {"json": {}},
        {"json": {"status": 5}},
        {"json": {"status": None}},
    ]
)
def test_read_status_invalid_body(kwargs):
    response = fake_response(200, **kwargs)
    with pytest.raises(ProtocolError):
        client.read_status(response)


@responses.activate
def test_cancel_transfer_ok():
    responses.delete(CARD_URL, status=200, json={"status": "cancelled"})
    assert client.cancel_transfer(CARD_URL) is True
    assert len(responses.calls) == 1
    assert responses.calls[0].request.method == "DELETE"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": 404, "json": {"error": "ошибка"}},
        {"status": 409, "json": {"error": "ошибка"}},
        {"body": requests.exceptions.ConnectionError()},
        {"body": requests.exceptions.ReadTimeout()},
    ]
)
@responses.activate
def test_cancel_transfer_failed(kwargs):
    responses.delete(CARD_URL, **kwargs)
    assert client.cancel_transfer(CARD_URL) is False


@responses.activate
def test_wait_for_decision_accepted(sleeps):
    responses.get(CARD_URL, json={"status": "pending"})
    responses.get(CARD_URL, json={"status": "pending"})
    responses.get(CARD_URL, json={"status": "accepted"})
    client.wait_for_decision(CARD_URL)
    assert sleeps == [client.POLL_INTERVAL] * 2


@pytest.mark.parametrize(
    ("kwargs", "error_class"),
    [
        ({"json": {"status": "declined"}}, TransferDeclinedError),
        ({"json": {"status": "cancelled"}}, ProtocolError),
        ({"json": {"status": "receiving"}}, ProtocolError),
        ({"json": {"status": "completed"}}, ProtocolError),
        ({"json": {"status": "abc"}}, ProtocolError),
        ({"status": 404, "json": {"error": "нет"}}, TransferNotFoundError),
        ({"body": requests.exceptions.ConnectionError()}, ConnectionLostError),
    ]
)
@responses.activate
def test_wait_for_decision_errors(kwargs, error_class, sleeps):
    responses.get(CARD_URL, **kwargs)
    with pytest.raises(error_class):
        client.wait_for_decision(CARD_URL)
    methods = [call.request.method for call in responses.calls]
    assert "DELETE" not in methods


@responses.activate
def test_wait_for_decision_timeout(sleeps, monkeypatch):
    clock = iter([0, 0, client.DECISION_TIMEOUT + 1])
    monkeypatch.setattr(client.time, "monotonic", lambda: next(clock))
    responses.get(CARD_URL, json={"status": "pending"})
    responses.delete(CARD_URL, json={"status": "cancelled"})
    with pytest.raises(NoResponseError):
        client.wait_for_decision(CARD_URL)
    methods = [call.request.method for call in responses.calls]
    assert methods == ["GET", "DELETE"]


@responses.activate
def test_wait_for_decision_cancelled(sleeps):
    event = threading.Event()
    event.set()
    with pytest.raises(TransferCancelledError):
        client.wait_for_decision(CARD_URL, event)
    assert len(responses.calls) == 0


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        (10, 10),
        (-1, client.CHUNK_SIZE),
        (client.CHUNK_SIZE * 2, client.CHUNK_SIZE),
    ]
)
def test_progress_reader_read(requested, expected):
    data = b"x" * (client.CHUNK_SIZE * 3)
    calls = []
    reader = client.ProgressReader(io.BytesIO(data), len(data), calls.append)
    assert len(reader.read(requested)) == expected
    assert calls == [expected]


def test_progress_reader_end():
    calls = []
    reader = client.ProgressReader(io.BytesIO(b""), 0, calls.append)
    assert reader.read() == b""
    assert calls == []


def test_progress_reader_no_callback():
    reader = client.ProgressReader(io.BytesIO(b"test"), 4)
    assert reader.read() == b"test"


@responses.activate
def test_upload_content_ok(sample_file):
    responses.put(
        CARD_URL + "/content",
        status=201,
        json={"status": "completed"},
    )
    calls = []
    client.upload_content(CARD_URL, sample_file, calls.append)
    sent = responses.calls[0].request
    assert sent.headers["Content-Type"] == "application/octet-stream"
    assert sent.headers["Content-Length"] == "4"
    assert sent.body == b"test"
    assert calls == [4]


@pytest.mark.parametrize(
    ("kwargs", "error_class"),
    [
        ({"status": 422, "json": {"error": "сумма"}}, ChecksumMismatchError),
        ({"status": 507, "json": {"error": "диск"}}, InsufficientStorageError),
        ({"status": 409, "json": {"error": "статус"}}, ServerError),
        ({"status": 201, "json": {"status": "accepted"}}, ProtocolError),
        ({"body": requests.exceptions.ConnectionError()}, ConnectionLostError),
    ]
)
@responses.activate
def test_upload_content_errors(kwargs, error_class, sample_file):
    responses.put(CARD_URL + "/content", **kwargs)
    with pytest.raises(error_class):
        client.upload_content(CARD_URL, sample_file)


@responses.activate
def test_upload_content_missing_file(tmp_path):
    with pytest.raises(FileReadError):
        client.upload_content(CARD_URL, tmp_path / "none.txt")
    assert len(responses.calls) == 0


@pytest.mark.parametrize("cancel_event", [None, threading.Event()])
def test_check_cancelled_not_set(cancel_event):
    client.check_cancelled(cancel_event)


def test_check_cancelled_set():
    event = threading.Event()
    event.set()
    with pytest.raises(TransferCancelledError):
        client.check_cancelled(event)


def test_start_stage_ok():
    stages = []
    client.start_stage("Этап…", stages.append, None)
    assert stages == ["Этап…"]


def test_start_stage_cancelled():
    stages = []
    event = threading.Event()
    event.set()
    with pytest.raises(TransferCancelledError):
        client.start_stage("Этап…", stages.append, event)
    assert stages == []


@responses.activate
def test_send_file_ok(sample_file, sleeps):
    mock_offer("accepted")
    responses.put(
        CARD_URL + "/content",
        status=201,
        json={"status": "completed"},
    )

    stages, progress = [], []
    client.send_file(
        BASE_URL,
        sample_file,
        on_progress=progress.append,
        on_stage=stages.append,
    )

    assert stages == [
        "Вычисление SHA-256…",
        "Создание заявки…",
        "Ожидание решения получателя…",
        "Отправка…",
    ]
    assert progress == [4]
    methods = [call.request.method for call in responses.calls]
    assert methods == ["POST", "GET", "PUT"]


@responses.activate
def test_send_file_cancelled_before_start(sample_file):
    event = threading.Event()
    event.set()
    with pytest.raises(TransferCancelledError):
        client.send_file(BASE_URL, sample_file, cancel_event=event)
    assert len(responses.calls) == 0


@responses.activate
def test_send_file_cancelled_during_upload(sample_file, sleeps):
    mock_offer("accepted")
    responses.put(
        CARD_URL + "/content",
        status=201,
        json={"status": "completed"},
    )
    responses.delete(CARD_URL, status=200, json={"status": "cancelled"})
    event = threading.Event()

    def cancel_on_upload(text):
        if text == "Отправка…":
            event.set()

    with pytest.raises(TransferCancelledError):
        client.send_file(
            BASE_URL,
            sample_file,
            cancel_event=event,
            on_stage=cancel_on_upload,
        )
    methods = [call.request.method for call in responses.calls]
    assert methods == ["POST", "GET", "DELETE"]


@responses.activate
def test_send_file_declined(sample_file, sleeps):
    mock_offer("declined")
    with pytest.raises(TransferDeclinedError):
        client.send_file(BASE_URL, sample_file)
    methods = [call.request.method for call in responses.calls]
    assert "DELETE" not in methods


@pytest.mark.parametrize(
    ("kwargs", "error_class"),
    [
        ({"status": 422, "json": {"error": "сумма"}}, ChecksumMismatchError),
        ({"status": 507, "json": {"error": "диск"}}, InsufficientStorageError),
        ({"body": requests.exceptions.ConnectionError()}, ConnectionLostError),
    ]
)
@responses.activate
def test_send_file_failed(kwargs, error_class, sample_file, sleeps):
    mock_offer("accepted")
    responses.put(CARD_URL + "/content", **kwargs)
    responses.delete(CARD_URL, status=200, json={"status": "cancelled"})
    with pytest.raises(error_class):
        client.send_file(BASE_URL, sample_file)
    methods = [call.request.method for call in responses.calls]
    assert methods[-1] == "DELETE"
    assert sleeps == []


@responses.activate
def test_send_file_cancel_retry(sample_file, sleeps):
    mock_offer("accepted")
    responses.put(
        CARD_URL + "/content",
        status=422,
        json={"error": "сумма"},
    )
    responses.delete(CARD_URL, status=409, json={"error": "receiving"})
    responses.delete(CARD_URL, status=200, json={"status": "cancelled"})
    with pytest.raises(ChecksumMismatchError):
        client.send_file(BASE_URL, sample_file)
    methods = [call.request.method for call in responses.calls]
    assert methods == ["POST", "GET", "PUT", "DELETE", "DELETE"]
    assert sleeps == [client.POLL_INTERVAL]


@responses.activate
def test_send_file_keyboard_interrupt(sample_file, sleeps, monkeypatch):
    mock_offer("accepted")
    responses.delete(CARD_URL, status=200, json={"status": "cancelled"})

    def interrupted_upload(*args):
        raise KeyboardInterrupt()

    monkeypatch.setattr(client, "upload_content", interrupted_upload)

    with pytest.raises(KeyboardInterrupt):
        client.send_file(BASE_URL, sample_file)
    methods = [call.request.method for call in responses.calls]
    assert methods == ["POST", "GET", "DELETE"]


@responses.activate
def test_send_with_progress_ok(sample_file, sleeps, capsys):
    mock_offer("accepted")
    responses.put(
        CARD_URL + "/content",
        status=201,
        json={"status": "completed"},
    )
    client.send_with_progress(BASE_URL, sample_file)
    err = capsys.readouterr().err
    assert "100%" in err
    assert "Отправка…" in err


@responses.activate
def test_send_with_progress_declined(sample_file, sleeps):
    mock_offer("declined")
    with pytest.raises(TransferDeclinedError):
        client.send_with_progress(BASE_URL, sample_file)


@responses.activate
def test_send_with_progress_missing_file(tmp_path):
    with pytest.raises(FileReadError):
        client.send_with_progress(BASE_URL, tmp_path / "none.txt")
