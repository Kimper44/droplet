"""Проверки обмена заявками между отправителем и получателем."""

import errno
import json
import logging
import socket
import sys
from hashlib import sha256
from io import BytesIO
from queue import Queue
from unittest.mock import ANY, Mock, call

import pytest
import requests
from werkzeug.serving import BaseWSGIServer

import server
from errors import (
    ChecksumMismatchError,
    DropletError,
    ProtocolError,
    TransferConflict,
)
from server import Receiver, confirm_offers, create_app


@pytest.fixture
def receiver(tmp_path):
    """Создаёт получателя с отдельной папкой для теста.

    Args:
        tmp_path: Временная папка pytest.

    Returns:
        Получатель без заявок.
    """
    return Receiver(tmp_path / "входящие")


@pytest.fixture
def http(receiver):
    """Позволяет отправлять запросы без запуска сервера в сети.

    Args:
        receiver: Получатель для этого теста.

    Returns:
        Тестовый клиент Flask.
    """
    return create_app(receiver).test_client()


def make_offer(content=b"", filename="отчёт.bin"):
    """Готовит описание файла для заявки.

    Args:
        content: Байты файла. По умолчанию файл пустой.
        filename: Имя файла.

    Returns:
        Словарь с именем, размером и суммой SHA-256.
    """
    return {
        "filename": filename,
        "size": len(content),
        "sha256": sha256(content).hexdigest(),
    }


def propose(http, content):
    """Отправляет заявку без содержимого файла.

    Args:
        http: Тестовый клиент.
        content: Байты предлагаемого файла.

    Returns:
        Номер созданной заявки.
    """
    response = http.post("/transfers", json=make_offer(content))
    assert response.status_code == 201
    return response.json["id"]


def accept_file(receiver, http, content):
    """Создаёт заявку и подтверждает её от имени получателя.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        content: Байты предлагаемого файла.

    Returns:
        Номер одобренной заявки.
    """
    number = propose(http, content)
    receiver.decide(number, accept=True)
    return number


def upload(http, number, content):
    """Отправляет байты файла по номеру заявки.

    Args:
        http: Тестовый клиент.
        number: Номер заявки.
        content: Байты файла.

    Returns:
        Ответ Flask на запрос PUT.
    """
    return http.put(
        f"/transfers/{number}/content", data=content,
        content_type="application/octet-stream",
        environ_overrides={"CONTENT_LENGTH": str(len(content))},
    )


def check_retry(receiver, http, number, content):
    """Проверяет очистку папки и повторную загрузку после ошибки.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        number: Номер заявки после неудачной загрузки.
        content: Исходные байты файла.
    """
    assert list(receiver.folder.iterdir()) == []
    assert receiver.get(number).status == "accepted"
    assert http.get(f"/transfers/{number}").json["status"] == "accepted"
    assert upload(http, number, content).status_code == 201


def test_invalid_requests(http):
    """Проверяет корневой адрес и ошибки входящих запросов.

    Args:
        http: Тестовый клиент.
    """
    assert http.post("/transfers", data="hello").status_code == 415
    malformed = http.post(
        "/transfers", data="{", content_type="application/json"
    )
    assert malformed.status_code == 400
    assert http.post("/transfers", json=[]).status_code == 400
    assert http.post("/transfers", json={}).status_code == 400
    assert http.post("/transfers", json="x" * 8192).status_code == 413
    assert http.get("/transfers/unknown").status_code == 404
    assert http.get("/").text == "Server is up and running"


@pytest.mark.parametrize("accept, status", [
    (True, "accepted"), (False, "declined"),
])
def test_transfer_decision(receiver, http, accept, status):
    """Получатель может принять или отклонить заявку только один раз.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        accept: Решение получателя.
        status: Ожидаемый статус после решения.
    """
    offer = make_offer()
    proposed = http.post("/transfers", json=offer)
    assert proposed.status_code == 201
    card = proposed.json
    assert card["status"] == "pending"
    for field in offer:
        assert card[field] == offer[field]
    location = proposed.headers["Location"]
    assert http.get(location).json == card

    waiting = receiver.pending()[0]
    assert waiting.id == card["id"]
    receiver.decide(waiting.id, accept=accept)
    assert receiver.pending() == []
    assert http.get(location).json["status"] == status
    with pytest.raises(ProtocolError):
        receiver.decide(waiting.id, accept=not accept)
    assert http.get(location).json["status"] == status


@pytest.mark.parametrize("field, value", [
    ("filename", ""), ("filename", "../file"), ("filename", "dir\\file"),
    ("filename", "я" * 128), ("filename", "nul.txt"),
    ("filename", "a:b"), ("filename", "COM9.log"), ("filename", "x."),
    ("filename", "LPT1.txt"), ("filename", "prn .pdf"),
    ("filename", "x "), ("filename", "x\x7f"), ("filename", "\ud800"),
    ("size", -1), ("size", True), ("size", False), ("size", 1.0),
    ("size", "10"),
    ("sha256", "0" * 63), ("sha256", "g" * 64),
])
def test_invalid_offer(receiver, http, field, value):
    """Сервер отклоняет заявку, если одно из полей заполнено неверно.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        field: Название изменяемого поля.
        value: Некорректное значение.
    """
    offer = make_offer()
    offer[field] = value
    response = http.post("/transfers", json=offer)
    assert response.status_code == 400
    assert response.json["error"]
    assert receiver.pending() == []


def test_offer_boundaries(receiver, http):
    """Проверяет имя длиной 255 байт и заявку размером ровно 8 КиБ.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
    """
    offer = make_offer(filename="я" * 127 + "a")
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


def test_large_chunked_offer(receiver, http):
    """Предел в 8 КиБ действует и для заявки без указанного размера тела.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
    """
    body = json.dumps(make_offer()).encode().ljust(8193)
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


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_invalid_json_numbers(receiver, http, constant):
    """Проверяет, как HTTP и UDP обрабатывают недопустимые числа в JSON.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        constant: Значение, которое нельзя использовать в JSON.
    """
    offer = make_offer()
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


def test_offer_read_error(receiver, http):
    """Обрыв при чтении заявки даёт 400 и не создаёт карточку.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
    """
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


def test_no_space_at_offer(receiver, monkeypatch):
    """Если места мало, сервер отклоняет заявку до показа в консоли.

    Args:
        receiver: Получатель файла.
        monkeypatch: Подменяет результат проверки свободного места.
    """
    inbox = Queue()
    http = create_app(receiver, inbox).test_client()
    offer = make_offer(b"x")
    usage = Mock(free=0)
    monkeypatch.setattr(server.shutil, "disk_usage", Mock(return_value=usage))
    response = http.post("/transfers", json=offer)
    assert response.status_code == 507
    assert response.json["error"]
    assert inbox.empty()
    assert receiver.pending() == []


def test_text_is_not_a_decision(receiver):
    """Метод decide принимает True или False. Строка «нет» вызовет ошибку.

    Args:
        receiver: Получатель файла.
    """
    card = receiver.offer(make_offer())
    with pytest.raises(ProtocolError):
        receiver.decide(card.id, accept="нет")
    assert receiver.pending() == [card]


def test_unknown_decision(receiver):
    """Нельзя принять заявку по неизвестному номеру.

    Args:
        receiver: Получатель файла.
    """
    with pytest.raises(ProtocolError, match="заявка не найдена"):
        receiver.decide("unknown", accept=True)
    assert receiver.pending() == []


@pytest.mark.parametrize("accept", [False, True])
def test_cancel(receiver, http, accept):
    """Проверяет отмену заявки до начала загрузки.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        accept: Если True, получатель уже согласился принять файл.
    """
    number = propose(http, b"x")
    address = f"/transfers/{number}"
    if accept:
        receiver.decide(number, accept=True)
    response = http.delete(address)
    assert response.status_code == 200
    assert response.json["status"] == "cancelled"
    assert http.get(address).json == response.json
    assert receiver.pending() == []
    with pytest.raises(ProtocolError, match="отменена отправителем"):
        receiver.decide(number, accept=True)
    assert http.delete(address).status_code == 409
    assert upload(http, number, b"x").status_code == 409
    assert http.delete("/transfers/unknown").status_code == 404


@pytest.mark.parametrize("accept", [True, False])
def test_closed_offer(receiver, http, accept):
    """Закрытую заявку нельзя отменить. После перезапуска её номер исчезает.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        accept: При True файл принимают, при False от него отказываются.
    """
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


def test_upload_requires_consent(receiver, http):
    """Сервер сохраняет файл только с согласия получателя.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
    """
    number = propose(http, b"x")
    assert upload(http, "unknown", b"x").status_code == 404
    waiting = upload(http, number, b"x")
    assert waiting.status_code == 409
    assert waiting.json["error"] == "получатель ещё не подтвердил передачу"
    receiver.decide(number, accept=False)
    declined = upload(http, number, b"x")
    assert declined.status_code == 409
    assert declined.json["error"] == "получатель отклонил файл"
    assert list(receiver.folder.iterdir()) == []


def test_upload_headers(receiver, http):
    """После ошибки в заголовках заявка остаётся в статусе accepted.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
    """
    number = accept_file(receiver, http, b"x")
    address = f"/transfers/{number}/content"
    wrong = http.put(address, data=b"x", content_type="text/plain")
    assert wrong.status_code == 415
    assert http.put(address).status_code == 411
    assert http.put(address, data=b"x").status_code == 415
    assert upload(http, number, b"xx").status_code == 400
    check_retry(receiver, http, number, b"x")


@pytest.mark.parametrize("length", ["abc", "-1"])
def test_invalid_content_length(receiver, http, length):
    """Некорректная длина отклоняется до записи файла.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        length: Значение заголовка длины.
    """
    number = accept_file(receiver, http, b"x")
    response = http.put(
        f"/transfers/{number}/content", data=b"x",
        content_type="application/octet-stream",
        environ_overrides={"CONTENT_LENGTH": length},
    )
    assert response.status_code == 400
    assert response.json["error"] == "неверный Content-Length"
    check_retry(receiver, http, number, b"x")


def test_conflicting_upload_headers(receiver, http):
    """Сервер отклоняет PUT с двумя способами задания длины тела.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
    """
    number = accept_file(receiver, http, b"abc")
    address = f"/transfers/{number}/content"
    response = http.put(
        address, data=b"abc", content_type="application/octet-stream",
        headers={"Transfer-Encoding": "chunked"},
        environ_overrides={"wsgi.input_terminated": True},
    )
    assert response.status_code == 400
    assert response.json["error"]
    check_retry(receiver, http, number, b"abc")


def test_save_checked(receiver, tmp_path):
    """Проверяет запись байтов без HTTP и ошибки размера и суммы.

    Args:
        receiver: Получатель файла.
        tmp_path: Папка для файлов этой проверки.
    """
    card = receiver.offer(make_offer(b"abc"))
    path = tmp_path / "верный.bin"
    server.save_checked(BytesIO(b"abc"), path, card)
    assert path.read_bytes() == b"abc"

    with pytest.raises(ProtocolError, match="больше байтов"):
        server.save_checked(BytesIO(b"abcd"), tmp_path / "длинный.bin", card)
    with pytest.raises(ProtocolError, match="размер файла"):
        server.save_checked(BytesIO(b"ab"), tmp_path / "короткий.bin", card)
    with pytest.raises(ChecksumMismatchError):
        server.save_checked(BytesIO(b"xyz"), tmp_path / "другой.bin", card)


@pytest.mark.parametrize("data", [b"", bytes(range(256)) * 600])
def test_save_two_files_with_same_name(receiver, http, data):
    """Файлы с одинаковым именем попадают в разные папки.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        data: Содержимое первого файла.
    """
    for content in (data, b"second"):
        number = accept_file(receiver, http, content)
        response = upload(http, number, content)
        assert response.status_code == 201
        assert response.json["status"] == "completed"
        path = receiver.folder / number / "отчёт.bin"
        assert path.read_bytes() == content
        assert upload(http, number, content).status_code == 409
    assert len(list(receiver.folder.iterdir())) == 2


@pytest.mark.parametrize("damaged, code", [
    (b"ab", 400), (b"abcd", 400), (b"xyz", 422),
])
def test_retry_after_bad_data(receiver, http, damaged, code):
    """Проверяет повторную загрузку после ошибки в размере или SHA-256.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        damaged: Байты с неверной длиной или суммой.
        code: Ожидаемый код ошибки.
    """
    number = accept_file(receiver, http, b"abc")
    response = upload(http, number, damaged)
    assert response.status_code == code
    assert response.json["error"]
    check_retry(receiver, http, number, b"abc")


def test_failed_write(receiver, http):
    """Ошибка записи не отменяет согласие получателя.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
    """
    number = accept_file(receiver, http, b"x")
    receiver.folder.rmdir()
    receiver.folder.write_text("Здесь уже есть файл", encoding="utf-8")
    response = upload(http, number, b"x")
    assert response.status_code == 500
    receiver.folder.unlink()
    receiver.folder.mkdir()
    check_retry(receiver, http, number, b"x")


def test_no_space_at_write(receiver, http, monkeypatch):
    """Если диск заполнился, файл можно отправить заново после очистки.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        monkeypatch: Помогает имитировать ошибку записи на диск.
    """
    number = accept_file(receiver, http, b"x")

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
    check_retry(receiver, http, number, b"x")


def test_interrupted_upload_can_be_retried(receiver, http):
    """Проверяет повторную отправку после обрыва соединения.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
    """
    number = accept_file(receiver, http, b"abc")
    response = http.put(
        f"/transfers/{number}/content",
        content_type="application/octet-stream",
        environ_overrides={"wsgi.input": BytesIO(b"a"), "CONTENT_LENGTH": "3"},
    )
    assert response.status_code == 400
    check_retry(receiver, http, number, b"abc")


@pytest.mark.parametrize("error", [ConnectionResetError(), TimeoutError()])
def test_upload_read_error(receiver, http, error):
    """После ошибки чтения посреди файла загрузку можно повторить.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        error: Обрыв связи или истечение времени ожидания.
    """
    number = accept_file(receiver, http, b"abc")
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
    check_retry(receiver, http, number, b"abc")


def test_overlapping_upload(receiver, http, monkeypatch):
    """Во время записи нельзя отменить заявку или начать второй PUT.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        monkeypatch: Средство pytest для временной замены функции.
    """
    number = accept_file(receiver, http, b"x")
    original = server.save_checked

    def while_receiving(stream, path, card):
        """Пробует загрузить файл повторно и отменить текущую передачу.

        Args:
            stream: Поток первого запроса.
            path: Временный файл первой загрузки.
            card: Карточка разрешённого файла.
        """
        assert receiver.get(number).status == "receiving"
        assert upload(http, number, b"x").status_code == 409
        assert http.delete(f"/transfers/{number}").status_code == 409
        original(stream, path, card)

    monkeypatch.setattr(server, "save_checked", while_receiving)
    assert upload(http, number, b"x").status_code == 201


class InvalidOffer(ProtocolError):
    """Пример ошибки заявки, которой нет в списке ошибок сервера."""


@pytest.mark.parametrize("error, code", [
    (InvalidOffer("неверная заявка"), 400),
    (TransferConflict("загрузка уже идёт"), 409),
    (DropletError("другая ошибка"), 500),
])
def test_transfer_error_code(receiver, http, monkeypatch, error, code):
    """Проверяет выбор кода для разных ошибок и их наследников.

    Args:
        receiver: Получатель файла.
        http: Тестовый клиент.
        monkeypatch: Подменяет создание заявки.
        error: Исключение, которое возникнет при создании заявки.
        code: Ожидаемый код ответа.
    """
    monkeypatch.setattr(receiver, "offer", Mock(side_effect=error))
    response = http.post("/transfers", json=make_offer())
    assert response.status_code == code
    assert response.json == {"error": str(error)}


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
    offer = make_offer(source.read_bytes(), source.name)
    response = http.post("/transfers", json=offer, base_url=base)
    assert response.status_code == 201
    location = response.headers["Location"]
    card = inbox.get_nowait()
    assert receiver.pending() == [card]
    assert http.get(location).json["id"] == card.id
    receiver.decide(card.id, accept=True)
    assert http.get(location).json["status"] == "accepted"

    with source.open("rb") as stream:
        url = base + location + "/content"
        headers = {"Content-Type": "application/octet-stream"}
        request = requests.Request("PUT", url, data=stream, headers=headers)
        prepared = request.prepare()
        result = http.put(
            prepared.path_url, headers=dict(prepared.headers),
            input_stream=prepared.body,
        )
    assert result.status_code == 201
    assert http.get(location).json["status"] == "completed"
    saved = receiver.folder / card.id / source.name
    assert saved.read_bytes() == source.read_bytes()
    inbox.put(None)
    confirm_offers(receiver, inbox)
    assert str(saved) in capsys.readouterr().out


def run_console(receiver, cards):
    """Передаёт консоли список заявок и завершает её работу.

    Args:
        receiver: Получатель файла.
        cards: Карточки в порядке поступления.
    """
    inbox = Queue()
    for card in cards:
        inbox.put(card)
    inbox.put(None)
    confirm_offers(receiver, inbox)


def test_console_after_interface_decision(receiver, monkeypatch):
    """Проверяет, что консоль учитывает решение из другого интерфейса.

    Args:
        receiver: Получатель файла.
        monkeypatch: Подменяет ввод в консоли на время теста.
    """
    offer = make_offer()
    first = receiver.offer(offer)
    second = receiver.offer(offer)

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
    run_console(receiver, [first, second])
    assert receiver.get(first.id).status == "declined"
    assert receiver.get(second.id).status == "accepted"


def test_console_eof(receiver, monkeypatch):
    """Если ввод закрыт, консоль отклоняет заявку.

    Args:
        receiver: Получатель файла.
        monkeypatch: Подменяет ввод в терминале.
    """
    card = receiver.offer(make_offer())
    monkeypatch.setattr("builtins.input", Mock(side_effect=EOFError))
    run_console(receiver, [card])
    assert receiver.get(card.id).status == "declined"


def test_console_skips_cancelled(receiver, monkeypatch):
    """Консоль пропускает заявку, которую отправитель уже отменил.

    Args:
        receiver: Получатель файла.
        monkeypatch: Позволяет проверить, вызывался ли input.
    """
    card = receiver.offer(make_offer())
    receiver.cancel(card.id)
    ask = Mock(return_value="да")
    monkeypatch.setattr("builtins.input", ask)
    run_console(receiver, [card])
    ask.assert_not_called()
    assert receiver.get(card.id).status == "cancelled"


def test_discovery():
    """Ответ содержит имя и фактический HTTP-порт."""
    query = {"service": "droplet", "type": "discover", "version": 1}
    data = json.dumps(query).encode()
    result = server.discovery_reply(data, "Ноутбук", 8012)
    assert json.loads(result.decode()) == {
        "service": "droplet", "type": "announce", "version": 1,
        "name": "Ноутбук", "http_port": 8012,
    }
    invalid_fields = [
        ("version", True), ("version", 2), ("version", 1.0),
        ("type", "announce"), ("service", "other"),
    ]
    for field, value in invalid_fields:
        changed = query.copy()
        changed[field] = value
        packet = json.dumps(changed).encode()
        assert server.discovery_reply(packet, "Ноутбук", 8012) is None
    for invalid in (b"[]", b"x", b"\xff", data.ljust(1025)):
        assert server.discovery_reply(invalid, "Ноутбук", 8012) is None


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


@pytest.mark.parametrize("option, value", [
    ("--name", ""), ("--name", "   "), ("--name", "a\tb"),
    ("--name", "a\nb"), ("--name", "a\u200bb"), ("--name", "я" * 65),
    ("--port", "-1"), ("--port", "65536"),
    ("--udp-port", "0"), ("--udp-port", "65536"),
])
def test_invalid_server_options(option, value, capsys):
    """При ошибке в параметрах сервер объясняет причину и завершает запуск.

    Args:
        option: Имя параметра командной строки.
        value: Недопустимое значение.
        capsys: Читает сообщение об ошибке.
    """
    with pytest.raises(SystemExit) as error:
        server.parse_args([option, value])
    assert error.value.code == 2
    assert option in capsys.readouterr().err.splitlines()[-1]


@pytest.mark.parametrize("name", ["Ноутбук Кирилла", "я" * 64])
def test_server_options(name):
    """Проверяет имя с пробелом, граничную длину и выбор портов.

    Args:
        name: Допустимое имя устройства.
    """
    options = ["--name", name, "--port", "0", "--udp-port", "65535"]
    args = server.parse_args(options)
    assert args.name == name
    assert args.port == 0
    assert args.udp_port == 65535


def test_main(monkeypatch):
    """Проверяет параметры запуска сервера и настройку журнала.

    Args:
        monkeypatch: Подменяет запуск сервера, потока консоли и журнал.
    """
    run = Mock()
    set_level = Mock()
    monkeypatch.setattr(server, "run_server", run)
    monkeypatch.setattr(server, "Thread", Mock())
    monkeypatch.setattr(logging.getLogger("werkzeug"), "setLevel", set_level)
    server.main(["--name", "Ноутбук", "--port", "0", "--udp-port", "65535"])
    run.assert_called_once_with(ANY, "0.0.0.0", 0, 65535, "Ноутбук")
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


def test_busy_http_port(capsys, monkeypatch):
    """Занятый порт вызывает ошибку, которую может обработать интерфейс.

    В Windows с SO_REUSEADDR второй сокет может получить отказ в доступе
    вместо ошибки занятого порта.

    Args:
        capsys: Проверяет, что Werkzeug не напечатал свою ошибку.
        monkeypatch: Временно отключает SO_REUSEADDR у Werkzeug в Windows.
    """
    app = create_app(Receiver())
    if sys.platform == "win32":
        monkeypatch.setattr(BaseWSGIServer, "allow_reuse_address", False)

    with socket.socket() as busy:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            busy.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_EXCLUSIVEADDRUSE,
                1,
            )

        busy.bind(("127.0.0.1", 0))
        busy.listen()
        host, port = busy.getsockname()
        with pytest.raises(OSError, match=f"HTTP-порт {port} уже занят"):
            server.run_server(app, host, port, 0, "Ноутбук")
    assert capsys.readouterr().err == ""


def test_busy_udp_port():
    """Проверяет, что в сообщении об ошибке указан занятый UDP-порт."""
    app = create_app(Receiver())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind(("", 0))
        port = busy.getsockname()[1]
        with pytest.raises(OSError) as error:
            server.run_server(app, "127.0.0.1", 0, port, "Ноутбук")
    assert str(error.value) == f"UDP-порт {port} уже занят"
