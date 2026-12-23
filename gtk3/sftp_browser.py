"""
sftp_browser.py - Pannello SFTP laterale per PCM (GTK3)

Usa Gtk.TreeView + paramiko.
I thread bloccanti usano GLib.idle_add() per aggiornare la UI
in modo Wayland-safe (dal thread principale).
"""

import contextlib
import os
import posixpath
import stat
import threading
import time
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Gdk, GdkPixbuf, Pango

try:
    import paramiko
    PARAMIKO_OK = True
except ImportError:
    PARAMIKO_OK = False

from translations import t
from protocols import is_ftps
from pcm_logging import get_logger as _get_log

_HERE  = os.path.dirname(os.path.abspath(__file__))
_ICONS = os.path.join(_HERE, "icons")


def _pb(name: str, size: int = 16) -> GdkPixbuf.Pixbuf | None:
    path = os.path.join(_ICONS, name)
    if os.path.isfile(path):
        try:
            return GdkPixbuf.Pixbuf.new_from_file_at_size(path, size, size)
        except Exception as e:
            _get_log(__name__).debug("SFTP icon loading failed: %s", e)
    return None


def sftp_rmtree(sftp, path: str):
    """Elimina una directory remota con tutto il contenuto.

    I link simbolici vengono rimossi senza seguirli; il primo errore si
    propaga, così il chiamante può riferirlo invece di fingere un successo."""
    for attr in sftp.listdir_attr(path):
        figlio = posixpath.join(path, attr.filename)
        if stat.S_ISDIR(attr.st_mode):
            sftp_rmtree(sftp, figlio)
        else:
            sftp.remove(figlio)
    sftp.rmdir(path)


class SftpBrowserWidget(Gtk.Box):
    """Browser SFTP laterale stile MobaXterm (GTK3)."""

    def __init__(self, profilo: dict, parent=None, on_apri_editor=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_size_request(240, -1)
        self._profilo        = profilo
        self._sftp           = None
        self._ssh            = None
        self._cwd            = "/"
        self._list_gen       = 0      # contatore: ignora listing obsoleti
        self._chiuso         = False   # True dopo chiudi(): stop aggiornamenti UI
        self._on_apri_editor = on_apri_editor  # callback(sftp, remote_path)
        self._init_ui()

        self.connect("destroy", lambda w: self.chiudi())

        if PARAMIKO_OK:
            threading.Thread(target=self._connetti, daemon=True).start()
        else:
            GLib.idle_add(self._set_status, "paramiko non installato")

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _init_ui(self):
        # Barra indirizzo
        nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        nav_box.set_margin_start(4)
        nav_box.set_margin_end(4)
        nav_box.set_margin_top(4)

        self._path_entry = Gtk.Entry()
        self._path_entry.set_text("/")
        self._path_entry.set_hexpand(True)
        self._path_entry.connect("activate", lambda e: self._naviga(e.get_text()))

        btn_up = Gtk.Button()
        btn_up.add(Gtk.Image.new_from_icon_name("go-up-symbolic", Gtk.IconSize.SMALL_TOOLBAR))
        btn_up.set_tooltip_text(t("sftp.tooltip_up"))
        btn_up.connect("clicked", lambda b: self._naviga_su())

        btn_ref = Gtk.Button()
        btn_ref.add(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.SMALL_TOOLBAR))
        btn_ref.set_tooltip_text(t("sftp.refresh"))
        btn_ref.connect("clicked", lambda b: self._naviga(self._cwd))

        nav_box.pack_start(self._path_entry, True, True, 0)
        nav_box.pack_start(btn_up,  False, False, 0)
        nav_box.pack_start(btn_ref, False, False, 0)
        self.pack_start(nav_box, False, False, 0)

        # Toolbar operazioni
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        tb.set_margin_start(4)
        tb.set_margin_end(4)
        tb.set_margin_top(2)
        tb.set_margin_bottom(2)

        for label, cb in [
            (t("sftp.upload"),   self._on_upload),
            (t("sftp.download"), self._on_download),
            (t("sftp.mkdir"),    self._on_mkdir),
            (t("sftp.delete"),   self._on_delete),
        ]:
            btn = Gtk.Button(label=label)
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.connect("clicked", lambda b, c=cb: c())
            tb.pack_start(btn, False, False, 0)

        self.pack_start(tb, False, False, 0)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.pack_start(sep, False, False, 0)

        # Lista file: icona, nome, dimensione, permessi
        self._store = Gtk.ListStore(GdkPixbuf.Pixbuf, str, str, str, bool)
        # cols: pixbuf, nome, size_str, perms, is_dir

        self._view = Gtk.TreeView(model=self._store)
        self._view.set_headers_visible(True)

        col_name = Gtk.TreeViewColumn(t("sftp.col_name"))
        cell_pb  = Gtk.CellRendererPixbuf()
        cell_txt = Gtk.CellRendererText()
        cell_txt.set_property("ellipsize", Pango.EllipsizeMode.END)
        col_name.pack_start(cell_pb,  False)
        col_name.pack_start(cell_txt, True)
        col_name.add_attribute(cell_pb,  "pixbuf", 0)
        col_name.add_attribute(cell_txt, "text",   1)
        col_name.set_expand(True)
        col_name.set_resizable(True)
        self._view.append_column(col_name)

        for i, h in enumerate([t("sftp.col_size"), t("sftp.col_perms")], start=2):
            cell = Gtk.CellRendererText()
            col  = Gtk.TreeViewColumn(h, cell, text=i)
            col.set_resizable(True)
            col.set_min_width(50)
            self._view.append_column(col)

        self._view.connect("row-activated", self._on_row_activated)
        self._view.connect("button-press-event", self._on_button_press)
        self._setup_drag_drop(self._view)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._view)
        self.pack_start(scroll, True, True, 0)

        # Statusbar
        self._status_lbl = Gtk.Label(label=t("sftp.loading"))
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.set_margin_start(6)
        self._status_lbl.set_margin_top(2)
        self._status_lbl.set_margin_bottom(2)
        self.pack_start(self._status_lbl, False, False, 0)

        self._progress = Gtk.ProgressBar()
        self._progress.set_show_text(True)
        self._progress.set_margin_start(6)
        self._progress.set_margin_end(6)
        self._progress.set_margin_bottom(4)
        self._progress.set_no_show_all(True)
        self.pack_start(self._progress, False, False, 0)

    # ------------------------------------------------------------------
    # Connessione SSH/SFTP
    # ------------------------------------------------------------------

    def _connetti(self):
        import socket as _socket

        host = str(self._profilo.get("host", "")).strip("[]")
        if not host:
            GLib.idle_add(self._set_status, "Host non configurato")
            return

        port = int(self._profilo.get("port") or 22)

        # Per VNC/RDP la password del profilo è quella VNC/RDP, non SSH.
        proto = self._profilo.get("protocol", "ssh")
        if proto in ("vnc", "rdp"):
            user = ""
            pwd  = ""
        else:
            user = self._profilo.get("user", "")
            pwd  = self._profilo.get("password", "")

        # Verifica raggiungibilità porta SSH prima di tentare l'auth.
        # Una semplice probe TCP non scatena fail2ban.
        GLib.idle_add(self._set_status, f"Verifica SSH {host}:{port}…")
        try:
            probe = _socket.create_connection((host, port), timeout=3)
            probe.close()
        except OSError:
            GLib.idle_add(self._set_status, f"SSH non disponibile su {host}:{port}")
            return

        # Porta aperta ma credenziali SSH mancanti: chiedi all'utente.
        if not user:
            creds = [None]
            done  = threading.Event()
            GLib.idle_add(self._mostra_dialog_credenziali_ssh, host, port, creds, done)
            done.wait(timeout=120)
            if not creds[0]:
                GLib.idle_add(self._set_status, "Connessione SSH annullata")
                return
            user, pwd = creds[0]

        GLib.idle_add(self._set_status, f"Connessione SSH {user}@{host}:{port}…")
        try:
            from session_command import make_ssh_client, ssh_connect_kwargs
            ssh = make_ssh_client(self._profilo, confirm_host_key=self._conferma_host_key)

            ssh.connect(**ssh_connect_kwargs(
                {**self._profilo, "host": host, "user": user, "password": pwd}, port=port))
            sftp = ssh.open_sftp()
            if self._chiuso:
                # Il pannello è stato chiuso mentre connect() era in corso:
                # non pubblicare client che nessuno chiuderà più.
                with contextlib.suppress(Exception):
                    sftp.close()
                with contextlib.suppress(Exception):
                    ssh.close()
                return
            self._ssh = ssh
            self._sftp = sftp

            _, stdout, _ = self._ssh.exec_command("echo $HOME")
            home = stdout.read().decode().strip() or "/"
            if self._chiuso:
                return
            self._cwd = home

            GLib.idle_add(self._naviga_ui, home)
        except paramiko.ssh_exception.SSHException as e:
            msg = str(e)
            if "not found in known_hosts" in msg or "Unknown server" in msg.lower():
                avviso = (
                    f"Chiave host di '{host}' non trovata nei known_hosts.\n"
                    f"Verifica l'impronta con il server e aggiungi manualmente:\n"
                    f"  ssh-keyscan -H {host} >> ~/.ssh/known_hosts\n"
                    f"oppure connettiti prima via terminale SSH per accettare la chiave."
                )
                GLib.idle_add(self._set_status, avviso)
            else:
                GLib.idle_add(self._set_status, t("sftp.err_connect").format(e=e))
        except Exception as e:
            GLib.idle_add(self._set_status, t("sftp.err_connect").format(e=e))

    def _mostra_dialog_credenziali_ssh(self, host: str, port: int,
                                       creds: list, done: threading.Event):
        """Dialog GTK per inserire username/password SSH. Chiamato sul main thread."""
        parent = self.get_toplevel()
        parent = parent if isinstance(parent, Gtk.Window) else None
        dlg = Gtk.Dialog(
            title=f"Credenziali SSH — {host}:{port}",
            transient_for=parent,
            modal=True,
        )
        dlg.add_buttons("Annulla", Gtk.ResponseType.CANCEL,
                         "Connetti",  Gtk.ResponseType.OK)
        dlg.set_default_response(Gtk.ResponseType.OK)

        area = dlg.get_content_area()
        area.set_spacing(6)
        area.set_margin_start(12)
        area.set_margin_end(12)
        area.set_margin_top(8)
        area.set_margin_bottom(8)

        grid = Gtk.Grid(row_spacing=6, column_spacing=8)
        lbl_u = Gtk.Label(label="Utente SSH:", xalign=1.0)
        ent_u = Gtk.Entry()
        ent_u.set_hexpand(True)
        ent_u.set_activates_default(True)
        lbl_p = Gtk.Label(label="Password SSH:", xalign=1.0)
        ent_p = Gtk.Entry()
        ent_p.set_visibility(False)
        ent_p.set_hexpand(True)
        ent_p.set_activates_default(True)
        grid.attach(lbl_u, 0, 0, 1, 1)
        grid.attach(ent_u, 1, 0, 1, 1)
        grid.attach(lbl_p, 0, 1, 1, 1)
        grid.attach(ent_p, 1, 1, 1, 1)
        area.pack_start(grid, False, False, 0)
        dlg.show_all()

        resp = dlg.run()
        user = ent_u.get_text().strip()
        pwd  = ent_p.get_text()
        dlg.destroy()

        if resp == Gtk.ResponseType.OK and user:
            creds[0] = (user, pwd)
        done.set()

    def _conferma_host_key(self, hostname: str, key) -> bool:
        """Chiede all'utente (main thread) se fidarsi di una host key ignota."""
        result = [False]
        done = threading.Event()
        GLib.idle_add(self._dlg_host_key, hostname, key, result, done)
        done.wait(timeout=120)
        return result[0]

    def _dlg_host_key(self, hostname: str, key, result: list, done: threading.Event):
        parent = self.get_toplevel()
        parent = parent if isinstance(parent, Gtk.Window) else None
        fp = key.get_fingerprint()
        if isinstance(fp, bytes):
            fp = ":".join(f"{b:02x}" for b in fp)
        dlg = Gtk.MessageDialog(
            transient_for=parent, modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.CANCEL,
            text=f"Host sconosciuto: {hostname}",
        )
        dlg.format_secondary_text(
            f"Impronta della chiave (MD5):\n{fp}\n\n"
            "Non è possibile verificare l'identità del server.\n"
            "Fidarsi e continuare?"
        )
        dlg.add_button("Fidati", Gtk.ResponseType.OK)
        resp = dlg.run()
        dlg.destroy()
        result[0] = (resp == Gtk.ResponseType.OK)
        done.set()

    # ------------------------------------------------------------------
    # Navigazione
    # ------------------------------------------------------------------

    def _naviga(self, path: str):
        if not self._sftp:
            return
        self._list_gen += 1
        threading.Thread(
            target=self._list_dir,
            args=(path, self._list_gen),
            daemon=True
        ).start()

    def _naviga_su(self):
        parent = str(Path(self._cwd).parent)
        self._naviga(parent)

    def _naviga_ui(self, path: str):
        """Chiamato sul thread principale tramite GLib.idle_add."""
        self._path_entry.set_text(path)
        self._naviga(path)

    def _list_dir(self, path: str, gen: int = 0):
        try:
            entries = self._sftp.listdir_attr(path)
            if self._chiuso or gen != self._list_gen:
                return   # una navigazione più recente ha già sostituito questa
            self._cwd = path
            GLib.idle_add(self._popola_lista, entries, path, gen)
        except Exception as e:
            GLib.idle_add(self._set_status, t("sftp.err_connect").format(e=e))

    def _popola_lista(self, entries, path: str = "", gen: int = -1):
        if self._chiuso or (gen >= 0 and gen != self._list_gen):
            return
        self._store.clear()
        folder_pb = _pb("folder.png", 16)
        file_pb   = _pb("file.png", 16)

        # Prima le cartelle, poi i file
        dirs  = [e for e in entries if stat.S_ISDIR(e.st_mode)]
        files = [e for e in entries if not stat.S_ISDIR(e.st_mode)]

        for e in sorted(dirs,  key=lambda x: x.filename.lower()):
            self._store.append([folder_pb, e.filename, "", self._perms(e.st_mode), True])
        for e in sorted(files, key=lambda x: x.filename.lower()):
            size = self._fmt_size(e.st_size)
            self._store.append([file_pb, e.filename, size, self._perms(e.st_mode), False])

        self._path_entry.set_text(path or self._cwd)
        self._set_status(t("sftp.n_items").format(n=len(entries)))

    @staticmethod
    def _perms(mode: int) -> str:
        chars = "rwxrwxrwx"
        bits  = [0o400,0o200,0o100,0o040,0o020,0o010,0o004,0o002,0o001]
        return "".join(c if mode & b else "-" for c, b in zip(chars, bits))

    @staticmethod
    def _fmt_size(n: int) -> str:
        for unit in ("B","KB","MB","GB"):
            if n < 1024:
                return f"{n:.0f} {unit}"
            n /= 1024
        return f"{n:.1f} TB"

    def _set_status(self, msg: str):
        if self._chiuso:
            return
        self._status_lbl.set_text(msg)

    def _mostra_progress(self, nome: str):
        self._status_lbl.set_text(f"⟳ {nome}…")
        self._progress.set_fraction(0.0)
        self._progress.set_text("0%")
        self._progress.show()

    def _aggiorna_progress(self, tx: int, tot: int):
        if self._chiuso:
            return
        frac = min(tx / tot, 1.0) if tot > 0 else 0.0
        self._progress.set_fraction(frac)
        self._progress.set_text(
            f"{int(frac * 100)}%  {self._fmt_size(tx)} / {self._fmt_size(tot)}"
        )

    def _nascondi_progress(self, msg: str):
        if self._chiuso:
            return
        self._progress.hide()
        self._set_status(msg)

    # ------------------------------------------------------------------
    # Interazioni
    # ------------------------------------------------------------------

    def _on_row_activated(self, view, path, column):
        it = self._store.get_iter(path)
        if it is None:
            return
        is_dir = self._store.get_value(it, 4)
        nome   = self._store.get_value(it, 1)
        if is_dir:
            import posixpath
            self._naviga(posixpath.join(self._cwd, nome))
        elif self._on_apri_editor and self._sftp:
            import posixpath
            self._on_apri_editor(self._sftp, posixpath.join(self._cwd, nome))

    def _on_button_press(self, view, event):
        if event.button != 3:
            return False
        info = view.get_path_at_pos(int(event.x), int(event.y))
        if not info:
            return False
        path, _, _, _ = info
        it = self._store.get_iter(path)
        if it is None:
            return False
        nome = self._store.get_value(it, 1)
        menu = Gtk.Menu()

        def _mi(label, cb):
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda _: cb(nome))
            menu.append(mi)

        _mi(t("sftp.download"), lambda n: self._on_download(nome=n))
        _mi(t("sftp.rename"),   self._on_rename)
        _mi(t("sftp.delete"),   lambda n: self._on_delete(nome=n))

        if not self._store.get_value(it, 4) and self._on_apri_editor and self._sftp:
            import posixpath
            menu.append(Gtk.SeparatorMenuItem())
            mi_edit = Gtk.MenuItem(label="✎ Modifica file…")
            mi_edit.connect("activate",
                lambda _, n=nome: self._on_apri_editor(
                    self._sftp, posixpath.join(self._cwd, n)))
            menu.append(mi_edit)

        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    # ------------------------------------------------------------------
    # Operazioni file
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Drag & drop
    # ------------------------------------------------------------------

    def _setup_drag_drop(self, view):
        """Trascina un file remoto (path nel terminale) o droppa file locali."""
        view.enable_model_drag_source(
            Gdk.ModifierType.BUTTON1_MASK,
            [Gtk.TargetEntry.new("application/x-pcm-remote-path", 0, 0),
             Gtk.TargetEntry.new("text/plain", 0, 1)],
            Gdk.DragAction.COPY)
        view.connect("drag-data-get", self._on_drag_data_get)
        view.drag_dest_set(
            Gtk.DestDefaults.ALL,
            [Gtk.TargetEntry.new("text/uri-list", 0, 0)],
            Gdk.DragAction.COPY)
        view.connect("drag-data-received", self._on_drag_data_received)

    def _on_drag_data_get(self, _view, _context, data, info, _time):
        model, it = self._view.get_selection().get_selected()
        if it is None:
            return
        remoto = posixpath.join(self._cwd.rstrip("/") or "/",
                                model.get_value(it, 1))
        if info == 0:
            data.set(data.get_target(), 8, remoto.encode("utf-8"))
        else:
            data.set_text(remoto, -1)

    def _on_drag_data_received(self, _view, context, _x, _y, data,
                               _info, _time):
        import urllib.parse
        avviati = 0
        cartelle = 0
        for uri in data.get_uris():
            parsed = urllib.parse.urlparse(uri)
            if parsed.scheme != "file":
                continue
            locale = urllib.parse.unquote(parsed.path)
            if os.path.isdir(locale):
                cartelle += 1
            elif self.carica_file(locale):
                avviati += 1
        if cartelle:
            GLib.idle_add(self._set_status, t("sftp.drop_files_only"))
        Gtk.drag_finish(context, bool(avviati), False, _time)

    def _on_upload(self):
        if not self._sftp:
            return
        dlg = Gtk.FileChooserDialog(
            title=t("sftp.upload_title"),
            parent=self.get_toplevel(),
            action=Gtk.FileChooserAction.OPEN
        )
        dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL, t("sftp.btn_upload"), Gtk.ResponseType.OK)
        if dlg.run() == Gtk.ResponseType.OK:
            local  = dlg.get_filename()
            remote = self._cwd + "/" + os.path.basename(local)
            self._mostra_progress(os.path.basename(local))
            threading.Thread(
                target=self._upload_file, args=(local, remote), daemon=True
            ).start()
        dlg.destroy()

    def _upload_file(self, local: str, remote: str):
        def _cb(tx: int, tot: int):
            GLib.idle_add(self._aggiorna_progress, tx, tot)
        try:
            self._sftp.put(local, remote, callback=_cb)
            GLib.idle_add(self._nascondi_progress,
                          t("sftp.upload_done").format(name=os.path.basename(local)))
            GLib.idle_add(self._naviga, self._cwd)
        except Exception as e:
            GLib.idle_add(self._nascondi_progress, t("sftp.upload_err") + f": {e}")

    def carica_file(self, local: str, remote_dir: str | None = None) -> bool:
        """Upload di un file locale nella directory remota corrente.

        Usato dal drag & drop sul terminale o sul pannello stesso.
        Ritorna True se il trasferimento è stato avviato.
        """
        if not self._sftp or not os.path.isfile(local):
            return False
        remota = remote_dir or self._cwd
        remote = posixpath.join(remota.rstrip("/") or "/",
                                os.path.basename(local))
        self._mostra_progress(os.path.basename(local))
        threading.Thread(target=self._upload_file,
                         args=(local, remote), daemon=True).start()
        return True

    def misura_latenza(self, timeout: float = 3.0) -> int | None:
        """RTT SSH reale (exec di 'true' sulla connessione già aperta).

        Sicuro da chiamare da un thread: apre un canale sulla transport
        esistente, senza nuove autenticazioni.
        """
        ssh = self._ssh
        if ssh is None:
            return None
        transport = ssh.get_transport()
        if transport is None or not transport.is_active():
            return None
        canale = None
        try:
            t0 = time.monotonic()
            canale = transport.open_session(timeout=timeout)
            canale.exec_command("true")
            canale.recv_exit_status()
            return max(0, int((time.monotonic() - t0) * 1000))
        except Exception as e:
            _get_log(__name__).debug("Misura latenza SSH fallita: %s", e)
            return None
        finally:
            if canale is not None:
                with contextlib.suppress(Exception):
                    canale.close()

    def _on_download(self, nome: str | None = None):
        if not self._sftp:
            return
        is_dir = False
        if nome is None:
            sel = self._view.get_selection()
            model, it = sel.get_selected()
            if it is None:
                return
            nome   = model.get_value(it, 1)
            is_dir = model.get_value(it, 4)
        else:
            for row in self._store:
                if row[1] == nome:
                    is_dir = row[4]
                    break

        remote = self._cwd + "/" + nome

        if is_dir:
            dlg = Gtk.FileChooserDialog(
                title=t("sftp.download_title"),
                parent=self.get_toplevel(),
                action=Gtk.FileChooserAction.SELECT_FOLDER
            )
            dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL, t("sftp.btn_save"), Gtk.ResponseType.OK)
            if dlg.run() == Gtk.ResponseType.OK:
                local = dlg.get_filename()
                self._mostra_progress(nome)
                threading.Thread(
                    target=self._download_dir, args=(remote, local), daemon=True
                ).start()
            dlg.destroy()
        else:
            dlg = Gtk.FileChooserDialog(
                title=t("sftp.download_title"),
                parent=self.get_toplevel(),
                action=Gtk.FileChooserAction.SAVE
            )
            dlg.set_current_name(nome)
            dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL, t("sftp.btn_save"), Gtk.ResponseType.OK)
            if dlg.run() == Gtk.ResponseType.OK:
                local  = dlg.get_filename()
                self._mostra_progress(nome)
                threading.Thread(
                    target=self._download_file, args=(remote, local), daemon=True
                ).start()
            dlg.destroy()

    def _download_file(self, remote: str, local: str):
        def _cb(tx: int, tot: int):
            GLib.idle_add(self._aggiorna_progress, tx, tot)
        try:
            self._sftp.get(remote, local, callback=_cb)
            GLib.idle_add(self._nascondi_progress, t("sftp.download_done"))
        except Exception as e:
            GLib.idle_add(self._nascondi_progress, t("sftp.download_err_detail").format(e=e))

    def _download_dir(self, remote: str, local_parent: str):
        import posixpath
        dir_name  = posixpath.basename(remote.rstrip("/"))
        local_dir = os.path.join(local_parent, dir_name)

        def _recursive(rem, loc):
            os.makedirs(loc, exist_ok=True)
            for attr in self._sftp.listdir_attr(rem):
                # Il nome arriva dal server: non deve poter uscire da `loc`.
                if attr.filename in ("", ".", "..") or "/" in attr.filename:
                    continue
                r = rem + "/" + attr.filename
                l = os.path.join(loc, attr.filename)
                if stat.S_ISDIR(attr.st_mode):
                    _recursive(r, l)
                    continue
                if stat.S_ISLNK(attr.st_mode):
                    # Un link rotto o a cartella (possibile ciclo) farebbe
                    # fallire l'intero scaricamento.
                    try:
                        if not stat.S_ISREG(self._sftp.stat(r).st_mode):
                            continue
                    except OSError:
                        continue
                elif not stat.S_ISREG(attr.st_mode):
                    continue   # FIFO, socket e device
                self._sftp.get(r, l)

        try:
            _recursive(remote, local_dir)
            GLib.idle_add(self._nascondi_progress, t("sftp.download_done"))
        except Exception as e:
            GLib.idle_add(self._nascondi_progress, t("sftp.download_err_detail").format(e=e))

    def _on_mkdir(self):
        if not self._sftp:
            return
        dlg = Gtk.Dialog(
            title=t("sftp.mkdir_title"),
            transient_for=self.get_toplevel(),
            modal=True
        )
        area = dlg.get_content_area()
        entry = Gtk.Entry()
        entry.set_placeholder_text(t("sftp.mkdir_ph"))
        entry.set_margin_start(12)
        entry.set_margin_end(12)
        entry.set_margin_top(8)
        entry.set_margin_bottom(8)
        area.add(entry)
        dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL, t("sftp.btn_create"), Gtk.ResponseType.OK)
        dlg.show_all()
        if dlg.run() == Gtk.ResponseType.OK:
            nome = entry.get_text().strip()
            if nome:
                try:
                    self._sftp.mkdir(self._cwd + "/" + nome)
                    self._naviga(self._cwd)
                except Exception as e:
                    self._set_status(t("sftp.err_connect").format(e=e))
        dlg.destroy()

    def _on_delete(self, nome: str | None = None):
        if not self._sftp:
            return
        if nome is None:
            sel = self._view.get_selection()
            model, it = sel.get_selected()
            if it is None:
                return
            nome = model.get_value(it, 1)
        is_dir = any(row[1] == nome and row[4] for row in self._store)

        confirm = Gtk.MessageDialog(
            transient_for=self.get_toplevel(),
            modal=True,
            message_type=Gtk.MessageType.WARNING if is_dir else Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=t("sftp.delete_confirm").format(name=nome)
        )
        if is_dir:
            confirm.format_secondary_text(t("sftp.delete_dir_note"))
        risposta = confirm.run()
        confirm.destroy()
        if risposta == Gtk.ResponseType.YES:
            threading.Thread(
                target=self._elimina_remoto,
                args=(posixpath.join(self._cwd, nome), is_dir), daemon=True).start()

    def _elimina_remoto(self, path: str, is_dir: bool):
        try:
            if is_dir:
                sftp_rmtree(self._sftp, path)
            else:
                self._sftp.remove(path)
        except Exception as e:
            GLib.idle_add(self._set_status, t("sftp.err_delete").format(e=e))
            return
        GLib.idle_add(self._naviga, self._cwd)

    def _on_rename(self, nome: str):
        if not self._sftp:
            return
        dlg = Gtk.Dialog(
            title=t("sftp.rename_title"),
            transient_for=self.get_toplevel(),
            modal=True
        )
        area = dlg.get_content_area()
        entry = Gtk.Entry()
        entry.set_text(nome)
        entry.set_margin_start(12); entry.set_margin_end(12)
        entry.set_margin_top(8);   entry.set_margin_bottom(8)
        area.add(entry)
        dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL, t("sftp.btn_rename"), Gtk.ResponseType.OK)
        dlg.show_all()
        if dlg.run() == Gtk.ResponseType.OK:
            nuovo = entry.get_text().strip()
            if nuovo and nuovo != nome:
                try:
                    self._sftp.rename(
                        self._cwd + "/" + nome,
                        self._cwd + "/" + nuovo
                    )
                    self._naviga(self._cwd)
                except Exception as e:
                    self._set_status(t("sftp.err_rename").format(e=e))
        dlg.destroy()

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def chiudi(self):
        self._chiuso = True
        if self._sftp:
            try:
                self._sftp.close()
            except Exception as e:
                _get_log(__name__).debug("SFTP channel close failed: %s", e)
        if self._ssh:
            try:
                self._ssh.close()
            except Exception as e:
                _get_log(__name__).debug("SSH connection close failed: %s", e)
        self._sftp = None
        self._ssh = None

    def chiudi_processo(self):
        """Alias per PCM per il cleanup alla chiusura della tab."""
        self.chiudi()


# ---------------------------------------------------------------------------
# FtpBrowserWidget — browser FTP laterale (ftplib, stdlib)
# ---------------------------------------------------------------------------

import ftplib
from pathlib import Path as _FtpPath


class FtpBrowserWidget(Gtk.Box):
    """Browser FTP laterale stile MobaXterm (GTK3). Usa ftplib della stdlib."""

    def __init__(self, profilo: dict, parent=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_size_request(240, -1)
        self._profilo = profilo
        self._ftp: ftplib.FTP | None = None
        self._cwd = "/"
        self._init_ui()

        self.connect("destroy", lambda w: self.chiudi())
        threading.Thread(target=self._connetti, daemon=True).start()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _init_ui(self):
        # Barra navigazione
        nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        nav_box.set_margin_start(4)
        nav_box.set_margin_end(4)
        nav_box.set_margin_top(4)

        self._path_entry = Gtk.Entry()
        self._path_entry.set_text("/")
        self._path_entry.set_hexpand(True)
        self._path_entry.connect("activate", lambda e: self._naviga(e.get_text().strip()))

        btn_up = Gtk.Button()
        btn_up.add(Gtk.Image.new_from_icon_name("go-up-symbolic", Gtk.IconSize.SMALL_TOOLBAR))
        btn_up.set_tooltip_text(t("sftp.tooltip_up"))
        btn_up.connect("clicked", lambda b: self._naviga_su())

        btn_ref = Gtk.Button()
        btn_ref.add(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.SMALL_TOOLBAR))
        btn_ref.set_tooltip_text(t("sftp.refresh"))
        btn_ref.connect("clicked", lambda b: self._naviga(self._cwd))

        nav_box.pack_start(self._path_entry, True, True, 0)
        nav_box.pack_start(btn_up,  False, False, 0)
        nav_box.pack_start(btn_ref, False, False, 0)
        self.pack_start(nav_box, False, False, 0)

        # Toolbar operazioni
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        tb.set_margin_start(4)
        tb.set_margin_end(4)
        tb.set_margin_top(2)
        tb.set_margin_bottom(2)

        for label, cb in [
            (t("sftp.upload"),   self._on_upload),
            (t("sftp.download"), lambda: self._on_download()),
            (t("sftp.mkdir"),    self._on_mkdir),
            (t("sftp.delete"),   lambda: self._on_delete()),
        ]:
            btn = Gtk.Button(label=label)
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.connect("clicked", lambda b, c=cb: c())
            tb.pack_start(btn, False, False, 0)

        self.pack_start(tb, False, False, 0)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.pack_start(sep, False, False, 0)

        # TreeView: icona, nome, dimensione, is_dir (nascosta)
        self._store = Gtk.ListStore(GdkPixbuf.Pixbuf, str, str, bool)
        self._view  = Gtk.TreeView(model=self._store)
        self._view.set_headers_visible(True)

        col_name = Gtk.TreeViewColumn(t("sftp.col_name"))
        cell_pb  = Gtk.CellRendererPixbuf()
        cell_txt = Gtk.CellRendererText()
        cell_txt.set_property("ellipsize", Pango.EllipsizeMode.END)
        col_name.pack_start(cell_pb,  False)
        col_name.pack_start(cell_txt, True)
        col_name.add_attribute(cell_pb,  "pixbuf", 0)
        col_name.add_attribute(cell_txt, "text",   1)
        col_name.set_expand(True)
        col_name.set_resizable(True)
        self._view.append_column(col_name)

        cell_size = Gtk.CellRendererText()
        col_size  = Gtk.TreeViewColumn(t("sftp.col_size"), cell_size, text=2)
        col_size.set_min_width(60)
        col_size.set_resizable(True)
        self._view.append_column(col_size)

        self._view.connect("row-activated",      self._on_row_activated)
        self._view.connect("button-press-event", self._on_button_press)
        self._setup_drag_drop(self._view)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._view)
        self.pack_start(scroll, True, True, 0)

        self._status_lbl = Gtk.Label(label=t("sftp.connecting"))
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.set_margin_start(6)
        self._status_lbl.set_margin_top(2)
        self._status_lbl.set_margin_bottom(2)
        self.pack_start(self._status_lbl, False, False, 0)

    # ------------------------------------------------------------------
    # Connessione FTP
    # ------------------------------------------------------------------

    def _connetti(self):
        host = self._profilo.get("host", "")
        port = int(self._profilo.get("port", 21))
        user = self._profilo.get("user", "anonymous")
        pwd  = self._profilo.get("password", "")
        tls  = is_ftps(self._profilo)

        try:
            if tls:
                ftp = ftplib.FTP_TLS(timeout=15)
                ftp.connect(host, port)
                ftp.auth()
                ftp.prot_p()
            else:
                ftp = ftplib.FTP(timeout=15)
                ftp.connect(host, port)
            ftp.encoding = "latin-1"
            ftp.login(user, pwd)
            ftp.set_pasv(self._profilo.get("ftp_passive", True))
            self._ftp = ftp
            cwd = ftp.pwd()
            GLib.idle_add(self._on_connesso, cwd)
        except Exception as e:
            GLib.idle_add(self._set_status, t("sftp.ftp_err").format(e=e))

    def _on_connesso(self, cwd: str):
        proto = "FTPS" if is_ftps(self._profilo) else "FTP"
        host  = self._profilo.get("host", "")
        self._set_status(f"✔ {proto} {host}")
        self._naviga(cwd)

    # ------------------------------------------------------------------
    # Navigazione
    # ------------------------------------------------------------------

    def _naviga(self, path: str):
        if not self._ftp:
            return
        threading.Thread(target=self._list_dir, args=(path,), daemon=True).start()

    def _naviga_su(self):
        parent = str(_FtpPath(self._cwd).parent)
        if parent != self._cwd:
            self._naviga(parent)

    def _list_dir(self, path: str):
        try:
            self._ftp.cwd(path)
            self._cwd = self._ftp.pwd()
            voci = []

            # Prova MLSD, poi LIST, poi NLST
            try:
                for nome, fatti in self._ftp.mlsd(path=self._cwd):
                    if nome in (".", ".."):
                        continue
                    is_dir = fatti.get("type", "file") in ("dir", "cdir", "pdir")
                    size   = 0 if is_dir else int(fatti.get("size", 0) or 0)
                    voci.append((nome, is_dir, size))
            except Exception:
                righe_raw: list[bytes] = []
                try:
                    self._ftp.retrbinary(
                        "LIST " + self._cwd,
                        lambda blk: righe_raw.extend(blk.split(b"\n"))
                    )
                except Exception:
                    try:
                        for nome in self._ftp.nlst(self._cwd):
                            if nome not in (".", ".."):
                                voci.append((nome, False, 0))
                    except Exception as e:
                        _get_log(__name__).debug("FTP directory listing fallback failed: %s", e)
                else:
                    for riga_b in righe_raw:
                        riga = riga_b.decode("latin-1", errors="replace").strip()
                        if not riga:
                            continue
                        parti = riga.split(None, 8)
                        if len(parti) < 9:
                            continue
                        nome = parti[8].strip()
                        if nome in (".", ".."):
                            continue
                        is_dir = riga.startswith("d")
                        try:
                            size = int(parti[4])
                        except ValueError:
                            size = 0
                        voci.append((nome, is_dir, size))

            GLib.idle_add(self._popola, self._cwd, voci)
        except Exception as e:
            GLib.idle_add(self._set_status, f"✖ {e}")

    def _popola(self, path: str, voci: list):
        self._store.clear()
        folder_pb = _pb("folder.png", 16)
        file_pb   = _pb("file.png", 16)

        dirs  = sorted([(n, s) for n, d, s in voci if d],      key=lambda x: x[0].lower())
        files = sorted([(n, s) for n, d, s in voci if not d],  key=lambda x: x[0].lower())

        for nome, _ in dirs:
            self._store.append([folder_pb, nome, "", True])
        for nome, size in files:
            self._store.append([file_pb, nome, _SftpBrowserWidget_fmt_size(size), False])

        self._path_entry.set_text(path)
        self._set_status(t("sftp.ftp_dir_summary").format(dirs=len(dirs), files=len(files), path=path))

    # ------------------------------------------------------------------
    # Interazioni
    # ------------------------------------------------------------------

    def _on_row_activated(self, view, path, column):
        it = self._store.get_iter(path)
        if it is None:
            return
        is_dir = self._store.get_value(it, 3)
        nome   = self._store.get_value(it, 1)
        if is_dir:
            import posixpath
            self._naviga(posixpath.join(self._cwd, nome))
        else:
            self._on_download(nome)

    def _on_button_press(self, view, event):
        if event.button != 3:
            return False
        info = view.get_path_at_pos(int(event.x), int(event.y))
        nome = None
        is_dir = False
        if info:
            path, _, _, _ = info
            it = self._store.get_iter(path)
            if it:
                nome   = self._store.get_value(it, 1)
                is_dir = self._store.get_value(it, 3)

        menu = Gtk.Menu()

        def _mi(label, cb):
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda _: cb())
            menu.append(mi)

        if nome and not is_dir:
            _mi(t("sftp.download"), lambda: self._on_download(nome))
        if nome:
            _mi(t("sftp.rename"),  lambda: self._on_rename(nome))
            _mi(t("sftp.delete"),  lambda: self._on_delete(nome))
            menu.append(Gtk.SeparatorMenuItem())

        _mi(t("sftp.upload"),  self._on_upload)
        _mi(t("sftp.mkdir"),   self._on_mkdir)
        menu.append(Gtk.SeparatorMenuItem())
        _mi(t("sftp.refresh"), lambda: self._naviga(self._cwd))

        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    # ------------------------------------------------------------------
    # Operazioni file
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Drag & drop
    # ------------------------------------------------------------------

    def _setup_drag_drop(self, view):
        view.enable_model_drag_source(
            Gdk.ModifierType.BUTTON1_MASK,
            [Gtk.TargetEntry.new("application/x-pcm-remote-path", 0, 0),
             Gtk.TargetEntry.new("text/plain", 0, 1)],
            Gdk.DragAction.COPY)
        view.connect("drag-data-get", self._on_drag_data_get)
        view.drag_dest_set(
            Gtk.DestDefaults.ALL,
            [Gtk.TargetEntry.new("text/uri-list", 0, 0)],
            Gdk.DragAction.COPY)
        view.connect("drag-data-received", self._on_drag_data_received)

    def _on_drag_data_get(self, _view, _context, data, info, _time):
        model, it = self._view.get_selection().get_selected()
        if it is None:
            return
        remoto = posixpath.join(self._cwd.rstrip("/") or "/",
                                model.get_value(it, 1))
        if info == 0:
            data.set(data.get_target(), 8, remoto.encode("utf-8"))
        else:
            data.set_text(remoto, -1)

    def _on_drag_data_received(self, _view, context, _x, _y, data,
                               _info, _time):
        import urllib.parse
        avviati = 0
        cartelle = 0
        for uri in data.get_uris():
            parsed = urllib.parse.urlparse(uri)
            if parsed.scheme != "file":
                continue
            locale = urllib.parse.unquote(parsed.path)
            if os.path.isdir(locale):
                cartelle += 1
            elif self.carica_file(locale):
                avviati += 1
        if cartelle:
            GLib.idle_add(self._set_status, t("sftp.drop_files_only"))
        Gtk.drag_finish(context, bool(avviati), False, _time)

    def _on_upload(self):
        if not self._ftp:
            return
        dlg = Gtk.FileChooserDialog(
            title=t("sftp.upload_title"),
            parent=self.get_toplevel(),
            action=Gtk.FileChooserAction.OPEN
        )
        dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL,
                        t("sftp.btn_upload"),  Gtk.ResponseType.OK)
        if dlg.run() == Gtk.ResponseType.OK:
            local  = dlg.get_filename()
            remote = self._cwd.rstrip("/") + "/" + os.path.basename(local)
            threading.Thread(target=self._upload_file, args=(local, remote), daemon=True).start()
        dlg.destroy()

    def _upload_file(self, local: str, remote: str):
        try:
            with open(local, "rb") as fp:
                self._ftp.storbinary(f"STOR {remote}", fp)
            GLib.idle_add(self._naviga, self._cwd)
            GLib.idle_add(self._set_status, t("sftp.upload_done").format(name=os.path.basename(local)))
        except Exception as e:
            GLib.idle_add(self._set_status, t("sftp.upload_err_detail").format(e=e))

    def carica_file(self, local: str, remote_dir: str | None = None) -> bool:
        """Upload FTP di un file locale nella directory remota corrente."""
        if not self._ftp or not os.path.isfile(local):
            return False
        remota = remote_dir or self._cwd
        remote = posixpath.join(remota.rstrip("/") or "/",
                                os.path.basename(local))
        threading.Thread(target=self._upload_file,
                         args=(local, remote), daemon=True).start()
        return True

    def _on_download(self, nome: str | None = None):
        if not self._ftp:
            return
        if nome is None:
            sel = self._view.get_selection()
            model, it = sel.get_selected()
            if it is None:
                return
            nome = model.get_value(it, 1)

        dlg = Gtk.FileChooserDialog(
            title=t("sftp.download_title"),
            parent=self.get_toplevel(),
            action=Gtk.FileChooserAction.SAVE
        )
        dlg.set_current_name(nome)
        dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL,
                        t("sftp.btn_save"),   Gtk.ResponseType.OK)
        if dlg.run() == Gtk.ResponseType.OK:
            local  = dlg.get_filename()
            remote = self._cwd.rstrip("/") + "/" + nome
            threading.Thread(target=self._download_file, args=(remote, local), daemon=True).start()
        dlg.destroy()

    def _download_file(self, remote: str, local: str):
        try:
            with open(local, "wb") as fp:
                self._ftp.retrbinary(f"RETR {remote}", fp.write)
            GLib.idle_add(self._set_status, t("sftp.download_done_name").format(name=os.path.basename(local)))
        except Exception as e:
            GLib.idle_add(self._set_status, t("sftp.download_err_detail").format(e=e))

    def _on_mkdir(self):
        if not self._ftp:
            return
        dlg = Gtk.Dialog(title=t("sftp.mkdir_title"), transient_for=self.get_toplevel(), modal=True)
        area = dlg.get_content_area()
        entry = Gtk.Entry()
        entry.set_placeholder_text(t("sftp.mkdir_ph"))
        entry.set_margin_start(12); entry.set_margin_end(12)
        entry.set_margin_top(8);   entry.set_margin_bottom(8)
        area.add(entry)
        dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL,
                        t("sftp.btn_create"), Gtk.ResponseType.OK)
        dlg.show_all()
        if dlg.run() == Gtk.ResponseType.OK:
            nome = entry.get_text().strip()
            if nome:
                try:
                    self._ftp.mkd(self._cwd.rstrip("/") + "/" + nome)
                    self._naviga(self._cwd)
                except Exception as e:
                    self._set_status(f"✖ {e}")
        dlg.destroy()

    def _on_delete(self, nome: str | None = None):
        if not self._ftp:
            return
        if nome is None:
            sel = self._view.get_selection()
            model, it = sel.get_selected()
            if it is None:
                return
            nome   = model.get_value(it, 1)
            is_dir = model.get_value(it, 3)
        else:
            # cerca is_dir nello store
            is_dir = False
            for row in self._store:
                if row[1] == nome:
                    is_dir = row[3]
                    break

        confirm = Gtk.MessageDialog(
            transient_for=self.get_toplevel(), modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=t("sftp.delete_confirm").format(name=nome)
        )
        if confirm.run() == Gtk.ResponseType.YES:
            try:
                path = self._cwd.rstrip("/") + "/" + nome
                if is_dir:
                    self._ftp.rmd(path)
                else:
                    self._ftp.delete(path)
                self._naviga(self._cwd)
            except Exception as e:
                self._set_status(t("sftp.err_delete").format(e=e))
        confirm.destroy()

    def _on_rename(self, nome: str):
        if not self._ftp:
            return
        dlg = Gtk.Dialog(title=t("sftp.rename_title"), transient_for=self.get_toplevel(), modal=True)
        area = dlg.get_content_area()
        entry = Gtk.Entry()
        entry.set_text(nome)
        entry.set_margin_start(12); entry.set_margin_end(12)
        entry.set_margin_top(8);   entry.set_margin_bottom(8)
        area.add(entry)
        dlg.add_buttons(t("sftp.btn_cancel"), Gtk.ResponseType.CANCEL,
                        t("sftp.btn_rename"), Gtk.ResponseType.OK)
        dlg.show_all()
        if dlg.run() == Gtk.ResponseType.OK:
            nuovo = entry.get_text().strip()
            if nuovo and nuovo != nome:
                try:
                    self._ftp.rename(
                        self._cwd.rstrip("/") + "/" + nome,
                        self._cwd.rstrip("/") + "/" + nuovo
                    )
                    self._naviga(self._cwd)
                except Exception as e:
                    self._set_status(t("sftp.err_rename").format(e=e))
        dlg.destroy()

    # ------------------------------------------------------------------
    # Cleanup / Utility
    # ------------------------------------------------------------------

    def chiudi(self):
        if self._ftp:
            try:
                self._ftp.quit()
            except Exception:
                try:
                    self._ftp.close()
                except Exception as e:
                    _get_log(__name__).debug("FTP connection close failed: %s", e)
        self._ftp = None

    def chiudi_processo(self):
        """Alias per PCM per il cleanup alla chiusura della tab."""
        self.chiudi()

    def _set_status(self, msg: str):
        self._status_lbl.set_text(msg)


def _SftpBrowserWidget_fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"
