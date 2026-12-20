"""Приём файлов по HTTP и поиск получателя по UDP."""

import argparse
import dataclasses
import errno
import hashlib
import json
import logging
import ntpath
import os
import shutil
import socket
import sys
import time
from contextlib import redirect_stderr
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Lock, Thread

import flask
from werkzeug.exceptions import ClientDisconnected, HTTPException
from werkzeug.serving import WSGIRequestHandler, make_server

import errors

BLOCK_SIZE = 64 * 1024
MAX_OFFER = 8 * 1024


def reject_constant(value):
    """Отклоняет числа, которые не входят в стандарт JSON.

    Args:
        value: Строка NaN, Infinity или -Infinity.

    Raises:
        ValueError: Если встретилось такое число.
    """
    raise ValueError(value)


def read_json(data):
    """Читает сообщение клиента.

    Args:
        data: Байты HTTP-заявки или UDP-запроса.

    Returns:
        Разобранные данные JSON.

    Raises:
        ProtocolError: Если сообщение не удалось разобрать.
    """
    try:
        text = data.decode("utf-8")
        return json.loads(text, parse_constant=reject_constant)
    except (ValueError, RecursionError) as error:
        raise errors.ProtocolError("ожидается JSON в UTF-8") from error


def read_filename(value):
    """Проверяет имя файла, включая ограничения Windows на любом компьютере.

    Args:
        value: Имя, которое прислал клиент.

    Returns:
        Проверенное имя без пути.

    Raises:
        ProtocolError: Если имя нельзя использовать.
    """
    if not isinstance(value, str) or not value.strip():
        raise errors.ProtocolError("укажите имя файла")
    if value in (".", "..") or ntpath.basename(value) != value:
        raise errors.ProtocolError("передайте имя файла без пути")
    if ntpath.isreserved(value):
        raise errors.ProtocolError("в Windows такое имя файла недопустимо")
    # В эти диапазоны входят управляющие символы, например перевод строки.
    for char in value:
        code = ord(char)
        if code < 32 or 127 <= code <= 159:
            raise errors.ProtocolError("в имени файла есть управляющий символ")
    try:
        if len(value.encode("utf-8")) > 255:
            raise errors.ProtocolError("имя файла длиннее 255 байт")
    except UnicodeEncodeError as error:
        raise errors.ProtocolError("имя файла должно быть в UTF-8") from error
    return value


def read_size(value):
    """Проверяет размер из заявки.

    Args:
        value: Размер, указанный клиентом.

    Returns:
        Целое число байтов.

    Raises:
        ProtocolError: Если размер неверный.
    """
    if type(value) is not int or value < 0:
        message = "размер должен быть целым неотрицательным числом"
        raise errors.ProtocolError(message)
    return value


def read_sha256(value):
    """Проверяет запись контрольной суммы.

    Args:
        value: Сумма из заявки.

    Returns:
        64 шестнадцатеричных символа в нижнем регистре.

    Raises:
        ProtocolError: Если длина или символы суммы неверны.
    """
    if not isinstance(value, str) or len(value) != 64:
        raise errors.ProtocolError("в сумме SHA-256 должно быть 64 символа")
    for char in value:
        if char not in "0123456789abcdefABCDEF":
            message = "в сумме SHA-256 есть недопустимый символ"
            raise errors.ProtocolError(message)
    return value.lower()


@dataclasses.dataclass(frozen=True)
class Transfer:
    """Заявка на один файл.

    Attributes:
        id: Номер заявки.
        filename: Имя файла.
        size: Размер в байтах.
        sha256: Сумма, которую прислал клиент.
        status: Состояние заявки.
    """

    id: str
    filename: str
    size: int
    sha256: str
    status: str = "pending"


def check_upload(card):
    """Проверяет разрешение на загрузку.

    Args:
        card: Заявка или None, если номер неизвестен.

    Returns:
        Подтверждённая заявка.

    Raises:
        TransferNotFoundError: Заявка не найдена.
        TransferConflict: Загрузку нельзя начать.
    """
    if card is None:
        raise errors.TransferNotFoundError("заявка не найдена")
    if card.status == "accepted":
        return card
    reasons = {
        "pending": "получатель ещё не подтвердил передачу",
        "declined": "получатель отклонил файл",
        "cancelled": "отправитель отменил передачу",
        "receiving": "загрузка файла уже идёт",
        "completed": "файл уже сохранён",
    }
    reason = reasons.get(card.status, "загрузка недоступна")
    raise errors.TransferConflict(reason)


def read_chunk(stream, size):
    """Читает часть данных от клиента.

    Args:
        stream: Входной поток.
        size: Максимальное число байтов.

    Returns:
        Блок данных или пустые байты в конце потока.

    Raises:
        ProtocolError: При обрыве связи или ошибке чтения.
    """
    try:
        return stream.read(size)
    except (OSError, ClientDisconnected) as error:
        message = "не удалось прочитать тело запроса"
        raise errors.ProtocolError(message) from error


def save_checked(stream, path, card):
    """Пишет файл по частям и проверяет его во время записи.

    Args:
        stream: Поток байтов от клиента.
        path: Путь к временному файлу.
        card: Заявка с ожидаемым размером и суммой.

    Raises:
        ProtocolError: При обрыве связи или неверном размере.
        ChecksumMismatchError: Если сумма отличается от заявленной.
        OSError: При ошибке записи на диск.
    """
    digest = hashlib.sha256()
    size = 0
    with path.open("xb") as output:
        while True:
            block = read_chunk(stream, BLOCK_SIZE)
            if not block:
                break
            size += len(block)
            if size > card.size:
                message = "получено больше байтов, чем в заявке"
                raise errors.ProtocolError(message)
            output.write(block)
            digest.update(block)
    if size != card.size:
        raise errors.ProtocolError("размер файла отличается от заявки")
    if digest.hexdigest() != card.sha256:
        raise errors.ChecksumMismatchError("контрольная сумма не совпала")


def save_file(folder, card, stream):
    """Переносит файл из временной папки после проверки.

    Args:
        folder: Папка получателя.
        card: Подтверждённая заявка.
        stream: Байты файла от отправителя.

    Raises:
        DropletError: Файл не прошёл проверку.
        OSError: Ошибка записи.
    """
    with TemporaryDirectory(dir=folder) as temp:
        temp_folder = Path(temp)
        save_checked(stream, temp_folder / card.filename, card)
        temp_folder.rename(folder / card.id)


class Receiver:
    """Хранит заявки и принимает файлы.

    Attributes:
        folder: Папка получателя.
        _transfers: Заявки по номерам.
        _lock: Блокировка для доступа к заявкам из разных потоков.
    """

    def __init__(self, folder="received"):
        """Создаёт получателя без заявок.

        Args:
            folder: Куда сохранять файлы.
        """
        self.folder = Path(folder)
        self._transfers = {}
        self._lock = Lock()

    def offer(self, data):
        """Проверяет заявку и свободное место.

        Args:
            data: Описание файла от клиента.

        Returns:
            Новая заявка в ожидании ответа.

        Raises:
            ProtocolError: В заявке неверные данные.
            InsufficientStorageError: Места для файла не хватит.
            OSError: Папка недоступна.
        """
        if not isinstance(data, dict):
            raise errors.ProtocolError("передайте заявку в виде JSON-объекта")
        name = read_filename(data.get("filename"))
        size = read_size(data.get("size"))
        sha256 = read_sha256(data.get("sha256"))
        self.folder.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.folder).free < size:
            message = "у получателя недостаточно места"
            raise errors.InsufficientStorageError(message)
        transfer_id = os.urandom(16).hex()
        card = Transfer(transfer_id, name, size, sha256)
        with self._lock:
            self._transfers[card.id] = card
        return card

    def get(self, transfer_id):
        """Ищет заявку.

        Args:
            transfer_id: Номер заявки.

        Returns:
            Заявка или None, если такой заявки нет.
        """
        with self._lock:
            return self._transfers.get(transfer_id)

    def pending(self):
        """Выбирает заявки для показа получателю.

        Returns:
            Список заявок, которые ждут решения.
        """
        with self._lock:
            waiting = []
            for card in self._transfers.values():
                if card.status == "pending":
                    waiting.append(card)
            return waiting

    def _set_status(self, card, status):
        """Обновляет заявку, пока вызывающий метод держит блокировку.

        Args:
            card: Исходная заявка.
            status: Новое состояние.

        Returns:
            Обновлённая заявка.
        """
        updated = dataclasses.replace(card, status=status)
        self._transfers[card.id] = updated
        return updated

    def decide(self, transfer_id, *, accept):
        """Записывает решение получателя.

        Args:
            transfer_id: Номер заявки.
            accept: True для согласия, False для отказа.

        Returns:
            Заявка после решения.

        Raises:
            ProtocolError: Решение неверно или заявка уже недоступна.
        """
        if not isinstance(accept, bool):
            raise errors.ProtocolError("передайте решение как True или False")
        with self._lock:
            card = self._transfers.get(transfer_id)
            if card is None:
                raise errors.ProtocolError("заявка не найдена")
            if card.status == "cancelled":
                raise errors.ProtocolError("заявка отменена отправителем")
            if card.status != "pending":
                raise errors.ProtocolError("решение по заявке уже принято")
            if accept:
                return self._set_status(card, "accepted")
            return self._set_status(card, "declined")

    def cancel(self, transfer_id):
        """Отменяет передачу до начала записи.

        Args:
            transfer_id: Номер заявки.

        Returns:
            Отменённая заявка.

        Raises:
            TransferNotFoundError: Неизвестный номер.
            TransferConflict: Отменять уже поздно.
        """
        with self._lock:
            card = self._transfers.get(transfer_id)
            if card is None:
                raise errors.TransferNotFoundError("заявка не найдена")
            if card.status not in ("pending", "accepted"):
                raise errors.TransferConflict("эту заявку уже нельзя отменить")
            return self._set_status(card, "cancelled")

    def receive(self, transfer_id, stream):
        """Сохраняет проверенный файл. При ошибке разрешает повторную попытку.

        Args:
            transfer_id: Номер заявки.
            stream: Поток с содержимым файла.

        Returns:
            Завершённая заявка.

        Raises:
            DropletError: Заявка недоступна или данные не прошли проверку.
            OSError: Не удалось записать файл.
        """
        with self._lock:
            card = check_upload(self._transfers.get(transfer_id))
            self._set_status(card, "receiving")

        final_status = "accepted"
        try:
            save_file(self.folder, card, stream)
            final_status = "completed"
        finally:
            with self._lock:
                result = self._set_status(card, final_status)
        return result


def create_app(receiver, inbox=None):
    """Создаёт HTTP-сервер для заявок и файлов.

    Args:
        receiver: Получатель файлов.
        inbox: Очередь уведомлений для консоли или окна программы.

    Returns:
        Приложение Flask.
    """
    app = flask.Flask(__name__)

    @app.get("/")
    def hello():
        """Проверяет связь с сервером.

        Returns:
            Сообщение о готовности сервера.
        """
        return "Server is up and running"

    @app.post("/transfers")
    def offer_file():
        """Принимает описание файла.

        Returns:
            Новая заявка, код 201 и адрес для проверки статуса.
        """
        if flask.request.mimetype != "application/json":
            flask.abort(415, "ожидается application/json")
        length = flask.request.content_length
        if length is not None and length > MAX_OFFER:
            flask.abort(413, "заявка больше 8 КиБ")
        body = read_chunk(flask.request.stream, MAX_OFFER + 1)
        if len(body) > MAX_OFFER:
            flask.abort(413, "заявка больше 8 КиБ")
        data = read_json(body)
        card = receiver.offer(data)
        if inbox is not None:
            inbox.put(card)
        headers = {"Location": f"/transfers/{card.id}"}
        return dataclasses.asdict(card), 201, headers

    @app.get("/transfers/<transfer_id>")
    def get_transfer(transfer_id):
        """Показывает состояние заявки.

        Args:
            transfer_id: Номер из адреса запроса.

        Returns:
            Текущее состояние заявки.
        """
        card = receiver.get(transfer_id)
        if card is None:
            raise errors.TransferNotFoundError("заявка не найдена")
        return dataclasses.asdict(card)

    @app.delete("/transfers/<transfer_id>")
    def cancel_transfer(transfer_id):
        """Отменяет передачу по просьбе отправителя.

        Args:
            transfer_id: Номер заявки.

        Returns:
            Карточка со статусом cancelled.
        """
        return dataclasses.asdict(receiver.cancel(transfer_id))

    @app.put("/transfers/<transfer_id>/content")
    def upload(transfer_id):
        """Проверяет заголовки перед чтением файла.

        Args:
            transfer_id: Номер из адреса запроса.

        Returns:
            Завершённая заявка и код 201.
        """
        card = check_upload(receiver.get(transfer_id))
        length = flask.request.headers.get("Content-Length")
        if length is None:
            flask.abort(411, "укажите Content-Length")
        if "Transfer-Encoding" in flask.request.headers:
            raise errors.ProtocolError("передайте только Content-Length")
        if not length.isascii() or not length.isdecimal():
            raise errors.ProtocolError("неверный Content-Length")
        length = length.lstrip("0") or "0"
        if length != str(card.size):
            raise errors.ProtocolError("размер файла отличается от заявки")
        if flask.request.mimetype != "application/octet-stream":
            flask.abort(415, "ожидается application/octet-stream")
        saved = receiver.receive(transfer_id, flask.request.stream)
        if inbox is not None:
            inbox.put(saved)
        return dataclasses.asdict(saved), 201

    @app.errorhandler(OSError)
    def disk_error(error):
        """Сообщает об ошибке записи.

        Args:
            error: Ошибка операционной системы.

        Returns:
            Сообщение и код 507 или 500.
        """
        if error.errno == errno.ENOSPC:
            return {"error": "у получателя недостаточно места"}, 507
        return {"error": "не удалось сохранить файл"}, 500

    @app.errorhandler(errors.DropletError)
    def transfer_error(error):
        """Выбирает код ответа по типу ошибки.

        Args:
            error: Ошибка при работе с заявкой или файлом.

        Returns:
            Сообщение и код HTTP.
        """
        message = {"error": str(error)}
        if isinstance(error, errors.TransferConflict):
            return message, 409
        if isinstance(error, errors.ProtocolError):
            return message, 400
        if isinstance(error, errors.TransferNotFoundError):
            return message, 404
        if isinstance(error, errors.ChecksumMismatchError):
            return message, 422
        if isinstance(error, errors.InsufficientStorageError):
            return message, 507
        return message, 500

    # Начало заимствования из Flask, раздел Generic Exception Handlers.
    # https://flask.palletsprojects.com/en/stable/errorhandling/
    @app.errorhandler(HTTPException)
    def http_error(error):
        """Заменяет страницу ошибки на сообщение в JSON.

        Args:
            error: Исключение HTTP.

        Returns:
            Ответ с исходным кодом и заголовками.
        """
        response = error.get_response()
        messages = {
            404: "адрес не найден",
            405: "этот метод не поддерживается по указанному адресу",
            500: "внутренняя ошибка сервера",
        }
        message = messages.get(error.code, error.description)
        response.data = app.json.dumps({"error": message})
        response.content_type = "application/json"
        return response
    # Конец заимствования из документации Flask.

    return app


def confirm_offers(receiver, inbox):
    """Спрашивает согласие получателя и выводит путь к принятому файлу.

    Args:
        receiver: Получатель файлов.
        inbox: Очередь заявок. Значение None завершает работу.
    """
    while True:
        card = inbox.get()
        if card is None:
            return
        if card.status == "completed":
            path = receiver.folder / card.id / card.filename
            print(f"Файл сохранён: {path}", flush=True)
        elif receiver.get(card.id).status == "pending":
            print(f"Файл {card.filename}, размер {card.size} байт.")
            try:
                answer = input("Принять? [да/нет] ")
            except EOFError:
                answer = "нет"
            accept = answer.strip().lower() == "да"
            try:
                receiver.decide(card.id, accept=accept)
            except errors.ProtocolError as error:
                print(f"Ошибка: {error}")


def discovery_reply(data, name, port):
    """Готовит ответ на запрос поиска.

    Args:
        data: Содержимое UDP-пакета.
        name: Имя получателя.
        port: Порт HTTP-сервера.

    Returns:
        Байты ответа или None при неверном запросе.
    """
    if len(data) > 1024:
        return None
    try:
        query = read_json(data)
    except errors.ProtocolError:
        return None
    if not isinstance(query, dict):
        return None
    if query.get("service") != "droplet" or query.get("type") != "discover":
        return None
    version = query.get("version")
    if type(version) is not int or version != 1:
        return None
    reply = {"service": "droplet", "type": "announce", "version": 1,
             "name": name, "http_port": port}
    return json.dumps(reply, ensure_ascii=False).encode("utf-8")


def answer_discovery(sock, name, port):
    """Принимает запросы поиска и отвечает отправителю.

    Args:
        sock: Открытый UDP-сокет.
        name: Имя получателя.
        port: Порт для передачи файлов.
    """
    while sock.fileno() != -1:
        try:
            data, address = sock.recvfrom(65535)
            reply = discovery_reply(data, name, port)
            if reply is not None:
                sock.sendto(reply, address)
        except OSError as error:
            if error.errno in (errno.EBADF, errno.ENOTSOCK):
                return
            time.sleep(0.05)


class RequestHandler(WSGIRequestHandler):
    """Задаёт время ожидания данных от клиента.

    Attributes:
        timeout: Время в секундах.
    """

    timeout = 30


def run_server(app, host, port, udp_port, name):
    """Запускает приём по HTTP и поиск по UDP.

    Args:
        app: Приложение Flask.
        host: Адрес для приёма файлов.
        port: HTTP-порт. При нуле порт выберет система.
        udp_port: Порт поиска.
        name: Имя получателя в сети.

    Raises:
        OSError: Если порт недоступен.
    """
    try:
        # Werkzeug при занятом порте вызывает sys.exit и пишет в stderr.
        with open(os.devnull, "w") as log, redirect_stderr(log):
            http = make_server(host, port, app, threaded=True,
                               request_handler=RequestHandler)
    except SystemExit as error:
        cause = error.__context__
        message = f"не удалось открыть HTTP-порт {port} на адресе {host}"
        if isinstance(cause, OSError) and cause.errno == errno.EADDRINUSE:
            message = f"HTTP-порт {port} уже занят"
        raise OSError(message) from error

    with http, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        try:
            udp.bind(("", udp_port))
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                raise OSError(f"UDP-порт {udp_port} уже занят") from error
            raise
        args = (udp, name, http.server_port)
        Thread(target=answer_discovery, args=args, daemon=True).start()
        print(f"HTTP: {http.server_port}, UDP: {udp_port}", flush=True)
        http.serve_forever()


def parse_args(argv=None):
    """Читает настройки сервера.

    Args:
        argv: Аргументы запуска. По умолчанию берутся из консоли.

    Returns:
        Папка, адрес, порты и имя устройства.

    Raises:
        SystemExit: При запросе справки или неверных параметрах.
    """
    parser = argparse.ArgumentParser(description="Приём файлов Droplet")
    parser.add_argument("--folder", type=Path, default="received", help="путь")
    parser.add_argument("--host", default="0.0.0.0", help="адрес HTTP")
    parser.add_argument("--port", type=int, default=8000,
                        help="порт HTTP (8000, 0 для автовыбора)")
    parser.add_argument("--udp-port", type=int, default=8001, help="UDP 8001")
    parser.add_argument("--name", default=socket.gethostname()[:64],
                        help="имя в сети (по умолчанию имя компьютера)")
    args = parser.parse_args(argv)
    name = args.name
    if not name.strip() or not name.isprintable() or len(name) > 64:
        parser.error("--name: нужно непустое имя до 64 печатных символов")
    if not 0 <= args.port <= 65535:
        parser.error("--port: укажите число от 0 до 65535")
    if not 1 <= args.udp_port <= 65535:
        parser.error("--udp-port: укажите число от 1 до 65535")
    return args


def main(argv=None):
    """Запускает сервер из консоли.

    Args:
        argv: Аргументы запуска без имени программы.

    Raises:
        SystemExit: При ошибке запуска или запросе справки.
    """
    args = parse_args(argv)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    receiver = Receiver(args.folder)
    inbox = Queue()
    Thread(target=confirm_offers, args=(receiver, inbox), daemon=True).start()
    app = create_app(receiver, inbox)
    try:
        run_server(app, args.host, args.port, args.udp_port, args.name)
    except OSError as error:
        print(f"Не удалось запустить сервер: {error}", file=sys.stderr)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
