"""Поиск по UDP и приём файлов по HTTP с проверкой SHA-256."""

import argparse
import errno
import hashlib
import json
import shutil
import socket
import unicodedata
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from queue import Queue
from string import hexdigits
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import sleep
from typing import BinaryIO
from uuid import uuid4

from flask import Flask, request, url_for
from werkzeug.exceptions import ClientDisconnected, Conflict, HTTPException
from werkzeug.exceptions import InternalServerError, LengthRequired, NotFound
from werkzeug.exceptions import RequestEntityTooLarge, UnprocessableEntity
from werkzeug.exceptions import UnsupportedMediaType
from werkzeug.serving import make_server

from errors import ProtocolError

MAX_OFFER_KIB = 8
BLOCK_SIZE = 64 * 1024


class NoSpace(HTTPException):
    """На диске получателя не хватает места для файла.

    Attributes:
        code: Код HTTP 507.
        description: Сообщение об ошибке для отправителя.
    """

    code = 507
    description = "На устройстве получателя недостаточно места."


def reject_constant(value: str) -> None:
    """Отклоняет специальные числа, которые Python допускает при чтении JSON.

    Args:
        value: NaN, Infinity или -Infinity из сообщения.

    Raises:
        ValueError: Эти значения запрещены в JSON.
    """
    raise ValueError(f"Недопустимое число в JSON: {value}")


def read_filename(value: object) -> str:
    """Проверяет, можно ли сохранить файл под указанным именем.

    Args:
        value: Поле `filename` из заявки.

    Returns:
        Имя файла в исходном написании.

    Raises:
        ProtocolError: Если имя пустое, содержит путь или запрещённые
            символы, занято в Windows или длиннее 255 байт в UTF-8.
    """
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError("Укажите имя файла.")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise ProtocolError("Передайте только имя файла без пути.")
    try:
        length = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ProtocolError("Имя файла должно быть в UTF-8.") from error
    if length > 255 or value.endswith((" ", ".")):
        raise ProtocolError("Слишком длинное имя или точка/пробел в конце.")
    for char in value:
        if char in '<>:"|?*' or unicodedata.category(char) == "Cc":
            raise ProtocolError("В имени файла есть недопустимый символ.")
    stem = value.split(".", 1)[0].rstrip(" ").upper()
    if stem in ("CON", "PRN", "AUX", "NUL"):
        raise ProtocolError("Это имя занято в Windows.")
    if stem[:3] in ("COM", "LPT") and len(stem) == 4:
        if stem[3] in "123456789":
            raise ProtocolError("Это имя занято в Windows.")
    return value


def read_size(value: object) -> int:
    """Проверяет размер файла из заявки.

    Args:
        value: Поле `size` из заявки.

    Returns:
        Размер в байтах. У пустого файла он равен нулю.

    Raises:
        ProtocolError: Если размер отрицательный или вместо целого числа
            передали значение другого типа, в том числе True или False.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProtocolError("Размер должен быть целым неотрицательным числом.")
    return value


def read_sha256(value: object) -> str:
    """Проверяет формат SHA-256 и переводит буквы в нижний регистр.

    Args:
        value: Поле `sha256` из заявки.

    Returns:
        Строка из 64 шестнадцатеричных цифр в нижнем регистре.

    Raises:
        ProtocolError: Если длина или символы суммы неверны.
    """
    if not isinstance(value, str) or len(value) != 64:
        raise ProtocolError("В сумме SHA-256 должно быть 64 символа.")
    for char in value:
        if char not in hexdigits:
            raise ProtocolError("Сумма SHA-256 содержит недопустимую цифру.")
    return value.lower()


@dataclass(frozen=True)
class Transfer:
    """Заявка на передачу одного файла.

    Attributes:
        id: Уникальный номер заявки.
        filename: Имя файла без пути.
        size: Ожидаемое число байтов.
        sha256: Ожидаемая сумма SHA-256.
        status: Текущее состояние заявки, например `pending`.
    """

    id: str
    filename: str
    size: int
    sha256: str
    status: str = "pending"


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
            Новая карточка со статусом `pending`.

        Raises:
            ProtocolError: Если данные заявки неверны.
            NoSpace: Если файл не поместится в папку приёма.
            OSError: Если папка недоступна.
        """
        if not isinstance(data, dict):
            raise ProtocolError("Передайте заявку в виде JSON-объекта.")
        filename = read_filename(data.get("filename"))
        size = read_size(data.get("size"))
        sha256 = read_sha256(data.get("sha256"))
        self.folder.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.folder).free < size:
            raise NoSpace()
        transfer = Transfer(uuid4().hex, filename, size, sha256)
        with self._lock:
            self._transfers[transfer.id] = transfer
        return transfer

    def get(self, transfer_id: str) -> Transfer | None:
        """Ищет заявку по номеру.

        Args:
            transfer_id: Идентификатор, выданный при регистрации.

        Returns:
            Карточка или `None`, если номер неизвестен.
        """
        with self._lock:
            return self._transfers.get(transfer_id)

    def pending(self) -> list[Transfer]:
        """Возвращает заявки, по которым получатель ещё не ответил.

        Returns:
            Список карточек со статусом `pending`.
        """
        result = []
        with self._lock:
            for transfer in self._transfers.values():
                if transfer.status == "pending":
                    result.append(transfer)
        return result

    def decide(self, transfer_id: str, *, accept: bool) -> Transfer:
        """Принимает или отклоняет заявку по решению получателя.

        Args:
            transfer_id: Номер рассматриваемой заявки.
            accept: `True` для согласия, `False` для отказа.

        Returns:
            Карточка со статусом accepted или declined.

        Raises:
            ProtocolError: Если заявки нет, отправитель её отменил,
                получатель уже ответил или accept имеет тип, отличный от bool.
        """
        if not isinstance(accept, bool):
            raise ProtocolError("Передайте решение как True или False.")
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None:
                raise ProtocolError("Заявка не найдена.")
            if transfer.status == "cancelled":
                raise ProtocolError("Заявка отменена отправителем.")
            if transfer.status != "pending":
                raise ProtocolError("Решение по заявке уже принято.")
            if accept:
                status = "accepted"
            else:
                status = "declined"
            updated = replace(transfer, status=status)
            self._transfers[transfer_id] = updated
            return updated

    def cancel(self, transfer_id: str) -> Transfer:
        """Отменяет заявку, пока загрузка файла ещё не началась.

        Args:
            transfer_id: Номер заявки.

        Returns:
            Карточка со статусом cancelled.

        Raises:
            NotFound: Заявка не найдена.
            Conflict: Файл уже принимается или заявка закрыта.
        """
        with self._lock:
            card = self._transfers.get(transfer_id)
            if card is None:
                raise NotFound("Заявка не найдена.")
            if card.status not in ("pending", "accepted"):
                raise Conflict("Эту заявку уже нельзя отменить.")
            card = replace(card, status="cancelled")
            self._transfers[transfer_id] = card
            return card

    def receive(self, transfer_id: str, stream: BinaryIO) -> Transfer:
        """Сохраняет файл в папке с номером заявки.

        Если загрузка прервётся или проверка не пройдёт, сервер удалит
        временный файл. Отправитель сможет повторить загрузку по той же заявке.

        Args:
            transfer_id: Номер заявки из адреса запроса.
            stream: Поток байтов из тела HTTP-запроса.

        Returns:
            Карточка со статусом `completed`.

        Raises:
            NotFound: Если заявка неизвестна.
            Conflict: Если текущий статус не разрешает запись.
            ProtocolError: Не удалось прочитать файл или размер не совпал.
            UnprocessableEntity: Если сумма не совпала.
            OSError: Если не удалось сохранить файл.
        """
        with self._lock:
            card = self._transfers.get(transfer_id)
            if card is None:
                raise NotFound("Заявка не найдена.")
            if card.status != "accepted":
                raise Conflict("Для приёма файла нужен статус accepted.")
            self._transfers[transfer_id] = replace(card, status="receiving")

        final_card = card
        try:
            with TemporaryDirectory(dir=self.folder) as temp:
                path = Path(temp) / card.filename
                save_checked(stream, path, card)
                # После переименования старого пути уже нет, поэтому
                # TemporaryDirectory при выходе не удалит готовый файл.
                Path(temp).rename(self.folder / card.id)
            final_card = replace(card, status="completed")
        finally:
            with self._lock:
                self._transfers[transfer_id] = final_card
        return final_card


def read_chunk(stream: BinaryIO, size: int) -> bytes:
    """Читает часть заявки или файла из HTTP-запроса.

    Args:
        stream: Поток данных от отправителя.
        size: Сколько байтов можно прочитать за один раз.

    Returns:
        Прочитанные байты или b'' в конце потока.

    Raises:
        ProtocolError: Если соединение оборвалось или данные не прочитаны.
    """
    try:
        return stream.read(size)
    except (OSError, ClientDisconnected) as error:
        raise ProtocolError("Не удалось прочитать данные запроса.") from error


def save_checked(stream: BinaryIO, path: Path, card: Transfer) -> None:
    """Пишет файл по частям и сверяет его размер и SHA-256 с заявкой.

    Args:
        stream: Поток, из которого читаются байты файла.
        path: Путь к временному файлу.
        card: Ожидаемые размер и контрольная сумма.

    Raises:
        ProtocolError: Не удалось прочитать файл или размер не совпал.
        UnprocessableEntity: Если сумма не совпала.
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
                raise ProtocolError("Получено больше байтов, чем в заявке.")
            output.write(block)
            digest.update(block)
    if size != card.size:
        raise ProtocolError("Размер файла отличается от заявки.")
    if digest.hexdigest() != card.sha256:
        raise UnprocessableEntity("Контрольная сумма не совпала.")


def create_app(receiver: Receiver, inbox: Queue | None = None) -> Flask:
    """Создаёт приложение Flask для приёма заявок и файлов.

    Args:
        receiver: Объект, который хранит заявки и принимает файлы.
        inbox: Очередь уведомлений для консоли. Для GUI можно опустить.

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
            Карточка, код 201 и адрес заявки в заголовке Location.

        Raises:
            UnsupportedMediaType: Если тип содержимого отличается от JSON.
            ProtocolError: Ошибка чтения или неверное описание файла.
            RequestEntityTooLarge: Если заявка больше 8 КиБ.
            NoSpace: Если на диске не хватает места для файла.
            OSError: Если не удалось открыть или создать папку приёма.
        """
        if request.mimetype != "application/json":
            raise UnsupportedMediaType("Ожидается application/json.")
        limit = MAX_OFFER_KIB * 1024
        if request.content_length and request.content_length > limit:
            raise RequestEntityTooLarge("Заявка больше 8 КиБ.")
        body = read_chunk(request.stream, limit + 1)
        if len(body) > limit:
            raise RequestEntityTooLarge("Заявка больше 8 КиБ.")
        try:
            data = json.loads(
                body.decode("utf-8"), parse_constant=reject_constant
            )
        except (ValueError, RecursionError) as error:
            raise ProtocolError("Ожидается JSON в UTF-8.") from error
        transfer = receiver.offer(data)
        if inbox is not None:
            inbox.put(transfer)
        address = url_for("get_transfer", transfer_id=transfer.id)
        return asdict(transfer), 201, {"Location": address}

    @app.get("/transfers/<transfer_id>")
    def get_transfer(transfer_id: str):
        """Возвращает отправителю текущее состояние заявки.

        Args:
            transfer_id: Номер из адреса запроса.

        Returns:
            Карточка в формате JSON.

        Raises:
            NotFound: Если номер заявки неизвестен.
        """
        transfer = receiver.get(transfer_id)
        if transfer is None:
            raise NotFound("Заявка не найдена.")
        return asdict(transfer)

    @app.delete("/transfers/<transfer_id>")
    def cancel_transfer(transfer_id: str):
        """Обрабатывает запрос отправителя на отмену заявки.

        Args:
            transfer_id: Номер из адреса.

        Returns:
            Карточка отменённой заявки.

        Raises:
            NotFound: Если заявки с таким номером нет.
            Conflict: Если загрузка уже началась или заявка закрыта.
        """
        return asdict(receiver.cancel(transfer_id))

    @app.put("/transfers/<transfer_id>/content")
    def upload(transfer_id: str):
        """Проверяет заголовки запроса и передаёт файл получателю.

        Args:
            transfer_id: Номер согласованной заявки.

        Returns:
            Карточка со статусом completed и код 201.

        Raises:
            UnsupportedMediaType: Если тело не имеет двоичного типа.
            NotFound: Если номера нет в списке заявок.
            Conflict: Если состояние заявки не разрешает загрузку.
            LengthRequired: Если не указан размер тела.
            ProtocolError: Ошибка чтения, длины или заголовков запроса.
            UnprocessableEntity: Если не совпала сумма.
            OSError: Если запись не удалась.
        """
        card = receiver.get(transfer_id)
        if card is None:
            raise NotFound("Заявка не найдена.")
        if card.status != "accepted":
            raise Conflict("Для приёма файла нужен статус accepted.")
        length = request.headers.get("Content-Length")
        if length is None:
            raise LengthRequired("Укажите Content-Length.")
        if "Transfer-Encoding" in request.headers:
            raise ProtocolError(
                "Нельзя указать и Content-Length, и Transfer-Encoding."
            )
        if not length.isascii() or not length.isdecimal():
            raise ProtocolError("Неверный Content-Length.")
        if (length.lstrip("0") or "0") != str(card.size):
            raise ProtocolError("Размер файла отличается от заявки.")
        if request.mimetype != "application/octet-stream":
            raise UnsupportedMediaType("Ожидается application/octet-stream.")
        return asdict(receiver.receive(transfer_id, request.stream)), 201

    @app.errorhandler(OSError)
    def disk_error(error):
        """Сообщает отправителю, почему файл не удалось сохранить.

        Args:
            error: Ошибка при работе с папкой приёма.

        Returns:
            Ответ с кодом 507 при нехватке места и 500 при других ошибках.
        """
        if error.errno == errno.ENOSPC:
            return http_error(NoSpace())
        return http_error(InternalServerError("Не удалось сохранить файл."))

    @app.errorhandler(ProtocolError)
    def invalid_data(error):
        """Возвращает причину ошибки в заявке или файле.

        Args:
            error: Исключение при проверке заявки или содержимого.

        Returns:
            JSON с причиной и HTTP-код 400.
        """
        return {"error": str(error)}, 400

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
        response.data = app.json.dumps({"error": error.description})
        response.content_type = "application/json"
        return response
    # Конец заимствования из документации Flask.

    return app


def confirm_offers(receiver: Receiver, inbox: Queue) -> None:
    """Спрашивает в терминале, принять ли каждый из предложенных файлов.

    Ответ «да» разрешает передачу. Любой другой ответ или закрытие
    ввода означает отказ. Если отправитель уже отменил заявку, пропускаем её.

    Args:
        receiver: Получатель запущенного сервера.
        inbox: Очередь новых карточек. Значение None завершает цикл.
    """
    while True:
        card = inbox.get()
        if card is None:
            return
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
            print(error)


def discovery_reply(data: bytes, name: str, port: int) -> bytes | None:
    """Готовит ответ на запрос поиска устройств Droplet.

    Args:
        data: Байты входящего UDP-пакета.
        name: Имя компьютера для списка устройств.
        port: Порт работающего HTTP-сервера.

    Returns:
        Ответ с именем и HTTP-портом в кодировке UTF-8. Если запрос
        не подходит по формату или превышает 1024 байта, возвращает None.
    """
    if len(data) > 1024:
        return None
    try:
        message = json.loads(
            data.decode("utf-8"), parse_constant=reject_constant
        )
    except (ValueError, RecursionError):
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


def main() -> None:
    """Запускает HTTP-сервер, поиск по UDP и подтверждение в консоли."""
    parser = argparse.ArgumentParser(description="Приём файлов Droplet")
    parser.add_argument("--folder", type=Path, default=Path("received"))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--udp-port", type=int, default=8001)
    parser.add_argument("--name", default=socket.gethostname()[:64])
    args = parser.parse_args()
    if not 1 <= len(args.name) <= 64:
        parser.error("Имя устройства должно содержать от 1 до 64 символов.")
    if not 1 <= args.udp_port <= 65535 or not 0 <= args.port <= 65535:
        parser.error("Неверный номер порта.")
    receiver = Receiver(args.folder)
    inbox = Queue()
    console = Thread(target=confirm_offers, args=(receiver, inbox))
    console.daemon = True
    console.start()
    app = create_app(receiver, inbox)
    try:
        with make_server(args.host, args.port, app, threaded=True) as http:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.bind(("", args.udp_port))
                search = Thread(target=answer_discovery,
                                args=(udp, args.name, http.server_port),
                                daemon=True)
                search.start()
                print(f"HTTP: {http.server_port}, UDP: {args.udp_port}")
                http.serve_forever()
    except OSError as error:
        parser.exit(1, f"Не удалось запустить сервер: {error}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
