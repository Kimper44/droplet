"""Проверки обмена заявками между отправителем и получателем."""

import errno
import json
from hashlib import sha256
from io import BytesIO
from queue import Queue

import pytest
import requests

import server
from client import file_sha256, parse_address
from errors import ProtocolError
from server import Receiver, confirm_offers, create_app


@pytest.fixture
def offer():
    """Подготовить описание пустого файла.

    Returns:
        Новый словарь для каждого теста.
    """
    return {
        "filename": "отчёт.txt",
        "size": 0,
        "sha256": sha256(b"").hexdigest(),
    }


@pytest.mark.parametrize("accept, status", [
    (True, "accepted"), (False, "declined"),
])
def test_transfer_decision(delivery, offer, accept, status):
    """Проверить согласие, отказ и запрет повторного решения.

    Args:
        delivery: Получатель и его тестовый клиент.
        offer: Описание пустого файла.
        accept: Решение получателя.
        status: Ожидаемый статус после решения.
    """
    receiver, client = delivery
    proposed = client.post("/transfers", json=offer)
    assert proposed.status_code == 201
    card = proposed.get_json()
    assert card["status"] == "pending"
    assert card["filename"] == offer["filename"]
    assert card["size"] == offer["size"]
    assert card["sha256"] == offer["sha256"]
    location = proposed.headers["Location"]
    assert client.get(location).get_json() == card

    waiting = receiver.pending()[0]
    assert waiting.id == card["id"]
    receiver.decide(waiting.id, accept=accept)
    assert receiver.pending() == []
    assert client.get(location).get_json()["status"] == status
    with pytest.raises(ProtocolError):
        receiver.decide(waiting.id, accept=not accept)
    assert client.get(location).get_json()["status"] == status


@pytest.mark.parametrize(("field", "value"), [
    ("filename", ""), ("filename", "../file"), ("filename", "dir\\file"),
    ("filename", "я" * 128), ("filename", "nul.txt"),
    ("filename", "a:b"), ("filename", "COM9.log"), ("filename", "x."),
    ("filename", "x "), ("filename", "x\x7f"), ("filename", "\ud800"),
    ("size", -1), ("size", True), ("size", "10"),
    ("sha256", "0" * 63), ("sha256", "g" * 64),
])
def test_invalid_offer(offer, field, value):
    """Проверить отказ в создании заявки с ошибочным полем.

    Args:
        offer: Корректная заявка до замены поля.
        field: Название изменяемого поля.
        value: Некорректное значение.
    """
    receiver = Receiver()
    offer[field] = value
    client = create_app(receiver).test_client()
    response = client.post("/transfers", json=offer)
    assert response.status_code == 400
    assert response.get_json()["error"]
    assert receiver.pending() == []


def test_invalid_requests():
    """Проверить корневой адрес и ошибки входящих запросов."""
    client = create_app(Receiver()).test_client()
    assert client.post("/transfers", data="hello").status_code == 415
    malformed = client.post(
        "/transfers", data="{", content_type="application/json"
    )
    assert malformed.status_code == 400
    assert client.post("/transfers", json=[]).status_code == 400
    assert client.post("/transfers", json={}).status_code == 400
    assert client.post("/transfers", json="x" * 8192).status_code == 413
    assert client.get("/transfers/unknown").status_code == 404
    assert client.get("/").get_data(as_text=True) == "Server is up and running"


@pytest.fixture
def delivery(tmp_path):
    """Собрать изолированный сервер для теста.

    Args:
        tmp_path: Временный каталог pytest.

    Returns:
        Пара из получателя и тестового HTTP-клиента.
    """
    receiver = Receiver(tmp_path / "входящие")
    client = create_app(receiver).test_client()
    return receiver, client


def propose(client, content):
    """Предложить двоичный файл через HTTP.

    Args:
        client: Тестовый HTTP-клиент.
        content: Байты предлагаемого файла.

    Returns:
        Номер созданной заявки.
    """
    offer = {
        "filename": "отчёт.bin",
        "size": len(content),
        "sha256": sha256(content).hexdigest(),
    }
    response = client.post("/transfers", json=offer)
    assert response.status_code == 201
    return response.get_json()["id"]


def upload(client, number, content):
    """Отправить тело файла в тестовом запросе.

    Args:
        client: Тестовый HTTP-клиент.
        number: Номер заявки.
        content: Байты файла.

    Returns:
        Ответ Flask на запрос PUT.
    """
    return client.put(
        f"/transfers/{number}/content", data=content,
        content_type="application/octet-stream",
        environ_overrides={"CONTENT_LENGTH": str(len(content))},
    )


@pytest.mark.parametrize("data", [b"", bytes(range(256)) * 600])
def test_save_two_files_with_same_name(delivery, data):
    """Проверить сохранение двух одноимённых файлов.

    Args:
        delivery: Получатель и его тестовый клиент.
        data: Содержимое первого файла.
    """
    receiver, client = delivery
    for content in (data, b"second"):
        number = propose(client, content)
        receiver.decide(number, accept=True)
        response = upload(client, number, content)
        assert response.status_code == 201
        assert response.get_json()["status"] == "completed"
        path = receiver.folder / number / "отчёт.bin"
        assert path.read_bytes() == content
        assert upload(client, number, content).status_code == 409
    assert len(list(receiver.folder.iterdir())) == 2


@pytest.mark.parametrize("damaged, code", [
    (b"ab", 400), (b"abcd", 400), (b"xyz", 422),
])
def test_retry_after_bad_data(delivery, damaged, code):
    """Проверить очистку и повтор после повреждённой передачи.

    Args:
        delivery: Получатель и его тестовый клиент.
        damaged: Байты с неверной длиной или суммой.
        code: Ожидаемый код ошибки.
    """
    receiver, client = delivery
    number = propose(client, b"abc")
    receiver.decide(number, accept=True)
    response = upload(client, number, damaged)
    assert response.status_code == code
    assert response.get_json()["error"]
    assert list(receiver.folder.iterdir()) == []
    status = client.get(f"/transfers/{number}").get_json()["status"]
    assert status == "accepted"
    assert upload(client, number, b"abc").status_code == 201


def test_upload_requires_consent(delivery):
    """Проверить запрет записи до согласия и после отказа.

    Args:
        delivery: Получатель и его тестовый клиент.
    """
    receiver, client = delivery
    number = propose(client, b"x")
    assert upload(client, "unknown", b"x").status_code == 404
    assert upload(client, number, b"x").status_code == 409
    receiver.decide(number, accept=False)
    assert upload(client, number, b"x").status_code == 409
    assert list(receiver.folder.iterdir()) == []


def test_failed_write_and_wrong_media_type(delivery):
    """Проверить неверный тип тела и ошибку файловой системы.

    Args:
        delivery: Получатель и его тестовый клиент.
    """
    receiver, client = delivery
    number = propose(client, b"x")
    receiver.decide(number, accept=True)
    address = f"/transfers/{number}/content"
    wrong = client.put(address, data=b"x", content_type="text/plain")
    assert wrong.status_code == 415
    receiver.folder.rmdir()
    receiver.folder.write_text("Здесь уже есть файл", encoding="utf-8")
    response = upload(client, number, b"x")
    assert response.status_code == 500
    assert receiver.get(number).status == "accepted"


def test_overlapping_upload(delivery, monkeypatch):
    """Попробовать начать вторую запись во время первой.

    Args:
        delivery: Получатель и его тестовый клиент.
        monkeypatch: Средство pytest для временной замены функции.
    """
    receiver, client = delivery
    number = propose(client, b"x")
    receiver.decide(number, accept=True)
    original = server.save_checked

    def while_receiving(stream, path, card):
        """Выполнить второй PUT до окончания первого.

        Args:
            stream: Поток первого запроса.
            path: Временный файл первой загрузки.
            card: Карточка разрешённого файла.
        """
        assert receiver.get(number).status == "receiving"
        assert upload(client, number, b"x").status_code == 409
        assert client.delete(f"/transfers/{number}").status_code == 409
        original(stream, path, card)

    monkeypatch.setattr(server, "save_checked", while_receiving)
    assert upload(client, number, b"x").status_code == 201


def test_client_file_and_local_confirmation(tmp_path):
    source = tmp_path / "билет.txt"
    source.write_text("Билет на поезд\n", encoding="utf-8")
    receiver = Receiver(tmp_path / "копии")
    inbox = Queue()
    http = create_app(receiver, inbox).test_client()
    host, port = parse_address("127.0.0.1:8000")
    base = f"http://{host}:{port}"
    offer = {
        "filename": source.name,
        "size": source.stat().st_size,
        "sha256": file_sha256(source),
    }
    response = http.post("/transfers", json=offer, base_url=base)
    assert response.status_code == 201
    location = response.headers["Location"]
    card = inbox.get_nowait()
    assert receiver.pending() == [card]
    assert http.get(location).get_json()["id"] == card.id
    receiver.decide(card.id, accept=True)
    assert http.get(location).get_json()["status"] == "accepted"

    with source.open("rb") as stream:
        url = base + location + "/content"
        headers = {"Content-Type": "application/octet-stream"}
        prepared = requests.Request(
            "PUT", url, data=stream, headers=headers
        ).prepare()
        result = http.open(
            prepared.path_url, method="PUT", headers=dict(prepared.headers),
            input_stream=prepared.body,
        )
    assert result.status_code == 201
    assert http.get(location).get_json()["status"] == "completed"
    saved = receiver.folder / card.id / source.name
    assert saved.read_bytes() == source.read_bytes()


def test_console_after_interface_decision(delivery, offer, monkeypatch):
    receiver, _ = delivery
    first = receiver.offer(offer)
    second = receiver.offer(offer)
    inbox = Queue()
    for item in (first, second, None):
        inbox.put(item)

    def answer(prompt):
        if receiver.get(first.id).status == "pending":
            receiver.decide(first.id, accept=False)
        return " ДА "

    monkeypatch.setattr("builtins.input", answer)
    confirm_offers(receiver, inbox)
    assert receiver.get(first.id).status == "declined"
    assert receiver.get(second.id).status == "accepted"


def test_interrupted_upload_can_be_retried(delivery):
    receiver, http = delivery
    number = propose(http, b"abc")
    receiver.decide(number, accept=True)
    response = http.put(
        f"/transfers/{number}/content",
        content_type="application/octet-stream",
        environ_overrides={"wsgi.input": BytesIO(b"a"), "CONTENT_LENGTH": "3"},
    )
    assert response.status_code == 400
    assert list(receiver.folder.iterdir()) == []
    assert receiver.get(number).status == "accepted"
    assert upload(http, number, b"abc").status_code == 201


def test_text_is_not_a_decision(delivery, offer):
    receiver, _ = delivery
    card = receiver.offer(offer)
    with pytest.raises(ProtocolError):
        receiver.decide(card.id, accept="нет")
    assert receiver.pending() == [card]


@pytest.mark.parametrize("accept", [False, True])
def test_cancel(delivery, accept):
    """Отправитель может отменить ожидающую и принятую заявку."""
    receiver, http = delivery
    number = propose(http, b"x")
    address = f"/transfers/{number}"
    if accept:
        receiver.decide(number, accept=True)
    response = http.delete(address)
    assert response.status_code == 200
    assert response.get_json()["status"] == "cancelled"
    assert http.get(address).get_json() == response.get_json()
    assert receiver.pending() == []
    with pytest.raises(ProtocolError, match="отменена отправителем"):
        receiver.decide(number, accept=True)
    assert http.delete(address).status_code == 409
    assert upload(http, number, b"x").status_code == 409
    assert http.delete("/transfers/unknown").status_code == 404


def test_upload_headers(delivery):
    """Проверки заголовков не должны менять карточку."""
    receiver, http = delivery
    number = propose(http, b"x")
    address = f"/transfers/{number}/content"
    receiver.decide(number, accept=True)
    assert http.put(address).status_code == 411
    assert http.put(address, data=b"x").status_code == 415
    assert upload(http, number, b"xx").status_code == 400
    assert receiver.get(number).status == "accepted"
    assert list(receiver.folder.iterdir()) == []


def test_offer_boundaries(delivery, offer):
    """Имя до 255 байт и заявка до 8192 байт разрешены."""
    receiver, http = delivery
    offer["filename"] = "я" * 127 + "a"
    offer["sha256"] = offer["sha256"].upper()
    body = json.dumps(offer).encode().ljust(8192)
    response = http.post(
        "/transfers", data=body, content_type="application/json"
    )
    assert response.status_code == 201
    assert response.json["sha256"] == offer["sha256"].lower()
    assert response.headers["Location"] == "/transfers/" + response.json["id"]
    assert len(bytes.fromhex(response.json["id"])) == 16
    wrong = http.post(
        "/transfers", data=body, content_type="application/x+json"
    )
    assert wrong.status_code == 415
    assert len(receiver.pending()) == 1


def test_no_space_at_offer(delivery, offer, monkeypatch):
    """При нехватке места пользователь не увидит заявку."""
    receiver, _ = delivery
    inbox = Queue()
    http = create_app(receiver, inbox).test_client()
    offer["size"] = 1
    usage = server.shutil.disk_usage(receiver.folder.parent)
    empty = usage._replace(free=0)
    monkeypatch.setattr(server.shutil, "disk_usage", lambda path: empty)
    response = http.post("/transfers", json=offer)
    assert response.status_code == 507
    assert response.json["error"]
    assert inbox.empty()
    assert receiver.pending() == []


def test_no_space_at_write(delivery, monkeypatch):
    """После заполнения диска временный файл удаляется."""
    receiver, http = delivery
    number = propose(http, b"x")
    receiver.decide(number, accept=True)

    def full_disk(stream, path, card):
        path.write_bytes(b"x")
        raise OSError(errno.ENOSPC, "Диск заполнен")

    with monkeypatch.context() as patch:
        patch.setattr(server, "save_checked", full_disk)
        response = upload(http, number, b"x")
    assert response.status_code == 507
    assert response.json["error"]
    assert list(receiver.folder.iterdir()) == []
    assert receiver.get(number).status == "accepted"
    assert upload(http, number, b"x").status_code == 201


def test_discovery():
    """Ответ содержит имя и фактический HTTP-порт."""
    query = {"service": "droplet", "type": "discover", "version": 1}
    data = json.dumps(query).encode()
    result = server.discovery_reply(data, "Ноутбук", 8012)
    assert json.loads(result.decode()) == {
        "service": "droplet", "type": "announce", "version": 1,
        "name": "Ноутбук", "http_port": 8012,
    }
    for field, value in (("version", True), ("version", 2),
                         ("type", "announce"), ("service", "other")):
        changed = json.dumps({**query, field: value}).encode()
        assert server.discovery_reply(changed, "Ноутбук", 8012) is None
    for invalid in (b"[]", b"x", b"\xff", data.ljust(1025)):
        assert server.discovery_reply(invalid, "Ноутбук", 8012) is None


@pytest.mark.parametrize("accept", [True, False])
def test_closed_offer(delivery, accept):
    """Закрытая заявка хранится до перезапуска и не допускает отмены."""
    receiver, http = delivery
    number = propose(http, b"")
    receiver.decide(number, accept=accept)
    if accept:
        assert upload(http, number, b"").status_code == 201
    address = f"/transfers/{number}"
    assert http.delete(address).status_code == 409
    restarted = create_app(Receiver(receiver.folder)).test_client()
    assert restarted.get(address).status_code == 404
    wrong = http.post(address)
    assert wrong.status_code == 405
    assert wrong.json["error"]
