"""Исключения программы Droplet."""


class DropletError(Exception):
    """Базовое исключение для всех ошибок программы Droplet."""


class ProtocolError(DropletError):
    """Некорректные данные: адрес, сообщение или ответ сервера."""


class FileReadError(DropletError):
    """Не удалось найти или прочитать локальный файл."""


class ConnectionLostError(DropletError):
    """Нет связи с получателем: ошибка подключения, тайм-аут или обрыв."""


class TransferDeclinedError(DropletError):
    """Получатель отклонил заявку на передачу файла."""


class NoResponseError(DropletError):
    """Получатель не принял решение по заявке за отведённое время."""


class TransferCancelledError(DropletError):
    """Отправитель отменил передачу файла до её завершения."""


class ServerError(DropletError):
    """Сервер ответил кодом ошибки 4xx или 5xx.

    Общий класс для ответов, у которых нет более точного наследника.
    Сообщение берётся из поля ``error`` тела ответа.
    """


class TransferNotFoundError(ServerError):
    """Сервер не нашёл заявку (код 404)."""


class ChecksumMismatchError(ServerError):
    """SHA-256 принятого файла не совпала с заявленной (код 422)."""


class InsufficientStorageError(ServerError):
    """На устройстве получателя недостаточно места для файла (код 507)."""


class TransferConflict(ProtocolError):
    """Состояние заявки не позволяет выполнить действие (код 409)."""


class DiscoveryError(DropletError):
    """Ошибка при обнаружении устройств в локальной сети."""


class DiscoveryTimeoutError(DiscoveryError):
    """Не удалось получить ответ за время ожидания."""


class ReceiveError(DropletError):
    """Не удалось запустить приём файлов на этом устройстве."""
