"""Графический интерфейс Droplet: отправка и приём файлов в локальной сети.

Окно одновременно отправляет и принимает файлы. Вкладка «Отправка»
показывает устройства, найденные модулем ``discovery``, и отправляет
выбранные файлы функцией ``client.send_file``. Вкладка «Приём»
запускает сервер из модуля ``server`` и показывает входящие заявки,
которые пользователь принимает или отклоняет. Потоки обнаружения,
отправки и приёма не обращаются к виджетам напрямую: они кладут
сообщения в очереди, а окно забирает их таймером.
"""

import argparse
import logging
import queue
import socket
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from flask import Flask

import client
import discovery
import server
from errors import (
    DiscoveryError,
    DropletError,
    ProtocolError,
    ReceiveError,
    TransferCancelledError,
)

RECEIVE_HOST = "0.0.0.0"
POLL_MS = 100
SIZE_UNITS = ("КиБ", "МиБ", "ГиБ", "ТиБ")


def is_valid_name(name: str) -> bool:
    """Проверяет имя устройства по правилу из PROTOCOL.md, §2.

    Args:
        name: Имя устройства для списка у других пользователей.

    Returns:
        ``True``, если в имени 1–64 символа, оно не состоит только
        из пробелов и в нём нет непечатаемых символов.
    """
    return 1 <= len(name) <= 64 and bool(name.strip()) and name.isprintable()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки графического интерфейса.

    Args:
        argv: Список аргументов без имени программы. Если ``None``,
            берутся аргументы, с которыми запущена программа.

    Returns:
        Объект с полями ``folder`` (папка для полученных файлов),
        ``port`` (HTTP-порт приёма), ``udp_port`` (UDP-порт
        обнаружения) и ``name`` (имя этого устройства).

    Raises:
        SystemExit: Если аргументы указаны неверно, порт вне диапазона
            1–65535 или имя не подходит по правилу из протокола —
            код 2, если запрошена справка ``-h`` — код 0. Перед выходом
            argparse сам печатает сообщение в консоль.
    """
    parser = argparse.ArgumentParser(
        description="Отправка и приём файлов Droplet в локальной сети"
    )
    parser.add_argument(
        "--folder", type=Path, default=Path("received"),
        help="папка для полученных файлов (по умолчанию received)",
    )
    parser.add_argument(
        "--port", type=int, default=8000,
        help="HTTP-порт приёма файлов (по умолчанию 8000)",
    )
    parser.add_argument(
        "--udp-port", type=int, default=discovery.DISCOVERY_PORT,
        help="UDP-порт обнаружения устройств (по умолчанию 8001)",
    )
    parser.add_argument(
        "--name", default=socket.gethostname()[:64],
        help="имя этого устройства в списке у других "
             "(по умолчанию имя компьютера)",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port: укажите число от 1 до 65535")
    if not 1 <= args.udp_port <= 65535:
        parser.error("--udp-port: укажите число от 1 до 65535")
    if not is_valid_name(args.name):
        parser.error(
            "--name: нужно 1–64 печатаемых символа, не только пробелы"
        )
    return args


def format_size(size: int) -> str:
    """Переводит размер в байтах в короткую строку для пользователя.

    Args:
        size: Размер в байтах, целое неотрицательное число.

    Returns:
        Строка вида ``"512 Б"`` или ``"1,5 МиБ"``: одна цифра после
        запятой, единицы с шагом 1024.
    """
    if size < 1024:
        return f"{size} Б"
    value = size / 1024
    unit_index = 0
    while value >= 1024 and unit_index < len(SIZE_UNITS) - 1:
        value /= 1024
        unit_index += 1
    return f"{value:.1f} {SIZE_UNITS[unit_index]}".replace(".", ",")


def describe_file(path: Path) -> str:
    """Готовит строку для списка файлов: имя и размер.

    Args:
        path: Путь к выбранному файлу.

    Returns:
        Строка вида ``"отчёт.pdf (1,5 МиБ)"``. Если размер узнать
        не удалось, вместо него пишется «файл недоступен».
    """
    try:
        size = path.stat().st_size
    except OSError:
        return f"{path.name} (файл недоступен)"
    return f"{path.name} ({format_size(size)})"


def device_label(key: tuple[str, int], name: str) -> str:
    """Готовит строку для списка устройств.

    Args:
        key: Пара ``(IP-адрес, http_port)`` из модуля ``discovery``.
        name: Имя устройства из UDP-ответа сервера.

    Returns:
        Строка вида ``"Ноутбук Кирилла (192.168.1.15:8000)"``.
    """
    host, port = key
    return f"{name} ({host}:{port})"


def sorted_devices(servers: discovery.Servers) -> list[tuple[str, int]]:
    """Упорядочивает устройства для показа в списке.

    Устройства сортируются по имени без учёта регистра, а при
    одинаковых именах — по IP-адресу и порту, поэтому порядок
    в списке не прыгает между обновлениями.

    Args:
        servers: Словарь устройств из ``discovery``: ключ
            ``(IP-адрес, http_port)``, значение ``{"name": ...,
            "last_seen": ...}``.

    Returns:
        Список ключей устройств в порядке показа.
    """
    return sorted(
        servers, key=lambda key: (str(servers[key]["name"]).lower(), key)
    )


def make_base_url(key: tuple[str, int]) -> str:
    """Собирает адрес сервера для функций модуля ``client``.

    Args:
        key: Пара ``(IP-адрес, http_port)`` выбранного устройства.

    Returns:
        Адрес вида ``"http://192.168.1.15:8000"``.
    """
    host, port = key
    return f"http://{host}:{port}"


def incoming_label(card: server.Transfer) -> str:
    """Готовит строку для списка входящих заявок.

    Args:
        card: Заявка из ``server.Receiver``.

    Returns:
        Строка вида ``"отчёт.pdf (1,5 МиБ)"``.
    """
    return f"{card.filename} ({format_size(card.size)})"


def saved_path(folder: Path, card: server.Transfer) -> Path:
    """Возвращает путь, по которому сервер сохранил принятый файл.

    Сервер кладёт каждый файл в отдельную папку с номером заявки,
    поэтому файлы с одинаковыми именами не перезаписывают друг друга.

    Args:
        folder: Папка для полученных файлов.
        card: Заявка со статусом ``completed``.

    Returns:
        Путь вида ``received/<id>/<имя файла>``.
    """
    return folder / card.id / card.filename


def run_receiver(
    app: Flask,
    port: int,
    udp_port: int,
    name: str,
    inbox: queue.Queue,
) -> None:
    """Запускает сервер приёма; работает в фоновом потоке.

    Сервер работает, пока работает программа. Если его не удалось
    запустить (например, порт занят), ошибка передаётся окну через
    ту же очередь, в которую сервер кладёт заявки.

    Args:
        app: Приложение Flask из ``server.create_app``.
        port: HTTP-порт приёма файлов.
        udp_port: UDP-порт, на котором сервер отвечает на поиск.
        name: Имя этого устройства для списка у других.
        inbox: Очередь заявок сервера; сюда же кладётся
            ``ReceiveError`` при ошибке запуска.
    """
    try:
        server.run_server(app, RECEIVE_HOST, port, udp_port, name)
    except OSError as err:
        error = ReceiveError(f"приём файлов не запущен: {err}")
        error.__cause__ = err
        inbox.put(error)


def file_size(path: Path) -> int:
    """Узнаёт размер файла для полосы прогресса.

    Args:
        path: Путь к отправляемому файлу.

    Returns:
        Размер в байтах или 0, если файл недоступен. Об ошибке чтения
        пользователю сообщит ``client.send_file``, а полосе прогресса
        достаточно нуля.
    """
    try:
        return path.stat().st_size
    except OSError:
        return 0


class ProgressCounter:
    """Считает отправленные байты файла и сообщает о них окну.

    Объект передаётся в ``client.send_file`` вместо функции
    ``on_progress``: его вызывают после каждой прочитанной части файла
    с числом прочитанных байтов. Чтобы не засыпать окно сообщениями,
    в очередь попадает только изменение целого процента.

    Attributes:
        events: Очередь сообщений для окна.
        total: Размер файла в байтах.
        sent: Сколько байтов уже прочитано для отправки.
        percent: Последний процент, о котором сообщили окну,
            или -1, если сообщений ещё не было.
    """

    def __init__(self, events: queue.Queue, total: int) -> None:
        """Сохраняет очередь и размер файла.

        Args:
            events: Очередь сообщений для окна.
            total: Размер файла в байтах.
        """
        self.events = events
        self.total = total
        self.sent = 0
        self.percent = -1

    def __call__(self, count: int) -> None:
        """Учитывает очередную часть файла.

        Args:
            count: Сколько байтов прочитано за последний раз.
        """
        self.sent += count
        percent = min(self.sent * 100 // max(self.total, 1), 100)
        if percent != self.percent:
            self.percent = percent
            self.events.put(("progress", self.sent, self.total))


def send_files(
    base_url: str,
    paths: list[Path],
    events: queue.Queue,
    cancel_event: threading.Event,
) -> None:
    """Отправляет файлы по очереди и сообщает окну о каждом шаге.

    Каждый файл отправляет ``client.send_file``: он считает SHA-256,
    создаёт заявку, ждёт решения получателя, загружает файл и сам
    отменяет заявку при сбое или отмене. Функция работает в фоновом
    потоке. Ошибка одного файла не останавливает отправку остальных,
    а отмена останавливает всё. Сообщение ``("finished", ...)``
    отправляется всегда, даже при непредвиденной ошибке, чтобы окно
    не осталось в режиме отправки.

    Args:
        base_url: Адрес сервера вида ``http://IPv4:порт``.
        paths: Пути к файлам в порядке отправки.
        events: Очередь сообщений для окна: ``("file", номер, всего,
            имя)``, ``("stage", текст)``, ``("progress", отправлено,
            всего)``, ``("done", имя)``, ``("failed", имя, текст
            ошибки)``, ``("cancelled", имя)`` и ``("finished",
            отправлено, всего)``.
        cancel_event: Событие отмены, которое устанавливает окно.
    """
    sent_count = 0
    try:
        for number, path in enumerate(paths, start=1):
            events.put(("file", number, len(paths), path.name))
            counter = ProgressCounter(events, file_size(path))
            try:
                client.send_file(
                    base_url,
                    path,
                    on_progress=counter,
                    cancel_event=cancel_event,
                    on_stage=lambda text: events.put(("stage", text)),
                )
            except TransferCancelledError:
                events.put(("cancelled", path.name))
                break
            except DropletError as err:
                events.put(("failed", path.name, str(err)))
            else:
                sent_count += 1
                events.put(("done", path.name))
    finally:
        events.put(("finished", sent_count, len(paths)))


class DropletApp:
    """Главное окно Droplet: вкладки «Отправка» и «Приём» и общий журнал.

    Обнаружение устройств, отправка и сервер приёма работают в отдельных
    потоках и передают данные через очереди. Окно раз в ``POLL_MS``
    миллисекунд забирает их и обновляет виджеты: tkinter разрешает
    менять виджеты только из главного потока.

    Attributes:
        root: Главное окно tkinter.
        udp_port: UDP-порт обнаружения устройств.
        http_port: HTTP-порт приёма файлов на этом устройстве.
        name: Имя этого устройства для списка у других.
        receiver: Хранилище входящих заявок из модуля ``server``.
        inbox: Очередь новых и принятых заявок от сервера и ошибок
            ``ReceiveError``.
        incoming: Ожидающие решения заявки в порядке строк списка.
        devices: Последний снимок устройств из ``discovery``.
        device_keys: Ключи устройств в порядке строк списка.
        files: Пути к выбранным файлам в порядке отправки.
        discovery_updates: Очередь снимков устройств и ошибок
            ``DiscoveryError`` от потока обнаружения.
        stop_discovery: Событие остановки потока обнаружения.
        events: Очередь сообщений от потока отправки.
        cancel_event: Событие отмены текущей отправки.
        sending: ``True``, пока идёт отправка.
        poll_job: Номер запланированного вызова ``poll_queues``
            или ``None``.
        notebook: Вкладки «Отправка» и «Приём».
        receive_tab: Вкладка «Приём».
        device_list: Список найденных устройств.
        devices_label: Подпись о ходе поиска устройств.
        file_list: Список выбранных файлов.
        add_button: Кнопка «Добавить файлы…».
        remove_button: Кнопка «Убрать выбранные».
        clear_button: Кнопка «Очистить».
        send_button: Кнопка «Отправить».
        cancel_button: Кнопка «Отменить».
        file_label: Подпись с номером и именем текущего файла.
        stage_label: Подпись с текущим этапом отправки.
        progress: Полоса прогресса текущего файла в процентах.
        progress_label: Подпись с процентом и объёмом отправленного.
        receive_label: Подпись с настройками или ошибкой приёма.
        incoming_list: Список входящих заявок.
        accept_button: Кнопка «Принять».
        decline_button: Кнопка «Отклонить».
        log: Журнал отправки и приёма.
    """

    def __init__(
        self,
        root: tk.Tk,
        udp_port: int,
        http_port: int,
        name: str,
        folder: Path,
    ) -> None:
        """Создаёт виджеты окна. Фоновые потоки запускает ``start``.

        Args:
            root: Главное окно tkinter.
            udp_port: UDP-порт обнаружения устройств.
            http_port: HTTP-порт приёма файлов.
            name: Имя этого устройства для списка у других.
            folder: Папка для полученных файлов.
        """
        self.root = root
        self.udp_port = udp_port
        self.http_port = http_port
        self.name = name
        self.receiver = server.Receiver(folder)
        self.inbox = queue.Queue()
        self.incoming: list[server.Transfer] = []
        self.devices: discovery.Servers = {}
        self.device_keys: list[tuple[str, int]] = []
        self.files: list[Path] = []
        self.discovery_updates = queue.Queue()
        self.stop_discovery = threading.Event()
        self.events = queue.Queue()
        self.cancel_event = threading.Event()
        self.sending = False
        self.poll_job: str | None = None

        root.title(f"Droplet — {name}")
        root.minsize(520, 640)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.notebook = ttk.Notebook(root)
        self.notebook.grid(row=0, column=0, sticky="nsew", padx=8, pady=4)
        send_tab = ttk.Frame(self.notebook)
        send_tab.columnconfigure(0, weight=1)
        self.notebook.add(send_tab, text="Отправка")
        self.receive_tab = ttk.Frame(self.notebook)
        self.receive_tab.columnconfigure(0, weight=1)
        self.receive_tab.rowconfigure(1, weight=1)
        self.notebook.add(self.receive_tab, text="Приём")
        self.build_devices_frame(send_tab)
        self.build_files_frame(send_tab)
        self.build_send_frame(send_tab)
        self.build_receive_tab(self.receive_tab)
        self.build_log()
        self.refresh_buttons()

    def build_devices_frame(self, parent: ttk.Frame) -> None:
        """Создаёт рамку со списком устройств в сети.

        Args:
            parent: Вкладка, в которой размещается рамка.
        """
        frame = ttk.LabelFrame(parent, text="Устройства в сети")
        frame.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        frame.columnconfigure(0, weight=1)
        self.device_list = tk.Listbox(
            frame, height=5, exportselection=False
        )
        self.device_list.grid(row=0, column=0, sticky="nsew")
        self.device_list.bind(
            "<<ListboxSelect>>", lambda event: self.refresh_buttons()
        )
        self.devices_label = ttk.Label(frame, text="Поиск устройств…")
        self.devices_label.grid(row=1, column=0, sticky="w")

    def build_files_frame(self, parent: ttk.Frame) -> None:
        """Создаёт рамку со списком файлов и кнопками для него.

        Args:
            parent: Вкладка, в которой размещается рамка.
        """
        frame = ttk.LabelFrame(parent, text="Файлы для отправки")
        frame.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)
        frame.columnconfigure(0, weight=1)
        self.file_list = tk.Listbox(
            frame, height=6, selectmode=tk.EXTENDED, exportselection=False
        )
        self.file_list.grid(row=0, column=0, columnspan=3, sticky="nsew")
        self.add_button = ttk.Button(
            frame, text="Добавить файлы…", command=self.add_files
        )
        self.add_button.grid(row=1, column=0, sticky="w")
        self.remove_button = ttk.Button(
            frame, text="Убрать выбранные", command=self.remove_files
        )
        self.remove_button.grid(row=1, column=1, padx=4)
        self.clear_button = ttk.Button(
            frame, text="Очистить", command=self.clear_files
        )
        self.clear_button.grid(row=1, column=2)

    def build_send_frame(self, parent: ttk.Frame) -> None:
        """Создаёт кнопки отправки и рамку с полосой прогресса.

        Args:
            parent: Вкладка, в которой размещаются виджеты.
        """
        buttons = ttk.Frame(parent)
        buttons.grid(row=2, column=0, sticky="e", padx=4, pady=4)
        self.send_button = ttk.Button(
            buttons, text="Отправить", command=self.start_sending
        )
        self.send_button.grid(row=0, column=0)
        self.cancel_button = ttk.Button(
            buttons, text="Отменить", command=self.cancel_sending
        )
        self.cancel_button.grid(row=0, column=1, padx=(4, 0))

        frame = ttk.LabelFrame(parent, text="Ход отправки")
        frame.grid(row=3, column=0, sticky="nsew", padx=4, pady=4)
        frame.columnconfigure(0, weight=1)
        self.file_label = ttk.Label(frame, text="")
        self.file_label.grid(row=0, column=0, sticky="w")
        self.stage_label = ttk.Label(frame, text="")
        self.stage_label.grid(row=1, column=0, sticky="w")
        self.progress = ttk.Progressbar(frame, maximum=100)
        self.progress.grid(row=2, column=0, sticky="ew")
        self.progress_label = ttk.Label(frame, text="")
        self.progress_label.grid(row=3, column=0, sticky="w")

    def build_receive_tab(self, parent: ttk.Frame) -> None:
        """Создаёт вкладку приёма: настройки, входящие заявки, кнопки.

        Args:
            parent: Вкладка «Приём».
        """
        self.receive_label = ttk.Label(
            parent,
            text=f"Это устройство: {self.name}, HTTP-порт {self.http_port}, "
                 f"папка: {self.receiver.folder}",
        )
        self.receive_label.grid(row=0, column=0, sticky="w", padx=4, pady=4)
        frame = ttk.LabelFrame(parent, text="Входящие файлы")
        frame.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.incoming_list = tk.Listbox(
            frame, height=8, exportselection=False
        )
        self.incoming_list.grid(row=0, column=0, columnspan=2, sticky="nsew")
        self.incoming_list.bind(
            "<<ListboxSelect>>", lambda event: self.refresh_buttons()
        )
        self.accept_button = ttk.Button(
            frame, text="Принять", command=lambda: self.decide(accept=True)
        )
        self.accept_button.grid(row=1, column=0, sticky="e")
        self.decline_button = ttk.Button(
            frame, text="Отклонить",
            command=lambda: self.decide(accept=False),
        )
        self.decline_button.grid(row=1, column=1, padx=(4, 0))
        hint = ttk.Label(
            parent,
            text=f"Отправитель ждёт решения {client.DECISION_TIMEOUT} с, "
                 f"потом отменяет заявку.",
        )
        hint.grid(row=2, column=0, sticky="w", padx=4)

    def build_log(self) -> None:
        """Создаёт общий журнал отправки и приёма под вкладками."""
        frame = ttk.LabelFrame(self.root, text="Журнал")
        frame.grid(row=1, column=0, sticky="nsew", padx=8, pady=4)
        frame.columnconfigure(0, weight=1)
        self.log = ScrolledText(frame, height=6, state=tk.DISABLED)
        self.log.grid(row=0, column=0, sticky="nsew")

    def start(self) -> None:
        """Запускает сервер приёма, обнаружение устройств и опрос очередей."""
        app = server.create_app(self.receiver, self.inbox)
        threading.Thread(
            target=run_receiver,
            args=(app, self.http_port, self.udp_port, self.name,
                  self.inbox),
            daemon=True,
        ).start()
        threading.Thread(
            target=discovery.discover_servers,
            args=(self.stop_discovery, self.discovery_updates,
                  self.udp_port),
            daemon=True,
        ).start()
        self.poll_job = self.root.after(POLL_MS, self.poll_queues)

    def write_log(self, text: str) -> None:
        """Добавляет строку в конец журнала.

        Args:
            text: Строка для журнала.
        """
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def selected_device(self) -> tuple[str, int] | None:
        """Возвращает выбранное в списке устройство.

        Returns:
            Пара ``(IP-адрес, http_port)`` или ``None``, если ничего
            не выбрано.
        """
        selection = self.device_list.curselection()
        if not selection:
            return None
        return self.device_keys[selection[0]]

    def selected_incoming(self) -> server.Transfer | None:
        """Возвращает выбранную входящую заявку.

        Returns:
            Заявка или ``None``, если ничего не выбрано.
        """
        selection = self.incoming_list.curselection()
        if not selection:
            return None
        return self.incoming[selection[0]]

    def refresh_buttons(self) -> None:
        """Включает и выключает кнопки по текущему состоянию окна.

        Отправить можно, когда выбраны устройство и хотя бы один файл
        и отправка ещё не идёт. Во время отправки список файлов
        менять нельзя, зато можно её отменить. Принять или отклонить
        можно выбранную входящую заявку.
        """
        ready = self.selected_device() is not None and bool(self.files)
        idle = tk.DISABLED if self.sending else tk.NORMAL
        for button in (self.add_button, self.remove_button,
                       self.clear_button):
            button.configure(state=idle)
        if ready and not self.sending:
            self.send_button.configure(state=tk.NORMAL)
        else:
            self.send_button.configure(state=tk.DISABLED)
        if self.sending and not self.cancel_event.is_set():
            self.cancel_button.configure(state=tk.NORMAL)
        else:
            self.cancel_button.configure(state=tk.DISABLED)
        if self.selected_incoming() is None:
            decision = tk.DISABLED
        else:
            decision = tk.NORMAL
        self.accept_button.configure(state=decision)
        self.decline_button.configure(state=decision)

    def update_devices(self, servers: discovery.Servers) -> None:
        """Показывает новый снимок устройств, сохраняя выбор.

        Если выбранное устройство пропало из сети, выбор снимается.
        Это устройство тоже отвечает на поиск, поэтому оно помечается
        в списке: отправить файл самому себе можно, но легко перепутать.

        Args:
            servers: Словарь устройств из ``discovery``.
        """
        selected = self.selected_device()
        self.devices = servers
        self.device_keys = sorted_devices(servers)
        self.device_list.delete(0, tk.END)
        for key in self.device_keys:
            name = str(servers[key]["name"])
            label = device_label(key, name)
            if name == self.name and key[1] == self.http_port:
                label += " — это устройство"
            self.device_list.insert(tk.END, label)
        if selected in self.device_keys:
            self.device_list.selection_set(self.device_keys.index(selected))
        if self.device_keys:
            text = f"Найдено устройств: {len(self.device_keys)}"
        else:
            text = "Поиск устройств…"
        self.devices_label.configure(text=text)
        self.refresh_buttons()

    def refresh_files(self) -> None:
        """Перерисовывает список выбранных файлов."""
        self.file_list.delete(0, tk.END)
        for path in self.files:
            self.file_list.insert(tk.END, describe_file(path))
        self.refresh_buttons()

    def add_files(self) -> None:
        """Открывает диалог выбора файлов и добавляет их в список.

        Уже добавленные файлы повторно не добавляются.
        """
        names = filedialog.askopenfilenames(
            parent=self.root, title="Выберите файлы для отправки"
        )
        for name in names:
            path = Path(name)
            if path not in self.files:
                self.files.append(path)
        self.refresh_files()

    def remove_files(self) -> None:
        """Убирает из списка выделенные файлы."""
        selection = set(self.file_list.curselection())
        self.files = [
            path for index, path in enumerate(self.files)
            if index not in selection
        ]
        self.refresh_files()

    def clear_files(self) -> None:
        """Очищает список файлов."""
        self.files = []
        self.refresh_files()

    def refresh_incoming(self) -> None:
        """Сверяет список входящих заявок с сервером.

        Заявки берутся из ``receiver.pending()``, поэтому заявка,
        которую отправитель отменил или которая уже решена, сразу
        пропадает из списка. Выбор сохраняется по номеру заявки.
        На вкладке «Приём» показывается число ожидающих заявок.
        """
        pending = self.receiver.pending()
        new_ids = [card.id for card in pending]
        if new_ids == [card.id for card in self.incoming]:
            return
        selected = self.selected_incoming()
        self.incoming = pending
        self.incoming_list.delete(0, tk.END)
        for card in pending:
            self.incoming_list.insert(tk.END, incoming_label(card))
        if selected is not None and selected.id in new_ids:
            self.incoming_list.selection_set(new_ids.index(selected.id))
        if pending:
            text = f"Приём ({len(pending)})"
        else:
            text = "Приём"
        self.notebook.tab(self.receive_tab, text=text)
        self.refresh_buttons()

    def decide(self, accept: bool) -> None:
        """Принимает или отклоняет выбранную входящую заявку.

        Если отправитель успел отменить заявку, сервер не даст
        принять решение, и в журнал попадёт причина (PROTOCOL.md, §5.5).

        Args:
            accept: ``True`` — принять файл, ``False`` — отклонить.
        """
        card = self.selected_incoming()
        if card is None:
            return
        try:
            self.receiver.decide(card.id, accept=accept)
        except ProtocolError as err:
            self.write_log(f"{card.filename}: {err}")
        else:
            if accept:
                self.write_log(f"{card.filename}: принят, ждём загрузку")
            else:
                self.write_log(f"{card.filename}: отклонён")
        self.refresh_incoming()

    def handle_incoming(self, item: server.Transfer | ReceiveError) -> None:
        """Обрабатывает сообщение сервера приёма.

        Args:
            item: Новая заявка (статус ``pending``), сохранённый файл
                (статус ``completed``) или ошибка запуска приёма.
        """
        if isinstance(item, ReceiveError):
            self.receive_label.configure(text=f"Ошибка: {item}")
            self.write_log(f"Ошибка: {item}")
        elif item.status == "completed":
            path = saved_path(self.receiver.folder, item)
            self.write_log(f"Принят файл {item.filename}: {path}")
        else:
            self.write_log(f"Входящий запрос: {incoming_label(item)}")
            self.root.bell()

    def poll_queues(self) -> None:
        """Забирает сообщения фоновых потоков и обновляет окно.

        Вызывается таймером tkinter раз в ``POLL_MS`` миллисекунд
        и сам планирует следующий вызов.
        """
        while True:
            try:
                update = self.discovery_updates.get_nowait()
            except queue.Empty:
                break
            if isinstance(update, DiscoveryError):
                self.devices_label.configure(
                    text=f"Ошибка обнаружения: {update}"
                )
            else:
                self.update_devices(update)
        while True:
            try:
                item = self.inbox.get_nowait()
            except queue.Empty:
                break
            self.handle_incoming(item)
        self.refresh_incoming()
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            self.handle_event(event)
        self.poll_job = self.root.after(POLL_MS, self.poll_queues)

    def handle_event(self, event: tuple) -> None:
        """Обновляет окно по сообщению потока отправки.

        Args:
            event: Кортеж, первый элемент которого — вид сообщения
                (см. ``send_files``).
        """
        match event:
            case ("file", number, count, name):
                self.file_label.configure(
                    text=f"Файл {number} из {count}: {name}"
                )
                self.progress.configure(value=0)
                self.progress_label.configure(text="")
            case ("stage", text):
                self.stage_label.configure(text=text)
            case ("progress", sent, total):
                percent = min(sent * 100 // max(total, 1), 100)
                self.progress.configure(value=percent)
                self.progress_label.configure(
                    text=f"{percent} % ({format_size(sent)} "
                         f"из {format_size(total)})"
                )
            case ("done", name):
                self.progress.configure(value=100)
                self.write_log(f"{name}: отправлен")
            case ("failed", name, text):
                self.write_log(f"{name}: ошибка: {text}")
            case ("cancelled", name):
                self.write_log(f"{name}: отправка отменена")
            case ("finished", sent_count, count):
                self.sending = False
                self.stage_label.configure(
                    text=f"Готово: отправлено {sent_count} из {count}"
                )
                self.refresh_buttons()

    def start_sending(self) -> None:
        """Запускает отправку выбранных файлов в отдельном потоке.

        Поток обычный, не фоновый (``daemon=False``): если окно закроют
        во время отправки, Python дождётся, пока ``client.send_file``
        отменит заявку на сервере, и только потом завершится.
        """
        key = self.selected_device()
        if key is None or not self.files or self.sending:
            return
        name = str(self.devices[key]["name"])
        self.write_log(f"Отправка на {device_label(key, name)}")
        self.cancel_event = threading.Event()
        self.sending = True
        thread = threading.Thread(
            target=send_files,
            args=(make_base_url(key), list(self.files), self.events,
                  self.cancel_event),
        )
        thread.start()
        self.refresh_buttons()

    def cancel_sending(self) -> None:
        """Отменяет отправку по кнопке «Отменить».

        Окно только ставит событие отмены. ``client.send_file`` замечает
        его между этапами, в цикле ожидания решения и при чтении
        очередной части файла, отменяет заявку на сервере и бросает
        ``TransferCancelledError``.
        """
        if not self.sending:
            return
        self.cancel_event.set()
        self.stage_label.configure(text="Отмена…")
        self.refresh_buttons()

    def close(self, confirm: bool = True) -> None:
        """Закрывает окно и останавливает фоновые потоки.

        Если идёт отправка, сначала спрашивает подтверждение и отменяет
        её. Поток отправки сам отменит заявку на сервере до выхода
        из программы.

        Args:
            confirm: Спрашивать ли подтверждение, если идёт отправка.
        """
        if self.sending:
            if confirm and not messagebox.askyesno(
                "Droplet", "Отправка ещё идёт. Прервать её и выйти?",
                parent=self.root,
            ):
                return
            self.cancel_event.set()
        self.stop_discovery.set()
        if self.poll_job is not None:
            self.root.after_cancel(self.poll_job)
            self.poll_job = None
        self.root.destroy()


def main(argv: list[str] | None = None) -> int:
    """Точка входа: открывает окно и ждёт, пока его закроют.

    Args:
        argv: Список аргументов без имени программы. Если ``None``,
            берутся аргументы, с которыми запущена программа.

    Returns:
        Код завершения: 0 при успехе, 1 если окно не удалось открыть.
    """
    args = parse_args(argv)
    try:
        root = tk.Tk()
    except tk.TclError as err:
        print(f"Ошибка: не удалось открыть окно: {err}", file=sys.stderr)
        return 1
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    app = DropletApp(root, args.udp_port, args.port, args.name, args.folder)
    app.start()
    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.close(confirm=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
