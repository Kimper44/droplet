"""Клиент Droplet: отправка файлов на устройство в локальной сети."""

import argparse
import hashlib
import ipaddress
import sys
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urljoin

import requests
from tqdm import tqdm

from errors import (
    ChecksumMismatchError,
    ConnectionLostError,
    DropletError,
    FileReadError,
    InsufficientStorageError,
    NoResponseError,
    ProtocolError,
    ServerError,
    TransferCancelledError,
    TransferDeclinedError,
    TransferNotFoundError,
)

CHUNK_SIZE = 64 * 1024
TIMEOUT = (5, 30)
POLL_INTERVAL = 1
DECISION_TIMEOUT = 60

ERRORS_BY_STATUS: dict[int, tuple[type[ServerError], str]] = {
    HTTPStatus.NOT_FOUND: (
        TransferNotFoundError,
        "заявка не найдена (возможно, сервер перезапущен)"
    ),
    HTTPStatus.UNPROCESSABLE_CONTENT: (
        ChecksumMismatchError,
        "контрольная сумма не совпала"
    ),
    HTTPStatus.INSUFFICIENT_STORAGE: (
        InsufficientStorageError,
        "на устройстве получателя недостаточно места"
    ),
}


def parse_address(address: str) -> tuple[str, int]:
    """Разбирает адрес получателя вида «IPv4-адрес:порт».

    Пробелы в начале и в конце адреса игнорируются.

    Args:
        address: Адрес в формате «IPv4-адрес:порт»,
            например ``"198.51.100.15:8000"``.

    Returns:
        Кортеж ``(хост, порт)``, где хост — IPv4-адрес в виде строки,
        а порт — целое число.

    Raises:
        ProtocolError: Если в адресе нет ровно одного двоеточия,
            не указан хост, хост не является корректным IPv4-адресом,
            не указан порт либо порт не является числом от 1 до 65535.
    """
    address = address.strip()
    if address.count(":") != 1:
        raise ProtocolError(
            f"адрес должен быть в формате «IPv4-адрес:порт», "
            f"получено: {address}"
        )

    host, port_text = address.split(":")
    if not host:
        raise ProtocolError(f"не указан хост в адресе: {address}")
    try:
        ipaddress.IPv4Address(host)
    except ValueError as err:
        raise ProtocolError(
            f"некорректный формат IPv4-адреса — {err}"
        ) from err
    if not port_text:
        raise ProtocolError(f"не указан порт в адресе: {address}")
    if not (port_text.isascii() and port_text.isdigit()):
        raise ProtocolError(f"некорректный формат порта: {port_text}")
    if len(port_text) > 5:
        raise ProtocolError(
            f"порт не может быть длиннее 5 цифр: {port_text}"
        )
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ProtocolError(f"порт вне диапазона 1-65535: {port}")

    return host, port


def file_sha256(path: str | Path) -> str:
    """Вычисляет контрольную сумму SHA-256 файла.

    Файл читается частями размером CHUNK_SIZE, поэтому функция
    подходит и для больших файлов.

    Args:
        path: Путь к файлу (строка или Path).

    Returns:
        Контрольная сумма в виде строки из 64 шестнадцатеричных символов.

    Raises:
        FileReadError: Если файл не существует, является папкой
            или не может быть прочитан.
    """
    path = Path(path)
    if not path.is_file():
        raise FileReadError(f"файл не найден: {path}")

    hasher = hashlib.sha256()
    try:
        with path.open("rb") as f:
            while chunk := f.read(CHUNK_SIZE):
                hasher.update(chunk)
    except OSError as err:
        raise FileReadError(f"не удалось прочитать файл: {path}") from err

    return hasher.hexdigest()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки.

    Args:
        argv: Список аргументов без имени программы. Если ``None``,
            берутся аргументы, с которыми запущена программа.

    Returns:
        Объект с полями ``files`` (список путей)
        и ``to`` (адрес получателя в формате «IPv4-адрес:порт»).

    Raises:
        SystemExit: Если аргументы указаны неверно — код 2, или если запрошена
            справка ``-h`` — код 0. Перед выходом argparse сам печатает
            сообщение в консоль.
    """
    parser = argparse.ArgumentParser(
        description="Отправка файлов на устройство Droplet в локальной сети"
    )
    parser.add_argument(
        "files", nargs="+", type=Path,
        help="путь к файлам для отправки"
    )
    parser.add_argument(
        "--to", required=True,
        help="адрес получателя в формате «IPv4-адрес:порт»"
    )
    return parser.parse_args(argv)


def error_text(response: requests.Response) -> str:
    """Достаёт текст ошибки из тела ответа сервера.

    По протоколу тело ответа с ошибкой имеет вид ``{"error": "текст"}``.
    Если тело не JSON или в нём нет строки ``error``, возвращается
    запасной текст с кодом ответа.

    Args:
        response: Ответ сервера с кодом ошибки.

    Returns:
        Текст ошибки для пользователя.
    """
    fallback = f"сервер вернул код: {response.status_code}"
    try:
        data = response.json()
    except ValueError:
        return fallback
    if not isinstance(data, dict):
        return fallback
    text = data.get("error")
    if not isinstance(text, str) or not text.strip():
        return fallback
    return text


def check_response(response: requests.Response) -> None:
    """Проверяет ответ сервера и бросает исключение, если это ошибка.

    Успешный ответ (код меньше 400) пропускается без изменений.
    Для кодов 404, 422 и 507 бросаются отдельные исключения с текстом
    из протокола, для остальных кодов ошибок — ``ServerError`` с текстом
    из поля ``error`` тела ответа.

    Args:
        response: Ответ сервера на HTTP-запрос клиента.

    Raises:
        TransferNotFoundError: Если сервер ответил 404.
        ChecksumMismatchError: Если сервер ответил 422.
        InsufficientStorageError: Если сервер ответил 507.
        ServerError: Если сервер ответил другим кодом 4xx или 5xx.
    """
    if response.ok:
        return
    if response.status_code in ERRORS_BY_STATUS:
        error_class, text = ERRORS_BY_STATUS[response.status_code]
        raise error_class(text)
    raise ServerError(error_text(response))


def create_transfer(base_url: str, path: Path, sha256: str) -> str:
    """Создаёт на сервере заявку на передачу файла.

    Отправляет ``POST /transfers`` с именем, размером и SHA-256 файла
    и возвращает полный адрес созданной заявки из заголовка ``Location``.

    Args:
        base_url: Адрес сервера вида ``http://IPv4:порт``.
        path: Путь к отправляемому файлу.
        sha256: Контрольная сумма файла, вычисленная заранее.

    Returns:
        Полный адрес заявки, например
        ``http://198.51.100.15:8000/transfers/<id>``.

    Raises:
        FileReadError: Если не удалось определить размер файла.
        ConnectionLostError: Если сервер недоступен, истёк тайм-аут
            или соединение оборвалось.
        ProtocolError: Если в ответе нет заголовка ``Location``.
        InsufficientStorageError: Если у получателя не хватает места (507).
        ServerError: Если сервер ответил другой ошибкой 4xx или 5xx.
    """
    try:
        size = path.stat().st_size
    except OSError as err:
        raise FileReadError(
            f"не удалось определить размер файла: {path}"
        ) from err
    offer = {"filename": path.name, "size": size, "sha256": sha256}

    try:
        response = requests.post(
            urljoin(base_url, "/transfers"),
            json=offer,
            timeout=TIMEOUT,
        )
    except requests.exceptions.RequestException as err:
        raise ConnectionLostError("разрыв соединения") from err
    check_response(response)

    location = response.headers.get("Location")
    if not location:
        raise ProtocolError("сервер не вернул адрес заявки")
    card_url = urljoin(base_url, location)

    return card_url


def read_status(response: requests.Response) -> str:
    """Достаёт статус заявки из карточки в теле ответа сервера.

    Args:
        response: Успешный ответ сервера с карточкой заявки.

    Returns:
        Статус заявки, например ``"pending"`` или ``"accepted"``.

    Raises:
        ProtocolError: Если тело не JSON-объект или в нём нет
            строкового поля ``status``.
    """
    message = "сервер прислал некорректную карточку заявки"
    try:
        card = response.json()
    except ValueError as err:
        raise ProtocolError(message) from err

    if not isinstance(card, dict) or not isinstance(card.get("status"), str):
        raise ProtocolError(message)

    return card["status"]


def cancel_transfer(card_url: str) -> bool:
    """Отменяет заявку на передачу файла.

    Отправляет ``DELETE`` на адрес заявки. Ошибки сети и ответы
    с кодом ошибки не пробрасываются.

    Args:
        card_url: Полный адрес заявки, который вернула
            ``create_transfer``.

    Returns:
        ``True``, если сервер подтвердил отмену, иначе ``False``.
    """
    try:
        response = requests.delete(card_url, timeout=TIMEOUT)
        check_response(response)
    except (requests.exceptions.RequestException, ServerError):
        return False
    return True


def wait_for_decision(
    card_url: str,
    cancel_event: threading.Event | None = None,
) -> None:
    """Ждёт, пока получатель примет или отклонит заявку.

    Статус заявки запрашивается раз в ``POLL_INTERVAL`` секунд.
    Если за ``DECISION_TIMEOUT`` секунд решения нет, заявка
    отменяется.

    Args:
        card_url: Полный адрес заявки, который вернула
            ``create_transfer``.
        cancel_event: Событие отмены или ``None``.
            Проверяется перед каждым запросом статуса.

    Raises:
        TransferCancelledError: Если отправку отменили во время ожидания.
        TransferDeclinedError: Если получатель отклонил файл.
        NoResponseError: Если получатель не ответил вовремя.
        ProtocolError: Если сервер вернул некорректную карточку
            или статус.
        ConnectionLostError: Если пропала связь с сервером.
        TransferNotFoundError: Если заявка не найдена (404).
        ServerError: Если сервер ответил другой ошибкой.
    """
    deadline = time.monotonic() + DECISION_TIMEOUT

    while time.monotonic() < deadline:
        check_cancelled(cancel_event)
        try:
            response = requests.get(card_url, timeout=TIMEOUT)
        except requests.exceptions.RequestException as err:
            raise ConnectionLostError("разрыв соединения") from err
        check_response(response)
        status = read_status(response)
        if status == "accepted":
            return
        if status == "declined":
            raise TransferDeclinedError("получатель отклонил файл")
        if status != "pending":
            raise ProtocolError(f"неожиданный статус заявки: {status}")
        time.sleep(POLL_INTERVAL)

    cancel_transfer(card_url)
    raise NoResponseError(f"получатель не ответил за {DECISION_TIMEOUT} с")


class ProgressReader:
    """Обёртка над файлом для отправки по частям с прогрессом.

    requests читает тело запроса методом ``read`` и берёт
    ``Content-Length`` из ``len()``, поэтому файл отправляется
    частями и не загружается в память целиком.

    Attributes:
        file: Файл, открытый на чтение в двоичном режиме.
        size: Размер файла в байтах.
        on_progress: Функция, которой передаётся число байтов,
            прочитанных за очередной вызов ``read``, или ``None``.
    """

    def __init__(
        self,
        file: BinaryIO,
        size: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> None:
        """Сохраняет файл, его размер и функцию прогресса.

        Args:
            file: Файл, открытый на чтение в двоичном режиме.
            size: Размер файла в байтах.
            on_progress: Функция для сообщения о прогрессе или ``None``.
        """
        self.file = file
        self.size = size
        self.on_progress = on_progress

    def __len__(self) -> int:
        """Возвращает размер файла для заголовка ``Content-Length``.

        Returns:
            Размер файла в байтах.
        """
        return self.size

    def read(self, size: int = -1) -> bytes:
        """Читает очередную часть файла и сообщает о прогрессе.

        Args:
            size: Сколько байтов прочитать. Значение меньше нуля или
                больше ``CHUNK_SIZE`` заменяется на ``CHUNK_SIZE``.

        Returns:
            Прочитанные байты. Пустая строка байтов означает конец файла.
        """
        # read(-1) или слишком большой size прочитали бы весь файл в память,
        # поэтому за один раз читаем не больше CHUNK_SIZE.
        if size < 0 or size > CHUNK_SIZE:
            size = CHUNK_SIZE
        chunk = self.file.read(size)
        if chunk and self.on_progress is not None:
            self.on_progress(len(chunk))
        return chunk


def upload_content(
    card_url: str,
    path: Path,
    on_progress: Callable[[int], None] | None = None,
) -> None:
    """Загружает содержимое файла на сервер по принятой заявке.

    Отправляет ``PUT /transfers/<id>/content``. Файл читается
    частями через ``ProgressReader``, поэтому не загружается
    в память целиком.

    Args:
        card_url: Полный адрес заявки, который вернула
            ``create_transfer``.
        path: Путь к отправляемому файлу.
        on_progress: Функция, которой передаётся число отправленных
            байтов после каждой части, или ``None``.

    Raises:
        FileReadError: Если файл не удалось открыть или прочитать.
        ConnectionLostError: Если сервер недоступен, истёк тайм-аут
            или соединение оборвалось.
        TransferNotFoundError: Если заявка не найдена (404).
        ChecksumMismatchError: Если SHA-256 не совпала на сервере (422).
        InsufficientStorageError: Если у получателя не хватило места (507).
        ServerError: Если сервер ответил другой ошибкой 4xx или 5xx.
        ProtocolError: Если после загрузки статус не ``completed``.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            reader = ProgressReader(f, size, on_progress)
            response = requests.put(
                card_url + "/content",
                data=reader,
                headers={"Content-Type": "application/octet-stream"},
                timeout=TIMEOUT,
            )
    except requests.exceptions.RequestException as err:
        raise ConnectionLostError("разрыв соединения") from err
    except OSError as err:
        raise FileReadError(f"не удалось прочитать файл: {path}") from err

    check_response(response)
    status = read_status(response)
    if status != "completed":
        raise ProtocolError(f"неожиданный статус после загрузки: {status}")


def check_cancelled(cancel_event: threading.Event | None) -> None:
    """Проверяет, не отменена ли отправка.

    Args:
        cancel_event: Событие отмены или ``None``, если отменять
            отправку некому.

    Raises:
        TransferCancelledError: Если событие отмены установлено.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise TransferCancelledError("отправка отменена")


def start_stage(
    text: str,
    on_stage: Callable[[str], None] | None,
    cancel_event: threading.Event | None,
) -> None:
    """Проверяет отмену и сообщает о начале этапа отправки.

    Args:
        text: Подпись этапа для пользователя.
        on_stage: Функция, которой передаётся подпись этапа, или ``None``.
        cancel_event: Событие отмены или ``None``.

    Raises:
        TransferCancelledError: Если отправку отменили.
    """
    check_cancelled(cancel_event)
    if on_stage is not None:
        on_stage(text)


def send_file(
    base_url: str,
    path: Path,
    on_progress: Callable[[int], object] | None = None,
    cancel_event: threading.Event | None = None,
    on_stage: Callable[[str], None] | None = None,
) -> None:
    """Отправляет один файл по сценарию из PROTOCOL.md, §3.

    Считает SHA-256, создаёт заявку, ждёт решения получателя
    и загружает файл. Если после создания заявки что-то пошло
    не так или отправку отменили, заявка отменяется (``DELETE``).

    Args:
        base_url: Адрес сервера вида ``http://IPv4:порт``.
        path: Путь к отправляемому файлу.
        on_progress: Функция, которой передаётся число отправленных
            байтов после каждой части, или ``None``.
        cancel_event: Событие отмены или ``None``. Проверяется перед
            каждым этапом, в цикле ожидания решения и при отправке
            каждой части файла.
        on_stage: Функция, которой передаётся текст текущего этапа,
            или ``None``.

    Raises:
        TransferCancelledError: Если отправку отменили.
        FileReadError: Если файл не удалось прочитать.
        TransferDeclinedError: Если получатель отклонил файл.
        NoResponseError: Если получатель не ответил вовремя.
        ConnectionLostError: Если пропала связь с сервером.
        TransferNotFoundError: Если заявка не найдена (404).
        ChecksumMismatchError: Если SHA-256 не совпала на сервере (422).
        InsufficientStorageError: Если у получателя мало места (507).
        ServerError: Если сервер ответил другой ошибкой.
        ProtocolError: Если сервер прислал некорректный ответ.
    """
    def progress(count: int) -> None:
        """Проверяет отмену и передаёт прогресс дальше.

        Args:
            count: Сколько байтов прочитано за последний раз.

        Raises:
            TransferCancelledError: Если отправку отменили.
        """
        check_cancelled(cancel_event)
        if on_progress is not None:
            on_progress(count)

    start_stage("Вычисление SHA-256…", on_stage, cancel_event)
    sha256 = file_sha256(path)

    start_stage("Создание заявки…", on_stage, cancel_event)
    card_url = create_transfer(base_url, path, sha256)

    try:
        start_stage("Ожидание решения получателя…", on_stage, cancel_event)
        wait_for_decision(card_url, cancel_event)

        start_stage("Отправка…", on_stage, cancel_event)
        upload_content(card_url, path, progress)
    except (TransferDeclinedError, NoResponseError):
        raise
    except (DropletError, KeyboardInterrupt):
        if not cancel_transfer(card_url):
            time.sleep(POLL_INTERVAL)
            cancel_transfer(card_url)
        raise


def send_with_progress(base_url: str, path: Path) -> None:
    """Отправляет один файл и показывает в консоли полосу прогресса.

    Полоса подписана именем файла, справа от неё виден текущий этап,
    а заполняется она по мере загрузки файла. С сервером работает
    ``send_file``.

    Args:
        base_url: Адрес сервера вида ``http://IPv4:порт``.
        path: Путь к отправляемому файлу.

    Raises:
        DropletError: Если файл не удалось отправить. Все подклассы
            перечислены в описании ``send_file``.
        KeyboardInterrupt: Если пользователь нажал Ctrl+C. Созданную
            заявку ``send_file`` к этому моменту уже отменил.
    """
    # Если файла нет, send_file сам бросит FileReadError с понятным текстом.
    total = path.stat().st_size if path.is_file() else 0
    with tqdm(
        total=total,
        desc=path.name,
        unit="B",
        unit_scale=True,
        unit_divisor=1024,
    ) as bar:
        send_file(
            base_url,
            path,
            on_progress=bar.update,
            on_stage=bar.set_postfix_str,
        )


def main(argv: list[str] | None = None) -> int:
    """Точка входа клиента: отправляет файлы получателю по очереди.

    Ошибка одного файла не останавливает отправку остальных,
    а Ctrl+C останавливает всё. В конце печатает, сколько файлов
    отправлено.

    Args:
        argv: Список аргументов без имени программы. Если ``None``,
            берутся аргументы, с которыми запущена программа.

    Returns:
        Код завершения: 0, если отправлены все файлы, иначе 1.

    Raises:
        SystemExit: Если аргументы указаны неверно или запрошена
            справка ``-h``. Выход делает argparse.
    """
    args = parse_args(argv)

    try:
        host, port = parse_address(args.to)
    except DropletError as err:
        print(f"Ошибка: {err}", file=sys.stderr)
        return 1

    base_url = f"http://{host}:{port}"
    sent_count = 0

    for path in args.files:
        try:
            send_with_progress(base_url, path)
        except DropletError as err:
            print(f"Ошибка: {err}", file=sys.stderr)
        except KeyboardInterrupt:
            print("Отправка прервана", file=sys.stderr)
            break
        else:
            sent_count += 1

    print(f"Отправлено файлов: {sent_count} из {len(args.files)}")
    return 0 if sent_count == len(args.files) else 1


if __name__ == "__main__":
    sys.exit(main())
