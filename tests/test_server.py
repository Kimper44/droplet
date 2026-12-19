"""Проверки сервера Droplet."""

import json
import socket
from hashlib import sha256

import pytest
from werkzeug.serving import BaseWSGIServer

from errors import ProtocolError
from server import Receiver, create_app, discovery_reply, run_server


def make_client(folder):
    """Создаёт получателя и клиента, который обращается к нему без сети.

    Args:
        folder: Временная папка для полученных файлов.

    Returns:
        Получатель и тестовый клиент Flask.
    """
    receiver = Receiver(folder)
    return receiver, create_app(receiver).test_client()


def make_offer(data):
    """Составляет заявку.

    Args:
        data: Содержимое файла в байтах.

    Returns:
        Имя, размер и контрольная сумма.
    """
    checksum = sha256(data).hexdigest()
    return {"filename": "отчёт.txt", "size": len(data), "sha256": checksum}


def upload(http, address, data):
    """Отправляет содержимое по адресу заявки.

    Args:
        http: Тестовый клиент.
        address: Адрес из заголовка Location.
        data: Байты файла.

    Returns:
        Ответ сервера.
    """
    # Без явного размера Flask убирает Content-Length у пустого файла.
    return http.put(address + "/content", data=data,
                    content_type="application/octet-stream",
                    environ_overrides={"CONTENT_LENGTH": str(len(data))})


@pytest.mark.parametrize("data", [b"", b"abc", b"x" * 100000])
def test_receive(tmp_path, data):
    """Проверяет передачу до согласия, после него и при повторе.

    Args:
        tmp_path: Пустая папка для теста.
        data: Пустой файл, маленький файл или файл больше одного блока.
    """
    receiver, http = make_client(tmp_path)
    response = http.post("/transfers", json=make_offer(data))
    assert response.status_code == 201
    address = response.headers["Location"]
    card = receiver.pending()[0]
    assert http.get(address).json["status"] == "pending"
    assert upload(http, address, data).status_code == 409
    receiver.decide(card.id, accept=True)
    assert upload(http, address, data).status_code == 201
    assert http.get(address).json["status"] == "completed"
    path = tmp_path / card.id / card.filename
    assert path.read_bytes() == data
    assert upload(http, address, data).status_code == 409


@pytest.mark.parametrize("field, value", [
    ("filename", "../x"), ("filename", "nul.txt"), ("filename", ""),
    ("filename", "dir\\file"), ("filename", "a:b"), ("filename", "x."),
    ("filename", "я" * 128), ("filename", "COM9.log"), ("filename", "x "),
    ("filename", "LPT1.txt"), ("filename", "prn .pdf"),
    ("filename", "x\x7f"), ("filename", "\ud800"), ("filename", "CONIN$"),
    ("size", -1), ("size", True), ("size", False), ("size", 1.0),
    ("size", "10"), ("sha256", "0" * 63), ("sha256", "g" * 64),
])
def test_bad_offer(tmp_path, field, value):
    """Проверяет отказ при неверных данных.

    Args:
        tmp_path: Пустая папка для теста.
        field: Поле заявки.
        value: Неверное значение.
    """
    receiver, http = make_client(tmp_path)
    data = make_offer(b"abc")
    data[field] = value
    response = http.post("/transfers", json=data)
    assert response.status_code == 400
    assert response.json["error"]
    assert receiver.pending() == []


@pytest.mark.parametrize("data, code", [(b"ab", 400), (b"xyz", 422)])
def test_retry(tmp_path, data, code):
    """Проверяет повтор после ошибки размера или суммы.

    Args:
        tmp_path: Пустая папка для теста.
        data: Повреждённые байты.
        code: Ожидаемый код HTTP.
    """
    receiver, http = make_client(tmp_path)
    card = receiver.offer(make_offer(b"abc"))
    receiver.decide(card.id, accept=True)
    address = f"/transfers/{card.id}"
    assert upload(http, address, data).status_code == code
    assert list(tmp_path.iterdir()) == []
    assert receiver.get(card.id).status == "accepted"
    assert upload(http, address, b"abc").status_code == 201


def test_cancel(tmp_path):
    """Проверяет отмену отправителем.

    Args:
        tmp_path: Пустая папка для теста.
    """
    receiver, http = make_client(tmp_path)
    card = receiver.offer(make_offer(b"abc"))
    address = f"/transfers/{card.id}"
    assert http.delete(address).json["status"] == "cancelled"
    with pytest.raises(ProtocolError):
        receiver.decide(card.id, accept=True)
    assert upload(http, address, b"abc").status_code == 409


def test_no_space(tmp_path):
    """Предлагает файл, который заведомо больше свободного места.

    Args:
        tmp_path: Пустая папка для теста.
    """
    receiver, http = make_client(tmp_path)
    data = make_offer(b"x")
    data["size"] = 10 ** 30
    response = http.post("/transfers", json=data)
    assert response.status_code == 507
    assert receiver.pending() == []


def test_discovery():
    """Правильный UDP-запрос получает ответ, неверная версия игнорируется."""
    query = {"service": "droplet", "type": "discover", "version": 1}
    reply = discovery_reply(json.dumps(query).encode(), "Ноутбук", 8000)
    expected = {"service": "droplet", "type": "announce", "version": 1,
                "name": "Ноутбук", "http_port": 8000}
    assert json.loads(reply) == expected
    query["version"] = True
    assert discovery_reply(json.dumps(query).encode(), "Ноутбук", 8000) is None


def test_busy_http_port(tmp_path, monkeypatch):
    """Проверяет запуск на занятом порте HTTP.

    Args:
        tmp_path: Пустая папка для теста.
        monkeypatch: Отключает повторное использование порта в Windows.
    """
    app = create_app(Receiver(tmp_path))
    with socket.socket() as busy:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            monkeypatch.setattr(BaseWSGIServer, "allow_reuse_address", False)
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        host, port = busy.getsockname()
        with pytest.raises(OSError, match=f"HTTP-порт {port} уже занят"):
            run_server(app, host, port, 0, "Ноутбук")


def test_busy_udp_port(tmp_path):
    """Проверяет запуск на занятом порте UDP.

    Args:
        tmp_path: Пустая папка для теста.
    """
    app = create_app(Receiver(tmp_path))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind(("", 0))
        port = busy.getsockname()[1]
        with pytest.raises(OSError, match=f"UDP-порт {port} уже занят"):
            run_server(app, "127.0.0.1", 0, port, "Ноутбук")
