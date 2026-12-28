"""Controllo automatico degli host in sidebar: frequenza e destinazioni."""

import socket
import threading
import time

import pytest

from session_panel import SessionPanel


class _Pannello:
    """La sola logica di controllo, senza widget GTK."""

    _REACH_SKIP_PROTO = SessionPanel._REACH_SKIP_PROTO
    _REACH_TICK = 0.02
    _reach_targets = SessionPanel._reach_targets
    _reach_scaduti = SessionPanel._reach_scaduti
    _reach_loop = SessionPanel._reach_loop
    _reach_visibilita = SessionPanel._reach_visibilita
    _reach_ferma = SessionPanel._reach_ferma

    def __init__(self, profili):
        self._profili = profili
        self._reach = {}
        self._reach_esiti = {}
        self._reach_enabled = True
        self._reach_visibile = True
        self._reach_interval = 600
        self._reach_stop = False
        self._reach_sveglia = threading.Event()

    def _reach_refresh(self):
        return False


def _ssh(host, **extra):
    return {"protocol": "ssh", "host": host, "port": "2223", **extra}


def test_same_host_and_port_checked_once():
    p = _Pannello({"a": _ssh("Srv"), "b": _ssh("srv"), "c": _ssh("srv", port="22")})
    assert p._reach_scaduti(p._reach_targets(), 0) == {("srv", 2223), ("srv", 22)}


def test_interval_is_respected():
    p = _Pannello({"a": _ssh("srv")})
    p._reach_esiti[("srv", 2223)] = (1000.0, True)
    assert p._reach_scaduti(p._reach_targets(), 1599.0) == set()
    assert p._reach_scaduti(p._reach_targets(), 1600.0) == {("srv", 2223)}


@pytest.mark.parametrize("campo", ["_reach_enabled", "_reach_visibile"])
def test_no_checks_when_disabled_or_hidden(campo):
    p = _Pannello({"a": _ssh("srv")})
    setattr(p, campo, False)
    assert p._reach_scaduti(p._reach_targets(), 0) == set()


def test_loop_opens_one_connection_for_duplicate_sessions():
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.5)
        porta = server.getsockname()[1]
        p = _Pannello({n: _ssh("127.0.0.1", port=porta) for n in ("a", "b", "c")})
        th = threading.Thread(target=p._reach_loop, daemon=True)
        th.start()
        connessioni = 0
        try:
            while True:
                server.accept()[0].close()
                connessioni += 1
        except TimeoutError:
            pass
        # Riaprire la finestra non deve anticipare il controllo successivo.
        p._reach_visibilita(False)
        p._reach_visibilita(True)
        time.sleep(0.1)
        with pytest.raises(TimeoutError):
            server.accept()
        p._reach_ferma()
        th.join(2)
    assert connessioni == 1
    assert p._reach == {"a": True, "b": True, "c": True}
    assert not th.is_alive()
