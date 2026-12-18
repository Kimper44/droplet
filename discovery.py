"""Модуль обнаружения серверов Droplet в локальной сети.

Модуль отвечает за поиск доступных серверов с помощью UDP broadcast,
обработку ответов и отслеживание доступности обнаруженных устройств.
"""

import json
import queue
import socket
import threading
import time

from errors import DiscoveryError, DiscoveryTimeoutError

DISCOVERY_PORT = 8001
BROADCAST_ADDRESS = "255.255.255.255"
DISCOVERY_PERIOD = 2
DEVICE_TTL = 6
MAX_DATAGRAM_SIZE = 1024
RECV_BUFFER_SIZE = 65535
POLL_INTERVAL = 0.1

Servers = dict[tuple[str, int], dict[str, str | float]]


def create_discovery_socket() -> socket.socket:
    """Создаёт и настраивает UDP-сокет для обнаружения серверов.

    Returns:
        Настроенный UDP-сокет с разрешённой отправкой broadcast-пакетов.

    Raises:
        DiscoveryError: Не удалось создать или настроить UDP-сокет.
    """
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        return sock
    except OSError as err:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        raise DiscoveryError(
            "не удалось создать или настроить "
            "UDP-сокет для обнаружения серверов"
        ) from err


def create_discovery_message() -> bytes:
    """Создаёт UDP-запрос для обнаружения серверов Droplet.

    Returns:
        JSON-запрос в кодировке UTF-8, готовый к отправке через UDP.

    Raises:
        DiscoveryError: Не удалось сформировать UDP-запрос.
    """
    try:
        request = {"service": "droplet", "type": "discover", "version": 1}
        return json.dumps(request).encode("utf-8")
    except (TypeError, ValueError) as err:
        raise DiscoveryError(
            "не удалось сформировать UDP-запрос для обнаружения серверов"
        ) from err


def send_discovery_request(
    sock: socket.socket,
    message: bytes,
    address: tuple[str, int] = (BROADCAST_ADDRESS, DISCOVERY_PORT),
) -> None:
    """Отправляет широковещательный UDP-запрос для поиска серверов.

    Args:
        sock: Настроенный UDP-сокет.
        message: Запрос в формате JSON UTF-8.
        address: Адрес и UDP-порт назначения.

    Raises:
        DiscoveryError: Не удалось отправить UDP-запрос.
    """
    try:
        sock.sendto(message, address)
    except OSError as err:
        raise DiscoveryError(
            "не удалось отправить UDP-запрос для обнаружения серверов."
        ) from err


def receive_discovery_response(
    sock: socket.socket,
) -> tuple[bytes, tuple[str, int]]:
    """Получает одну UDP-датаграмму и адрес её отправителя.

    Args:
        sock: UDP-сокет с предварительно установленным тайм-аутом.

    Returns:
        Кортеж из полученных байтов и адреса отправителя (IP, UDP-порт).

    Raises:
        DiscoveryTimeoutError: За время ожидания UDP-ответ не получен.
        DiscoveryError: Произошла ошибка при получении UDP-датаграммы.
    """
    try:
        return sock.recvfrom(RECV_BUFFER_SIZE)
    except socket.timeout as err:
        raise DiscoveryTimeoutError(
            "не получен UDP-ответ от сервера за отведённое время ожидания."
        ) from err
    except OSError as err:
        raise DiscoveryError(
            "не удалось получить UDP-ответ при обнаружении серверов."
        ) from err


def parse_discovery_response(data: bytes) -> dict[str, str | int] | None:
    """Проверяет UDP-ответ сервера и извлекает данные устройства.

    Пакеты, не соответствующие формату announce протокола Droplet,
    включая датаграммы размером более 1024 байт, игнорируются.

    Args:
        data: Полученная UDP-датаграмма.

    Returns:
        Словарь с полями ``name`` и ``http_port`` либо ``None``,
        если пакет необходимо игнорировать.
    """
    if len(data) > MAX_DATAGRAM_SIZE:
        return None

    try:
        response = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None

    if not isinstance(response, dict):
        return None

    if not (
            response.get("service") == "droplet"
            and response.get("type") == "announce"
            and type(response.get("version")) is int
            and response.get("version") == 1
    ):
        return None

    name = response.get("name")
    if (
            not isinstance(name, str)
            or not 1 <= len(name) <= 64
            or not name.strip()
            or not name.isprintable()
    ):
        return None

    http_port = response.get("http_port")
    if type(http_port) is not int or not 1 <= http_port <= 65535:
        return None

    return {"name": name, "http_port": http_port}


def collect_responses(
    sock: socket.socket,
    deadline: float,
    stop_event: threading.Event,
) -> list[tuple[str, int, str, float]]:
    """Собирает корректные ответы до окончания текущего периода.

    Некорректные пакеты игнорируются. Время последнего ответа
    last_seen фиксируется с помощью time.monotonic().

    Args:
        sock: UDP-сокет для получения ответов.
        deadline: Момент времени, когда сбор ответов должен завершиться.
        stop_event: Событие досрочной остановки обнаружения.

    Returns:
        Список кортежей ``(ip, http_port, name, last_seen)``.
    """
    responses = []
    while not stop_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break

        try:
            sock.settimeout(min(remaining, POLL_INTERVAL))
            data, address = receive_discovery_response(sock)
        except DiscoveryTimeoutError:
            continue
        except (DiscoveryError, OSError):
            stop_event.wait(min(POLL_INTERVAL, remaining))
            continue

        response = parse_discovery_response(data)
        if response is not None:
            responses.append(
                (
                    address[0],
                    response["http_port"],
                    response["name"],
                    time.monotonic(),
                )
            )

    return responses


def remove_expired(
    servers: Servers,
    now: float | int,
) -> list[tuple[str, int]]:
    """Удаляет устаревшие устройства из словаря на месте.

    Args:
        servers: Словарь устройств: ключ ``(IP, http_port)``,
            значение — словарь с полями ``name`` и ``last_seen``.
        now: Текущее значение монотонных часов.

    Returns:
        Список ключей устройств, удалённых из исходного словаря.
    """
    expired_servers = [
        key
        for key, info in servers.items()
        if now - info["last_seen"] > DEVICE_TTL
    ]
    for key in expired_servers:
        del servers[key]
    return expired_servers


def publish_update(
    updates_queue: queue.Queue | None,
    servers: Servers,
) -> None:
    """Передаёт GUI независимую копию словаря обнаруженных устройств.

    Копируются и внешний словарь, и вложенные словари устройств.
    Если очередь равна None, функция ничего не делает.

    Args:
        updates_queue: Очередь для передачи обновлений GUI.
        servers: Словарь устройств с ключом ``(IP, http_port)`` и
            значением ``{"name": ..., "last_seen": ...}``.
    """
    if updates_queue is not None:
        snapshot = {key: dict(info) for key, info in servers.items()}
        updates_queue.put(snapshot)


def merge_responses(
    servers: Servers,
    responses: list[tuple[str, int, str, float]],
) -> bool:
    """Добавляет ответы в словарь устройств или обновляет их данные.

    Args:
        servers: Текущий словарь устройств, изменяемый на месте.
        responses: Ответы в формате ``(ip, http_port, name, last_seen)``.

    Returns:
        True, если устройство добавлено или изменено; иначе False.
    """
    changed = False
    for host, http_port, name, last_seen in responses:
        key = (host, http_port)
        previous = servers.get(key)
        servers[key] = {"name": name, "last_seen": last_seen}
        if previous is None or previous["name"] != name:
            changed = True
    return changed


def discover_servers(
    stop_event: threading.Event,
    updates_queue: queue.Queue | None = None,
    port: int = DISCOVERY_PORT,
) -> Servers:
    """Периодически обнаруживает серверы Droplet в локальной сети.

    Отправляет UDP broadcast-запросы каждые ``DISCOVERY_PERIOD`` секунд.
    Словарь устройств имеет ключ ``(IP-адрес, http_port)`` и значение
    ``{"name": имя, "last_seen": время последнего ответа}``.
    Устройства без ответов дольше ``DEVICE_TTL`` секунд удаляются.

    Функция предназначена для фонового потока. В очередь передаются
    снимки словаря устройств или объекты ``DiscoveryError``. Сокет
    закрывается при выходе из функции.

    Args:
        stop_event: Событие, сигнализирующее о необходимости остановки.
        updates_queue: Необязательная очередь для GUI.
        port: UDP-порт серверов Droplet, по умолчанию 8001.

    Returns:
        Последний словарь обнаруженных устройств.
    """
    servers: Servers = {}

    try:
        message = create_discovery_message()
        sock = create_discovery_socket()
    except DiscoveryError as err:
        if updates_queue is not None:
            updates_queue.put(err)
        return servers

    try:
        while not stop_event.is_set():
            try:
                send_discovery_request(
                    sock,
                    message,
                    (BROADCAST_ADDRESS, port),
                )
            except DiscoveryError as err:
                if updates_queue is not None:
                    updates_queue.put(err)
                stop_event.wait(DISCOVERY_PERIOD)
            else:
                deadline = time.monotonic() + DISCOVERY_PERIOD
                responses = collect_responses(sock, deadline, stop_event)
                if merge_responses(servers, responses):
                    publish_update(updates_queue, servers)

            expired_servers = remove_expired(servers, time.monotonic())
            if expired_servers:
                publish_update(updates_queue, servers)

        return servers
    finally:
        try:
            sock.close()
        except OSError as err:
            if updates_queue is not None:
                error = DiscoveryError("не удалось закрыть UDP-сокет")
                error.__cause__ = err
                updates_queue.put(error)
