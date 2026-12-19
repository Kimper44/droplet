"""Поиск по UDP и приём файлов по HTTP с проверкой SHA-256."""

import argparse
import errno
import hashlib
import json
import logging
import shutil
import socket
import sys
import unicodedata
from contextlib import redirect_stderr
from dataclasses import asdict, dataclass, replace
from io import StringIO
from pathlib import Path
from queue import Queue
from string import hexdigits
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import sleep
from typing import BinaryIO
from uuid import uuid4

from flask import Flask, request, url_for
from werkzeug.exceptions import ClientDisconnected, HTTPException
from werkzeug.exceptions import LengthRequired, RequestEntityTooLarge
from werkzeug.exceptions import UnsupportedMediaType
from werkzeug.serving import WSGIRequestHandler, make_server

from errors import (
    ChecksumMismatchError,
    DropletError,
    InsufficientStorageError,
    ProtocolError,
    TransferConflict,
    TransferNotFoundError,
)

MAX_OFFER_KIB = 8
BLOCK_SIZE = 64 * 1024
WINDOWS_NAMES = (
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
)


class RequestHandler(WSGIRequestHandler):
    """Ограничивает время ожидания данных от отправителя.

    Attributes:
        timeout: Сколько секунд можно ждать очередную порцию данных.
    """

    timeout = 30


def reject_constant(value: str) -> None:
    """Отклоняет специальные числа, которые Python допускает при чтении JSON.

    Args:
        value: NaN, Infinity или -Infinity из сообщения.

    Raises:
        ValueError: Эти значения запрещены в JSON.
    """
    raise ValueError(f"недопустимое число в JSON: {value}")


def read_json(data: bytes) -> object:
    """Разбирает JSON из заявки или запроса поиска.

    Args:
        data: Байты сообщения в UTF-8.

    Returns:
        Значение, которое передал отправитель.

    Raises:
        ProtocolError: Если текст или JSON не удалось прочитать.
    """
    try:
        text = data.decode("utf-8")
        return json.loads(text, parse_constant=reject_constant)
    except (ValueError, RecursionError) as error:
        raise ProtocolError("ожидается JSON в UTF-8") from error


def read_filename(value: object) -> str:
    """Проверяет, можно ли сохранить файл под указанным именем.

    Args:
        value: Поле ``filename`` из заявки.

    Returns:
        Имя файла в исходном написании.

    Raises:
        ProtocolError: Если имя пустое, содержит путь или запрещённые
            символы, занято в Windows или длиннее 255 байт в UTF-8.
    """
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError("укажите имя файла")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise ProtocolError("передайте только имя файла без пути")
    try:
        length = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ProtocolError("имя файла должно быть в UTF-8") from error
    if length > 255:
        raise ProtocolError("имя файла длиннее 255 байт в UTF-8")
    if value.endswith((" ", ".")):
        raise ProtocolError("имя файла заканчивается точкой или пробелом")
    for char in value:
        if char in '<>:"|?*' or unicodedata.category(char) == "Cc":
            raise ProtocolError("в имени файла есть недопустимый символ")
    stem = value.split(".", 1)[0].rstrip(" ").upper()
    if stem in WINDOWS_NAMES:
        raise ProtocolError("это имя зарезервировано в Windows")
    return value


def read_size(value: object) -> int:
    """Проверяет размер файла из заявки.

    Args:
        value: Поле ``size`` из заявки.

    Returns:
        Размер в байтах. У пустого файла он равен нулю.

    Raises:
        ProtocolError: Если размер отрицательный или вместо целого числа
            передали значение другого типа, в том числе ``True`` или ``False``.
    """
    if type(value) is not int or value < 0:
        raise ProtocolError("размер должен быть целым неотрицательным числом")
    return value


def read_sha256(value: object) -> str:
    """Проверяет формат SHA-256 и переводит буквы в нижний регистр.

    Args:
        value: Поле ``sha256`` из заявки.

    Returns:
        Строка из 64 шестнадцатеричных цифр в нижнем регистре.

    Raises:
        ProtocolError: Если длина или символы суммы неверны.
    """
    if not isinstance(value, str) or len(value) != 64:
        raise ProtocolError("в сумме SHA-256 должно быть 64 символа")
    for char in value:
        if char not in hexdigits:
            raise ProtocolError("в сумме SHA-256 есть недопустимый символ")
    return value.lower()


@dataclass(frozen=True)
class Transfer:
    """Заявка на передачу одного файла.

    Attributes:
        id: Уникальный номер заявки.
        filename: Имя файла без пути.
        size: Ожидаемое число байтов.
        sha256: Ожидаемая сумма SHA-256.
        status: Текущее состояние заявки, например ``pending``.
    """

    id: str
    filename: str
    size: int
    sha256: str
    status: str = "pending"


def check_upload(card: Transfer | None) -> Transfer:
    """Проверяет, можно ли начать загрузку по этой заявке.

    Args:
        card: Найденная заявка или ``None``, если её нет.

    Returns:
        Заявка, которую одобрил получатель.

    Raises:
        TransferNotFoundError: Если заявки нет.
        TransferConflict: Если загрузка сейчас недоступна.
    """
    if card is None:
        raise TransferNotFoundError("заявка не найдена")
    if card.status == "accepted":
        return card

    reasons = {
        "pending": "получатель ещё не подтвердил передачу",
        "declined": "получатель отклонил файл",
        "cancelled": "отправитель отменил передачу",
        "receiving": "загрузка файла уже идёт",
        "completed": "файл уже сохранён",
    }
    reason = reasons.get(card.status, "сейчас файл нельзя загрузить")
    raise TransferConflict(reason)


class Receiver:
    """Хранит заявки одного получателя и сохраняет проверенные файлы.

    Attributes:
        folder: Каталог, выбранный получателем.
        _transfers: Словарь карточек по номеру заявки.
        _lock: Блокировка для одновременных обращений к словарю.
    """

    def __init__(self, folder: Path = Path("received")):
        """Задаёт папку для файлов и создаёт пустой словарь заявок.

        Args:
            folder: Корневая папка для полученных файлов.
        """
        self.folder = Path(folder)
        self._transfers: dict[str, Transfer] = {}
        self._lock = Lock()

    def offer(self, data: object) -> Transfer:
        """Проверяет данные и свободное место перед созданием заявки.

        Args:
            data: JSON-объект с именем, размером и SHA-256 файла.

        Returns:
            Новая карточка со статусом ``pending``.

        Raises:
            ProtocolError: Если данные заявки неверны.
            InsufficientStorageError: На диске мало места для файла.
            OSError: Если папка недоступна.
        """
        if not isinstance(data, dict):
            raise ProtocolError("передайте заявку в виде JSON-объекта")
        filename = read_filename(data.get("filename"))
        size = read_size(data.get("size"))
        sha256 = read_sha256(data.get("sha256"))
        self.folder.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.folder).free < size:
            raise InsufficientStorageError("у получателя недостаточно места")
        card = Transfer(uuid4().hex, filename, size, sha256)
        with self._lock:
            self._transfers[card.id] = card
        return card

    def get(self, transfer_id: str) -> Transfer | None:
        """Ищет заявку по номеру.

        Args:
            transfer_id: Идентификатор, выданный при регистрации.

        Returns:
            Карточка или ``None``, если номер неизвестен.
        """
        with self._lock:
            return self._transfers.get(transfer_id)

    def pending(self) -> list[Transfer]:
        """Возвращает заявки, по которым получатель ещё не ответил.

        Returns:
            Список карточек со статусом ``pending``.
        """
        result = []
        with self._lock:
            for card in self._transfers.values():
                if card.status == "pending":
                    result.append(card)
        return result

    def _set_status(self, card: Transfer, status: str) -> Transfer:
        """Меняет статус заявки. Вызывается под блокировкой ``_lock``.

        Args:
            card: Текущая карточка.
            status: Новый статус.

        Returns:
            Копия карточки с новым статусом.
        """
        updated = replace(card, status=status)
        self._transfers[card.id] = updated
        return updated

    def decide(self, transfer_id: str, *, accept: bool) -> Transfer:
        """Принимает или отклоняет заявку по решению получателя.

        Args:
            transfer_id: Номер рассматриваемой заявки.
            accept: ``True`` для согласия, ``False`` для отказа.

        Returns:
            Карточка со статусом ``accepted`` или ``declined``.

        Raises:
            ProtocolError: Если заявки нет, отправитель её отменил,
                получатель уже ответил или в ``accept`` передали не ``bool``.
        """
        if not isinstance(accept, bool):
            raise ProtocolError("передайте решение как True или False")
        with self._lock:
            card = self._transfers.get(transfer_id)
            if card is None:
                raise ProtocolError("заявка не найдена")
            if card.status == "cancelled":
                raise ProtocolError("заявка отменена отправителем")
            if card.status != "pending":
                raise ProtocolError("решение по заявке уже принято")
            if accept:
                return self._set_status(card, "accepted")
            return self._set_status(card, "declined")

    def cancel(self, transfer_id: str) -> Transfer:
        """Отменяет заявку, пока загрузка файла ещё не началась.

        Args:
            transfer_id: Номер заявки.

        Returns:
            Карточка со статусом ``cancelled``.

        Raises:
            TransferNotFoundError: Заявка не найдена.
            TransferConflict: Файл уже принимается или заявка закрыта.
        """
        with self._lock:
            card = self._transfers.get(transfer_id)
            if card is None:
                raise TransferNotFoundError("заявка не найдена")
            if card.status not in ("pending", "accepted"):
                raise TransferConflict("эту заявку уже нельзя отменить")
            return self._set_status(card, "cancelled")

    def receive(self, transfer_id: str, stream: BinaryIO) -> Transfer:
        """Сохраняет файл в папке с номером заявки.

        Если загрузка прервётся или проверка не пройдёт, сервер удалит
        временный файл. Отправитель сможет повторить загрузку по той же заявке.

        Args:
            transfer_id: Номер заявки из адреса запроса.
            stream: Поток байтов из тела HTTP-запроса.

        Returns:
            Карточка со статусом ``completed``.

        Raises:
            TransferNotFoundError: Если заявка неизвестна.
            TransferConflict: Если загрузка сейчас недоступна.
            ProtocolError: Не удалось прочитать файл или размер не совпал.
            ChecksumMismatchError: Если сумма не совпала.
            OSError: Если не удалось сохранить файл.
        """
        with self._lock:
            card = check_upload(self._transfers.get(transfer_id))
            self._set_status(card, "receiving")

        final_status = "accepted"
        try:
            with TemporaryDirectory(dir=self.folder) as temp:
                folder = Path(temp)
                save_checked(stream, folder / card.filename, card)
                # После переименования старого пути уже нет, поэтому
                # TemporaryDirectory при выходе не удалит готовый файл.
                folder.rename(self.folder / card.id)
            final_status = "completed"
        finally:
            with self._lock:
                result = self._set_status(card, final_status)
        return result


def read_chunk(stream: BinaryIO, size: int) -> bytes:
    """Читает часть заявки или файла из HTTP-запроса.

    Args:
        stream: Поток данных от отправителя.
        size: Сколько байтов можно прочитать за один раз.

    Returns:
        Прочитанные байты или ``b''`` в конце потока.

    Raises:
        ProtocolError: Если соединение оборвалось или данные не прочитаны.
    """
    try:
        return stream.read(size)
    except (OSError, ClientDisconnected) as error:
        raise ProtocolError("не удалось прочитать тело запроса") from error


def save_checked(stream: BinaryIO, path: Path, card: Transfer) -> None:
    """Пишет файл по частям и сверяет его размер и SHA-256 с заявкой.

    Args:
        stream: Поток, из которого читаются байты файла.
        path: Путь к временному файлу.
        card: Ожидаемые размер и контрольная сумма.

    Raises:
        ProtocolError: Не удалось прочитать файл или размер не совпал.
        ChecksumMismatchError: Если сумма не совпала.
        OSError: Если запись не удалась.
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
                raise ProtocolError("получено больше байтов, чем в заявке")
            output.write(block)
            digest.update(block)
    if size != card.size:
        raise ProtocolError("размер файла отличается от заявки")
    if digest.hexdigest() != card.sha256:
        raise ChecksumMismatchError("контрольная сумма не совпала")


def create_app(receiver: Receiver, inbox: Queue | None = None) -> Flask:
    """Создаёт приложение Flask для приёма заявок и файлов.

    Args:
        receiver: Объект, который хранит заявки и принимает файлы.
        inbox: Очередь новых и завершённых заявок для консоли или GUI.

    Returns:
        Приложение Flask, готовое к запуску или проверке.
    """
    app = Flask(__name__)

    @app.get("/")
    def hello():
        """Позволяет проверить, что сервер запущен.

        Returns:
            Строка «Server is up and running».
        """
        return "Server is up and running"

    @app.post("/transfers")
    def offer_file():
        """Создаёт заявку и передаёт её в очередь консоли, если она есть.

        Returns:
            Карточка, код 201 и адрес заявки в заголовке ``Location``.

        Raises:
            UnsupportedMediaType: Если тип содержимого отличается от JSON.
            ProtocolError: Ошибка чтения или неверное описание файла.
            RequestEntityTooLarge: Если заявка больше 8 КиБ.
            InsufficientStorageError: На диске мало места для файла.
            OSError: Если не удалось открыть или создать папку приёма.
        """
        if request.mimetype != "application/json":
            raise UnsupportedMediaType("ожидается application/json")
        limit = MAX_OFFER_KIB * 1024
        if request.content_length and request.content_length > limit:
            raise RequestEntityTooLarge("заявка больше 8 КиБ")
        body = read_chunk(request.stream, limit + 1)
        if len(body) > limit:
            raise RequestEntityTooLarge("заявка больше 8 КиБ")
        data = read_json(body)
        card = receiver.offer(data)
        if inbox is not None:
            inbox.put(card)
        address = url_for("get_transfer", transfer_id=card.id)
        return asdict(card), 201, {"Location": address}

    @app.get("/transfers/<transfer_id>")
    def get_transfer(transfer_id: str):
        """Возвращает отправителю текущее состояние заявки.

        Args:
            transfer_id: Номер из адреса запроса.

        Returns:
            Карточка в формате JSON.

        Raises:
            TransferNotFoundError: Если номер заявки неизвестен.
        """
        card = receiver.get(transfer_id)
        if card is None:
            raise TransferNotFoundError("заявка не найдена")
        return asdict(card)

    @app.delete("/transfers/<transfer_id>")
    def cancel_transfer(transfer_id: str):
        """Обрабатывает запрос отправителя на отмену заявки.

        Args:
            transfer_id: Номер из адреса.

        Returns:
            Карточка отменённой заявки.

        Raises:
            TransferNotFoundError: Если заявки с таким номером нет.
            TransferConflict: Загрузка уже началась или заявка закрыта.
        """
        return asdict(receiver.cancel(transfer_id))

    @app.put("/transfers/<transfer_id>/content")
    def upload(transfer_id: str):
        """Проверяет заголовки запроса и передаёт файл получателю.

        Args:
            transfer_id: Номер согласованной заявки.

        Returns:
            Карточка со статусом ``completed`` и код 201.

        Raises:
            UnsupportedMediaType: Если тело не имеет двоичного типа.
            TransferNotFoundError: Если номера нет в списке заявок.
            TransferConflict: Если загрузка сейчас недоступна.
            LengthRequired: Если не указан размер тела.
            ProtocolError: Ошибка чтения, длины или заголовков запроса.
            ChecksumMismatchError: Если не совпала сумма.
            OSError: Если запись не удалась.
        """
        card = check_upload(receiver.get(transfer_id))
        length = request.headers.get("Content-Length")
        if length is None:
            raise LengthRequired("укажите Content-Length")
        if "Transfer-Encoding" in request.headers:
            raise ProtocolError(
                "нельзя указать и Content-Length, и Transfer-Encoding"
            )
        if not length.isascii() or not length.isdecimal():
            raise ProtocolError("неверный Content-Length")
        length = length.lstrip("0") or "0"
        if length != str(card.size):
            raise ProtocolError("размер файла отличается от заявки")
        if request.mimetype != "application/octet-stream":
            raise UnsupportedMediaType("ожидается application/octet-stream")
        saved = receiver.receive(transfer_id, request.stream)
        if inbox is not None:
            inbox.put(saved)
        return asdict(saved), 201

    @app.errorhandler(OSError)
    def disk_error(error):
        """Сообщает отправителю, почему файл не удалось сохранить.

        Args:
            error: Ошибка при работе с папкой приёма.

        Returns:
            Сообщение и код 507 при нехватке места, иначе код 500.
        """
        if error.errno == errno.ENOSPC:
            return {"error": "у получателя недостаточно места"}, 507
        return {"error": "не удалось сохранить файл"}, 500

    @app.errorhandler(DropletError)
    def transfer_error(error):
        """Подбирает код HTTP для ошибки передачи.

        Args:
            error: Исключение при проверке заявки или файла.

        Returns:
            Сообщение об ошибке и код ответа.
        """
        if isinstance(error, TransferConflict):
            code = 409
        elif isinstance(error, ProtocolError):
            code = 400
        elif isinstance(error, TransferNotFoundError):
            code = 404
        elif isinstance(error, ChecksumMismatchError):
            code = 422
        elif isinstance(error, InsufficientStorageError):
            code = 507
        else:
            code = 500
        return {"error": str(error)}, code

    # Начало заимствования из Flask, раздел Generic Exception Handlers.
    # https://flask.palletsprojects.com/en/stable/errorhandling/
    @app.errorhandler(HTTPException)
    def http_error(error):
        """Записывает текст ошибки HTTP в поле error ответа.

        Args:
            error: Исключение с HTTP-кодом.

        Returns:
            HTTP-ответ с JSON и исходными заголовками протокола.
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


def confirm_offers(receiver: Receiver, inbox: Queue) -> None:
    """Спрашивает согласие на приём и показывает путь к сохранённому файлу.

    Ответ «да» разрешает передачу. Любой другой ответ или закрытие
    ввода означает отказ. Если отправитель уже отменил заявку, пропускаем её.

    Args:
        receiver: Получатель запущенного сервера.
        inbox: Очередь новых и завершённых заявок. ``None`` завершает цикл.
    """
    while True:
        card = inbox.get()
        if card is None:
            return
        if card.status == "completed":
            path = receiver.folder / card.id / card.filename
            print(f"Файл сохранён: {path}", flush=True)
            continue
        if receiver.get(card.id).status != "pending":
            continue
        print(f"Файл {card.filename}, размер {card.size} байт.")
        try:
            answer = input("Принять? [да/нет] ").strip().lower()
        except EOFError:
            answer = "нет"
        try:
            receiver.decide(card.id, accept=(answer == "да"))
        except ProtocolError as error:
            print(f"Ошибка: {error}")


def discovery_reply(data: bytes, name: str, port: int) -> bytes | None:
    """Готовит ответ на запрос поиска устройств Droplet.

    Args:
        data: Байты входящего UDP-пакета.
        name: Имя компьютера для списка устройств.
        port: Порт работающего HTTP-сервера.

    Returns:
        Ответ с именем и HTTP-портом в кодировке UTF-8. Если запрос
        не подходит по формату или превышает 1024 байта, возвращает ``None``.
    """
    if len(data) > 1024:
        return None
    try:
        message = read_json(data)
    except ProtocolError:
        return None
    if not isinstance(message, dict):
        return None
    if message.get("service") != "droplet":
        return None
    if message.get("type") != "discover":
        return None
    version = message.get("version")
    if type(version) is not int or version != 1:
        return None
    reply = {
        "service": "droplet", "type": "announce", "version": 1,
        "name": name, "http_port": port,
    }
    return json.dumps(reply, ensure_ascii=False).encode("utf-8")


def answer_discovery(sock: socket.socket, name: str, port: int) -> None:
    """Отвечает на запросы поиска, пока UDP-сокет открыт.

    После сетевой ошибки делаем короткую паузу, чтобы при повторных
    сбоях не занимать процессор постоянными попытками чтения.

    Args:
        sock: Сокет для поиска устройств.
        name: Имя получателя.
        port: Порт для заявок и файлов.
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
            sleep(0.05)


def run_server(app: Flask, host: str, port: int, udp_port: int,
               name: str) -> None:
    """Принимает файлы по HTTP и отвечает на запросы поиска по UDP.

    Функция работает до остановки сервера. При запуске из окна программы
    нужно перехватить ``OSError`` в потоке сервера и передать ошибку в окно.

    Args:
        app: Приложение, созданное через ``create_app``.
        host: Адрес для HTTP.
        port: HTTP-порт. При нуле система выбирает свободный порт.
        udp_port: Порт поиска устройств.
        name: Имя устройства в списке получателей.

    Raises:
        OSError: Если не удалось запустить HTTP-сервер или открыть порт UDP.
    """
    try:
        # При ошибке запуска Werkzeug печатает сообщение и вызывает sys.exit.
        with redirect_stderr(StringIO()):
            http = make_server(
                host, port, app, threaded=True, request_handler=RequestHandler,
            )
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

        search = Thread(
            target=answer_discovery,
            args=(udp, name, http.server_port),
            daemon=True,
        )
        search.start()
        print(f"HTTP: {http.server_port}, UDP: {udp_port}", flush=True)
        http.serve_forever()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Проверяет имя устройства и порты.

    Args:
        argv: Параметры запуска. По умолчанию берутся из консоли.

    Returns:
        Папка приёма, адрес, порты и имя устройства.

    Raises:
        SystemExit: При запросе справки или ошибке в параметрах.
    """
    parser = argparse.ArgumentParser(description="Приём файлов Droplet")
    parser.add_argument(
        "--folder", type=Path, default=Path("received"),
        help="папка для полученных файлов (по умолчанию received)",
    )
    parser.add_argument(
        "--host", default="0.0.0.0",
        help="адрес HTTP-сервера (по умолчанию все интерфейсы)",
    )
    parser.add_argument(
        "--port", type=int, default=8000,
        help="порт HTTP (по умолчанию 8000, 0 для автоматического выбора)",
    )
    parser.add_argument(
        "--udp-port", type=int, default=8001,
        help="порт поиска устройств (по умолчанию 8001)",
    )
    parser.add_argument(
        "--name", default=socket.gethostname()[:64],
        help="имя в списке устройств (по умолчанию имя компьютера)",
    )
    args = parser.parse_args(argv)
    if not args.name.strip():
        parser.error("--name: имя устройства не может быть пустым")
    if len(args.name) > 64:
        parser.error("--name: имя устройства длиннее 64 символов")
    if not args.name.isprintable():
        parser.error("--name: имя содержит непечатаемые символы")
    if not 0 <= args.port <= 65535:
        parser.error("--port: укажите число от 0 до 65535")
    if not 1 <= args.udp_port <= 65535:
        parser.error("--udp-port: укажите число от 1 до 65535")
    return args


def main(argv: list[str] | None = None) -> None:
    """Запускает сервер с подтверждением файлов в консоли.

    Папку приёма задаёт ``--folder``, имя устройства — ``--name``.
    Для HTTP указывают ``--host`` и ``--port``, для поиска — ``--udp-port``.

    Args:
        argv: Аргументы без имени программы. По умолчанию берутся из консоли.

    Raises:
        SystemExit: При запросе справки, ошибке параметров или запуска.
    """
    args = parse_args(argv)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    receiver = Receiver(args.folder)
    inbox = Queue()
    console = Thread(
        target=confirm_offers, args=(receiver, inbox), daemon=True,
    )
    console.start()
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
