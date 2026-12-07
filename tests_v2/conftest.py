"""Offline tests with isolated settings and temporary runtime storage."""

import logging
import os
import socket

import pytest

from cdash.settings import KEY_VARIABLES, get_settings


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    for key in (*KEY_VARIABLES, *(key for key in os.environ if key.startswith("CDASH_"))):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CDASH_DATA", str(tmp_path / "data"))
    # Even an explicit default load_secrets() must never read the user's file.
    monkeypatch.setenv("HOME", str(tmp_path))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
    logger = logging.getLogger("cdash")
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo

    def blocked(*args, **kwargs):
        raise AssertionError("Network access is forbidden in offline tests")

    def guarded_connect(self, address):
        if self.family != socket.AF_UNIX:
            blocked()
        return connect(self, address)

    def guarded_connect_ex(self, address):
        if self.family != socket.AF_UNIX:
            blocked()
        return connect_ex(self, address)

    def guarded_getaddrinfo(host, port, family=0, *args, **kwargs):
        if family != socket.AF_UNIX:
            blocked()
        return getaddrinfo(host, port, family, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
