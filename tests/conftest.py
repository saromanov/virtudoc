from __future__ import annotations

import ipaddress
import socket

import pytest

from virtudoc.config import DATA_DIR_ENV
from virtudoc.db import open_db
from virtudoc.indexer.chunker import Chunker
from virtudoc.indexer.indexer import add_library, index_library


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    monkeypatch.setenv(DATA_DIR_ENV, str(path))
    return path


@pytest.fixture
def conn(tmp_path):
    connection = open_db(tmp_path / "index.db")
    yield connection
    connection.close()


GUIDE_MD = """---
title: Guide
---
# Руководство

Введение в библиотеку и общие сведения.

## Установка

Установите пакет через pip и проверьте версию.

### Требования

Нужен Python 3.11 или новее.

## API

Основные классы и функции.

### Middleware

Функция use принимает middleware и добавляет её в конвейер обработки.
Каждая middleware получает контекст и вызывает следующий обработчик.

### Ошибки

Иерархия исключений библиотеки.
"""

API_MD = """# API Reference

## Маршрутизация

Роутер сопоставляет пути с обработчиками.
"""

PLAIN_TXT = """Контракт очереди сообщений

Очередь доставляет события подписчикам с гарантией порядка.
"""


@pytest.fixture
def docs_dir(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text(GUIDE_MD, encoding="utf-8")
    (docs / "api.md").write_text(API_MD, encoding="utf-8")
    (docs / "queue.txt").write_text(PLAIN_TXT, encoding="utf-8")
    hidden = docs / ".git"
    hidden.mkdir()
    (hidden / "internals.md").write_text("# Служебное\n\nСкрытый файл.\n", encoding="utf-8")
    (docs / "style.css").write_text("body {}", encoding="utf-8")
    return docs


@pytest.fixture
def indexed(conn, docs_dir):
    lib_id = add_library(conn, docs_dir, "demo", version="1.0")
    stats = index_library(conn, lib_id, Chunker())
    return lib_id, stats


BLOCKED_NETWORK_MESSAGE = "outbound network disabled in tests"

_LOOPBACK_NAMES = frozenset({"localhost"})


def _is_loopback_host(host: object) -> bool:
    """True for a bind host or a name that resolves to the local machine."""
    if host is None:
        return True
    if not isinstance(host, str):
        return False
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_loopback_address(address: object) -> bool:
    if not isinstance(address, tuple) or not address:
        return False
    return _is_loopback_host(address[0])


def _install_network_guard(monkeypatch) -> None:
    """Patch outbound socket entry points; loopback and AF_UNIX keep working."""
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def guarded_connect(sock, address, *args, **kwargs):
        if sock.family == socket.AF_UNIX or _is_loopback_address(address):
            return real_connect(sock, address, *args, **kwargs)
        raise RuntimeError(BLOCKED_NETWORK_MESSAGE)

    def guarded_create_connection(address, *args, **kwargs):
        if _is_loopback_address(address):
            return real_create_connection(address, *args, **kwargs)
        raise RuntimeError(BLOCKED_NETWORK_MESSAGE)

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if _is_loopback_host(host):
            return real_getaddrinfo(host, port, *args, **kwargs)
        raise RuntimeError(BLOCKED_NETWORK_MESSAGE)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


@pytest.fixture
def blocked_network(monkeypatch):
    """Fail every outbound connection attempt; loopback and UNIX sockets pass."""
    # A loopback HTTP proxy would bypass the socket guard.
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")
    _install_network_guard(monkeypatch)
