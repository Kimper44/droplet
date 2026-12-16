"""Модуль обнаружения серверов Droplet в локальной сети.

Модуль отвечает за поиск доступных серверов с помощью UDP broadcast,
обработку ответов и отслеживание доступности обнаруженных устройств.
"""

import socket
import json
import time
import threading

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
        sock.settimeout(None)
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


def discover_servers(stop_event: threading.Event) \
        -> dict[tuple[str, int], dict[str, str | float]]:
    """Обнаруживает доступные серверы Droplet в локальной сети.

    Отправляет широковещательные UDP-запросы каждые 2 секунды и
    принимает ответы от серверов в течение 2 секунд после каждого
    запроса. Проверяет корректность полученных ответов и сохраняет
    информацию об обнаруженных серверах. Если сервер повторно
    отвечает, обновляет время последнего получения ответа.
    Удаляет серверы, от которых не поступало ответов более 6 секунд.

    Обнаружение продолжается до установки события остановки
    stop_event. После завершения работы UDP-сокет закрывается.

    Args:
        stop_event (threading.Event): Событие, сигнализирующее
            о необходимости остановить обнаружение серверов.

    Returns:
        dict[tuple[str, int], dict[str, str | float]]: Словарь
            обнаруженных серверов. Ключом является кортеж из IP-адреса
            и HTTP-порта сервера. Значение содержит название сервера
            (name) и время последнего получения ответа (last_seen).

    Raises:
        DiscoveryError: Не удалось создать, настроить или использовать
            UDP-сокет, либо отправить или получить UDP-данные.
    """
    servers = {}
    message = create_discovery_message()
    sock = create_discovery_socket()
    last_request = 0.0
    try:
        while not stop_event.is_set():
            current_time = time.monotonic()

            if current_time - last_request >= 2:
                send_discovery_request(sock, message)
                last_request = current_time

                deadline = time.monotonic() + 2

                while True:
                    remaining = deadline - time.monotonic()
                    if stop_event.is_set() or remaining <= 0:
                        break
                    sock.settimeout(min(remaining, 0.1))

                    try:
                        data, address = receive_discovery_response(sock)
                    except DiscoveryTimeoutError:
                        continue

                    response = parse_discovery_response(data)

                    if response is not None:
                        server_key = (address[0], response["http_port"])

                        servers[server_key] = {
                            "name": response["name"],
                            "last_seen": time.monotonic()
                        }
                if stop_event.is_set():
                    break
            else:
                stop_event.wait(0.1)

            check_time = time.monotonic()

            for server_key, server_info in list(servers.items()):
                if check_time - server_info["last_seen"] > 6:
                    del servers[server_key]
        return servers
    finally:
        sock.close()
