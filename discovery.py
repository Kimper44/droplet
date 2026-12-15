"""Модуль обнаружения серверов Droplet в локальной сети.

Модуль отвечает за поиск доступных серверов с помощью UDP broadcast,
обработку ответов и отслеживание доступности обнаруженных устройств.
"""

import socket
import json

from errors import DiscoveryError, DiscoveryTimeoutError


def create_discovery_socket() -> socket.socket:
    """Создаёт и настраивает UDP-сокет для обнаружения серверов.

    Returns:
        socket.socket: Настроенный UDP-сокет.

    Raises:
        DiscoveryError: Не удалось создать или настроить сокет.
    """
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(2)
        return sock
    except OSError as err:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        raise DiscoveryError(
            "Не удалось создать или настроить "
            "UDP-сокет для обнаружения серверов."
        ) from err


def create_discovery_message() -> bytes:
    """Создаёт UDP-запрос для обнаружения серверов Droplet.

    Returns:
        bytes: JSON-сообщение в кодировке UTF-8,
            подготовленное для отправки через UDP.

    Raises:
        DiscoveryError: Не удалось сформировать UDP-запрос.
    """
    try:
        dictionary = {"service": "droplet", "type": "discover", "version": 1}
        message = json.dumps(dictionary)
        message = message.encode("utf-8")
        return message
    except (TypeError, ValueError) as err:
        raise DiscoveryError(
            "Не удалось сформировать UDP-запрос для обнаружения серверов."
        ) from err


def send_discovery_request(sock: socket.socket, message: bytes) -> None:
    """Отправляет широковещательный UDP-запрос для поиска серверов.

    Args:
        sock (socket.socket): Настроенный UDP-сокет.
        message (bytes): Сообщение для отправки в формате JSON UTF-8.

    Returns:
        None: Функция не возвращает значение.

    Raises:
        DiscoveryError: Не удалось отправить UDP-запрос.
    """
    try:
        address = ("255.255.255.255", 8001)
        sock.sendto(message, address)
    except OSError as err:
        raise DiscoveryError(
            "Не удалось отправить UDP-запрос для обнаружения серверов."
        ) from err


def receive_discovery_response(sock: socket.socket) \
        -> tuple[bytes, tuple[str, int]]:
    """Получает ответ от сервера Droplet по UDP.

    Args:
       sock (socket.socket): Настроенный UDP-сокет для обнаружения серверов.

    Returns:
       tuple[bytes, tuple[str, int]]: Полученные данные и адрес отправителя.

    Raises:
        DiscoveryTimeoutError: Ответ не получен за время ожидания.
        DiscoveryError: Произошла ошибка при получении UDP-ответа.
    """
    try:
        data, address = sock.recvfrom(1024)
        return data, address
    except socket.timeout as err:
        raise DiscoveryTimeoutError(
            "Не получен UDP-ответ от сервера за отведённое время ожидания."
        ) from err
    except OSError as err:
        raise DiscoveryError(
            "Не удалось получить UDP-ответ при обнаружении серверов."
        ) from err


def parse_discovery_response(data: bytes) -> dict | None:
    """Проверяет и разбирает UDP-ответ сервера Droplet.

    Args:
        data (bytes): Полученные UDP-данные.

    Returns:
        dict | None: Данные сервера, если ответ корректный,
            иначе None.
    """
    try:
        message = data.decode("utf-8")
        response = json.loads(message)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(response, dict):
        return None
    if (
            response.get("service") == "droplet" and
            response.get("type") == "announce" and
            type(response.get("version")) is int and
            response.get("version") == 1
    ):
        name = response.get("name")
        if not isinstance(name, str) or not 1 <= len(name) <= 64:
            return None

        http_port = response.get("http_port")
        if type(http_port) is not int or not 1 <= http_port <= 65535:
            return None

        return response

    return None
