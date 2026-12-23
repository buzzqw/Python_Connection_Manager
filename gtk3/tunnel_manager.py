"""
tunnel_manager.py - Gestore grafico SSH Tunnel per PCM (GTK3)

Usa Gtk.TreeView + Gtk.ListStore al posto di QTableWidget.
Aggiunto supporto a sshpass, campo Utente, e Log terminal integrato.
"""

import os
import glob
import shutil
import signal
import subprocess
import fcntl
import tempfile
import threading
import time
import contextlib

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib

import config_manager
from translations import t
from pcm_logging import get_logger as _get_log


# ---------------------------------------------------------------------------
# Proxy leggero per tracciare processi riagganciati (solo PID)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Stato condiviso a livello di modulo: sopravvive alla chiusura del dialogo
# ---------------------------------------------------------------------------

_active_procs: dict = {}  # idx → Popen | _PidProxy
_died_names: list = []    # tunnel terminati da soli (non fermati dall'utente)
_procs_lock = threading.Lock()  # protegge _active_procs da accessi concorrenti


def _mark_died(idx: int):
    tunnels = config_manager.load_tunnels()
    if idx < len(tunnels):
        _died_names.append(tunnels[idx].get("nome", "?"))


def pop_died_tunnels() -> list:
    """Nomi dei tunnel morti da soli dall'ultima chiamata."""
    out = list(_died_names)
    _died_names.clear()
    return out


def _proc_vivo(pid: int) -> bool:
    """True se il processo esiste, e' nostro e non e' uno zombie."""
    try:
        os.kill(pid, 0)
        with open(f"/proc/{pid}/stat") as f:
            # Il nome (campo 2) puo' contenere spazi e parentesi.
            return f.read().rpartition(")")[2].split()[0] != "Z"
    except (OSError, IndexError, TypeError, OverflowError):
        return False


def _porta(value) -> int | None:
    """Porta TCP valida come intero, oppure None."""
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _termina(proc) -> None:
    """SIGTERM al solo gruppo del tunnel, avviato con start_new_session."""
    try:
        if os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            os.kill(proc.pid, signal.SIGTERM)
    except OSError as e:
        _get_log(__name__).debug("Terminazione tunnel PID %s fallita: %s", proc.pid, e)
    _reap_process(proc)


def _reap_process(proc) -> None:
    """Reap non bloccante del processo per evitare che resti zombie."""
    def _wait():
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)

    threading.Thread(target=_wait, daemon=True).start()


def _porta_in_ascolto(port: int) -> int | None:
    """Cerca in /proc/net/tcp e /proc/net/tcp6 se la porta locale è in LISTEN.
    Restituisce il PID del processo che la tiene aperta, oppure None.
    Funziona senza dipendenze esterne su qualsiasi Linux."""
    hex_port = format(int(port), '04X')
    # Costruisce mappa inode → PID leggendo i symlink /proc/<pid>/fd/*
    inode_to_pid: dict[str, int] = {}
    for fdpath in glob.glob('/proc/[0-9]*/fd/*'):
        try:
            target = os.readlink(fdpath)
            if target.startswith('socket:['):
                inode = target[8:-1]
                pid = int(fdpath.split('/')[2])
                inode_to_pid[inode] = pid
        except Exception as e:
            _get_log(__name__).debug("Lettura /proc/*/fd fallita: %s", e)
    for path in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            with open(path) as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) < 10:
                        continue
                    local, state, inode = parts[1], parts[3], parts[9]
                    lport = local.split(':')[1]
                    if lport.upper() == hex_port and state == '0A':  # 0A = LISTEN
                        return inode_to_pid.get(inode)  # PID o None
        except Exception as e:
            _get_log(__name__).debug("Lettura /proc/*/fd fallita: %s", e)
    return None


def get_active_tunnels() -> list:
    """Restituisce lista di dict (con chiave _idx) per i tunnel attivi."""
    if not _active_procs:
        # Chiamata ogni pochi secondi dalla toolbar: senza tunnel attivi non
        # serve rileggere e decifrare la configurazione.
        return []
    tunnels = config_manager.load_tunnels()
    result = []
    dead = []
    with _procs_lock:
        for idx, proc in list(_active_procs.items()):
            if _proc_vivo(proc.pid):
                if idx < len(tunnels):
                    tun = dict(tunnels[idx])
                    tun["_idx"] = idx
                    result.append(tun)
            else:
                dead.append(idx)
        for idx in dead:
            _active_procs.pop(idx, None)
    for idx in dead:
        _mark_died(idx)
    return result


def stop_tunnel(idx: int):
    """Ferma un tunnel per indice (usabile senza aprire il dialogo)."""
    with _procs_lock:
        proc = _active_procs.pop(idx, None)
    if proc is not None:
        _termina(proc)
        # Azzera il PID salvato nella config
        tunnels = config_manager.load_tunnels()
        if idx < len(tunnels):
            tunnels[idx]["pid"] = None
            config_manager.save_tunnels(tunnels)


def get_recent_tunnels(limit: int = 4) -> list:
    """Ultimi `limit` tunnel avviati (piu' recenti per primi), con chiave _idx
    e _active (True se il processo e' in esecuzione)."""
    tunnels = config_manager.load_tunnels()
    usati = [(tun.get("last_used", 0), i) for i, tun in enumerate(tunnels)
             if tun.get("last_used")]
    usati.sort(reverse=True)
    result = []
    for _, i in usati[:limit]:
        tun = dict(tunnels[i])
        tun["_idx"] = i
        proc = _active_procs.get(i)
        tun["_active"] = bool(proc and _proc_vivo(proc.pid))
        result.append(tun)
    return result


def _porta_listening(port: int) -> bool:
    """True se la porta locale e' in LISTEN (anche se il PID non e' risolvibile)."""
    hex_port = format(int(port), '04X')
    for path in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            with open(path) as fh:
                for line in fh:
                    parts = line.split()
                    if (len(parts) >= 4 and parts[3] == '0A'
                            and parts[1].split(':')[1].upper() == hex_port):
                        return True
        except OSError:
            pass
    return False


def _e_nostro_tunnel(pid, tun: dict) -> bool:
    """True se il PID e' un ssh vivo con lo stesso inoltro e la stessa
    destinazione del tunnel (evita di adottare, e poi terminare, un processo
    estraneo che ha riusato il PID o occupa la stessa porta)."""
    if not pid or not _proc_vivo(pid):
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = f.read().decode(errors="replace").split("\0")
    except OSError:
        return False
    if not argv or not os.path.basename(argv[0]).startswith("ssh"):
        return False
    atteso = TunnelManagerDialog._build_cmd(tun)
    pos = next((i for i, a in enumerate(atteso) if a in ("-D", "-L", "-R")), None)
    if pos is None or atteso[-1] not in argv:
        return False
    return any(argv[i:i + 2] == atteso[pos:pos + 2] for i in range(len(argv) - 1))


def _ultimo_errore(path: str) -> str:
    """Ultima riga non vuota del file stderr di ssh."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            righe = [r.strip() for r in f if r.strip()]
        return righe[-1] if righe else ""
    except OSError:
        return ""


def _errore_porte(tun: dict) -> str:
    """Messaggio se una porta usata dal tunnel non e' valida, altrimenti ''."""
    campi = [("local_port", "1080"), ("ssh_port", "22")]
    if "SOCKS" not in tun.get("tipo", ""):
        campi.append(("remote_port", ""))
    for campo, default in campi:
        valore = tun.get(campo, default)
        if _porta(valore) is None:
            return t("tunnel.bad_port").format(port=valore)
    return ""


def start_tunnel(idx: int, wait: float = 0) -> tuple[bool, str]:
    """Avvia un tunnel per indice senza aprire il dialogo.

    Con ``wait`` > 0 attende (bloccando il chiamante: usare un thread) che la
    porta locale sia in ascolto o che ssh termini. Restituisce (ok, errore)."""
    tunnels = config_manager.load_tunnels()
    if idx >= len(tunnels):
        return False, "tunnel inesistente"
    proc = _active_procs.get(idx)
    if proc and _proc_vivo(proc.pid):
        return True, ""
    tun = tunnels[idx]
    tipo = tun.get("tipo", "")
    if str(tun.get("password", "")).startswith("ENC:"):
        return False, t("tunnel.locked")
    errore = _errore_porte(tun)
    if errore:
        return False, errore
    if "SOCKS" in tipo or "Locale" in tipo:
        lport = _porta(tun.get("local_port", "1080"))
        if _porta_listening(lport):
            # Il tunnel potrebbe essere ancora quello avviato da noi (es. PCM
            # riavviato): riconoscilo dal PID salvato e riusalo.
            pid_conf = tun.get("pid")
            if _e_nostro_tunnel(pid_conf, tun):
                with _procs_lock:
                    _active_procs[idx] = _PidProxy(pid_conf)
                return True, ""
            pid = _porta_in_ascolto(lport)
            quale = ""
            if pid:
                try:
                    with open(f"/proc/{pid}/comm") as f:
                        quale = f" da {f.read().strip()} (PID {pid})"
                except OSError:
                    quale = f" (PID {pid})"
            return False, f"porta locale {lport} già in uso{quale}"
    cmd = TunnelManagerDialog._build_cmd(tun)
    pwd = tun.get("password", "")
    env = os.environ.copy()
    askpass = None
    cache = os.path.join(os.path.expanduser("~"), ".cache", "pcm")
    os.makedirs(cache, mode=0o700, exist_ok=True)
    errpath = os.path.join(cache, f".tunnel_{idx}.err")
    try:
        if pwd:
            fd, askpass = tempfile.mkstemp(prefix=".pcm_ask_", suffix=".sh", dir=cache, text=True)
            with os.fdopen(fd, "w") as f:
                # Nessun segreto nel file: la password arriva via ambiente.
                f.write('#!/bin/sh\nprintf \'%s\' "$PCM_ASKPASS_PW"\n')
            os.chmod(askpass, 0o700)
            env["SSH_ASKPASS"] = askpass
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env["PCM_ASKPASS_PW"] = pwd
        errfd = os.open(errpath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            proc = subprocess.Popen(
                cmd, start_new_session=True, env=env,
                stdout=subprocess.DEVNULL, stderr=errfd,
            )
        finally:
            os.close(errfd)
    except Exception as e:
        _get_log(__name__).warning("Avvio tunnel fallito: %s", e)
        if askpass:
            _unlink_quiet(askpass)
        return False, str(e)
    if askpass:
        GLib.child_watch_add(proc.pid, lambda pid, status, path=askpass: _unlink_quiet(path))
    with _procs_lock:
        _active_procs[idx] = proc
    tun["pid"] = proc.pid
    tun["last_used"] = time.time()
    config_manager.save_tunnels(tunnels)

    if wait > 0:
        tipo = tun.get("tipo", "")
        attendi_porta = ("SOCKS" in tipo or "Locale" in tipo) and tun.get("local_port")
        fine = time.time() + wait
        while time.time() < fine:
            if proc.poll() is not None:
                with _procs_lock:
                    _active_procs.pop(idx, None)
                _reap_process(proc)
                return False, _ultimo_errore(errpath) or f"ssh terminato (codice {proc.returncode})"
            if not attendi_porta or _porta_listening(int(tun["local_port"])):
                return True, ""
            time.sleep(0.2)
        if proc.poll() is not None:
            with _procs_lock:
                _active_procs.pop(idx, None)
            _reap_process(proc)
            return False, _ultimo_errore(errpath) or f"ssh terminato (codice {proc.returncode})"
    return True, ""


def ensure_tunnel_by_name(nome: str, wait: float = 10) -> tuple[bool, str]:
    """Avvia (se non attivo) il tunnel con il nome dato e attende che sia pronto."""
    for i, tun in enumerate(config_manager.load_tunnels()):
        if tun.get("nome") == nome:
            return start_tunnel(i, wait)
    return False, f"tunnel '{nome}' non trovato"


def _unlink_quiet(path: str):
    with contextlib.suppress(OSError):
        os.unlink(path)


def reattach_tunnels():
    """Rileva i tunnel lasciati attivi da una precedente esecuzione: prima dal
    PID salvato, poi dal processo che tiene la porta locale. In entrambi i casi
    la riga di comando deve corrispondere al tunnel.
    Da chiamare all'avvio dell'app."""
    tunnels = config_manager.load_tunnels()
    changed = False
    for i, tun in enumerate(tunnels):
        with _procs_lock:
            if i in _active_procs:
                continue
        pid_conf = tun.get("pid")
        pid = pid_conf if _e_nostro_tunnel(pid_conf, tun) else None

        # PID assente o riusato: cerca chi tiene la porta locale, ma adottalo
        # solo se e' davvero questo tunnel (per -R la porta locale e' quella
        # del servizio esposto, non di ssh).
        if pid is None and "Remoto" not in tun.get("tipo", ""):
            lport = _porta(tun.get("local_port"))
            if lport and _porta_listening(lport):
                pid_net = _porta_in_ascolto(lport)
                pid = pid_net if _e_nostro_tunnel(pid_net, tun) else None

        if pid:
            with _procs_lock:
                _active_procs[i] = _PidProxy(pid)
        if pid != pid_conf:
            tunnels[i]["pid"] = pid
            changed = True

    if changed:
        config_manager.save_tunnels(tunnels)


# ---------------------------------------------------------------------------
# Proxy leggero per tracciare processi riagganciati (solo PID)
# ---------------------------------------------------------------------------

class _PidProxy:
    """Oggetto minimo compatibile con subprocess.Popen per tracciare un PID esterno."""
    __slots__ = ("pid", "returncode")

    def __init__(self, pid: int):
        self.pid        = pid
        self.returncode = None

    def poll(self):
        """Controlla se il processo è ancora vivo (compatibile con Popen.poll)."""
        if _proc_vivo(self.pid):
            return None
        self.returncode = -1
        return -1

    def wait(self, timeout=None):
        """Non e' figlio nostro: lo raccoglie init, qui non c'e' nulla da fare."""
        return self.poll()


# ---------------------------------------------------------------------------
# Dialog aggiungi/modifica tunnel
# ---------------------------------------------------------------------------

class TunnelEditDialog(Gtk.Dialog):

    TIPI = ["Proxy SOCKS (-D)", "Locale (-L)", "Remoto (-R)"]

    def __init__(self, parent=None, dati: dict = None):
        super().__init__(
            title=t("tunnel.edit_title"),
            transient_for=parent,
            modal=True,
            destroy_with_parent=True
        )
        self.set_default_size(420, 0)
        dati = dati or {}
        self._init_ui(dati)
        self.add_button(t("tunnel.btn_cancel"), Gtk.ResponseType.CANCEL)
        self.add_button(t("tunnel.btn_save"),   Gtk.ResponseType.OK)
        self.show_all()

    def _init_ui(self, d: dict):
        area = self.get_content_area()
        area.set_spacing(8)
        area.set_margin_start(12)
        area.set_margin_end(12)
        area.set_margin_top(12)
        area.set_margin_bottom(8)

        grid = Gtk.Grid()
        grid.set_row_spacing(8)
        grid.set_column_spacing(8)
        area.add(grid)

        def row(label, widget, r):
            lbl = Gtk.Label(label=label)
            lbl.set_xalign(1.0)
            grid.attach(lbl, 0, r, 1, 1)
            widget.set_hexpand(True)
            grid.attach(widget, 1, r, 1, 1)

        self.entry_nome = Gtk.Entry()
        self.entry_nome.set_text(d.get("nome", ""))
        self.entry_nome.set_placeholder_text(t("tunnel.ph_name"))
        row(t("tunnel.field_name"), self.entry_nome, 0)

        self.combo_tipo = Gtk.ComboBoxText()
        for tipo_item in self.TIPI:
            self.combo_tipo.append_text(tipo_item)
        tipo = d.get("tipo", self.TIPI[0])
        idx = self.TIPI.index(tipo) if tipo in self.TIPI else 0
        self.combo_tipo.set_active(idx)
        self.combo_tipo.connect("changed", self._on_tipo_changed)
        row(t("tunnel.field_type"), self.combo_tipo, 1)

        self.entry_user = Gtk.Entry()
        self.entry_user.set_text(d.get("ssh_user", ""))
        self.entry_user.set_placeholder_text("es. root")
        row(t("tunnel.field_user"), self.entry_user, 2)

        self.entry_host = Gtk.Entry()
        self.entry_host.set_text(d.get("ssh_host", ""))
        self.entry_host.set_placeholder_text("server.example.com")
        row(t("tunnel.field_host"), self.entry_host, 3)

        self.entry_ssh_port = Gtk.Entry()
        self.entry_ssh_port.set_text(str(d.get("ssh_port", "22")))
        row(t("tunnel.field_ssh_port"), self.entry_ssh_port, 4)

        self.entry_pwd = Gtk.Entry()
        self.entry_pwd.set_visibility(False)
        self.entry_pwd.set_text(d.get("password", ""))
        self.entry_pwd.set_placeholder_text(t("tunnel.ph_password"))
        row(t("tunnel.field_password"), self.entry_pwd, 5)

        self.entry_lport = Gtk.Entry()
        self.entry_lport.set_text(str(d.get("local_port", "1080")))
        row(t("tunnel.field_lport"), self.entry_lport, 6)

        self.entry_rhost = Gtk.Entry()
        self.entry_rhost.set_text(d.get("remote_host", ""))
        self.entry_rhost.set_placeholder_text(t("tunnel.ph_rhost"))
        row(t("tunnel.field_rhost"), self.entry_rhost, 7)

        self.entry_rport = Gtk.Entry()
        self.entry_rport.set_text(str(d.get("remote_port", "")))
        row(t("tunnel.field_rport"), self.entry_rport, 8)

        self.chk_batch = Gtk.CheckButton(label=t("tunnel.chk_batch"))
        self.chk_batch.set_tooltip_text(t("tunnel.chk_batch_tt"))
        self.chk_batch.set_active(d.get("batch_mode", True))
        grid.attach(self.chk_batch, 0, 9, 2, 1)

        self._on_tipo_changed(self.combo_tipo)

    def _on_tipo_changed(self, combo):
        is_socks = combo.get_active() == 0
        self.entry_rhost.set_sensitive(not is_socks)
        self.entry_rport.set_sensitive(not is_socks)

    def get_data(self) -> dict:
        return {
            "nome":        self.entry_nome.get_text().strip(),
            "tipo":        self.combo_tipo.get_active_text(),
            "ssh_user":    self.entry_user.get_text().strip(),
            "ssh_host":    self.entry_host.get_text().strip(),
            "ssh_port":    self.entry_ssh_port.get_text().strip() or "22",
            "password":    self.entry_pwd.get_text(),
            "local_port":  self.entry_lport.get_text().strip() or "1080",
            "remote_host": self.entry_rhost.get_text().strip(),
            "remote_port": self.entry_rport.get_text().strip(),
            "batch_mode":  self.chk_batch.get_active(),
            "pid":         None,
        }


# ---------------------------------------------------------------------------
# Dialog principale tunnel manager
# ---------------------------------------------------------------------------

class TunnelManagerDialog(Gtk.Dialog):

    def __init__(self, parent=None):
        super().__init__(
            title=t("tunnel.main_title"),
            transient_for=parent,
            modal=False,
            destroy_with_parent=True
        )
        self.set_default_size(750, 550)
        self._tunnels: list[dict] = config_manager.load_tunnels()
        self._procs = _active_procs  # alias al dict condiviso a livello di modulo
        self._proc_sources = {}      # idx → id del GLib.io_add_watch sullo stdout
        self._init_ui()
        self._ricarica_e_riaggancia()
        self.show_all()
        self._poll_source = GLib.timeout_add(3000, self._aggiorna_stati)
        self.connect("destroy", self._on_destroy)

    def _init_ui(self):
        area = self.get_content_area()
        area.set_spacing(0)

        # Toolbar pulsanti
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        tb.set_margin_start(8); tb.set_margin_end(8)
        tb.set_margin_top(8); tb.set_margin_bottom(8)
        area.pack_start(tb, False, False, 0)

        for label, callback in [
            (t("tunnel.btn_add"), self._on_aggiungi),
            (t("tunnel.btn_edit"), self._on_modifica),
            (t("tunnel.btn_duplicate"), self._on_duplica),
            (t("tunnel.btn_delete"),  self._on_elimina),
        ]:
            btn = Gtk.Button(label=label)
            btn.connect("clicked", lambda b, cb=callback: cb())
            tb.pack_start(btn, False, False, 0)

        tb.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 4)

        self.btn_start = Gtk.Button(label=t("tunnel.btn_start"))
        self.btn_start.connect("clicked", lambda b: self._on_avvia())
        tb.pack_start(self.btn_start, False, False, 0)

        self.btn_stop = Gtk.Button(label=t("tunnel.btn_stop"))
        self.btn_stop.connect("clicked", lambda b: self._on_ferma())
        tb.pack_start(self.btn_stop, False, False, 0)

        # Tabella (Metà superiore)
        self._store = Gtk.ListStore(str, str, str, str, str, str, str, int)
        self._view = Gtk.TreeView(model=self._store)
        self._view.set_headers_visible(True)

        headers = [t("tunnel.col_name"), t("tunnel.col_type"), t("tunnel.col_host"), t("tunnel.col_lport"), t("tunnel.col_rhost"), t("tunnel.col_rport"), t("tunnel.col_status")]
        for i, h in enumerate(headers):
            cell = Gtk.CellRendererText()
            col  = Gtk.TreeViewColumn(h, cell, text=i)
            col.set_resizable(True)
            col.set_min_width(80)
            self._view.append_column(col)

        scroll_tabella = Gtk.ScrolledWindow()
        scroll_tabella.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll_tabella.add(self._view)

        # Terminale di Log (Metà inferiore)
        self.log_buffer = Gtk.TextBuffer()
        self.log_view = Gtk.TextView(buffer=self.log_buffer)
        self.log_view.set_editable(False)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_view.set_monospace(True)

        css = Gtk.CssProvider()
        css.load_from_data(b"""
            textview.log-console {
                background-color: #1a1a1a;
                color: #33cc33;
                font-family: monospace;
                font-size: 10pt;
            }
        """)
        ctx = self.log_view.get_style_context()
        ctx.add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        ctx.add_class("log-console")

        scroll_log = Gtk.ScrolledWindow()
        scroll_log.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll_log.add(self.log_view)

        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        paned.pack1(scroll_tabella, True, True)
        paned.pack2(scroll_log, False, False)
        paned.set_position(200)

        area.pack_start(paned, True, True, 0)
        self.add_button(t("tunnel.btn_close"), Gtk.ResponseType.CLOSE)
        self.connect("response", lambda d, r: d.destroy())

    # ------------------------------------------------------------------

    def _processo_vivo(self, pid: int) -> bool:
        """Controlla se un PID è ancora in esecuzione senza ucciderlo."""
        return _proc_vivo(pid)

    def _ricarica_e_riaggancia(self):
        """
        Carica i tunnel dalla config e tenta di riagganciare i processi SSH
        già in esecuzione (identificati dal PID salvato). Utile dopo
        chiusura e riapertura della finestra.
        """
        for i, tun in enumerate(self._tunnels):
            if i in self._procs:
                # già tracciato dal dict condiviso (sopravvissuto alla chiusura del dialogo)
                continue
            pid = tun.get("pid")
            if _e_nostro_tunnel(pid, tun):
                # Crea un oggetto proxy per tracciare il PID
                proxy = _PidProxy(pid)
                self._procs[i] = proxy
                self._scrivi_log(f"[{tun.get('nome')}] Riagganciato processo PID {pid}\n")
            else:
                # PID non valido: reset stato
                if tun.get("pid"):
                    tun["pid"] = None
        self._ricarica()

    def _ricarica(self):
        self._store.clear()
        for i, tun in enumerate(self._tunnels):
            vivo = i in self._procs and self._processo_vivo(self._procs[i].pid)
            stato = t("tunnel.status_active") if vivo else t("tunnel.status_idle")
            target = f"{tun.get('ssh_user', '')}@{tun.get('ssh_host', '')}".strip("@")
            self._store.append([
                tun.get("nome", ""), tun.get("tipo", ""), target,
                str(tun.get("local_port", "")), tun.get("remote_host", ""),
                str(tun.get("remote_port", "")), stato, i
            ])

    def _selected_idx(self) -> int | None:
        sel = self._view.get_selection()
        model, it = sel.get_selected()
        if it:
            return model.get_value(it, 7)
        return None

    def _on_aggiungi(self):
        dlg = TunnelEditDialog(parent=self)
        if dlg.run() == Gtk.ResponseType.OK:
            self._tunnels.append(dlg.get_data())
            config_manager.save_tunnels(self._tunnels)
            self._ricarica()
        dlg.destroy()

    def _on_modifica(self):
        idx = self._selected_idx()
        if idx is None: return
        dlg = TunnelEditDialog(parent=self, dati=self._tunnels[idx])
        if dlg.run() == Gtk.ResponseType.OK:
            # Conserva le chiavi non modificabili qui (pid, last_used, ...)
            nuovo = {**self._tunnels[idx], **dlg.get_data(),
                     "pid": self._tunnels[idx].get("pid")}
            self._tunnels[idx] = nuovo
            config_manager.save_tunnels(self._tunnels)
            self._ricarica()
        dlg.destroy()

    def _on_duplica(self):
        idx = self._selected_idx()
        if idx is None: return
        nuovo = dict(self._tunnels[idx])
        nuovo["nome"] = f"{nuovo.get('nome', 'Tunnel')} (copia)"
        for k in ("pid", "last_used"):
            nuovo.pop(k, None)
        nuovo.pop("autostart", None)
        # porta locale libera: la prima non usata da altri tunnel né in ascolto
        usate = {str(x.get("local_port")) for x in self._tunnels}
        try:
            porta = int(nuovo.get("local_port", 1080))
            while str(porta) in usate or _porta_listening(porta):
                porta += 1
            nuovo["local_port"] = str(porta)
        except (TypeError, ValueError):
            pass
        self._tunnels.append(nuovo)
        config_manager.save_tunnels(self._tunnels)
        self._ricarica()

    def _on_elimina(self):
        idx = self._selected_idx()
        if idx is None: return
        dlg = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=t("tunnel.delete_confirm").format(name=self._tunnels[idx].get("nome", "?")))
        risposta = dlg.run()
        dlg.destroy()
        if risposta != Gtk.ResponseType.YES:
            return
        self._elimina_idx(idx)

    def _elimina_idx(self, idx: int):
        self._on_ferma_idx(idx)
        self._tunnels.pop(idx)
        # Processi e watch sono indicizzati per posizione: scala i successivi,
        # altrimenti "Ferma" agirebbe sul tunnel sbagliato.
        with _procs_lock:
            for mappa in (self._procs, self._proc_sources):
                spostati = {(k - 1 if k > idx else k): v for k, v in mappa.items()}
                mappa.clear()
                mappa.update(spostati)
        config_manager.save_tunnels(self._tunnels)
        self._ricarica()

    def _on_avvia(self):
        idx = self._selected_idx()
        if idx is None: return
        self._avvia_tunnel(idx)
        self._ricarica()

    def _on_ferma(self):
        idx = self._selected_idx()
        if idx is None: return
        self._on_ferma_idx(idx)
        self._ricarica()

    def _avvia_tunnel(self, idx: int):
        if idx in self._procs and self._processo_vivo(self._procs[idx].pid):
            return

        tun = self._tunnels[idx]
        errore = _errore_porte(tun)
        if str(tun.get("password", "")).startswith("ENC:"):
            errore = t("tunnel.locked")
        if errore:
            self._scrivi_log(f"\n[{tun.get('nome', 'Tunnel')}] {errore}\n")
            return
        cmd = self._build_cmd(tun)
        pwd = tun.get("password", "")

        self._scrivi_log(f"\n[{tun.get('nome', 'Tunnel')}] Esecuzione: {' '.join(cmd)}\n")

        env = os.environ.copy()
        _askpass_path = None
        if pwd:
            _tdir = os.path.join(os.path.expanduser("~"), ".cache", "pcm")
            os.makedirs(_tdir, mode=0o700, exist_ok=True)
            _tfd, _askpass_path = tempfile.mkstemp(prefix=".pcm_ask_", suffix=".sh", dir=_tdir, text=True)
            with os.fdopen(_tfd, "w") as _tf:
                _tf.write('#!/bin/sh\nprintf \'%s\' "$PCM_ASKPASS_PW"\n')
            os.chmod(_askpass_path, 0o700)
            env["SSH_ASKPASS"] = _askpass_path
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env["PCM_ASKPASS_PW"] = pwd
            self._tunnel_askpass_paths = getattr(self, "_tunnel_askpass_paths", [])
            self._tunnel_askpass_paths.append(_askpass_path)

        try:
            proc = subprocess.Popen(
                cmd,
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
            )
            self._procs[idx] = proc
            # Persisti il PID nella config per rilevarlo al prossimo avvio
            self._tunnels[idx]["pid"] = proc.pid
            self._tunnels[idx]["last_used"] = time.time()
            config_manager.save_tunnels(self._tunnels)

            # Rendiamo l'output non-bloccante per leggerlo in tempo reale
            fd = proc.stdout.fileno()
            fl = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)

            self._proc_sources[idx] = GLib.io_add_watch(
                proc.stdout, GLib.IO_IN | GLib.IO_HUP, self._leggi_output_processo)

        except Exception as e:
            self._scrivi_log(f"ERRORE CRITICO: {str(e)}\n")

    def _leggi_output_processo(self, file_obj, condition):
        """Legge l'output asincrono del processo e lo stampa nel terminalino."""
        try:
            data = file_obj.read()
            if data:
                text = data.decode('utf-8', errors='replace')
                GLib.idle_add(self._scrivi_log, text)

            if condition & GLib.IO_HUP:
                return False
            return True
        except Exception:
            return False

    def _scrivi_log(self, testo: str):
        end_iter = self.log_buffer.get_end_iter()
        self.log_buffer.insert(end_iter, testo)
        mark = self.log_buffer.get_insert()
        self.log_view.scroll_to_mark(mark, 0.0, True, 0.0, 1.0)

    def _rimuovi_watch(self, idx: int):
        src = self._proc_sources.pop(idx, None)
        if src:
            with contextlib.suppress(Exception):
                GLib.source_remove(src)

    def _on_ferma_idx(self, idx: int):
        self._rimuovi_watch(idx)
        with _procs_lock:
            proc = self._procs.pop(idx, None)
        if proc is not None:
            _termina(proc)
            self._scrivi_log(f"Tunnel (PID {proc.pid}) terminato.\n")
            if idx < len(self._tunnels):
                self._tunnels[idx]["pid"] = None
                config_manager.save_tunnels(self._tunnels)

    @staticmethod
    def _build_cmd(t: dict) -> list:
        tipo  = t.get("tipo", "Proxy SOCKS (-D)")
        user  = t.get("ssh_user", "")
        host  = t.get("ssh_host", "")
        sport = str(t.get("ssh_port", "22"))
        lport = str(t.get("local_port", "1080"))
        rhost = t.get("remote_host", "")
        rport = str(t.get("remote_port", ""))
        pwd   = t.get("password", "")

        target = f"{user}@{host}" if user else host

        # Rispetta l'impostazione globale invece di accettare sempre host nuovi.
        strict = config_manager.load_settings().get("ssh", {}).get("strict_host_check", False)
        cmd = [
            "ssh", "-N",
            "-p", sport,
            "-o", f"StrictHostKeyChecking={'yes' if strict else 'accept-new'}",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=60"
        ]

        if not pwd and t.get("batch_mode", True):
            cmd += ["-o", "BatchMode=yes"]

        dest_host = rhost.strip() or "localhost"
        if "SOCKS" in tipo:
            cmd += ["-D", lport]
        elif "Locale" in tipo:
            cmd += ["-L", f"{lport}:{dest_host}:{rport}"]
        elif "Remoto" in tipo:
            cmd += ["-R", f"{rport}:{dest_host}:{lport}"]

        cmd += ["--", target]
        return cmd

    def _aggiorna_stati(self) -> bool:
        """Aggiorna solo la colonna Stato usando os.kill(0) per verificare
        se il processo è vivo, senza ricostruire tutta la lista."""
        it = self._store.get_iter_first()
        while it:
            idx = self._store.get_value(it, 7)
            vivo = idx in self._procs and self._processo_vivo(self._procs[idx].pid)
            if not vivo and idx in self._procs:
                # processo morto inaspettatamente: pulizia
                self._procs.pop(idx, None)
                _mark_died(idx)
            self._store.set_value(it, 6, t("tunnel.status_active") if vivo else t("tunnel.status_idle"))
            it = self._store.iter_next(it)
        return True  # mantieni il timer attivo

    def _on_destroy(self, *args):
        if hasattr(self, "_poll_source"):
            GLib.source_remove(self._poll_source)
        # Interrompi l'osservazione dell'output: le callback scriverebbero su
        # widget ormai distrutti. I tunnel (setsid) continuano a vivere.
        for idx in list(getattr(self, "_proc_sources", {}).keys()):
            self._rimuovi_watch(idx)
        for path in getattr(self, "_tunnel_askpass_paths", []):
            with contextlib.suppress(OSError):
                os.unlink(path)
        # I tunnel SSH rimangono attivi dopo la chiusura della finestra.
        # I processi sopravvivono grazie a os.setsid(); i PID sono persistiti
        # su disco e verranno rilevati al prossimo avvio di PCM.

    def ferma_tutti_alla_chiusura(self):
        """Chiama questo alla chiusura dell'app principale se vuoi
        terminare tutti i tunnel attivi."""
        for idx in list(self._procs.keys()):
            self._on_ferma_idx(idx)
