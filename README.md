# Droplet

[English](#en) | [Русский](#ru)

<a name="en"></a>

Local network file sharing over HTTP with automatic device discovery via UDP.

Droplet lets you send files between computers on the same local network without cables, cloud services or a central server. Devices find each other automatically, the receiver confirms each transfer, and file integrity is verified with SHA-256.

> 🚧 The project is in active development.

## Project structure

```
droplet/
├── server.py          # HTTP server that receives files
├── client.py          # HTTP client that sends files
├── discovery.py       # UDP device discovery
├── gui.py             # Graphical interface
├── tests/             # Tests
└── requirements.txt   # Dependencies
```

## Tech stack

- [Flask](https://flask.palletsprojects.com/) — HTTP server
- [Requests](https://requests.readthedocs.io/) — HTTP client
- [tqdm](https://tqdm.github.io/) — progress bar
- `socket`, `hashlib`, `threading` — Python standard library

## Team

- Vnukov Alexander — Client
- Pastushkova Sofya — Discovery & GUI
- Simakov Kirill — Server

Course project for the AIP course, MIEM HSE University, 2026.

---

<a name="ru"></a>

## Droplet — русская версия

Передача файлов по локальной сети через HTTP с автоматическим обнаружением устройств по UDP.

Droplet позволяет пересылать файлы между компьютерами в одной локальной сети без проводов, облачных сервисов и центрального сервера. Устройства находят друг друга автоматически, получатель подтверждает каждую передачу, а целостность файла проверяется по хэшу SHA-256.

> 🚧 Проект в активной разработке.

### Структура проекта

```
droplet/
├── server.py          # HTTP-сервер для приёма файлов
├── client.py          # HTTP-клиент для отправки файлов
├── discovery.py       # Обнаружение устройств по UDP
├── gui.py             # Графический интерфейс
├── tests/             # Тесты
└── requirements.txt   # Зависимости
```

### Технологии

- [Flask](https://flask.palletsprojects.com/) — HTTP-сервер
- [Requests](https://requests.readthedocs.io/) — HTTP-клиент
- [tqdm](https://tqdm.github.io/) — прогресс-бар
- `socket`, `hashlib`, `threading` — стандартная библиотека Python

### Команда

- Внуков Александр — Клиентская часть
- Пастушкова Софья О. — Обнаружение и интерфейс
- Симаков Кирилл С. — Серверная часть

Учебный проект по предмету «АИП», МИЭМ НИУ ВШЭ, 2026.

### Как принять первый файл

Понадобятся Python 3.15 и два терминала. Следующий пример использует сервер
и библиотеку Requests. На одном компьютере оба терминала откройте в корне
Droplet. Для двух компьютеров запустите первый терминал у получателя,
второй — у отправителя, оба устройства должны быть в одной локальной сети.

**Подготовка.** В Linux или macOS создайте окружение и установите зависимости:

```sh
python3.15 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

В Windows PowerShell команды для создания и активации — `py -3.15 -m venv .venv`
и `./.venv/Scripts/Activate.ps1`. Команда установки пакетов та же.

**Терминал получателя.** Запустите сервер. Можно выбрать другую папку
для полученных файлов и другой порт:

```sh
python server.py --folder received --port 8000
```

**Терминал отправителя.** Активируйте здесь то же окружение, запустите
`python` и вставьте блок целиком в обычную консоль Python. Для опыта выбран
файл `README.md`. При отправке на другой компьютер укажите в `base` адрес
получателя в локальной сети и его порт.

```python
from pathlib import Path
import requests
from client import file_sha256

path = Path("README.md")
base = "http://127.0.0.1:8000"
offer = {"filename": path.name, "size": path.stat().st_size, "sha256": file_sha256(path)}
response = requests.post(base + "/transfers", json=offer, timeout=10)
response.raise_for_status()
card_url = base + response.headers["Location"]
print(response.json()["status"])
```

Вы увидите `pending`. В **терминале получателя** появятся имя и размер файла.
Введите `да` и нажмите Enter. В терминале отправителя выполните:

```python
state = requests.get(card_url, timeout=10).json()["status"]
print(state)
```

Когда появится `accepted`, выполните следующий блок. После строки с
`requests.put` в интерактивной консоли нужна пустая строка для завершения
блока `with`.

```python
headers = {"Content-Type": "application/octet-stream"}
with path.open("rb") as stream:
    result = requests.put(card_url + "/content", data=stream, headers=headers, timeout=60)

result.raise_for_status()
print(result.json()["status"], result.json()["id"])
```

При успехе вы увидите `completed` и номер заявки. На компьютере получателя
откройте `received/<номер заявки>/README.md`. Для проверки отказа создайте
новую заявку и введите `нет`. Её статус станет `declined`. Сервер завершает
работу по Ctrl+C. Все тесты запускаются командой `pytest` из корня проекта.

![Сеанс приёма файла в терминале получателя](docs/receive-demo.png)

[Справка по HTTP и классам сервера](docs/server.rst) · [Версия HTML](docs/server.html) · [Построчный разбор сервера и тестов](docs/server-lines.md)
