"""Тесты для модуля gui."""

import queue
import socket
import threading
import tkinter as tk
from pathlib import Path

import pytest

import client
import gui
import server
from errors import (
    ConnectionLostError,
    DiscoveryError,
    TransferCancelledError,
    TransferDeclinedError,
)

BASE_URL = "http://198.51.100.1:8000"
KEY_A = ("198.51.100.1", 8000)
KEY_B = ("198.51.100.2", 8000)
OFFER = {"filename": "a.txt", "size": 4, "sha256": "0" * 64}


@pytest.fixture
def sample_file(tmp_path):
    """Создаёт временный файл file.txt с содержимым ``b"test"``.

    Args:
        tmp_path: Временная папка теста (встроенная фикстура pytest).

    Returns:
        Путь к созданному файлу.
    """
    file = tmp_path / "file.txt"
    file.write_bytes(b"test")
    return file


@pytest.fixture
def root():
    """Создаёт скрытое главное окно tkinter.

    Если графический дисплей недоступен (например, на сервере без
    экрана), тест пропускается.

    Yields:
        Объект ``tk.Tk``.
    """
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("нет графического дисплея")
    root.withdraw()
    yield root
    try:
        root.destroy()
    except tk.TclError:
        pass


@pytest.fixture
def app(root, tmp_path):
    """Создаёт окно Droplet без фоновых потоков.

    Устройство называется «Мой Mac», принимает файлы на порту 8000
    в папку ``received`` внутри временной папки теста.

    Args:
        root: Скрытое главное окно tkinter (фикстура ``root``).
        tmp_path: Временная папка теста (встроенная фикстура pytest).

    Returns:
        Объект ``gui.DropletApp``.
    """
    return gui.DropletApp(root, 8001, 8000, "Мой Mac", tmp_path / "received")


def servers(*items: tuple[tuple[str, int], str]) -> dict:
    """Собирает словарь устройств в формате модуля ``discovery``.

    Args:
        *items: Пары ``(ключ устройства, имя)``.

    Returns:
        Словарь ``{(IP, http_port): {"name": имя, "last_seen": 0.0}}``.
    """
    return {key: {"name": name, "last_seen": 0.0} for key, name in items}


def drain(events: queue.Queue) -> list[tuple]:
    """Забирает все сообщения из очереди.

    Args:
        events: Очередь сообщений потока отправки.

    Returns:
        Список сообщений в порядке поступления.
    """
    result = []
    while not events.empty():
        result.append(events.get_nowait())
    return result


def join_threads() -> None:
    """Ждёт завершения потоков, запущенных тестом."""
    for thread in threading.enumerate():
        if thread is not threading.current_thread():
            thread.join(timeout=1)


class FakeSendFile:
    """Подменяет ``client.send_file`` и запоминает вызовы.

    Для каждого файла сообщает этап «Отправка…», передаёт весь размер
    файла в ``on_progress`` и завершается удачно, если для имени файла
    не задано исключение в ``errors``.

    Attributes:
        errors: Исключения по имени файла, которые нужно бросить.
        calls: Аргументы вызовов: путь и именованные аргументы.
    """

    def __init__(self, errors: dict | None = None) -> None:
        """Сохраняет исключения для отдельных файлов.

        Args:
            errors: Словарь ``{имя файла: исключение}`` или ``None``.
        """
        self.errors = errors or {}
        self.calls = []

    def __call__(self, base_url, path, **kwargs) -> None:
        """Имитирует отправку одного файла.

        Args:
            base_url: Адрес сервера.
            path: Путь к файлу.
            **kwargs: ``on_progress``, ``cancel_event`` и ``on_stage``.

        Raises:
            DropletError: Если для этого файла задано исключение.
        """
        self.calls.append((base_url, path, kwargs))
        if path.name in self.errors:
            raise self.errors[path.name]
        kwargs["on_stage"]("Отправка…")
        kwargs["on_progress"](gui.file_size(path))


def test_parse_args_default():
    """По умолчанию порты из протокола, папка received, имя компьютера."""
    args = gui.parse_args([])
    assert (args.port, args.udp_port) == (8000, 8001)
    assert args.folder == Path("received")
    assert args.name == socket.gethostname()[:64]


def test_parse_args_custom():
    """Порты, папку и имя можно задать при запуске."""
    args = gui.parse_args([
        "--port", "9000", "--udp-port", "9001",
        "--folder", "files/in", "--name", "Ноутбук Кирилла",
    ])
    assert (args.port, args.udp_port) == (9000, 9001)
    assert args.folder == Path("files/in")
    assert args.name == "Ноутбук Кирилла"


@pytest.mark.parametrize(
    "argv",
    [
        ["--udp-port", "0"],
        ["--udp-port", "65536"],
        ["--udp-port", "abc"],
        ["--port", "0"],
        ["--port", "70000"],
        ["--name", "   "],
        ["--name", "a\tb"],
        ["--name", "x" * 65],
    ]
)
def test_parse_args_invalid(argv):
    """Неверный порт или имя завершает программу с кодом 2."""
    with pytest.raises(SystemExit) as info:
        gui.parse_args(argv)
    assert info.value.code == 2


@pytest.mark.parametrize("name", ["a", "Ноутбук Кирилла", "x" * 64])
def test_is_valid_name_ok(name):
    """Имена по правилу из протокола проходят проверку."""
    assert gui.is_valid_name(name)


@pytest.mark.parametrize("name", ["", "  ", "x" * 65, "a\nb", "a\u200bb"])
def test_is_valid_name_invalid(name):
    """Пустые, длинные и непечатаемые имена отклоняются."""
    assert not gui.is_valid_name(name)


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 Б"),
        (1023, "1023 Б"),
        (1024, "1,0 КиБ"),
        (1536, "1,5 КиБ"),
        (5 * 1024 ** 2, "5,0 МиБ"),
        (3 * 1024 ** 3, "3,0 ГиБ"),
        (2048 * 1024 ** 4, "2048,0 ТиБ"),
    ]
)
def test_format_size(size, expected):
    """Размер переводится в байты, КиБ, МиБ, ГиБ или ТиБ."""
    assert gui.format_size(size) == expected


def test_describe_file_ok(sample_file):
    """Для существующего файла показываются имя и размер."""
    assert gui.describe_file(sample_file) == "file.txt (4 Б)"


def test_describe_file_missing(tmp_path):
    """Для пропавшего файла вместо размера пишется предупреждение."""
    text = gui.describe_file(tmp_path / "none.txt")
    assert text == "none.txt (файл недоступен)"


def test_device_label():
    """Строка устройства содержит имя, адрес и порт."""
    label = gui.device_label(KEY_A, "Ноутбук")
    assert label == "Ноутбук (198.51.100.1:8000)"


def test_sorted_devices():
    """Устройства сортируются по имени без учёта регистра, затем по адресу."""
    key_c = ("198.51.100.3", 8000)
    found = servers((KEY_B, "b"), (KEY_A, "B"), (key_c, "a"))
    assert gui.sorted_devices(found) == [key_c, KEY_A, KEY_B]


def test_sorted_devices_empty():
    """Пустой словарь устройств даёт пустой список."""
    assert gui.sorted_devices({}) == []


def test_make_base_url():
    """Адрес сервера собирается из IP-адреса и HTTP-порта."""
    assert gui.make_base_url(KEY_A) == BASE_URL


def test_incoming_label():
    """Строка входящей заявки содержит имя и размер файла."""
    card = server.Transfer("abc", "отчёт.pdf", 1536, "0" * 64)
    assert gui.incoming_label(card) == "отчёт.pdf (1,5 КиБ)"


def test_saved_path():
    """Принятый файл лежит в папке с номером заявки."""
    card = server.Transfer("abc", "a.txt", 4, "0" * 64, "completed")
    assert gui.saved_path(Path("in"), card) == Path("in/abc/a.txt")


def test_run_receiver_arguments(monkeypatch):
    """Сервер запускается на всех интерфейсах с портами и именем окна."""
    calls = []
    monkeypatch.setattr(
        gui.server, "run_server", lambda *args: calls.append(args)
    )
    inbox = queue.Queue()
    gui.run_receiver("app", 9000, 9001, "Мой Mac", inbox)
    assert calls == [("app", gui.RECEIVE_HOST, 9000, 9001, "Мой Mac")]
    assert inbox.empty()


def test_run_receiver_port_busy(tmp_path):
    """Если HTTP-порт занят, окно получает ReceiveError, а не падение."""
    app = server.create_app(server.Receiver(tmp_path))
    inbox = queue.Queue()
    with socket.socket() as busy:
        busy.bind(("0.0.0.0", 0))
        busy.listen()
        port = busy.getsockname()[1]
        gui.run_receiver(app, port, 0, "Мой Mac", inbox)
    error = inbox.get_nowait()
    assert isinstance(error, gui.ReceiveError)
    assert str(error).startswith("приём файлов не запущен")


def test_file_size_ok(sample_file):
    """Размер существующего файла берётся с диска."""
    assert gui.file_size(sample_file) == 4


def test_file_size_missing(tmp_path):
    """Для недоступного файла размер равен нулю, исключения нет."""
    assert gui.file_size(tmp_path / "none.txt") == 0


def test_progress_counter_reports_percent_changes():
    """В очередь попадает только изменение целого процента."""
    events = queue.Queue()
    counter = gui.ProgressCounter(events, 1000)
    for _ in range(4):
        counter(5)
    counter(980)
    assert counter.sent == 1000
    assert drain(events) == [
        ("progress", 5, 1000),
        ("progress", 10, 1000),
        ("progress", 20, 1000),
        ("progress", 1000, 1000),
    ]


def test_progress_counter_empty_file():
    """Для нулевого размера процент не превышает 100 и деления на 0 нет."""
    events = queue.Queue()
    counter = gui.ProgressCounter(events, 0)
    counter(10)
    assert drain(events) == [("progress", 10, 0)]
    assert counter.percent == 100


def test_send_files_ok(sample_file, monkeypatch):
    """Файл уходит через client.send_file с прогрессом, этапом и отменой."""
    fake = FakeSendFile()
    monkeypatch.setattr(client, "send_file", fake)
    events = queue.Queue()
    cancel_event = threading.Event()
    gui.send_files(BASE_URL, [sample_file], events, cancel_event)
    base_url, path, kwargs = fake.calls[0]
    assert (base_url, path) == (BASE_URL, sample_file)
    assert kwargs["cancel_event"] is cancel_event
    assert isinstance(kwargs["on_progress"], gui.ProgressCounter)
    assert drain(events) == [
        ("file", 1, 1, "file.txt"),
        ("stage", "Отправка…"),
        ("progress", 4, 4),
        ("done", "file.txt"),
        ("finished", 1, 1),
    ]


def test_send_files_continues_after_error(sample_file, tmp_path, monkeypatch):
    """Ошибка одного файла не мешает отправить следующий."""
    other = tmp_path / "other.txt"
    other.write_bytes(b"x")
    fake = FakeSendFile(
        {"file.txt": TransferDeclinedError("получатель отклонил файл")}
    )
    monkeypatch.setattr(client, "send_file", fake)
    events = queue.Queue()
    gui.send_files(BASE_URL, [sample_file, other], events, threading.Event())
    sent = drain(events)
    assert ("failed", "file.txt", "получатель отклонил файл") in sent
    assert ("done", "other.txt") in sent
    assert sent[-1] == ("finished", 1, 2)


def test_send_files_cancelled(sample_file, tmp_path, monkeypatch):
    """Отмена останавливает отправку всех оставшихся файлов."""
    fake = FakeSendFile({"file.txt": TransferCancelledError("отменено")})
    monkeypatch.setattr(client, "send_file", fake)
    events = queue.Queue()
    paths = [sample_file, tmp_path / "other.txt"]
    gui.send_files(BASE_URL, paths, events, threading.Event())
    assert drain(events) == [
        ("file", 1, 2, "file.txt"),
        ("cancelled", "file.txt"),
        ("finished", 0, 2),
    ]
    assert len(fake.calls) == 1


def test_send_files_unexpected_error(sample_file, monkeypatch):
    """Даже при непредвиденной ошибке окно получает ("finished", ...)."""
    fake = FakeSendFile({"file.txt": RuntimeError("сбой")})
    monkeypatch.setattr(client, "send_file", fake)
    events = queue.Queue()
    with pytest.raises(RuntimeError):
        gui.send_files(BASE_URL, [sample_file], events, threading.Event())
    assert drain(events)[-1] == ("finished", 0, 1)


def test_send_files_connection_lost(sample_file, monkeypatch):
    """Текст ошибки клиента попадает в сообщение для окна без изменений."""
    fake = FakeSendFile({"file.txt": ConnectionLostError("разрыв соединения")})
    monkeypatch.setattr(client, "send_file", fake)
    events = queue.Queue()
    gui.send_files(BASE_URL, [sample_file], events, threading.Event())
    assert ("failed", "file.txt", "разрыв соединения") in drain(events)


def test_app_initial_state(app):
    """В новом окне нечего отправлять и нечего отменять."""
    assert str(app.send_button["state"]) == tk.DISABLED
    assert str(app.cancel_button["state"]) == tk.DISABLED
    assert app.devices_label.cget("text") == "Поиск устройств…"


def test_update_devices_keeps_selection(app):
    """После обновления списка выбранное устройство остаётся выбранным."""
    app.update_devices(servers((KEY_B, "Б")))
    app.device_list.selection_set(0)
    app.update_devices(servers((KEY_B, "Б"), (KEY_A, "А")))
    assert app.selected_device() == KEY_B
    assert app.device_list.get(0) == "А (198.51.100.1:8000)"
    assert app.devices_label.cget("text") == "Найдено устройств: 2"


def test_update_devices_selected_disappears(app):
    """Если выбранное устройство пропало из сети, выбор снимается."""
    app.update_devices(servers((KEY_A, "А")))
    app.device_list.selection_set(0)
    app.update_devices({})
    assert app.selected_device() is None
    assert app.devices_label.cget("text") == "Поиск устройств…"


def test_add_files_without_duplicates(app, sample_file, monkeypatch):
    """Файлы из диалога добавляются в список по одному разу."""
    monkeypatch.setattr(
        gui.filedialog, "askopenfilenames",
        lambda **kwargs: (str(sample_file), str(sample_file)),
    )
    app.add_files()
    app.add_files()
    assert app.files == [sample_file]
    assert app.file_list.get(0) == "file.txt (4 Б)"


def test_add_files_dialog_cancelled(app, monkeypatch):
    """Если диалог закрыли без выбора, список не меняется."""
    monkeypatch.setattr(
        gui.filedialog, "askopenfilenames", lambda **kwargs: ""
    )
    app.add_files()
    assert app.files == []


def test_remove_and_clear_files(app, tmp_path):
    """Выделенные файлы убираются, «Очистить» убирает все."""
    app.files = [tmp_path / "a", tmp_path / "b", tmp_path / "c"]
    app.refresh_files()
    app.file_list.selection_set(0)
    app.file_list.selection_set(2)
    app.remove_files()
    assert app.files == [tmp_path / "b"]
    app.clear_files()
    assert app.files == []
    assert app.file_list.size() == 0


def test_send_button_needs_device_and_files(app, sample_file):
    """Кнопка «Отправить» включается, только когда выбрано всё нужное."""
    app.files = [sample_file]
    app.refresh_files()
    assert str(app.send_button["state"]) == tk.DISABLED
    app.update_devices(servers((KEY_A, "А")))
    app.device_list.selection_set(0)
    app.refresh_buttons()
    assert str(app.send_button["state"]) == tk.NORMAL


def test_start_sending(app, sample_file, monkeypatch):
    """Отправка уходит в отдельный поток с адресом выбранного устройства."""
    calls = []

    def fake_send_files(*args):
        """Запоминает аргументы и то, фоновый ли поток.

        Args:
            *args: Аргументы ``send_files``.
        """
        calls.append((args, threading.current_thread().daemon))

    monkeypatch.setattr(gui, "send_files", fake_send_files)
    app.update_devices(servers((KEY_A, "А")))
    app.device_list.selection_set(0)
    app.files = [sample_file]
    app.start_sending()
    assert app.sending
    assert str(app.add_button["state"]) == tk.DISABLED
    assert str(app.cancel_button["state"]) == tk.NORMAL
    join_threads()
    (base_url, paths, events, cancel_event), daemon = calls[0]
    assert not daemon
    assert (base_url, paths) == (BASE_URL, [sample_file])
    assert events is app.events and cancel_event is app.cancel_event


def test_start_sending_without_device(app, sample_file, monkeypatch):
    """Без выбранного устройства отправка не начинается."""
    monkeypatch.setattr(gui, "send_files", pytest.fail)
    app.files = [sample_file]
    app.start_sending()
    assert not app.sending


def test_handle_events(app):
    """Сообщения потока отправки отражаются в подписях, полосе и журнале."""
    app.sending = True
    app.handle_event(("file", 1, 2, "a.txt"))
    app.handle_event(("stage", "Отправка…"))
    app.handle_event(("progress", 512, 1024))
    assert app.file_label.cget("text") == "Файл 1 из 2: a.txt"
    assert app.stage_label.cget("text") == "Отправка…"
    assert app.progress["value"] == 50
    assert app.progress_label.cget("text") == "50 % (512 Б из 1,0 КиБ)"
    app.handle_event(("done", "a.txt"))
    app.handle_event(("failed", "b.txt", "разрыв соединения"))
    app.handle_event(("finished", 1, 2))
    log = app.log.get("1.0", tk.END)
    assert "a.txt: отправлен" in log
    assert "b.txt: ошибка: разрыв соединения" in log
    assert app.stage_label.cget("text") == "Готово: отправлено 1 из 2"
    assert not app.sending


def test_cancel_sending(app):
    """«Отменить» ставит событие отмены и выключает кнопку."""
    app.sending = True
    app.cancel_sending()
    assert app.cancel_event.is_set()
    assert app.stage_label.cget("text") == "Отмена…"
    assert str(app.cancel_button["state"]) == tk.DISABLED


def test_cancel_sending_when_idle(app):
    """Если отправка не идёт, отмена ничего не делает."""
    app.cancel_sending()
    assert not app.cancel_event.is_set()


def test_poll_queues(app):
    """Снимки устройств и ошибки обнаружения попадают в окно."""
    app.discovery_updates.put(servers((KEY_A, "А")))
    app.events.put(("stage", "Отправка…"))
    app.poll_queues()
    assert app.device_keys == [KEY_A]
    assert app.stage_label.cget("text") == "Отправка…"
    assert app.poll_job is not None
    app.discovery_updates.put(DiscoveryError("нет сети"))
    app.poll_queues()
    assert app.devices_label.cget("text") == "Ошибка обнаружения: нет сети"


def test_start_and_close(app, monkeypatch):
    """start запускает приём и обнаружение, close останавливает таймер."""
    calls = []
    receivers = []
    monkeypatch.setattr(
        gui, "run_receiver", lambda *args: receivers.append(args)
    )

    def fake_discover(stop_event, updates_queue, port):
        """Запоминает аргументы вместо настоящего обнаружения.

        Args:
            stop_event: Событие остановки обнаружения.
            updates_queue: Очередь обновлений для окна.
            port: UDP-порт обнаружения.
        """
        calls.append((stop_event, updates_queue, port))

    monkeypatch.setattr(gui.discovery, "discover_servers", fake_discover)
    app.start()
    join_threads()
    assert calls == [(app.stop_discovery, app.discovery_updates, 8001)]
    assert receivers[0][1:] == (8000, 8001, "Мой Mac", app.inbox)
    assert app.poll_job is not None
    app.close()
    assert app.poll_job is None
    assert app.stop_discovery.is_set()


def test_handle_event_cancelled(app):
    """Отменённый файл отмечается в журнале."""
    app.handle_event(("cancelled", "a.txt"))
    assert "a.txt: отправка отменена" in app.log.get("1.0", tk.END)


def test_close_when_idle(app):
    """Закрытие окна останавливает обнаружение."""
    app.close()
    assert app.stop_discovery.is_set()
    with pytest.raises(tk.TclError):
        app.root.winfo_exists()


def test_close_while_sending_declined(app, monkeypatch):
    """Если пользователь не подтвердил выход, окно остаётся открытым."""
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: False)
    app.sending = True
    app.close()
    assert app.root.winfo_exists()
    assert not app.cancel_event.is_set()


def test_close_while_sending_confirmed(app, monkeypatch):
    """При подтверждённом выходе отправка отменяется, окно закрывается."""
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    app.sending = True
    app.close()
    assert app.cancel_event.is_set()
    with pytest.raises(tk.TclError):
        app.root.winfo_exists()


def test_main_without_display(monkeypatch, capsys):
    """Если окно не открылось, main печатает ошибку и возвращает 1."""
    def no_display():
        """Имитирует запуск без графического дисплея.

        Raises:
            tk.TclError: Всегда.
        """
        raise tk.TclError("no display name")

    monkeypatch.setattr(gui.tk, "Tk", no_display)
    assert gui.main([]) == 1
    assert "Ошибка: не удалось открыть окно" in capsys.readouterr().err


def test_main_runs_window(root, monkeypatch):
    """main создаёт окно, запускает потоки и ждёт закрытия окна."""
    started = []
    monkeypatch.setattr(
        gui.DropletApp, "start", lambda self: started.append(self)
    )
    monkeypatch.setattr(gui.tk.Tk, "mainloop", lambda self: self.destroy())
    argv = ["--udp-port", "9001", "--port", "9000", "--name", "Мой Mac"]
    assert gui.main(argv) == 0
    assert len(started) == 1
    assert started[0].udp_port == 9001
    assert started[0].http_port == 9000
    assert started[0].name == "Мой Mac"


def test_update_devices_marks_this_device(app):
    """Своё устройство (то же имя и HTTP-порт) помечается в списке."""
    app.update_devices(servers((KEY_A, "Мой Mac"), (KEY_B, "Другой")))
    assert app.device_list.get(1) == (
        "Мой Mac (198.51.100.1:8000) — это устройство"
    )
    assert app.device_list.get(0) == "Другой (198.51.100.2:8000)"


def test_refresh_incoming(app):
    """Новая заявка появляется в списке, а на вкладке видно их число."""
    app.receiver.offer(OFFER)
    app.refresh_incoming()
    assert app.incoming_list.get(0) == "a.txt (4 Б)"
    assert app.notebook.tab(app.receive_tab, "text") == "Приём (1)"
    assert str(app.accept_button["state"]) == tk.DISABLED
    app.incoming_list.selection_set(0)
    app.refresh_buttons()
    assert str(app.accept_button["state"]) == tk.NORMAL


def test_refresh_incoming_cancelled_by_sender(app):
    """Заявка, которую отменил отправитель, пропадает из списка."""
    card = app.receiver.offer(OFFER)
    app.refresh_incoming()
    app.receiver.cancel(card.id)
    app.refresh_incoming()
    assert app.incoming_list.size() == 0
    assert app.notebook.tab(app.receive_tab, "text") == "Приём"


def test_refresh_incoming_keeps_selection(app):
    """После появления новой заявки выбранная остаётся выбранной."""
    first = app.receiver.offer(OFFER)
    app.refresh_incoming()
    app.incoming_list.selection_set(0)
    app.receiver.offer({**OFFER, "filename": "b.txt"})
    app.refresh_incoming()
    assert app.selected_incoming().id == first.id
    assert app.incoming_list.size() == 2


@pytest.mark.parametrize(
    ("accept", "status", "text"),
    [
        (True, "accepted", "a.txt: принят, ждём загрузку"),
        (False, "declined", "a.txt: отклонён"),
    ]
)
def test_decide(app, accept, status, text):
    """Решение получателя попадает на сервер и в журнал."""
    card = app.receiver.offer(OFFER)
    app.refresh_incoming()
    app.incoming_list.selection_set(0)
    app.decide(accept=accept)
    assert app.receiver.get(card.id).status == status
    assert text in app.log.get("1.0", tk.END)
    assert app.incoming_list.size() == 0


def test_decide_cancelled_by_sender(app):
    """Если отправитель уже отменил заявку, окно сообщает об этом."""
    card = app.receiver.offer(OFFER)
    app.refresh_incoming()
    app.incoming_list.selection_set(0)
    app.receiver.cancel(card.id)
    app.decide(accept=True)
    log = app.log.get("1.0", tk.END)
    assert "a.txt: заявка отменена отправителем" in log
    assert app.receiver.get(card.id).status == "cancelled"


def test_decide_without_selection(app):
    """Без выбранной заявки решение не принимается."""
    card = app.receiver.offer(OFFER)
    app.refresh_incoming()
    app.decide(accept=True)
    assert app.receiver.get(card.id).status == "pending"


def test_handle_incoming(app):
    """Новая заявка, принятый файл и ошибка приёма попадают в журнал."""
    card = server.Transfer("abc", "a.txt", 4, "0" * 64)
    app.handle_incoming(card)
    app.handle_incoming(server.Transfer("abc", "a.txt", 4, "0" * 64,
                                        "completed"))
    app.handle_incoming(gui.ReceiveError("порт занят"))
    log = app.log.get("1.0", tk.END)
    assert "Входящий запрос: a.txt (4 Б)" in log
    path = gui.saved_path(app.receiver.folder, card)
    assert f"Принят файл a.txt: {path}" in log
    assert app.receive_label.cget("text") == "Ошибка: порт занят"


def test_poll_queues_inbox(app):
    """Заявки от сервера разбираются при опросе очередей."""
    card = app.receiver.offer(OFFER)
    app.inbox.put(card)
    app.poll_queues()
    assert "Входящий запрос: a.txt" in app.log.get("1.0", tk.END)
    assert app.incoming_list.size() == 1
