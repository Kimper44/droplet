"""Тесты для модуля discovery."""

import json
import queue
import socket
import threading
from unittest.mock import MagicMock, patch

import pytest

import discovery
from errors import DiscoveryError, DiscoveryTimeoutError


# create_discovery_socket

def test_create_discovery_socket_ok():
    """Проверяет создание IPv4 UDP-сокета с разрешённым broadcast."""
    sock = discovery.create_discovery_socket()
    try:
        assert isinstance(sock, socket.socket)
        assert sock.family == socket.AF_INET
        assert sock.type == socket.SOCK_DGRAM
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST) == 1
    finally:
        sock.close()


def test_create_discovery_socket_error():
    """Проверяет преобразование ошибки создания сокета."""
    with patch("discovery.socket.socket", side_effect=OSError):
        with pytest.raises(DiscoveryError):
            discovery.create_discovery_socket()


# create_discovery_message

def test_create_discovery_message_ok():
    """Проверяет формат и обязательные поля запроса."""
    message = discovery.create_discovery_message()

    assert isinstance(message, bytes)
    assert json.loads(message) == {
        "service": "droplet",
        "type": "discover",
        "version": 1,
    }


def test_create_discovery_message_error():
    """Проверяет преобразование ошибки сериализации в DiscoveryError."""
    with patch("discovery.json.dumps", side_effect=TypeError("JSON error")):
        with pytest.raises(DiscoveryError) as exc_info:
            discovery.create_discovery_message()

    assert isinstance(exc_info.value.__cause__, TypeError)


# send_discovery_request

def test_send_discovery_request_ok():
    """Проверяет отправку запроса на стандартный broadcast-адрес."""
    sock = MagicMock()
    message = b"test message"

    discovery.send_discovery_request(sock, message)

    sock.sendto.assert_called_once_with(
        message,
        ("255.255.255.255", 8001),
    )


def test_send_discovery_request_error():
    """Проверяет обработку ошибки отправки."""
    sock = MagicMock()
    sock.sendto.side_effect = OSError("send error")

    with pytest.raises(DiscoveryError):
        discovery.send_discovery_request(sock, b"test message")


# receive_discovery_response

def test_receive_discovery_response_ok():
    """Проверяет получение данных и адреса отправителя."""
    sock = MagicMock()
    expected = (b"response", ("192.168.1.10", 8001))
    sock.recvfrom.return_value = expected

    result = discovery.receive_discovery_response(sock)

    assert result == expected
    sock.recvfrom.assert_called_once_with(discovery.RECV_BUFFER_SIZE)


def test_receive_discovery_response_timeout():
    """Проверяет преобразование тайм-аута в DiscoveryTimeoutError."""
    sock = MagicMock()
    sock.recvfrom.side_effect = socket.timeout

    with pytest.raises(DiscoveryTimeoutError):
        discovery.receive_discovery_response(sock)


def test_receive_discovery_response_error():
    """Проверяет обработку другой ошибки получения данных."""
    sock = MagicMock()
    sock.recvfrom.side_effect = OSError("receive error")

    with pytest.raises(DiscoveryError):
        discovery.receive_discovery_response(sock)


# parse_discovery_response

def valid_response(**changes):
    """Создаёт корректный ответ сервера с возможностью изменить поля."""
    response = {
        "service": "droplet",
        "type": "announce",
        "version": 1,
        "name": "Test device",
        "http_port": 8080,
    }
    response.update(changes)
    return json.dumps(response).encode("utf-8")


def test_parse_discovery_response_ok():
    """Проверяет разбор корректного ответа."""
    result = discovery.parse_discovery_response(valid_response())

    assert result == {"name": "Test device", "http_port": 8080}


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"\\xff",
        b"[]",
        b"x" * (discovery.MAX_DATAGRAM_SIZE + 1),
    ],
)
def test_parse_discovery_response_invalid_data(data):
    """Некорректные данные и слишком большие датаграммы игнорируются."""
    assert discovery.parse_discovery_response(data) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"service": "other"},
        {"type": "discover"},
        {"version": 2},
        {"name": ""},
        {"name": "   "},
        {"name": 123},
        {"http_port": 0},
        {"http_port": 65536},
        {"http_port": "8080"},
    ],
)
def test_parse_discovery_response_invalid_fields(changes):
    """Ответ с неверными обязательными полями отклоняется."""
    result = discovery.parse_discovery_response(valid_response(**changes))
    assert result is None


# collect_responses

def test_collect_responses_ok():
    """Собирает корректный ответ и возвращает данные устройства."""
    sock = MagicMock()
    stop_event = threading.Event()
    packet = valid_response()
    address = ("192.168.1.10", 8001)

    with (
        patch("discovery.receive_discovery_response",
              side_effect=[(packet, address), DiscoveryTimeoutError()]),
        patch("discovery.time.monotonic", side_effect=[0.0, 0.1, 2.0]),
    ):
        result = discovery.collect_responses(sock, 1.0, stop_event)

    assert result == [("192.168.1.10", 8080, "Test device", 0.1)]
    sock.settimeout.assert_called_once_with(0.1)


def test_collect_responses_skips_invalid():
    """Игнорирует некорректный пакет и сохраняет только корректный ответ."""
    sock = MagicMock()
    stop_event = threading.Event()
    invalid_packet = b"not json"
    valid_packet = valid_response()
    address = ("192.168.1.10", 8001)

    with (
        patch(
            "discovery.receive_discovery_response",
            side_effect=[
                (invalid_packet, address),
                (valid_packet, address),
                DiscoveryTimeoutError(),
            ],
        ),
        patch(
            "discovery.time.monotonic",
            side_effect=[0.0, 0.1, 0.2, 0.3, 2.0],
        ),
    ):
        result = discovery.collect_responses(sock, 1.0, stop_event)

    assert result == [("192.168.1.10", 8080, "Test device", 0.2)]


def test_collect_responses_stops_when_deadline_passed():
    """Если срок сбора уже истёк, функция возвращает пустой список."""
    sock = MagicMock()
    stop_event = threading.Event()

    with patch("discovery.time.monotonic", return_value=10.0):
        result = discovery.collect_responses(sock, 10.0, stop_event)

    assert result == []
    sock.settimeout.assert_not_called()


def test_collect_responses_stops_when_event_is_set():
    """Установленное событие остановки завершает сбор ответов."""
    sock = MagicMock()
    stop_event = threading.Event()
    stop_event.set()

    result = discovery.collect_responses(sock, 100.0, stop_event)

    assert result == []


# remove_expired

def test_remove_expired_ok():
    """Удаляет устройство, не отвечавшее дольше DEVICE_TTL."""
    servers = {
        ("192.168.1.10", 8080): {
            "name": "Old device",
            "last_seen": 1.0,
        },
        ("192.168.1.11", 8080): {
            "name": "Recent device",
            "last_seen": 9.0,
        },
    }

    removed = discovery.remove_expired(servers, now=10.0)

    assert removed == [("192.168.1.10", 8080)]
    assert ("192.168.1.10", 8080) not in servers
    assert ("192.168.1.11", 8080) in servers


def test_remove_expired_nothing_expired():
    """Не удаляет устройства, если срок их жизни ещё не истёк."""
    servers = {
        ("192.168.1.10", 8080): {
            "name": "Laptop",
            "last_seen": 9.0,
        },
    }

    removed = discovery.remove_expired(servers, now=10.0)

    assert removed == []
    assert ("192.168.1.10", 8080) in servers


# publish_update

def test_publish_update_ok():
    """Передаёт в очередь независимую копию словаря устройств."""
    updates_queue = queue.Queue()
    servers = {
        ("192.168.1.10", 8080): {
            "name": "Laptop",
            "last_seen": 10.0,
        },
    }

    discovery.publish_update(updates_queue, servers)
    published = updates_queue.get_nowait()

    assert published == servers
    assert published is not servers
    assert published[("192.168.1.10", 8080)] is not servers[
        ("192.168.1.10", 8080)
    ]


def test_publish_update_without_queue():
    """При отсутствии очереди функция ничего не публикует."""
    assert discovery.publish_update(None, {}) is None


# merge_responses

def test_merge_responses_adds_device():
    """Добавляет новое устройство и сообщает об изменении."""
    servers = {}
    responses = [("192.168.1.10", 8080, "Laptop", 10.0)]

    changed = discovery.merge_responses(servers, responses)

    assert changed is True
    assert servers == {
        ("192.168.1.10", 8080): {
            "name": "Laptop",
            "last_seen": 10.0,
        },
    }


def test_merge_responses_same_name_only_updates_last_seen():
    """Обновляет время ответа, не считая это изменением имени или состава."""
    servers = {
        ("192.168.1.10", 8080): {
            "name": "Laptop",
            "last_seen": 1.0,
        },
    }
    responses = [("192.168.1.10", 8080, "Laptop", 10.0)]

    changed = discovery.merge_responses(servers, responses)

    assert changed is False
    assert servers[("192.168.1.10", 8080)]["last_seen"] == 10.0


# discover_servers

def test_discover_servers_socket_error():
    """Если сокет создать не удалось, ошибка передаётся в очередь."""
    stop_event = threading.Event()
    updates_queue = queue.Queue()

    with patch(
            "discovery.create_discovery_socket",
            side_effect=DiscoveryError("socket error"),
    ):
        result = discovery.discover_servers(stop_event, updates_queue)

    assert result == {}
    assert isinstance(updates_queue.get_nowait(), DiscoveryError)


def test_discover_servers_adds_device():
    """Обнаруженное устройство добавляется и передаётся в очередь GUI."""
    stop_event = threading.Event()
    updates_queue = queue.Queue()
    fake_socket = MagicMock()
    response = [("192.168.1.10", 8080, "Laptop", 10.0)]

    def collect_once(*args):
        stop_event.set()
        return response

    with (
        patch("discovery.create_discovery_socket", return_value=fake_socket),
        patch("discovery.send_discovery_request"),
        patch("discovery.collect_responses", side_effect=collect_once),
        patch("discovery.time.monotonic", return_value=10.0),
    ):
        result = discovery.discover_servers(stop_event, updates_queue)

    expected = {
        ("192.168.1.10", 8080): {
            "name": "Laptop",
            "last_seen": 10.0,
        },
    }
    assert result == expected
    assert updates_queue.get_nowait() == expected
    fake_socket.close.assert_called_once_with()


def test_discover_servers_stops_and_closes_socket():
    """При запросе остановки функция завершает работу и закрывает сокет."""
    stop_event = threading.Event()
    stop_event.set()
    fake_socket = MagicMock()

    with patch("discovery.create_discovery_socket", return_value=fake_socket):
        result = discovery.discover_servers(stop_event)

    assert result == {}
    fake_socket.close.assert_called_once_with()
