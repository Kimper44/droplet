"""HTTP-сервер Droplet. Получатель рассматривает заявку до передачи файла."""

from dataclasses import asdict, dataclass, replace
from string import hexdigits
from threading import Lock
from uuid import uuid4

from flask import Flask, request, url_for

from errors import ProtocolError

MAX_OFFER_KIB = 8


def read_filename(value: object) -> str:
    """Проверить имя предложенного файла.

    :param value: Поле ``filename`` из заявки.
    :return: Имя файла в исходном написании.
    :raises ProtocolError: Если имя пустое или содержит путь.
    """
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError("Укажите имя файла.")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise ProtocolError("Передайте только имя файла без пути.")
    if ":" in value or not value.isprintable():
        raise ProtocolError("В имени файла есть недопустимый символ.")
    return value


def read_size(value: object) -> int:
    """Прочитать размер файла в байтах.

    :param value: Поле ``size`` из заявки.
    :return: Целое число от нуля и выше.
    :raises ProtocolError: Если размер указан неверно.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProtocolError("Размер должен быть целым неотрицательным числом.")
    return value


def read_sha256(value: object) -> str:
    """Проверить запись контрольной суммы.

    :param value: Поле ``sha256`` из заявки.
    :return: Строка из 64 шестнадцатеричных цифр в нижнем регистре.
    :raises ProtocolError: Если длина или символы суммы неверны.
    """
    if not isinstance(value, str) or len(value) != 64:
        raise ProtocolError("В сумме SHA-256 должно быть 64 символа.")
    for char in value:
        if char not in hexdigits:
            raise ProtocolError("Сумма SHA-256 содержит недопустимую цифру.")
    return value.lower()


@dataclass(frozen=True)
class Transfer:
    """Карточка одного файла. Размер указан в байтах."""

    id: str
    filename: str
    size: int
    sha256: str
    status: str = "pending"


class Receiver:
    """Хранит заявки в памяти одного запущенного сервера."""

    def __init__(self):
        self._transfers: dict[str, Transfer] = {}
        self._lock = Lock()

    def offer(self, data: object) -> Transfer:
        """Зарегистрировать заявку, когда все её поля прошли проверку.

        :param data: JSON-объект с именем, размером и SHA-256 файла.
        :return: Новая карточка со статусом ``pending``.
        :raises ProtocolError: Если данные заявки неверны.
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

        :param transfer_id: Идентификатор, выданный при регистрации.
        :return: Карточка или ``None``, если номер неизвестен.
        """
        with self._lock:
            return self._transfers.get(transfer_id)

    def pending(self) -> list[Transfer]:
        """Вернуть заявки, по которым получателю предстоит принять решение."""
        result = []
        with self._lock:
            for transfer in self._transfers.values():
                if transfer.status == "pending":
                    result.append(transfer)
        return result

    def decide(self, transfer_id: str, *, accept: bool) -> Transfer:
        """Сохранить решение получателя. Этот метод вызывает местный интерфейс.

        :param transfer_id: Номер рассматриваемой заявки.
        :param accept: ``True`` для согласия, ``False`` для отказа.
        :return: Карточка после принятия решения.
        :raises ProtocolError: Если номер неизвестен или решение уже принято.
        """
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


def create_app(receiver: Receiver) -> Flask:
    """Связать HTTP-маршруты с получателем.

    :param receiver: Получатель, к которому сможет обратиться и интерфейс.
    :return: Приложение Flask, готовое к запуску или проверке.
    """
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_OFFER_KIB * 1024

    @app.get("/")
    def hello():
        """Ответить на проверку доступности сервера."""
        return "Server is up and running"

    @app.post("/transfers")
    def offer_file():
        """Принять описание файла и вернуть адрес созданной заявки."""
        if not request.is_json:
            return {"error": "Укажите тип содержимого application/json."}, 415
        data = request.get_json(silent=True)
        try:
            transfer = receiver.offer(data)
        except ProtocolError as error:
            return {"error": str(error)}, 400
        address = url_for("get_transfer", transfer_id=transfer.id)
        return asdict(transfer), 201, {"Location": address}

    @app.get("/transfers/<transfer_id>")
    def get_transfer(transfer_id: str):
        """Вернуть карточку, чтобы отправитель мог увидеть решение."""
        transfer = receiver.get(transfer_id)
        if transfer is None:
            return {"error": "Заявка не найдена."}, 404
        return asdict(transfer)

    @app.errorhandler(413)
    def offer_too_large(error):
        """Сообщить, что описание файла превышает лимит тела запроса."""
        return {"error": f"Описание файла превышает {MAX_OFFER_KIB} КиБ."}, 413

    return app


receiver = Receiver()
app = create_app(receiver)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
