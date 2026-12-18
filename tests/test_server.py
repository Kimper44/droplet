"""Проверки обмена заявками между отправителем и получателем."""

import errno
import json
import logging
import socket
from hashlib import sha256
from io import BytesIO
from queue import Queue
from unittest.mock import Mock, call

import pytest
import requests

import server
from errors import ChecksumMismatchError, DropletError, ProtocolError
from server import Receiver, confirm_offers, create_app


@pytest.fixture
def offer():
    """Готовит заявку на отправку пустого файла.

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
    """Получатель может принять или отклонить заявку только один раз.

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
    """Сервер отклоняет заявку, если одно из полей заполнено неверно.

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
    """Проверяет корневой адрес и ошибки входящих запросов."""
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
    """Создаёт сервер с отдельной папкой для каждого теста.

    Args:
        tmp_path: Временный каталог pytest.

    Returns:
        Пара из получателя и тестового HTTP-клиента.
    """
    receiver = Receiver(tmp_path / "входящие")
    client = create_app(receiver).test_client()
    return receiver, client


def propose(client, content):
    """Создаёт заявку по размеру и SHA-256 переданных байтов.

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
    """Отправляет байты файла по номеру заявки.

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
    """Файлы с одинаковым именем попадают в разные папки.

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
    """Проверяет повторную загрузку после ошибки в размере или SHA-256.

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
    """Сервер сохраняет файл только с согласия получателя.

    Args:
        delivery: Получатель и его тестовый клиент.
    """
    receiver, client = delivery
    number = propose(client, b"x")
    assert upload(client, "unknown", b"x").status_code == 404
    waiting = upload(client, number, b"x")
    assert waiting.status_code == 409
    assert waiting.json["error"] == "получатель ещё не подтвердил передачу"
    receiver.decide(number, accept=False)
    declined = upload(client, number, b"x")
    assert declined.status_code == 409
    assert declined.json["error"] == "получатель отклонил файл"
    assert list(receiver.folder.iterdir()) == []


def test_failed_write_and_wrong_media_type(delivery):
    """Проверяет ответы на неверный тип данных и ошибку записи.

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
    """Во время записи нельзя отменить заявку или начать второй PUT.

    Args:
        delivery: Получатель и его тестовый клиент.
        monkeypatch: Средство pytest для временной замены функции.
    """
    receiver, client = delivery
    number = propose(client, b"x")
    receiver.decide(number, accept=True)
    original = server.save_checked

    def while_receiving(stream, path, card):
        """Пробует загрузить файл повторно и отменить текущую передачу.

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


def test_client_file_and_local_confirmation(tmp_path, capsys):
    """Сравнивает файл отправителя с копией, которую сохранил сервер.

    Args:
        tmp_path: Временная папка для исходного файла и его копии.
        capsys: Читает вывод консоли получателя.
    """
    source = tmp_path / "билет.txt"
    source.write_text("Билет на поезд\n", encoding="utf-8")
    receiver = Receiver(tmp_path / "копии")
    inbox = Queue()
    http = create_app(receiver, inbox).test_client()
    base = "http://127.0.0.1:8000"
    offer = {
        "filename": source.name,
        "size": source.stat().st_size,
        "sha256": sha256(source.read_bytes()).hexdigest(),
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
    inbox.put(None)
    confirm_offers(receiver, inbox)
    assert str(saved) in capsys.readouterr().out


def test_console_after_interface_decision(delivery, offer, monkeypatch):
    """Проверяет, что консоль учитывает решение из другого интерфейса.

    Args:
        delivery: Получатель и его тестовый клиент.
        offer: Заявка на пустой файл.
        monkeypatch: Подменяет ввод в консоли на время теста.
    """
    receiver, _ = delivery
    first = receiver.offer(offer)
    second = receiver.offer(offer)
    inbox = Queue()
    for item in (first, second, None):
        inbox.put(item)

    def answer(prompt):
        """Имитирует отказ в интерфейсе, пока консоль ждёт ответа.

        Args:
            prompt: Вопрос, который программа передаёт в input.

        Returns:
            Согласие с пробелами и заглавными буквами.
        """
        if receiver.get(first.id).status == "pending":
            receiver.decide(first.id, accept=False)
        return " ДА "

    monkeypatch.setattr("builtins.input", answer)
    confirm_offers(receiver, inbox)
    assert receiver.get(first.id).status == "declined"
    assert receiver.get(second.id).status == "accepted"


def test_interrupted_upload_can_be_retried(delivery):
    """Проверяет повторную отправку после обрыва соединения.

    Args:
        delivery: Получатель и его тестовый клиент.
    """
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
    """Метод decide принимает True или False. Строка «нет» вызовет ошибку.

    Args:
        delivery: Получатель и его тестовый клиент.
        offer: Заявка на пустой файл.
    """
    receiver, _ = delivery
    card = receiver.offer(offer)
    with pytest.raises(ProtocolError):
        receiver.decide(card.id, accept="нет")
    assert receiver.pending() == [card]


@pytest.mark.parametrize("accept", [False, True])
def test_cancel(delivery, accept):
    """Проверяет отмену заявки до начала загрузки.

    Args:
        delivery: Получатель и его тестовый клиент.
        accept: Если True, получатель уже согласился принять файл.
    """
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
    """После ошибки в заголовках заявка остаётся в статусе accepted.

    Args:
        delivery: Получатель и его тестовый клиент.
    """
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
    """Проверяет имя длиной 255 байт и заявку размером ровно 8 КиБ.

    Args:
        delivery: Получатель и его тестовый клиент.
        offer: Заявка, в которой меняем имя и регистр букв в SHA-256.
    """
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
    """Если места мало, сервер отклоняет заявку до показа в консоли.

    Args:
        delivery: Получатель и его тестовый клиент.
        offer: Заявка на пустой файл.
        monkeypatch: Подменяет результат проверки свободного места.
    """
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
    """Если диск заполнился, файл можно отправить заново после очистки.

    Args:
        delivery: Получатель и его тестовый клиент.
        monkeypatch: Помогает имитировать ошибку записи на диск.
    """
    receiver, http = delivery
    number = propose(http, b"x")
    receiver.decide(number, accept=True)

    def full_disk(stream, path, card):
        """Записывает один байт и имитирует заполнение диска.

        Args:
            stream: Поток с данными файла.
            path: Путь к временному файлу.
            card: Заявка, по которой идёт загрузка.

        Raises:
            OSError: После записи первого байта место заканчивается.
        """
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
    """Закрытую заявку нельзя отменить. После перезапуска её номер исчезает.

    Args:
        delivery: Получатель и его тестовый клиент.
        accept: При True файл принимают, при False от него отказываются.
    """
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
    assert "GET" in wrong.allow
    assert "DELETE" in wrong.allow
    assert wrong.json["error"]


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_invalid_json_numbers(delivery, offer, constant):
    """Проверяет, как HTTP и UDP обрабатывают недопустимые числа в JSON.

    Args:
        delivery: Получатель и его тестовый клиент.
        offer: Заявка на пустой файл.
        constant: Значение, которое нельзя использовать в JSON.
    """
    receiver, http = delivery
    offer["extra"] = float(constant)
    response = http.post(
        "/transfers", data=json.dumps(offer), content_type="application/json"
    )
    assert response.status_code == 400
    assert response.json["error"]
    assert receiver.pending() == []

    query = {"service": "droplet", "type": "discover", "version": 1}
    query["extra"] = float(constant)
    data = json.dumps(query).encode()
    assert server.discovery_reply(data, "Ноутбук", 8000) is None


def test_console_eof(delivery, offer, monkeypatch):
    """Если ввод закрыт, консоль отклоняет заявку.

    Args:
        delivery: Получатель и тестовый клиент.
        offer: Заявка на пустой файл.
        monkeypatch: Подменяет ввод в терминале.
    """
    receiver, _ = delivery
    card = receiver.offer(offer)
    inbox = Queue()
    inbox.put(card)
    inbox.put(None)
    monkeypatch.setattr("builtins.input", Mock(side_effect=EOFError))
    confirm_offers(receiver, inbox)
    assert receiver.get(card.id).status == "declined"


def test_console_skips_cancelled(delivery, offer, monkeypatch):
    """Консоль пропускает заявку, которую отправитель уже отменил.

    Args:
        delivery: Получатель и тестовый клиент.
        offer: Заявка на пустой файл.
        monkeypatch: Позволяет проверить, вызывался ли input.
    """
    receiver, _ = delivery
    card = receiver.offer(offer)
    inbox = Queue()
    inbox.put(card)
    inbox.put(None)
    receiver.cancel(card.id)
    ask = Mock(return_value="да")
    monkeypatch.setattr("builtins.input", ask)
    confirm_offers(receiver, inbox)
    ask.assert_not_called()
    assert receiver.get(card.id).status == "cancelled"


def test_discovery_after_socket_errors():
    """После ошибок чтения и отправки сервер отвечает следующему клиенту."""
    sock = Mock()
    sock.fileno.return_value = 5
    first = ("127.0.0.1", 8002)
    second = ("127.0.0.1", 8003)
    query = b'{"service":"droplet","type":"discover","version":1}'
    sock.recvfrom.side_effect = [
        ConnectionResetError(10054, "Порт клиента закрыт"),
        (b"{}", first),
        (query, first),
        (query, second),
        OSError(errno.EBADF, "Сокет закрыт"),
    ]
    sock.sendto.side_effect = [OSError("Ошибка отправки"), None]
    server.answer_discovery(sock, "Ноутбук", 8012)
    reply = server.discovery_reply(query, "Ноутбук", 8012)
    expected = [call(reply, first), call(reply, second)]
    assert sock.sendto.call_args_list == expected


def test_offer_read_error(delivery):
    """Обрыв при чтении заявки даёт 400 и не создаёт карточку.

    Args:
        delivery: Получатель и тестовый клиент.
    """
    receiver, http = delivery
    stream = Mock()
    stream.read.side_effect = OSError("Ошибка чтения")
    response = http.post(
        "/transfers", content_type="application/json",
        environ_overrides={
            "wsgi.input": stream,
            "wsgi.input_terminated": True,
        },
    )
    assert response.status_code == 400
    assert response.json["error"]
    assert receiver.pending() == []


@pytest.mark.parametrize("error", [ConnectionResetError(), TimeoutError()])
def test_upload_read_error(delivery, error):
    """После ошибки чтения посреди файла загрузку можно повторить.

    Args:
        delivery: Получатель и тестовый клиент.
        error: Обрыв связи или истечение времени ожидания.
    """
    receiver, http = delivery
    number = propose(http, b"abc")
    receiver.decide(number, accept=True)
    stream = Mock()
    stream.read.side_effect = [b"a", error]
    response = http.put(
        f"/transfers/{number}/content",
        content_type="application/octet-stream",
        environ_overrides={
            "wsgi.input": stream,
            "wsgi.input_terminated": True,
            "CONTENT_LENGTH": "3",
        },
    )
    assert response.status_code == 400
    assert response.json["error"]
    assert list(receiver.folder.iterdir()) == []
    assert receiver.get(number).status == "accepted"
    assert upload(http, number, b"abc").status_code == 201


def test_conflicting_upload_headers(delivery):
    """Сервер отклоняет PUT с двумя способами задания длины тела.

    Args:
        delivery: Получатель и тестовый клиент.
    """
    receiver, http = delivery
    number = propose(http, b"abc")
    receiver.decide(number, accept=True)
    address = f"/transfers/{number}/content"
    response = http.put(
        address, data=b"abc", content_type="application/octet-stream",
        headers={"Transfer-Encoding": "chunked"},
        environ_overrides={"wsgi.input_terminated": True},
    )
    assert response.status_code == 400
    assert response.json["error"]
    assert receiver.get(number).status == "accepted"
    assert list(receiver.folder.iterdir()) == []


def test_save_checked(delivery, tmp_path):
    """Проверяет запись байтов без HTTP и ошибки размера и суммы.

    Args:
        delivery: Получатель и тестовый клиент.
        tmp_path: Папка для файлов этой проверки.
    """
    receiver, http = delivery
    number = propose(http, b"abc")
    card = receiver.get(number)
    path = tmp_path / "верный.bin"
    server.save_checked(BytesIO(b"abc"), path, card)
    assert path.read_bytes() == b"abc"

    with pytest.raises(ProtocolError, match="больше байтов"):
        server.save_checked(BytesIO(b"abcd"), tmp_path / "длинный.bin", card)
    with pytest.raises(ProtocolError, match="размер файла"):
        server.save_checked(BytesIO(b"ab"), tmp_path / "короткий.bin", card)
    with pytest.raises(ChecksumMismatchError):
        server.save_checked(BytesIO(b"xyz"), tmp_path / "другой.bin", card)


@pytest.mark.parametrize("length", ["abc", "-1"])
def test_invalid_content_length(delivery, length):
    """Некорректная длина отклоняется до записи файла.

    Args:
        delivery: Получатель и тестовый клиент.
        length: Значение заголовка длины.
    """
    receiver, http = delivery
    number = propose(http, b"x")
    receiver.decide(number, accept=True)
    response = http.put(
        f"/transfers/{number}/content", data=b"x",
        content_type="application/octet-stream",
        environ_overrides={"CONTENT_LENGTH": length},
    )
    assert response.status_code == 400
    assert response.json["error"] == "неверный Content-Length"
    assert receiver.get(number).status == "accepted"
    assert list(receiver.folder.iterdir()) == []


def test_unknown_decision(delivery):
    """Нельзя принять заявку по неизвестному номеру.

    Args:
        delivery: Получатель и тестовый клиент.
    """
    receiver, _ = delivery
    with pytest.raises(ProtocolError, match="заявка не найдена"):
        receiver.decide("unknown", accept=True)
    assert receiver.pending() == []


def test_large_chunked_offer(delivery, offer):
    """Предел в 8 КиБ действует и для заявки без указанного размера тела.

    Args:
        delivery: Получатель и тестовый клиент.
        offer: Заявка, которую дополняем пробелами до 8193 байт.
    """
    receiver, http = delivery
    body = json.dumps(offer).encode().ljust(8193)
    response = http.post(
        "/transfers", content_type="application/json",
        headers={"Transfer-Encoding": "chunked"},
        environ_overrides={
            "wsgi.input": BytesIO(body),
            "wsgi.input_terminated": True,
        },
    )
    assert response.request.content_length is None
    assert response.status_code == 413
    assert receiver.pending() == []


@pytest.mark.parametrize("option, value", [
    ("--name", ""), ("--name", "   "), ("--name", "a\tb"),
    ("--name", "a\nb"), ("--name", "a\u200bb"), ("--name", "я" * 65),
    ("--port", "-1"), ("--port", "65536"),
    ("--udp-port", "0"), ("--udp-port", "65536"),
])
def test_invalid_server_options(option, value, capsys, monkeypatch):
    """При ошибке в параметрах сервер объясняет причину и завершает запуск.

    Args:
        option: Имя параметра командной строки.
        value: Недопустимое значение.
        capsys: Читает сообщение об ошибке.
        monkeypatch: Подменяет запуск сети и консоли.
    """
    run = Mock()
    monkeypatch.setattr(server, "run_server", run)
    monkeypatch.setattr(server, "Thread", Mock())
    with pytest.raises(SystemExit) as error:
        server.main([option, value])
    assert error.value.code == 2
    assert option in capsys.readouterr().err.splitlines()[-1]
    run.assert_not_called()


@pytest.mark.parametrize("name", ["Ноутбук Кирилла", "я" * 64])
def test_server_options(name, monkeypatch):
    """Проверяет имя с пробелом, граничную длину и выбор портов.

    Args:
        name: Допустимое имя устройства.
        monkeypatch: Подменяет запуск сервера и ввод в терминале.
    """
    run = Mock()
    monkeypatch.setattr(server, "run_server", run)
    monkeypatch.setattr(server, "Thread", Mock())
    logger = logging.getLogger("werkzeug")
    set_level = Mock()
    monkeypatch.setattr(logger, "setLevel", set_level)
    server.main(["--name", name, "--port", "0", "--udp-port", "65535"])
    run.assert_called_once()
    assert run.call_args.args[1:] == ("0.0.0.0", 0, 65535, name)
    set_level.assert_called_once_with(logging.WARNING)


def test_server_start_error(monkeypatch, capsys):
    """Проверяет тайм-аут обработчика и сообщение при ошибке запуска.

    Args:
        monkeypatch: Подменяет создание HTTP-сервера и запуск консоли.
        capsys: Читает сообщение об ошибке.
    """
    start = Mock(side_effect=SystemExit(1))
    monkeypatch.setattr(server, "make_server", start)
    monkeypatch.setattr(server, "Thread", Mock())
    monkeypatch.setattr(logging.getLogger("werkzeug"), "setLevel", Mock())
    with pytest.raises(SystemExit) as error:
        server.main(["--name", "Ноутбук"])
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert "Не удалось запустить сервер" in message
    assert "HTTP-порт 8000" in message
    handler = start.call_args.kwargs["request_handler"]
    assert handler.timeout == 30


def test_busy_http_port(capsys):
    """Занятый порт вызывает ошибку, которую может обработать интерфейс.

    Args:
        capsys: Проверяет, что Werkzeug не напечатал свою ошибку.
    """
    app = create_app(Receiver())
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        host, port = busy.getsockname()
        with pytest.raises(OSError, match=f"HTTP-порт {port} уже занят"):
            server.run_server(app, host, port, 0, "Ноутбук")
    assert capsys.readouterr().err == ""


class InvalidOffer(ProtocolError):
    """Пример ошибки заявки, которой нет в списке ошибок сервера."""


@pytest.mark.parametrize("error, code", [
    (InvalidOffer("неверная заявка"), 400),
    (server.TransferConflict("загрузка уже идёт"), 409),
    (DropletError("другая ошибка"), 500),
])
def test_transfer_error_code(delivery, offer, monkeypatch, error, code):
    """Проверяет выбор кода для разных ошибок и их наследников.

    Args:
        delivery: Получатель и тестовый клиент.
        offer: Заявка на передачу файла.
        monkeypatch: Подменяет создание заявки.
        error: Исключение, которое возникнет при создании заявки.
        code: Ожидаемый код ответа.
    """
    receiver, http = delivery
    monkeypatch.setattr(receiver, "offer", Mock(side_effect=error))
    response = http.post("/transfers", json=offer)
    assert response.status_code == code
    assert response.json == {"error": str(error)}
