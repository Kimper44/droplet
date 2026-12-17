"""Тесты для модуля discovery."""

import json
import socket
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
