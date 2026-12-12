"""Приём файлов по HTTP с подтверждением получателя и проверкой SHA-256."""

import argparse
import hashlib
import ntpath
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from queue import Queue
from string import hexdigits
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from typing import BinaryIO
from uuid import uuid4

from flask import Flask, request, url_for
from werkzeug.exceptions import Conflict, HTTPException, InternalServerError
from werkzeug.exceptions import NotFound, UnsupportedMediaType

from errors import ProtocolError

MAX_OFFER_KIB = 8
BLOCK_SIZE = 64 * 1024


def read_filename(value: object) -> str:
    """Проверить имя предложенного файла.

    Args:
        value: Поле `filename` из заявки.

    Returns:
        Имя файла в исходном написании.

    Raises:
        ProtocolError: Если имя пустое или содержит путь.
    """
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError("Укажите имя файла.")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise ProtocolError("Передайте только имя файла без пути.")
    if ntpath.isreserved(value) or not value.isprintable():
        raise ProtocolError("В имени файла есть недопустимый символ.")
    return value


def read_size(value: object) -> int:
    """Прочитать размер файла в байтах.

    Args:
        value: Поле `size` из заявки.

    Returns:
        Целое число от нуля и выше.

    Raises:
        ProtocolError: Если размер указан неверно.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProtocolError("Размер должен быть целым неотрицательным числом.")
    return value


def read_sha256(value: object) -> str:
    """Проверить запись контрольной суммы.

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
    """Карточка одного предложенного файла.

    Attributes:
        id: Уникальный номер заявки.
        filename: Имя файла без пути.
        size: Ожидаемое число байтов.
        sha256: Ожидаемая сумма SHA-256.
        status: Состояние от `pending` до `declined` или `completed`.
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
        """Подготовить пустой список заявок.

        Args:
            folder: Корневая папка для полученных файлов.
        """
        self.folder = Path(folder)
        self._transfers: dict[str, Transfer] = {}
        self._lock = Lock()

    def offer(self, data: object) -> Transfer:
        """Зарегистрировать заявку, когда все её поля прошли проверку.

        Args:
            data: JSON-объект с именем, размером и SHA-256 файла.

        Returns:
            Новая карточка со статусом `pending`.

        Raises:
            ProtocolError: Если данные заявки неверны.
        """
        if not isinstance(data, dict):
            raise ProtocolError("Передайте заявку в виде JSON-объекта.")
        filename = read_filename(data.get("filename"))
        size = read_size(data.get("size"))
        sha256 = read_sha256(data.get("sha256"))
        transfer = Transfer(uuid4().hex, filename, size, sha256)
        with self._lock:
            self._transfers[transfer.id] = transfer
        return transfer

    def get(self, transfer_id: str) -> Transfer | None:
        """Найти заявку по номеру.

        Args:
            transfer_id: Идентификатор, выданный при регистрации.

        Returns:
            Карточка или `None`, если номер неизвестен.
        """
        with self._lock:
            return self._transfers.get(transfer_id)

    def pending(self) -> list[Transfer]:
        """Собрать заявки для показа получателю.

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
        """Сохранить решение получателя. Этот метод вызывает местный интерфейс.

        Args:
            transfer_id: Номер рассматриваемой заявки.
            accept: `True` для согласия, `False` для отказа.

        Returns:
            Карточка после принятия решения.

        Raises:
            ProtocolError: Если номер неизвестен, решение уже принято
                или accept имеет тип, отличный от bool.
        """
        if not isinstance(accept, bool):
            raise ProtocolError("Передайте решение как True или False.")
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None:
                raise ProtocolError("Заявка не найдена.")
            if transfer.status != "pending":
                raise ProtocolError("Решение по заявке уже принято.")
            if accept:
                status = "accepted"
            else:
                status = "declined"
            updated = replace(transfer, status=status)
            self._transfers[transfer_id] = updated
            return updated

    def receive(self, transfer_id: str, stream: BinaryIO) -> Transfer:
        """Принять содержимое ранее одобренного файла.

        Args:
            transfer_id: Номер заявки из адреса запроса.
            stream: Поток байтов из тела HTTP-запроса.

        Returns:
            Карточка со статусом `completed`.

        Raises:
            NotFound: Если заявка неизвестна.
            Conflict: Если текущий статус не разрешает запись.
            ProtocolError: Если размер или сумма отличаются от заявки.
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
            self.folder.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.folder) as temp:
                path = Path(temp) / card.filename
                save_checked(stream, path, card)
                Path(temp).rename(self.folder / card.id)
            final_card = replace(card, status="completed")
        finally:
            with self._lock:
                self._transfers[transfer_id] = final_card
        return final_card


def save_checked(stream: BinaryIO, path: Path, card: Transfer) -> None:
    """Записать поток во временный файл, проверяя размер и SHA-256.

    Args:
        stream: Входящие байты.
        path: Путь в приватной временной папке заявки.
        card: Ожидаемые размер и контрольная сумма.

    Raises:
        ProtocolError: Если данные расходятся с карточкой.
        OSError: Если запись не удалась.
    """
    digest = hashlib.sha256()
    size = 0
    with path.open("xb") as output:
        while True:
            block = stream.read(BLOCK_SIZE)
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
        raise ProtocolError("Сумма SHA-256 отличается от заявки.")


def create_app(receiver: Receiver, inbox: Queue | None = None) -> Flask:
    """Связать HTTP-маршруты с получателем.

    Args:
        receiver: Получатель, к которому сможет обратиться и интерфейс.
        inbox: Очередь уведомлений для консоли. Для GUI можно опустить.

    Returns:
        Приложение Flask, готовое к запуску или проверке.
    """
    app = Flask(__name__)

    @app.get("/")
    def hello():
        """Проверить доступность сервера.

        Returns:
            Текст для браузера.
        """
        return "Server is up and running"

    @app.post("/transfers")
    def offer_file():
        """Зарегистрировать предложение файла.

        Returns:
            Карточка, код 201 и заголовок Location.

        Raises:
            UnsupportedMediaType: Если тело запроса не JSON.
            ProtocolError: Если описание файла некорректно.
            RequestEntityTooLarge: Если описание больше 8 КиБ.
        """
        request.max_content_length = MAX_OFFER_KIB * 1024
        if not request.is_json:
            raise UnsupportedMediaType("Ожидается application/json.")
        transfer = receiver.offer(request.get_json(silent=True))
        if inbox is not None:
            inbox.put(transfer)
        address = url_for("get_transfer", transfer_id=transfer.id)
        return asdict(transfer), 201, {"Location": address}

    @app.get("/transfers/<transfer_id>")
    def get_transfer(transfer_id: str):
        """Показать состояние передачи.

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

    @app.put("/transfers/<transfer_id>/content")
    def upload(transfer_id: str):
        """Принять байты файла, в том числе без заголовка Content-Type.

        Args:
            transfer_id: Номер согласованной заявки.

        Returns:
            Карточка сохранённого файла.

        Raises:
            UnsupportedMediaType: Если тело не имеет двоичного типа.
            NotFound: Если номера нет в списке заявок.
            Conflict: Если состояние заявки не разрешает загрузку.
            ProtocolError: Если размер или сумма не совпали.
            InternalServerError: Если не удалось сохранить файл.
        """
        if request.mimetype not in ("", "application/octet-stream"):
            raise UnsupportedMediaType("Ожидается application/octet-stream.")
        try:
            card = receiver.receive(transfer_id, request.stream)
        except OSError as error:
            raise InternalServerError("Не удалось сохранить файл.") from error
        return asdict(card)

    @app.errorhandler(ProtocolError)
    def invalid_data(error):
        """Объяснить ошибку в переданных данных.

        Args:
            error: Исключение при проверке заявки или содержимого.

        Returns:
            JSON с причиной и HTTP-код 400.
        """
        return {"error": str(error)}, 400

    @app.errorhandler(HTTPException)
    def http_error(error):
        """Передать сообщение Flask клиенту.

        Args:
            error: Исключение с HTTP-кодом.

        Returns:
            HTTP-ответ с JSON и исходными заголовками протокола.
        """
        response = error.get_response()
        response.data = app.json.dumps({"error": error.description})
        response.content_type = "application/json"
        return response

    return app


def confirm_offers(receiver: Receiver, inbox: Queue) -> None:
    """По очереди запросить решения в терминале получателя.

    Закрытый ввод означает отказ.

    Args:
        receiver: Получатель запущенного сервера.
        inbox: Очередь новых карточек. Значение None завершает цикл.
    """
    while True:
        card = inbox.get()
        if card is None:
            return
        print(f"Файл {card.filename}, размер {card.size} байт.")
        try:
            answer = input("Принять? [да/нет] ").strip().lower()
        except EOFError:
            answer = "нет"
        try:
            receiver.decide(card.id, accept=(answer == "да"))
        except ProtocolError as error:
            print(error)


def main() -> None:
    """Запустить сервер и консоль подтверждения файлов."""
    parser = argparse.ArgumentParser(description="Приём файлов Droplet")
    parser.add_argument("--folder", type=Path, default=Path("received"))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    local_receiver = Receiver(args.folder)
    inbox = Queue()
    console = Thread(target=confirm_offers, args=(local_receiver, inbox))
    console.daemon = True
    console.start()
    create_app(local_receiver, inbox).run(host=args.host, port=args.port)


receiver = Receiver()
app = create_app(receiver)

if __name__ == "__main__":
    main()
