"""
winscp_widget.py — Browser SFTP dual-pane stile WinSCP per PCM (GTK3)

Layout:
  ┌────────────────────────────────────────────────────────────┐
  │  Toolbar: Upload ▲  Download ▼  Sincronizza  Elimina       │
  ├───────────────────────┬────────────────────────────────────┤
  │  LOCALE               │  REMOTO                            │
  │  path bar + nav       │  path bar + nav                    │
  │  [TreeView file]      │  [TreeView file]                   │
  ├───────────────────────┴────────────────────────────────────┤
  │  Coda trasferimenti (Op | Src | Dst | % | Velocità)        │
  └────────────────────────────────────────────────────────────┘

Thread GTK-safe: tutti gli aggiornamenti UI via GLib.idle_add().
"""

import contextlib
import os
import re
import stat
import shutil
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from datetime import datetime

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Pango, GObject

try:
    import paramiko
    PARAMIKO_OK = True
except ImportError:
    PARAMIKO_OK = False

from translations import t
from pcm_logging import get_logger as _get_log
from protocols import is_ftps
from sftp_browser import sftp_rmtree

_log = _get_log(__name__)


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------

def _fmt_size(n) -> str:
    if n is None:
        return ""
    n = int(n)
    if n < 1024:        return f"{n} B"
    if n < 1024**2:     return f"{n/1024:.1f} KB"
    if n < 1024**3:     return f"{n/1024**2:.1f} MB"
    return f"{n/1024**3:.2f} GB"


def _fmt_attr(mode: int) -> str:
    chars = ""
    for r, w, x in [(0o400,0o200,0o100),(0o040,0o020,0o010),(0o004,0o002,0o001)]:
        chars += "r" if mode & r else "-"
        chars += "w" if mode & w else "-"
        chars += "x" if mode & x else "-"
    return chars


# ---------------------------------------------------------------------------
# TransferJob — un singolo elemento di coda
# ---------------------------------------------------------------------------

CHUNK_SIZE = 262144  # 256 KB per chunk — pipelining/prefetch con controllo pausa/annulla

class TransferJob:
    def __init__(self, op, src, dst, size=0, nome=""):
        self.op         = op        # 'upload' | 'download'
        self.src        = src
        self.dst        = dst
        self.size       = size
        self.nome       = nome or os.path.basename(src)
        self.trasferito = 0
        self.stato      = t("winscp.status_wait")
        self.errore     = ""
        self.velocita   = 0
        self.t_inizio   = 0.0
        self.annulla    = False     # flag: interrompi trasferimento in corso
        self.mtime      = None      # se impostata, data da dare al file copiato


@contextlib.contextmanager
def _file_download(dst: str):
    """Apre un file provvisorio accanto a `dst` e lo sostituisce solo se il
    blocco termina senza errori: un download interrotto non deve né troncare
    il file esistente né lasciarne uno parziale che sembri completo."""
    finale = os.path.realpath(dst)
    fd, tmp = tempfile.mkstemp(prefix=".pcm-part-", dir=os.path.dirname(finale))
    try:
        with os.fdopen(fd, "wb") as f:
            yield f
        if os.path.exists(finale):
            shutil.copymode(finale, tmp)
        else:
            umask = os.umask(0)
            os.umask(umask)
            os.chmod(tmp, 0o666 & ~umask)
        os.replace(tmp, finale)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class _Annullato(Exception):
    """Trasferimento interrotto dall'utente o dalla chiusura della scheda."""


# ---------------------------------------------------------------------------
# Pannello file (base) — Gtk.TreeView
# ---------------------------------------------------------------------------

# Colonne store: nome_display, nome_raw, ext, size_str, mtime, attr, is_dir, path, size_int
C_NOME_D, C_NOME, C_EXT, C_SIZE, C_MTIME, C_ATTR, C_ISDIR, C_PATH, C_SIZE_INT = range(9)


class FilePanel(Gtk.Box):
    """
    Singolo pannello file (locale o remoto).
    Emette segnali GObject per navigazione.
    """

    def __init__(self, titolo: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.titolo = titolo
        self.path   = ""
        self._nav_gen = 0   # scarta gli elenchi arrivati in ritardo
        self._init_ui()

    def _init_ui(self):
        # Header
        hdr = Gtk.Label(label=f"  {self.titolo}")
        hdr.set_xalign(0.0)
        hdr.get_style_context().add_class("section-header")
        self.pack_start(hdr, False, False, 0)

        # Barra navigazione
        nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        nav.set_margin_start(4)
        nav.set_margin_end(4)
        nav.set_margin_top(2)
        nav.set_margin_bottom(2)

        self.btn_su   = Gtk.Button(label="⬆")
        self.btn_home = Gtk.Button(label="🏠")
        self.btn_ref  = Gtk.Button(label="↺")
        for btn, tip in [(self.btn_su, t("winscp.tooltip_up")), (self.btn_home, t("winscp.tooltip_home")), (self.btn_ref, t("winscp.tooltip_refresh"))]:
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_tooltip_text(tip)
            nav.pack_start(btn, False, False, 0)

        self.path_entry = Gtk.Entry()
        self.path_entry.set_hexpand(True)
        self.path_entry.connect("activate", lambda e: self.naviga(e.get_text().strip()))
        nav.pack_start(self.path_entry, True, True, 0)

        self.pack_start(nav, False, False, 0)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.pack_start(sep, False, False, 0)

        # TreeView
        # Store: nome_display, nome_raw, ext, size, mtime, attr, is_dir, path, size_int
        self._store = Gtk.ListStore(str, str, str, str, str, str, bool, str, GObject.TYPE_INT64)
        self._sorted = Gtk.TreeModelSort(model=self._store)
        self._view = Gtk.TreeView(model=self._sorted)
        self._view.set_headers_visible(True)
        self._view.set_headers_clickable(True)
        self._view.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)

        col_defs = [
            (t("winscp.col_name"),  C_NOME_D, True),
            (t("winscp.col_ext"),      C_EXT,    False),
            (t("winscp.col_size"),     C_SIZE,   False),
            (t("winscp.col_modified"), C_MTIME,  False),
            (t("winscp.col_attrs"),    C_ATTR,   False),
        ]
        sort_cols = [C_NOME, C_EXT, C_SIZE_INT, C_MTIME, C_ATTR]

        for i, (h, data_col, expand) in enumerate(col_defs):
            cell = Gtk.CellRendererText()
            cell.set_property("ellipsize", Pango.EllipsizeMode.END)
            col = Gtk.TreeViewColumn(h, cell, text=data_col)
            col.set_resizable(True)
            col.set_expand(expand)
            col.set_sort_column_id(sort_cols[i])
            self._view.append_column(col)

        self._view.connect("row-activated",       self._on_row_activated)
        self._view.connect("button-press-event",  self._on_button_press)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.add(self._view)
        self.pack_start(scroll, True, True, 0)

        # Status
        self._status = Gtk.Label(label="")
        self._status.set_xalign(0.0)
        self._status.set_margin_start(6)
        self.pack_start(self._status, False, False, 0)

        # Connetti bottoni nav
        self.btn_su.connect("clicked",   lambda b: self._vai_su())
        self.btn_home.connect("clicked", lambda b: self._vai_home())
        self.btn_ref.connect("clicked",  lambda b: self.aggiorna())

    # ------------------------------------------------------------------
    # Navigazione (da implementare nelle sottoclassi)
    # ------------------------------------------------------------------

    def naviga(self, path: str):
        raise NotImplementedError

    def aggiorna(self):
        self.naviga(self.path)

    def _naviga_async(self, path: str):
        """Elenca `path` in un thread e ci si sposta solo se l'elenco riesce.

        Cambiare self.path prima dell'esito farebbe puntare upload e nuove
        cartelle a una directory inesistente mentre a video resta la vecchia."""
        path = path or self.path
        self._nav_gen += 1
        threading.Thread(target=self._list_thread, args=(path, self._nav_gen),
                         daemon=True).start()

    def _list_thread(self, path: str, gen: int):
        try:
            voci = self._elenca(path)
            GLib.idle_add(self._elenco_pronto, path, gen, voci)
        except Exception as e:
            GLib.idle_add(self._elenco_fallito, gen, str(e))

    def _elenca(self, path: str) -> list:
        raise NotImplementedError

    def _elenco_pronto(self, path: str, gen: int, voci: list):
        if gen != self._nav_gen:
            return
        self.path = path
        self.path_entry.set_text(path)
        self._popola(voci)

    def _elenco_fallito(self, gen: int, msg: str):
        if gen != self._nav_gen:
            return
        self.path_entry.set_text(self.path)
        self._status.set_text(f"  ✖ {msg}")

    def _vai_su(self):
        parent = str(Path(self.path).parent)
        if parent != self.path:
            self.naviga(parent)

    def _vai_home(self):
        self.naviga(os.path.expanduser("~"))

    # ------------------------------------------------------------------
    # Popolamento
    # ------------------------------------------------------------------

    def _popola(self, voci: list):
        """voci: lista di dict {nome, is_dir, path, size, mtime, attr}"""
        self._store.clear()
        for v in voci:
            nome   = v["nome"]
            is_dir = v.get("is_dir", False)
            icona  = "📁 " if is_dir else "📄 "
            ext    = "" if is_dir else (Path(nome).suffix.lstrip(".") or "")
            size_s = "" if is_dir else _fmt_size(v.get("size", 0))
            self._store.append([
                icona + nome,
                nome,
                ext,
                size_s,
                v.get("mtime", ""),
                v.get("attr", ""),
                is_dir,
                v.get("path", ""),
                v.get("size", 0) or 0,
            ])
        n = sum(1 for v in voci if v["nome"] != "..")
        self._status.set_text(f"  {n} elementi  |  {self.path}")

    # ------------------------------------------------------------------
    # Selezione
    # ------------------------------------------------------------------

    def selezione(self) -> list:
        """Lista di dict per le righe selezionate."""
        sel = self._view.get_selection()
        model, paths = sel.get_selected_rows()
        result = []
        for p in paths:
            it = model.get_iter(p)
            # ".." è una scorciatoia di navigazione, non un file: con
            # "seleziona tutto" elimina/trasferisci agirebbero sulla cartella
            # superiore.
            if model.get_value(it, C_NOME) == "..":
                continue
            result.append({
                "nome":   model.get_value(it, C_NOME),
                "is_dir": model.get_value(it, C_ISDIR),
                "path":   model.get_value(it, C_PATH),
                "size":   model.get_value(it, C_SIZE_INT),
            })
        return result

    # ------------------------------------------------------------------
    # Interazioni
    # ------------------------------------------------------------------

    def _on_row_activated(self, view, path, column):
        it = self._sorted.get_iter(path)
        if it is None:
            return
        nome   = self._sorted.get_value(it, C_NOME)
        is_dir = self._sorted.get_value(it, C_ISDIR)
        fpath  = self._sorted.get_value(it, C_PATH)
        if nome == "..":
            self._vai_su()
        elif is_dir:
            self.naviga(fpath)

    def _on_button_press(self, view, event):
        if event.button != 3:
            return False
        info = view.get_path_at_pos(int(event.x), int(event.y))
        if info:
            path, col, _, _ = info
            sel = view.get_selection()
            if not sel.path_is_selected(path):
                sel.unselect_all()
                sel.select_path(path)
        self._menu_contestuale(event)
        return True

    def _menu_contestuale(self, event):
        pass  # override nelle sottoclassi

    # ------------------------------------------------------------------
    # Helper dialog
    # ------------------------------------------------------------------

    def _chiedi_nome(self, titolo: str, default: str = "") -> str | None:
        dlg = Gtk.Dialog(
            title=titolo,
            transient_for=self.get_toplevel(),
            modal=True
        )
        entry = Gtk.Entry()
        entry.set_text(default)
        entry.set_margin_start(12); entry.set_margin_end(12)
        entry.set_margin_top(8);   entry.set_margin_bottom(8)
        dlg.get_content_area().add(entry)
        dlg.add_buttons(t("sd.cancel"), Gtk.ResponseType.CANCEL, "OK", Gtk.ResponseType.OK)
        dlg.show_all()
        resp = dlg.run()
        result = entry.get_text().strip() if resp == Gtk.ResponseType.OK else None
        dlg.destroy()
        return result

    def _elimina_async(self, sel: list, elimina):
        """Elimina in un thread: una cartella grande bloccherebbe la finestra."""
        self._status.set_text(f"  {t('winscp.deleting')}")

        def _lavoro():
            errori = []
            for v in sel:
                try:
                    elimina(v)
                except Exception as e:
                    errori.append(f"{v['nome']}: {e}")
            GLib.idle_add(self._eliminazione_finita, errori)

        threading.Thread(target=_lavoro, daemon=True).start()

    def _eliminazione_finita(self, errori: list):
        self.aggiorna()
        if errori:
            self._errore_ui("\n".join(errori[:10]))

    def _errore_ui(self, msg: str):
        GLib.idle_add(self._mostra_errore, msg)

    def _mostra_errore(self, msg: str):
        parent = self.get_toplevel()
        dlg = Gtk.MessageDialog(
            transient_for=parent if isinstance(parent, Gtk.Window) else None, modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK, text=msg
        )
        dlg.run()
        dlg.destroy()

    def _conferma(self, msg: str) -> bool:
        dlg = Gtk.MessageDialog(
            transient_for=self.get_toplevel(), modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO, text=msg
        )
        resp = dlg.run()
        dlg.destroy()
        return resp == Gtk.ResponseType.YES

    def _trova_winscp(self):
        """Risale la gerarchia widget per trovare il WinScpWidget padre."""
        w = self.get_parent()
        while w:
            if hasattr(w, "_esegui_jobs"):
                return w
            w = w.get_parent()
        return None


# ---------------------------------------------------------------------------
# Pannello LOCALE
# ---------------------------------------------------------------------------

class LocalPanel(FilePanel):

    def __init__(self):
        super().__init__("💻  Locale")
        self.naviga(os.path.expanduser("~"))

    def naviga(self, path: str):
        path = os.path.expanduser(path)
        if not os.path.isdir(path):
            return
        self.path = path
        self.path_entry.set_text(path)

        voci = [{"nome": "..", "is_dir": True,
                  "path": str(Path(path).parent), "size": 0, "mtime": "", "attr": ""}]
        try:
            raw = list(os.scandir(path))
        except (PermissionError, OSError):
            raw = []

        raw.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))

        for e in raw:
            try:
                st = e.stat(follow_symlinks=False)
                is_dir = e.is_dir(follow_symlinks=False)
                if e.is_symlink():
                    try:
                        st = e.stat(follow_symlinks=True)
                        is_dir = os.path.isdir(e.path)
                    except OSError:
                        voci.append({"nome": f"⚠ {e.name}", "is_dir": False,
                                     "path": e.path, "size": 0, "mtime": "", "attr": "link?"})
                        continue
                size  = 0 if is_dir else st.st_size
                mtime = datetime.fromtimestamp(st.st_mtime).strftime("%d.%m.%Y %H:%M:%S")
                m     = st.st_mode
                attr  = ("r" if m & 0o444 else "-") + ("w" if m & 0o222 else "-") + ("x" if m & 0o111 else "-")
                voci.append({"nome": e.name, "is_dir": is_dir,
                              "path": e.path, "size": size, "mtime": mtime, "attr": attr})
            except (PermissionError, OSError):
                voci.append({"nome": e.name, "is_dir": False,
                              "path": e.path, "size": 0, "mtime": "", "attr": "?"})
        self._popola(voci)

    def _menu_contestuale(self, event):
        sel = self.selezione()
        menu = Gtk.Menu()

        def _mi(label, cb):
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda _: cb())
            menu.append(mi)

        if sel:
            ws = self._trova_winscp()
            _mi(t("winscp.ctx_ul_remote").format(n=len(sel)),
                lambda: ws._upload_selezione() if ws else None)
            _mi(t("winscp.queue_add").format(n=len(sel)),
                lambda: ws._accoda_upload(sel) if ws else None)
        menu.append(Gtk.SeparatorMenuItem())
        _mi(t("winscp.new_folder"), self._nuova_cartella)
        if sel:
            _mi(t("winscp.ctx_delete"), lambda: self._elimina(sel))
        menu.append(Gtk.SeparatorMenuItem())
        _mi(t("winscp.ctx_refresh"), self.aggiorna)

        menu.show_all()
        menu.popup_at_pointer(event)

    def _nuova_cartella(self):
        nome = self._chiedi_nome(t("winscp.new_folder"))
        if nome:
            try:
                os.makedirs(os.path.join(self.path, nome), exist_ok=True)
                self.aggiorna()
            except Exception as e:
                self._errore(str(e))

    def _elimina(self, sel: list):
        nomi = ", ".join(v["nome"] for v in sel)
        if self._conferma(f"Eliminare: {nomi}?"):
            for v in sel:
                try:
                    # Un link a cartella va scollegato, non percorso.
                    if v["is_dir"] and not os.path.islink(v["path"]):
                        shutil.rmtree(v["path"])
                    else:
                        os.remove(v["path"])
                except Exception as e:
                    self._errore(str(e))
            self.aggiorna()

    def _errore(self, msg: str):
        dlg = Gtk.MessageDialog(
            transient_for=self.get_toplevel(), modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK, text=msg
        )
        dlg.run()
        dlg.destroy()


# ---------------------------------------------------------------------------
# Pannello REMOTO
# ---------------------------------------------------------------------------

class RemotePanel(FilePanel):

    def __init__(self, sftp):
        super().__init__("🌐  Remoto")
        self._sftp = sftp
        try:
            home = sftp.normalize(".")
        except Exception:
            home = "/"
        self.path = home
        self.naviga(home)

    def naviga(self, path: str):
        self._naviga_async(path)

    def _elenca(self, path: str) -> list:
        entries = self._sftp.listdir_attr(path)
        voci = [{"nome": "..", "is_dir": True,
                 "path": str(Path(path).parent), "size": 0, "mtime": "", "attr": ""}]
        dirs  = sorted([e for e in entries if stat.S_ISDIR(e.st_mode)],
                        key=lambda e: e.filename.lower())
        files = sorted([e for e in entries if not stat.S_ISDIR(e.st_mode)],
                        key=lambda e: e.filename.lower())
        for e in dirs + files:
            mtime = datetime.fromtimestamp(e.st_mtime).strftime("%d.%m.%Y %H:%M:%S") \
                    if e.st_mtime else ""
            voci.append({
                "nome":   e.filename,
                "is_dir": stat.S_ISDIR(e.st_mode),
                "path":   path.rstrip("/") + "/" + e.filename,
                "size":   e.st_size or 0,
                "mtime":  mtime,
                "attr":   _fmt_attr(e.st_mode),
            })
        return voci

    def _vai_home(self):
        try:
            home = self._sftp.normalize(".")
        except Exception:
            home = "/"
        self.naviga(home)

    def _menu_contestuale(self, event):
        sel = self.selezione()
        menu = Gtk.Menu()

        def _mi(label, cb):
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda _: cb())
            menu.append(mi)

        if sel:
            ws = self._trova_winscp()
            _mi(t("winscp.ctx_dl_local").format(n=len(sel)),
                lambda: ws._download_selezione() if ws else None)
            _mi(t("winscp.queue_add").format(n=len(sel)),
                lambda: ws._accoda_download(sel) if ws else None)
        menu.append(Gtk.SeparatorMenuItem())
        _mi(t("winscp.new_folder"), self._nuova_cartella)
        if sel:
            _mi(t("winscp.rename"), lambda: self._rinomina(sel[0]))
            _mi(t("winscp.ctx_delete"),  lambda: self._elimina(sel))
        menu.append(Gtk.SeparatorMenuItem())
        _mi(t("winscp.ctx_refresh"), self.aggiorna)

        menu.show_all()
        menu.popup_at_pointer(event)

    def _nuova_cartella(self):
        nome = self._chiedi_nome(t("winscp.new_folder_remote"))
        if nome:
            try:
                self._sftp.mkdir(self.path.rstrip("/") + "/" + nome)
                self.aggiorna()
            except Exception as e:
                self._errore_ui(str(e))

    def _rinomina(self, v: dict):
        nuovo = self._chiedi_nome(t("winscp.rename"), default=v["nome"])
        if nuovo and nuovo != v["nome"]:
            try:
                self._sftp.rename(v["path"], self.path.rstrip("/") + "/" + nuovo)
                self.aggiorna()
            except Exception as e:
                self._errore_ui(str(e))

    def _elimina(self, sel: list):
        nomi = ", ".join(v["nome"] for v in sel)
        if self._conferma(f"Eliminare dal remoto: {nomi}?"):
            self._elimina_async(sel, lambda v: (
                sftp_rmtree(self._sftp, v["path"]) if v["is_dir"]
                else self._sftp.remove(v["path"])))


# ---------------------------------------------------------------------------
# Coda trasferimenti
# ---------------------------------------------------------------------------

class CodaWidget(Gtk.Box):
    """Pannello inferiore con la lista dei trasferimenti."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._jobs: list[TransferJob] = []
        self._init_ui()

    def _init_ui(self):
        # Header + toolbar coda
        hdr_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        hdr_box.set_margin_start(4); hdr_box.set_margin_end(4)
        hdr_box.set_margin_top(2);   hdr_box.set_margin_bottom(2)

        hdr = Gtk.Label(label=f"  {t('winscp.queue_title')}")
        hdr.set_xalign(0.0)
        hdr.get_style_context().add_class("section-header")
        hdr.set_hexpand(True)
        hdr_box.pack_start(hdr, True, True, 0)

        self._btn_pausa = Gtk.Button(label=t("winscp.btn_pause"))
        self._btn_pausa.set_relief(Gtk.ReliefStyle.NONE)
        self._btn_pausa.set_tooltip_text(t("winscp.transfer_running"))
        self._btn_pausa.connect("clicked", self._on_pausa_riprendi)
        hdr_box.pack_start(self._btn_pausa, False, False, 0)

        btn_annulla = Gtk.Button(label=t("winscp.btn_cancel"))
        btn_annulla.set_relief(Gtk.ReliefStyle.NONE)
        btn_annulla.set_tooltip_text(t("winscp.tooltip_cancel_all"))
        btn_annulla.connect("clicked", self._on_annulla)
        hdr_box.pack_start(btn_annulla, False, False, 0)

        btn_pulisci = Gtk.Button(label=t("winscp.btn_clear"))
        btn_pulisci.set_relief(Gtk.ReliefStyle.NONE)
        btn_pulisci.set_tooltip_text(t("winscp.tooltip_clear_queue"))
        btn_pulisci.connect("clicked", self._on_pulisci)
        hdr_box.pack_start(btn_pulisci, False, False, 0)

        self.pack_start(hdr_box, False, False, 0)
        self._in_pausa = False

        # Store: icona, op, src, dst, trasferito, velocità, pct(int)
        self._store = Gtk.ListStore(str, str, str, str, str, str, int)
        self._view  = Gtk.TreeView(model=self._store)
        self._view.set_headers_visible(True)

        headers = ["", t("winscp.col_op"), t("winscp.col_src"), t("winscp.col_dst"), t("winscp.col_transferred"), t("winscp.col_speed")]
        widths  = [24,  60,    0,           0,              80,           100]
        expand  = [False, False, True, True, False, False]

        for i, (h, w, ex) in enumerate(zip(headers, widths, expand)):
            cell = Gtk.CellRendererText()
            cell.set_property("ellipsize", Pango.EllipsizeMode.END)
            col = Gtk.TreeViewColumn(h, cell, text=i)
            col.set_resizable(True)
            col.set_expand(ex)
            if w:
                col.set_min_width(w)
            self._view.append_column(col)

        # Colonna progress bar
        cell_pb = Gtk.CellRendererProgress()
        col_pb  = Gtk.TreeViewColumn(t("winscp.col_pct"), cell_pb, value=6)
        col_pb.set_min_width(80)
        self._view.append_column(col_pb)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(110)
        scroll.set_max_content_height(130)
        scroll.add(self._view)
        self.pack_start(scroll, False, False, 0)

    def aggiungi_job(self, job: TransferJob) -> int:
        self._jobs.append(job)
        icona = "⬆" if job.op == "upload" else "⬇"
        self._store.append([icona, job.op.capitalize(),
                            job.src, job.dst, "—", t("winscp.status_wait_lbl"), 0])
        return len(self._jobs) - 1

    def _risolvi_idx(self, ref) -> int:
        """Risolve il riferimento a una riga: indice memorizzato o job.

        Passare il job è più sicuro: se la coda viene ripulita mentre un
        trasferimento è in corso, gli indici delle righe cambiano e un indice
        salvato all'inizio punterebbe al file sbagliato.
        """
        if isinstance(ref, TransferJob):
            for i, job in enumerate(self._jobs):
                if job is ref:
                    return i
            return -1
        return ref

    def aggiorna_progress(self, ref, tx: int, tot: int):
        idx = self._risolvi_idx(ref)
        if idx < 0 or idx >= len(self._store):
            return
        pct = int(tx * 100 / tot) if tot > 0 else 0
        it  = self._store.get_iter_from_string(str(idx))
        if it is None:
            return
        job = self._jobs[idx] if idx < len(self._jobs) else None
        self._store.set_value(it, 4, _fmt_size(tx))
        self._store.set_value(it, 6, pct)
        if job and job.velocita > 0:
            eta = int((tot - tx) / job.velocita) if tot > tx else 0
            vel = f"{_fmt_size(job.velocita)}/s  ETA {eta}s"
            self._store.set_value(it, 5, vel)

    def segna_completato(self, ref, ok: bool, msg: str):
        idx = self._risolvi_idx(ref)
        if idx < 0 or idx >= len(self._store):
            return
        it = self._store.get_iter_from_string(str(idx))
        if it is None:
            return
        self._store.set_value(it, 5, "✓ OK" if ok else f"✖ {msg}")
        self._store.set_value(it, 6, 100 if ok else 0)


    def _on_pausa_riprendi(self, btn):
        self._in_pausa = not self._in_pausa
        self._btn_pausa.set_label(t("winscp.btn_resume") if self._in_pausa else t("winscp.btn_pause"))

    def _on_annulla(self, btn):
        """Annulla il job in corso e tutti quelli in attesa."""
        self.annulla_tutti()

    def annulla_tutti(self, aggiorna_ui: bool = True):
        """Marca come annullati i job in corso e in attesa e sblocca la pausa.

        Con aggiorna_ui=False è chiamabile anche da thread non GTK (chiusura
        del widget): tocca solo flag Python, mai lo store Gtk.
        """
        stato_in_corso  = t("winscp.status_running")
        stato_in_attesa = t("winscp.status_wait")
        stato_annullato = t("winscp.status_cancelled")
        for i, job in enumerate(self._jobs):
            if job.stato in (stato_in_corso, stato_in_attesa):
                job.annulla = True
                job.stato   = stato_annullato
                if aggiorna_ui:
                    it = self._store.get_iter_from_string(str(i))
                    if it:
                        self._store.set_value(it, 5, f"✖ {stato_annullato}")
        self._in_pausa = False
        if aggiorna_ui:
            self._btn_pausa.set_label(t("winscp.btn_pause"))

    def _on_pulisci(self, btn):
        """Rimuove dalla coda tutti i job non in esecuzione (completati, errore, annullati, in attesa)."""
        self.pulisci()

    def is_in_pausa(self) -> bool:
        return self._in_pausa

    def aggiungi_in_attesa(self, job: TransferJob) -> int:
        """Aggiunge un job come «in attesa» (non ancora avviato). Ritorna idx."""
        self._jobs.append(job)
        icona = "⬆" if job.op == "upload" else "⬇"
        self._store.append([icona, job.op.capitalize(),
                            job.src, job.dst, "—", t("winscp.status_wait_lbl"), 0])
        return len(self._jobs) - 1

    def prendi_jobs_in_attesa(self) -> list:
        """Restituisce la lista di (idx, job) in stato 'In attesa' e la svuota
        impostando lo stato a 'In corso' (così non vengono riletti)."""
        result = []
        for i, job in enumerate(self._jobs):
            if job.stato == t("winscp.status_wait"):
                result.append((i, job))
        return result

    def n_in_attesa(self) -> int:
        return sum(1 for j in self._jobs if j.stato == t("winscp.status_wait"))

    def pulisci(self):
        """Rimuove dalla coda tutti i job non in esecuzione.

        I job in attesa vengono marcati come annullati: altrimenti resterebbero
        nei deque dei worker e verrebbero eseguiti (o peggio, scriverebbero il
        progresso su righe altrui dopo lo spostamento degli indici).
        """
        stato_running = t("winscp.status_running")
        stato_wait = t("winscp.status_wait")
        stato_annullato = t("winscp.status_cancelled")
        to_remove = [i for i, j in enumerate(self._jobs) if j.stato != stato_running]
        for i in reversed(to_remove):
            job = self._jobs[i]
            if job.stato == stato_wait:
                job.annulla = True
                job.stato = stato_annullato
            it = self._store.get_iter_from_string(str(i))
            if it:
                self._store.remove(it)
            self._jobs.pop(i)


# ---------------------------------------------------------------------------
# WinScpWidget — widget principale dual-pane
# ---------------------------------------------------------------------------

class WinScpWidget(Gtk.Box):
    """
    Browser SFTP dual-pane stile WinSCP (GTK3).
    Riceve un profilo sessione SSH e apre la connessione SFTP.
    """

    def __init__(self, profilo: dict):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._profilo = profilo
        self._sftp    = None
        self._sftp_transfer = None  # Connessione SFTP separata per i trasferimenti
        self._ssh     = None
        self._ssh_transfer = None   # Connessione SSH separata per i trasferimenti
        self._worker_thread = None
        # True dopo chiudi_processo(): i thread di trasferimento devono uscire
        # e nessuna callback deve più toccare la UI (widget distrutto).
        self._stopped = False
        # Il canale SFTP non è thread-safe: un solo worker, coda condivisa.
        self._pending_jobs = deque()
        self._jobs_lock = threading.Lock()

        self._init_ui()

        if PARAMIKO_OK:
            threading.Thread(target=self._connetti, daemon=True).start()
        else:
            GLib.idle_add(self._mostra_errore_init, "paramiko non installato.\npip install paramiko")

    def _init_ui(self):
        # --- Toolbar ---
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        tb.set_margin_start(8)
        tb.set_margin_end(8)
        tb.set_margin_top(6)
        tb.set_margin_bottom(6)
        self.pack_start(tb, False, False, 0)

        for label, tip, cb in [
            (t("winscp.btn_upload"),        t("winscp.tooltip_upload"),        self._upload_selezione),
            (t("winscp.btn_download"),      t("winscp.tooltip_download"),      self._download_selezione),
            (t("winscp.tooltip_btn_start"), t("winscp.tooltip_start_all"),     self._avvia_coda),
            (t("sync.btn"),                  t("sync.tooltip"),                      self._on_sincronizza),
            (t("winscp.btn_delete"),        t("winscp.tooltip_delete"),        self._elimina_selezione),
            (t("winscp.btn_refresh"),       t("winscp.tooltip_refresh_both"),  self._aggiorna_tutto),
            (t("winscp.btn_clear"),         t("winscp.tooltip_clear_queue"),   self._pulisci_coda),
        ]:
            btn = Gtk.Button(label=label)
            btn.set_tooltip_text(tip)
            btn.connect("clicked", lambda b, c=cb: c())
            tb.pack_start(btn, False, False, 0)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.pack_start(sep, False, False, 0)

        # --- Pannello caricamento (mostrato finché SFTP non è pronto) ---
        self._loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._loading_box.set_halign(Gtk.Align.CENTER)
        self._loading_box.set_valign(Gtk.Align.CENTER)
        self._loading_lbl = Gtk.Label(label=t("winscp.connecting"))
        self._loading_spinner = Gtk.Spinner()
        self._loading_spinner.start()
        self._loading_box.pack_start(self._loading_spinner, False, False, 0)
        self._loading_box.pack_start(self._loading_lbl, False, False, 0)
        self.pack_start(self._loading_box, True, True, 0)

        # --- Dual-pane (nascosto finché non connesso) ---
        self._dual_pane = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self._local_panel  = LocalPanel()
        self._remote_panel = None  # creato dopo connessione

        self._dual_pane.pack1(self._local_panel, True, True)
        self._dual_pane.set_no_show_all(True)

        self.pack_start(self._dual_pane, True, True, 0)

        sep2 = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.pack_start(sep2, False, False, 0)

        # --- Coda trasferimenti ---
        self._coda = CodaWidget()
        self.pack_start(self._coda, False, False, 0)

    # ------------------------------------------------------------------
    # Connessione SFTP
    # ------------------------------------------------------------------

    def _connetti(self):
        try:
            # Stessa politica host-key della connessione SSH/SFTP da riga di
            # comando: con strict disattivato chiediamo conferma all'utente
            # prima di fidarci di un host
            # sconosciuto (mai AutoAddPolicy: accetterebbe silenziosamente un
            # host non verificato, esponendo a MITM al primo accesso).
            from session_command import make_ssh_client, ssh_connect_kwargs

            def _nuovo_client():
                return make_ssh_client(self._profilo, confirm_host_key=self._conferma_host_key)

            kw = ssh_connect_kwargs(self._profilo, timeout=15)

            # Connessione principale per navigazione
            self._ssh = _nuovo_client()
            self._ssh.connect(**kw)
            self._sftp = self._ssh.open_sftp()

            # Connessione separata per trasferimenti
            self._ssh_transfer = _nuovo_client()
            self._ssh_transfer.connect(**kw)
            self._sftp_transfer = self._ssh_transfer.open_sftp()

            if self._stopped:   # tab chiusa mentre connettevamo
                self.chiudi_processo()
                return
            GLib.idle_add(self._on_connesso)
        except Exception as e:
            # Se una delle due connessioni è già riuscita e l'altra fallisce,
            # senza questo le sessioni SSH/SFTP restano aperte (orfane).
            self.chiudi_processo()
            GLib.idle_add(self._mostra_errore_init, str(e))

    def _on_connesso(self):
        """Chiamato sul thread principale dopo connessione riuscita."""
        if self._stopped:
            return
        self._remote_panel = RemotePanel(self._sftp)
        self._dual_pane.pack2(self._remote_panel, True, True)
        self._dual_pane.set_position(500)

        self._loading_box.hide()
        self._loading_spinner.stop()

        self._dual_pane.set_no_show_all(False)
        self._dual_pane.show_all()

    def _mostra_errore_init(self, msg: str):
        self._loading_spinner.stop()
        self._loading_lbl.set_text(f"✖ Errore connessione:\n{msg}")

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
    # Operazioni toolbar
    # ------------------------------------------------------------------

    def _upload_selezione(self):
        if not self._sftp or not self._remote_panel:
            return
        sel = self._local_panel.selezione()
        if not sel:
            return
        base = self._remote_panel.path
        self._prepara_jobs(lambda: self._espandi_upload(sel, base), self._esegui_jobs)

    def _espandi_upload(self, sel: list, base: str) -> list:
        jobs = []
        for v in sel:
            rpath = base.rstrip("/") + "/" + v["nome"]
            if v["is_dir"]:
                jobs += self._jobs_upload_dir(v["path"], rpath)
            else:
                jobs.append(TransferJob("upload", v["path"], rpath,
                                        size=v["size"], nome=v["nome"]))
        return jobs

    def _prepara_jobs(self, espandi, poi):
        """Esegue espandi() in un thread e passa i job a poi() sul thread GTK.

        Percorrere un albero remoto richiede una richiesta di rete per
        cartella: farlo nel gestore del clic congelava l'interfaccia."""
        def _lavoro():
            try:
                jobs = espandi()
            except Exception as e:
                self._ui_idle(self._remote_panel._mostra_errore, str(e))
                return
            self._ui_idle(poi, jobs)

        threading.Thread(target=_lavoro, daemon=True).start()

    def _metti_in_attesa(self, jobs: list):
        for job in jobs:
            self._coda.aggiungi_in_attesa(job)

    def _download_selezione(self):
        if not self._sftp or not self._remote_panel:
            return
        sel = self._remote_panel.selezione()
        if not sel:
            return
        base = self._local_panel.path
        self._prepara_jobs(lambda: self._espandi_download(sel, base), self._esegui_jobs)

    def _espandi_download(self, sel: list, base: str) -> list:
        jobs = []
        for v in sel:
            safe_name = os.path.basename(v["nome"].rstrip("/\\"))
            if not safe_name or safe_name in (".", ".."):
                continue
            lpath = os.path.abspath(os.path.join(base, safe_name))
            if v["is_dir"]:
                jobs += self._jobs_download_dir(v["path"], lpath)
            else:
                jobs.append(TransferJob("download", v["path"], lpath,
                                        size=v["size"], nome=safe_name))
        return jobs

    def _elimina_selezione(self):
        """Elimina la selezione nel pannello attivo (tenta remoto, poi locale)."""
        if self._remote_panel:
            sel = self._remote_panel.selezione()
            if sel:
                self._remote_panel._elimina(sel)
                return
        sel = self._local_panel.selezione()
        if sel:
            self._local_panel._elimina(sel)

    def _aggiorna_tutto(self):
        self._local_panel.aggiorna()
        if self._remote_panel:
            self._remote_panel.aggiorna()

    def _accoda_download(self, sel: list):
        """Aggiunge i file selezionati dal pannello remoto alla coda senza avviarli."""
        if not self._sftp or not self._remote_panel:
            return
        base = self._local_panel.path
        self._prepara_jobs(lambda: self._espandi_download(sel, base), self._metti_in_attesa)

    def _accoda_upload(self, sel: list):
        """Aggiunge i file selezionati dal pannello locale alla coda senza avviarli."""
        if not self._sftp or not self._remote_panel:
            return
        base = self._remote_panel.path
        self._prepara_jobs(lambda: self._espandi_upload(sel, base), self._metti_in_attesa)

    def _avvia_coda(self):
        """Avvia tutti i job in attesa nella coda (chiamato dal pulsante ▶)."""
        self._avvia_coda_se_idle()

    def _pulisci_coda(self):
        self._coda.pulisci()

    def _ui_idle(self, fn, *args):
        """Esegue fn(*args) sul thread GTK solo se il widget è ancora vivo.

        I worker girano su thread separati e possono completare dopo la
        chiusura del tab: senza questo guard aggiornerebbero store Gtk già
        distrutti (eccezioni nei callback idle).
        """
        if self._stopped:
            return
        GLib.idle_add(self._ui_call, fn, args)

    def _ui_call(self, fn, args):
        if self._stopped:
            return False
        try:
            fn(*args)
        except Exception as e:
            _log.debug("Callback UI trasferimento fallita: %s", e)
        return False

    # ------------------------------------------------------------------
    # Sincronizzazione directory locale ↔ remota
    # ------------------------------------------------------------------

    def _on_sincronizza(self):
        if not self._sftp or not self._remote_panel:
            return
        local_path  = self._local_panel.path
        remote_path = self._remote_panel.path
        if not local_path or not remote_path:
            return
        dlg = _SyncDialog(
            parent=self.get_toplevel(),
            sftp=self._sftp,
            local_path=local_path,
            remote_path=remote_path,
        )
        if dlg.run() == Gtk.ResponseType.OK:
            jobs = dlg.get_jobs()
            self._esegui_jobs(jobs)
        dlg.destroy()

    def _avvia_coda_se_idle(self):
        """Avvia i job in attesa usando lo stesso worker di _esegui_jobs.

        In precedenza qui partiva un worker con uno snapshot dei job: quelli
        accodati da _esegui_jobs mentre era in corso restavano bloccati in
        _pending_jobs e non venivano mai trasferiti.
        """
        if self._stopped:
            return
        if self._worker_thread and self._worker_thread.is_alive():
            return
        stato_attesa = t("winscp.status_wait")
        with self._jobs_lock:
            gia_pendenti = {id(j) for j, _ in self._pending_jobs}
            nuovi = [(i, j) for i, j in enumerate(self._coda._jobs)
                     if j.stato == stato_attesa and id(j) not in gia_pendenti]
            if not nuovi:
                return
            self._pending_jobs.extend((j, i) for i, j in nuovi)
        self._worker_thread = threading.Thread(target=self._run_jobs, daemon=True)
        self._worker_thread.start()

    # ------------------------------------------------------------------
    # Esecuzione job in thread
    # ------------------------------------------------------------------

    def _jobs_upload_dir(self, local_dir: str, remote_dir: str) -> list:
        """Espande una cartella locale in lista di TransferJob ricorsivi."""
        jobs = []
        try:
            self._sftp.mkdir(remote_dir)
        except Exception as e:
            _get_log(__name__).debug("mkdir SFTP fallito '%s': %s", remote_dir, e)
        for entry in os.scandir(local_dir):
            rp = remote_dir.rstrip("/") + "/" + entry.name
            if entry.is_dir(follow_symlinks=False):
                jobs += self._jobs_upload_dir(entry.path, rp)
            elif entry.is_file():   # esclude link rotti, socket e FIFO
                jobs.append(TransferJob("upload", entry.path, rp,
                                        size=entry.stat().st_size, nome=entry.name))
        return jobs

    def _jobs_download_dir(self, remote_dir: str, local_dir: str,
                           visited: set | None = None) -> list:
        """Espande una cartella remota in lista di TransferJob ricorsivi,
        con protezione contro cicli infiniti da symlink e path traversal."""
        if visited is None:
            visited = set()

        jobs = []

        # Risolvi il percorso remoto normalizzato per rilevare loop di symlink
        try:
            canonical_remote = self._sftp.normalize(remote_dir)
        except Exception:
            canonical_remote = remote_dir.rstrip("/") or "/"

        if canonical_remote in visited:
            _get_log(__name__).warning("Ciclo symlink SFTP rilevato su '%s', download interrotto per questo ramo.", remote_dir)
            return jobs
        visited.add(canonical_remote)

        real_local_dir = os.path.abspath(local_dir)
        try:
            os.makedirs(real_local_dir, exist_ok=True)
            local_stat = os.stat(real_local_dir)
            loc_key = (local_stat.st_ino, local_stat.st_dev)
            if loc_key in visited:
                _get_log(__name__).warning("Ciclo cartella locale rilevato su '%s', salto.", real_local_dir)
                return jobs
            visited.add(loc_key)
        except Exception as e:
            _get_log(__name__).debug("makedirs/stat fallito '%s': %s", real_local_dir, e)

        try:
            entries = self._sftp.listdir_attr(remote_dir)
        except Exception as e:
            _get_log(__name__).warning("listdir_attr fallito su '%s': %s", remote_dir, e)
            return jobs

        for attr in entries:
            fname = attr.filename
            # Protezione path traversal e directory correnti/genitore
            if not fname or fname in (".", ".."):
                continue

            # Sanifica il nome file isolando solo il basename
            safe_name = os.path.basename(fname.rstrip("/\\"))
            if not safe_name or safe_name in (".", ".."):
                continue

            rp = remote_dir.rstrip("/") + "/" + safe_name
            lp = os.path.abspath(os.path.join(real_local_dir, safe_name))

            # Verifica di contenimento: lp deve risiedere rigorosamente dentro real_local_dir
            try:
                if os.path.commonpath([real_local_dir, lp]) != real_local_dir:
                    _get_log(__name__).warning("Tentativo di path traversal rilevato per '%s', elemento saltato.", fname)
                    continue
            except ValueError:
                continue

            is_dir = stat.S_ISDIR(attr.st_mode)
            size = attr.st_size
            # Se è un symlink, controlla se punta a una directory
            if stat.S_ISLNK(attr.st_mode):
                try:
                    target_stat = self._sftp.stat(rp)
                except (IOError, OSError):
                    # Symlink rotto o non accessibile: salta
                    continue
                if stat.S_ISDIR(target_stat.st_mode):
                    is_dir = True
                else:
                    # Per un symlink a file attr.st_size è la dimensione del
                    # link, non del target: usare quella reale per la barra.
                    size = target_stat.st_size

            if is_dir:
                jobs += self._jobs_download_dir(rp, lp, visited)
            else:
                jobs.append(TransferJob("download", rp, lp,
                                        size=size, nome=safe_name))
        return jobs

    def _esegui_jobs(self, jobs: list):
        """Accoda i job e avvia un solo worker. Se un trasferimento è già in
        corso i nuovi job vengono drenati dallo stesso worker: il canale SFTP
        di paramiko non è thread-safe e due worker paralleli lo corrompono."""
        if not jobs or self._stopped:
            return
        with self._jobs_lock:
            for job in jobs:
                idx = self._coda.aggiungi_job(job)
                self._pending_jobs.append((job, idx))

        if self._worker_thread and self._worker_thread.is_alive():
            return  # il worker attivo drenerà anche questi
        self._worker_thread = threading.Thread(target=self._run_jobs, daemon=True)
        self._worker_thread.start()

    def _run_jobs(self):
        _annullato = t("winscp.status_cancelled")
        while not self._stopped:
            with self._jobs_lock:
                if not self._pending_jobs:
                    break
                job, _idx = self._pending_jobs.popleft()
            while self._coda.is_in_pausa() and not self._stopped:
                time.sleep(0.3)
            if self._stopped:
                break
            if job.annulla or job.stato == _annullato:
                continue
            job.stato = t("winscp.status_running")
            job.t_inizio = time.time()
            try:
                self._trasferisci_chunk(job, job)
                if job.annulla or self._stopped:
                    job.stato = _annullato
                    self._ui_idle(self._coda.segna_completato, job, False, _annullato)
                else:
                    job.stato = t("winscp.status_done")
                    self._ui_idle(self._coda.segna_completato, job, True, "")
            except Exception as e:
                # Un errore causato dalla chiusura volontaria (socket chiuso da
                # chiudi_processo, pausa interrotta) NON è un errore del file:
                # resta "Annullato" invece di diventare "Errore: socket closed".
                if job.annulla or self._stopped:
                    job.stato = _annullato
                    self._ui_idle(self._coda.segna_completato, job, False, _annullato)
                else:
                    job.stato = t("winscp.status_err")
                    job.errore = str(e)
                    self._ui_idle(self._coda.segna_completato, job, False, str(e))

        self._ui_idle(self._aggiorna_tutto)

    # ------------------------------------------------------------------
    # Trasferimento a chunk (permette pausa/annulla)
    # ------------------------------------------------------------------

    def _trasferisci_chunk(self, job: TransferJob, ref):
        """
        Trasferisce un file a chunk di CHUNK_SIZE byte.
        Controlla job.annulla e _coda.is_in_pausa() ad ogni chunk,
        permettendo interruzione e pausa reali durante il trasferimento.
        Usa la connessione SFTP separata per i trasferimenti.
        """
        if job.op == "download":
            remote_f = self._sftp_transfer.open(job.src, "rb")
            try:
                if hasattr(remote_f, "prefetch"):
                    try:
                        remote_f.prefetch(job.size) if job.size else remote_f.prefetch()
                    except Exception as e:
                        _log.debug("SFTP prefetch non riuscito: %s", e)
                with _file_download(job.dst) as local_f:
                    tx = 0
                    last_dl_update = 0.0
                    while True:
                        while self._coda.is_in_pausa() and not self._stopped:
                            time.sleep(0.3)
                        if job.annulla or self._stopped:
                            raise _Annullato
                        chunk = remote_f.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        local_f.write(chunk)
                        tx += len(chunk)
                        job.trasferito = tx
                        dt = time.time() - job.t_inizio
                        job.velocita = int(tx / dt) if dt > 0 else 0
                        now = time.monotonic()
                        if now - last_dl_update >= 0.1:
                            self._ui_idle(self._coda.aggiorna_progress, ref, tx, job.size or tx)
                            last_dl_update = now
            finally:
                remote_f.close()
            if job.mtime is not None:
                os.utime(job.dst, (job.mtime, job.mtime))
        else:  # upload
            job.size = os.path.getsize(job.src)
            try:
                self._sftp_transfer.stat(job.dst)
                esisteva = True
            except OSError:
                esisteva = False
            try:
                self._carica_chunk(job, ref)
            except Exception:
                # Un file nuovo rimasto a metà sembrerebbe un caricamento
                # riuscito. Uno preesistente non si cancella mai.
                if not esisteva:
                    with contextlib.suppress(Exception):
                        self._sftp_transfer.remove(job.dst)
                raise
            if job.mtime is not None:
                self._sftp_transfer.utime(job.dst, (job.mtime, job.mtime))

    def _carica_chunk(self, job: TransferJob, ref):
        with open(job.src, "rb") as local_f:
            remote_f = self._sftp_transfer.open(job.dst, "wb")
            try:
                if hasattr(remote_f, "set_pipelined"):
                    try:
                        remote_f.set_pipelined(True)
                    except Exception as e:
                        _log.debug("SFTP set_pipelined non riuscito: %s", e)
                tx = 0
                last_update = 0.0
                while True:
                    while self._coda.is_in_pausa() and not self._stopped:
                        time.sleep(0.3)
                    if job.annulla or self._stopped:
                        raise _Annullato
                    chunk = local_f.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    remote_f.write(chunk)
                    tx += len(chunk)
                    job.trasferito = tx
                    dt = time.time() - job.t_inizio
                    job.velocita = int(tx / dt) if dt > 0 else 0
                    now = time.monotonic()
                    if now - last_update >= 0.1:
                        self._ui_idle(self._coda.aggiorna_progress, ref, tx, job.size or tx)
                        last_update = now
            finally:
                remote_f.close()

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def chiudi_processo(self):
        # 1. Ferma i worker PRIMA di chiudere i socket: un errore di socket
        #    chiuso non deve diventare "Errore" su un trasferimento che
        #    l'utente ha annullato chiudendo la scheda.
        self._stopped = True
        with self._jobs_lock:
            pendenti = [job for job, _ in self._pending_jobs]
            self._pending_jobs.clear()
        for job in pendenti:
            job.annulla = True
        if getattr(self, "_coda", None) is not None:
            # aggiorna_ui=False: potremmo essere su un thread non GTK
            self._coda.annulla_tutti(aggiorna_ui=False)

        # 2. Chiudi i socket SFTP/SSH
        if self._sftp:
            try: self._sftp.close()
            except Exception as e: _get_log(__name__).debug("SFTP close: %s", e)
            self._sftp = None
        if self._ssh:
            try: self._ssh.close()
            except Exception as e: _get_log(__name__).debug("SSH close: %s", e)
            self._ssh = None
        if self._sftp_transfer:
            try: self._sftp_transfer.close()
            except Exception as e: _get_log(__name__).debug("SFTP transfer close: %s", e)
            self._sftp_transfer = None
        if self._ssh_transfer:
            try: self._ssh_transfer.close()
            except Exception as e: _get_log(__name__).debug("SSH transfer close: %s", e)
            self._ssh_transfer = None


# ---------------------------------------------------------------------------
# FTP — importazioni (stdlib)
# ---------------------------------------------------------------------------

import ftplib


# ---------------------------------------------------------------------------
# FtpTransferWorker — thread trasferimenti FTP
# ---------------------------------------------------------------------------

class FtpTransferWorker(threading.Thread):
    """
    Worker thread per trasferimenti FTP.
    Usa GLib.idle_add per tutti gli update UI — nessun segnale GObject.
    """

    def __init__(self, ftp_factory, callback_progress, callback_done, callback_tutti_finiti,
                 in_pausa=lambda: False):
        super().__init__(daemon=True)
        self._in_pausa              = in_pausa
        self._ftp_factory           = ftp_factory
        self._cb_progress           = callback_progress
        self._cb_done               = callback_done
        self._cb_tutti_finiti       = callback_tutti_finiti
        self._jobs: list[tuple]     = []   # lista di (idx, TransferJob)
        self._stop                  = False

    def aggiungi(self, idx: int, job: TransferJob):
        self._jobs.append((idx, job))

    def stop(self):
        self._stop = True

    def run(self):
        try:
            ftp = self._ftp_factory()
        except Exception as e:
            for _idx, job in self._jobs:
                job.stato, job.errore = t("winscp.status_err"), str(e)
                GLib.idle_add(self._cb_done, job, False, str(e))
            GLib.idle_add(self._cb_tutti_finiti)
            return

        _annullato = t("winscp.status_cancelled")
        for _idx, job in self._jobs:
            if self._stop or job.annulla:
                GLib.idle_add(self._cb_done, job, False, _annullato)
                continue

            job.stato    = t("winscp.status_running")
            job.t_inizio = time.time()
            ok  = True
            msg = ""
            try:
                if job.op == "download":
                    self._scarica(ftp, job)
                else:
                    self._carica(ftp, job)

                if job.annulla or self._stop:
                    ok, msg = False, _annullato
                    job.stato = _annullato
                else:
                    job.stato = t("winscp.status_done")
            except Exception as e:
                if self._stop or job.annulla:
                    # Socket abortito da stop()/chiudi_processo(): il file è
                    # annullato, non "in errore".
                    ok, msg   = False, _annullato
                    job.stato = _annullato
                else:
                    ok, msg   = False, str(e)
                    job.stato = t("winscp.status_err")
                    job.errore = msg

            GLib.idle_add(self._cb_done, job, ok, msg)

        try:
            ftp.quit()
        except Exception as e:
            _get_log(__name__).debug("FTP quit fallito: %s", e)

        GLib.idle_add(self._cb_tutti_finiti)

    # ------------------------------------------------------------------
    # Trasferimento chunk-based
    # ------------------------------------------------------------------

    def _scarica(self, ftp: ftplib.FTP, job: TransferJob):
        """Download: RETR → file locale, a blocchi di CHUNK_SIZE."""
        os.makedirs(os.path.dirname(job.dst) or ".", exist_ok=True)
        tx = [0]
        ultimo = [0.0]

        def _cb(chunk):
            self._attendi_ripresa(job)
            if self._stop or job.annulla:
                # Sollevare dall'interno di retrbinary salta voidresp(): il
                # reply "226 Transfer complete" resterebbe sul socket di
                # controllo e disallineerebbe tutti i job successivi. abort()
                # lo consuma e ripristina la sincronizzazione del protocollo.
                with contextlib.suppress(Exception):
                    ftp.abort()
                raise ftplib.error_reply("annullato")
            local_f.write(chunk)
            tx[0] += len(chunk)
            job.trasferito = tx[0]
            dt = time.time() - job.t_inizio
            job.velocita = int(tx[0] / dt) if dt > 0 else 0
            if time.monotonic() - ultimo[0] >= 0.1:
                ultimo[0] = time.monotonic()
                GLib.idle_add(self._cb_progress, job, tx[0], job.size or tx[0])

        with _file_download(job.dst) as local_f:
            ftp.retrbinary(f"RETR {job.src}", _cb, blocksize=CHUNK_SIZE)

    def _attendi_ripresa(self, job: TransferJob):
        while self._in_pausa() and not (self._stop or job.annulla):
            time.sleep(0.3)

    def _carica(self, ftp: ftplib.FTP, job: TransferJob):
        """Upload: STOR → server FTP, a blocchi di CHUNK_SIZE."""
        size = job.size = os.path.getsize(job.src)
        tx = [0]
        ultimo = [0.0]
        try:
            ftp.voidcmd("TYPE I")   # in ASCII molti server rispondono 550 a SIZE
            esisteva = ftp.size(job.dst) is not None
        except ftplib.Error as e:
            # 550 = il file non c'è. Ogni altra risposta (es. SIZE non
            # supportato) lascia il dubbio, e nel dubbio non si cancella nulla.
            esisteva = not str(e).startswith("550")

        class _ChunkReader:
            """File-like wrapper che conta i byte e aggiorna il progresso."""
            def __init__(inner_self, fp):
                inner_self._fp = fp

            def read(inner_self, n=-1):
                self._attendi_ripresa(job)
                if self._stop or job.annulla:
                    return b""
                chunk = inner_self._fp.read(n if n > 0 else CHUNK_SIZE)
                if chunk:
                    tx[0] += len(chunk)
                    job.trasferito = tx[0]
                    dt = time.time() - job.t_inizio
                    job.velocita = int(tx[0] / dt) if dt > 0 else 0
                    if time.monotonic() - ultimo[0] >= 0.1:
                        ultimo[0] = time.monotonic()
                        GLib.idle_add(self._cb_progress, job, tx[0], size)
                return chunk

        with open(job.src, "rb") as fp:
            ftp.storbinary(f"STOR {job.dst}", _ChunkReader(fp), blocksize=CHUNK_SIZE)
        if (self._stop or job.annulla) and tx[0] < size and not esisteva:
            with contextlib.suppress(Exception):
                ftp.delete(job.dst)


# ---------------------------------------------------------------------------
# FtpRemotePanel — pannello remoto FTP (eredita da FilePanel)
# ---------------------------------------------------------------------------

class FtpRemotePanel(FilePanel):
    """Pannello remoto FTP con navigazione MLSD/LIST/NLST e menu contestuale."""

    def __init__(self, ftp: ftplib.FTP):
        super().__init__("🌐  Remoto FTP")
        self._ftp = ftp
        # ftplib non è thread-safe: due comandi sovrapposti sul canale di
        # controllo scambiano le risposte.
        self.ftp_lock = threading.RLock()
        try:
            home = ftp.pwd()
        except Exception:
            home = "/"
        self.path = home
        self.naviga(home)

    # ------------------------------------------------------------------
    # Navigazione
    # ------------------------------------------------------------------

    def naviga(self, path: str):
        self._naviga_async(path)

    def _vai_home(self):
        try:
            with self.ftp_lock:
                home = self._ftp.pwd()
        except Exception:
            home = "/"
        self.naviga(home)

    def _elenca(self, path: str) -> list:
        with self.ftp_lock:
            return self._lista_directory(path)

    def _lista_directory(self, path: str) -> list:
        """Prova MLSD → LIST raw → NLST. Ritorna lista voci."""
        from pcm_logging import get_logger
        _log = get_logger(__name__)
        any_ok = False
        parent = str(Path(path).parent) if path != "/" else "/"
        voci = [{"nome": "..", "is_dir": True, "path": parent,
                  "size": 0, "mtime": "", "attr": ""}]

        # --- Tentativo 1: MLSD (RFC 3659) ---
        try:
            entries = list(self._ftp.mlsd(path, facts=["type", "size", "modify", "perm"]))
            dirs, files = [], []
            for nome, facts in entries:
                if nome in (".", ".."):
                    continue
                is_dir = facts.get("type", "file").lower() in ("dir", "cdir", "pdir")
                size   = int(facts.get("size", 0) or 0)
                mtime  = ""
                raw_m  = facts.get("modify", "")
                if len(raw_m) >= 12:
                    try:
                        mtime = datetime.strptime(raw_m[:14], "%Y%m%d%H%M%S").strftime("%d.%m.%Y %H:%M:%S")
                    except ValueError:
                        pass
                entry = {
                    "nome":   nome,
                    "is_dir": is_dir,
                    "path":   path.rstrip("/") + "/" + nome,
                    "size":   0 if is_dir else size,
                    "mtime":  mtime,
                    "attr":   facts.get("perm", ""),
                }
                (dirs if is_dir else files).append(entry)
            dirs.sort(key=lambda v: v["nome"].lower())
            files.sort(key=lambda v: v["nome"].lower())
            any_ok = True
            return voci + dirs + files
        except ftplib.error_perm:
            _log.debug("MLSD non supportato da questo server FTP")
        except Exception:
            _log.debug("Errore MLSD", exc_info=True)

        # --- Tentativo 2: LIST raw ---
        try:
            righe = []
            self._ftp.retrlines(f"LIST {path}", righe.append)
            dirs, files = [], []
            for riga in righe:
                v = self._parse_list_line(riga, path)
                if v:
                    (dirs if v["is_dir"] else files).append(v)
            dirs.sort(key=lambda v: v["nome"].lower())
            files.sort(key=lambda v: v["nome"].lower())
            any_ok = True
            return voci + dirs + files
        except Exception:
            _log.debug("LIST fallito", exc_info=True)

        # --- Tentativo 3: NLST (solo nomi) ---
        try:
            nomi = []
            self._ftp.retrlines(f"NLST {path}", nomi.append)
            entries = []
            for nome in nomi:
                nome = nome.strip().split("/")[-1]
                if nome in (".", ".."):
                    continue
                entries.append({
                    "nome":   nome,
                    "is_dir": False,
                    "path":   path.rstrip("/") + "/" + nome,
                    "size":   0,
                    "mtime":  "",
                    "attr":   "",
                })
            any_ok = True
            return voci + entries
        except Exception:
            _log.debug("NLST fallito", exc_info=True)

        if not any_ok:
            _log.warning("Tutti i tentativi di listing falliti per '%s'", path)
        raise OSError(f"Impossibile elencare la directory remota: {path}")

    @staticmethod
    def _parse_list_line(riga: str, base_path: str) -> dict | None:
        """
        Parsing robusto di una riga LIST Unix-style.
        Formato: perms link user group size month day time/year name
        Esempio: drwxr-xr-x 2 user group 4096 Jan  1 12:00 dirname
        """
        # Solo se il server manda UTF-8 e la connessione lo ha letto come
        # latin-1. Un nome già decodificato bene va lasciato intatto.
        with contextlib.suppress(UnicodeError):
            riga = riga.encode("latin-1").decode("utf-8")

        if re.match(r"total \d+\s*$", riga):   # intestazione di ls -l
            return None

        # Formato MS-DOS (IIS): 01-23-26  10:15AM  <DIR>|size  nome
        dos = re.match(r"(\d\d-\d\d-\d{2,4}\s+\d\d:\d\d(?:[AP]M)?)\s+(<DIR>|\d+)\s+(.+)$", riga)
        if dos:
            nome = dos.group(3).strip()
            is_dir = dos.group(2) == "<DIR>"
            if nome in (".", "..") or "/" in nome:
                return None
            return {"nome": nome, "is_dir": is_dir,
                    "path": base_path.rstrip("/") + "/" + nome,
                    "size": 0 if is_dir else int(dos.group(2)),
                    "mtime": dos.group(1), "attr": ""}

        parts = riga.split(None, 8)
        if len(parts) < 9:
            # Tentativo di parsing semplificato (solo nome)
            nome = riga.strip().split("/")[-1]
            if nome and nome not in (".", ".."):
                return {"nome": nome, "is_dir": False,
                        "path": base_path.rstrip("/") + "/" + nome,
                        "size": 0, "mtime": "", "attr": ""}
            return None

        perms  = parts[0]
        size   = int(parts[4]) if parts[4].isdigit() else 0
        nome   = parts[8].strip()

        # Gestisci symlink (nome -> target)
        if " -> " in nome:
            nome = nome.split(" -> ")[0].strip()
        # "/" in un nome può arrivare solo da un server malevolo o rotto e
        # porterebbe i download fuori dalla cartella scelta.
        if nome in (".", "..") or not nome or "/" in nome:
            return None

        is_dir = perms.startswith("d")
        mtime  = " ".join(parts[5:8])

        return {
            "nome":   nome,
            "is_dir": is_dir,
            "path":   base_path.rstrip("/") + "/" + nome,
            "size":   0 if is_dir else size,
            "mtime":  mtime,
            "attr":   perms,
        }

    # ------------------------------------------------------------------
    # Menu contestuale
    # ------------------------------------------------------------------

    def _menu_contestuale(self, event):
        sel = self.selezione()
        menu = Gtk.Menu()

        def _mi(label, cb):
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda _: cb())
            menu.append(mi)

        if sel:
            ws = self._trova_winscp()
            _mi(t("winscp.ctx_dl_local").format(n=len(sel)),
                lambda: ws._download_selezione() if ws else None)
            _mi(t("winscp.queue_add").format(n=len(sel)),
                lambda: ws._accoda_download(sel) if ws else None)
        menu.append(Gtk.SeparatorMenuItem())
        _mi(t("winscp.new_folder"), self._nuova_cartella)
        if sel:
            _mi(t("winscp.rename"), lambda: self._rinomina(sel[0]))
            _mi(t("winscp.ctx_delete"), lambda: self._elimina(sel))
        menu.append(Gtk.SeparatorMenuItem())
        _mi(t("winscp.ctx_refresh"), self.aggiorna)

        menu.show_all()
        menu.popup_at_pointer(event)

    # ------------------------------------------------------------------
    # Operazioni FTP
    # ------------------------------------------------------------------

    def _nuova_cartella(self):
        nome = self._chiedi_nome(t("winscp.new_folder_remote"))
        if nome:
            try:
                with self.ftp_lock:
                    self._ftp.mkd(self.path.rstrip("/") + "/" + nome)
                self.aggiorna()
            except Exception as e:
                self._errore_ui(str(e))

    def _rinomina(self, v: dict):
        nuovo = self._chiedi_nome(t("winscp.rename"), default=v["nome"])
        if nuovo and nuovo != v["nome"]:
            try:
                with self.ftp_lock:
                    self._ftp.rename(v["path"], self.path.rstrip("/") + "/" + nuovo)
                self.aggiorna()
            except Exception as e:
                self._errore_ui(str(e))

    def _elimina(self, sel: list):
        nomi = ", ".join(v["nome"] for v in sel)
        if self._conferma(f"Eliminare dal remoto: {nomi}?"):
            def _uno(v):
                with self.ftp_lock:
                    if v["is_dir"]:
                        self._rmdir_ricorsivo(v["path"])
                    else:
                        self._ftp.delete(v["path"])
            self._elimina_async(sel, _uno)

    def _rmdir_ricorsivo(self, path: str):
        """Elimina ricorsivamente una directory via LIST. Gli errori si propagano."""
        righe = []
        self._ftp.retrlines(f"LIST {path}", righe.append)
        for riga in righe:
            v = self._parse_list_line(riga, path)
            if not v:
                continue
            if v["is_dir"]:
                self._rmdir_ricorsivo(v["path"])
            else:
                self._ftp.delete(v["path"])
        self._ftp.rmd(path)


# ---------------------------------------------------------------------------
# FtpWinScpWidget — widget principale dual-pane FTP
# ---------------------------------------------------------------------------

class FtpWinScpWidget(Gtk.Box):
    """
    Browser FTP dual-pane stile WinSCP (GTK3).
    Usa ftplib della stdlib. Connessione plain FTP o FTPS (ftp_tls=True).
    """

    def __init__(self, profilo: dict):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._profilo      = profilo
        self._ftp          = None       # connessione navigazione
        self._worker       = None       # FtpTransferWorker attivo
        self._riavvia_coda = False      # job richiesti mentre il worker girava
        self._remote_panel = None
        self._stopped      = False      # True dopo chiudi_processo()

        self._init_ui()
        threading.Thread(target=self._connetti, daemon=True).start()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _init_ui(self):
        # Toolbar
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        tb.set_margin_start(8); tb.set_margin_end(8)
        tb.set_margin_top(6);   tb.set_margin_bottom(6)
        self.pack_start(tb, False, False, 0)

        for label, tip, cb in [
            (t("winscp.btn_upload"),      t("winscp.tooltip_upload"),        self._upload_selezione),
            (t("winscp.btn_download"),    t("winscp.tooltip_download"),      self._download_selezione),
            (t("winscp.tooltip_btn_start"), t("winscp.tooltip_start_all"),  self._avvia_coda),
            (t("winscp.btn_new_folder_r"), t("winscp.tooltip_new_folder"),  self._nuova_cartella_remota),
            (t("winscp.btn_delete"),      t("winscp.tooltip_delete"),        self._elimina_selezione),
            (t("winscp.btn_refresh"),     t("winscp.tooltip_refresh_both"),  self._aggiorna_tutto),
            (t("winscp.btn_clear"),       t("winscp.tooltip_clear_queue"),   self._pulisci_coda),
        ]:
            btn = Gtk.Button(label=label)
            btn.set_tooltip_text(tip)
            btn.connect("clicked", lambda b, c=cb: c())
            tb.pack_start(btn, False, False, 0)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.pack_start(sep, False, False, 0)

        # Spinner caricamento
        self._loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._loading_box.set_halign(Gtk.Align.CENTER)
        self._loading_box.set_valign(Gtk.Align.CENTER)
        self._loading_lbl     = Gtk.Label(label=t("winscp.connecting"))
        self._loading_spinner = Gtk.Spinner()
        self._loading_spinner.start()
        self._loading_box.pack_start(self._loading_spinner, False, False, 0)
        self._loading_box.pack_start(self._loading_lbl,     False, False, 0)
        self.pack_start(self._loading_box, True, True, 0)

        # Dual-pane (nascosto finché non connesso)
        self._dual_pane   = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self._local_panel = LocalPanel()
        self._dual_pane.pack1(self._local_panel, True, True)
        self._dual_pane.set_no_show_all(True)
        self.pack_start(self._dual_pane, True, True, 0)

        sep2 = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.pack_start(sep2, False, False, 0)

        # Coda trasferimenti
        self._coda = CodaWidget()
        self.pack_start(self._coda, False, False, 0)

    # ------------------------------------------------------------------
    # Connessione FTP
    # ------------------------------------------------------------------

    def _ftp_factory(self) -> ftplib.FTP:
        """Crea e restituisce una nuova connessione FTP (per il worker)."""
        host = self._profilo.get("host", "")
        port = int(self._profilo.get("port", 21))
        user = self._profilo.get("user", "anonymous")
        pwd  = self._profilo.get("password", "")
        tls  = is_ftps(self._profilo)
        if tls:
            ftp = ftplib.FTP_TLS()
        else:
            ftp = ftplib.FTP()
        ftp.connect(host, port, timeout=30)
        ftp.login(user, pwd)
        if tls:
            ftp.prot_p()
        ftp.set_pasv(self._profilo.get("ftp_passive", True))
        return ftp

    def _connetti(self):
        try:
            self._ftp = self._ftp_factory()
            if self._stopped:   # tab chiusa mentre connettevamo
                self.chiudi_processo()
                return
            GLib.idle_add(self._on_connesso)
        except Exception as e:
            GLib.idle_add(self._mostra_errore_init, str(e))

    def _on_connesso(self):
        if self._stopped:
            return
        self._remote_panel = FtpRemotePanel(self._ftp)
        self._dual_pane.pack2(self._remote_panel, True, True)
        self._dual_pane.set_position(500)

        self._loading_box.hide()
        self._loading_spinner.stop()

        self._dual_pane.set_no_show_all(False)
        self._dual_pane.show_all()

    def _mostra_errore_init(self, msg: str):
        self._loading_spinner.stop()
        self._loading_lbl.set_text(f"✖ Errore FTP:\n{msg}")

    # ------------------------------------------------------------------
    # Operazioni toolbar
    # ------------------------------------------------------------------

    def _upload_selezione(self):
        if not self._ftp or not self._remote_panel:
            return
        sel = self._local_panel.selezione()
        if not sel:
            return
        base = self._remote_panel.path
        self._prepara_jobs(lambda: self._espandi_upload(sel, base), self._esegui_jobs)

    def _espandi_upload(self, sel: list, base: str) -> list:
        jobs = []
        for v in sel:
            rpath = base.rstrip("/") + "/" + v["nome"]
            if v["is_dir"]:
                jobs += self._jobs_upload_dir_ftp(v["path"], rpath)
            else:
                jobs.append(TransferJob("upload", v["path"], rpath,
                                        size=v["size"], nome=v["nome"]))
        return jobs

    def _prepara_jobs(self, espandi, poi):
        """Come in WinScpWidget: percorre gli alberi fuori dal thread GTK."""
        def _finito(fn, arg):
            if not self._stopped:
                fn(arg)

        def _lavoro():
            try:
                with self._remote_panel.ftp_lock:
                    jobs = espandi()
            except Exception as e:
                GLib.idle_add(_finito, self._remote_panel._mostra_errore, str(e))
                return
            GLib.idle_add(_finito, poi, jobs)

        threading.Thread(target=_lavoro, daemon=True).start()

    def _metti_in_attesa(self, jobs: list):
        for job in jobs:
            self._coda.aggiungi_in_attesa(job)

    def _download_selezione(self):
        if not self._ftp or not self._remote_panel:
            return
        sel = self._remote_panel.selezione()
        if not sel:
            return
        base = self._local_panel.path
        self._prepara_jobs(lambda: self._espandi_download(sel, base), self._esegui_jobs)

    def _espandi_download(self, sel: list, base: str) -> list:
        jobs = []
        for v in sel:
            nome = os.path.basename(v["nome"])
            if nome in ("", ".", ".."):
                continue
            lpath = os.path.join(base, nome)
            if v["is_dir"]:
                jobs += self._jobs_download_dir_ftp(v["path"], lpath)
            else:
                jobs.append(TransferJob("download", v["path"], lpath,
                                        size=v["size"], nome=nome))
        return jobs

    def _accoda_upload(self, sel: list = None):
        """Aggiunge la selezione locale alla coda senza avviare il worker."""
        if not self._ftp or not self._remote_panel:
            return
        if sel is None:
            sel = self._local_panel.selezione()
        base = self._remote_panel.path
        self._prepara_jobs(lambda: self._espandi_upload(sel, base), self._metti_in_attesa)

    def _accoda_download(self, sel: list = None):
        """Aggiunge la selezione remota alla coda senza avviare il worker."""
        if not self._ftp or not self._remote_panel:
            return
        if sel is None:
            sel = self._remote_panel.selezione()
        base = self._local_panel.path
        self._prepara_jobs(lambda: self._espandi_download(sel, base), self._metti_in_attesa)

    def _avvia_coda(self):
        """Avvia il FtpTransferWorker con i job in attesa."""
        if self._stopped:
            return
        if self._worker and self._worker.is_alive():
            self._riavvia_coda = True
            return
        jobs_in_attesa = self._coda.prendi_jobs_in_attesa()
        if not jobs_in_attesa:
            return

        def _cb(fn):
            """Wrappizza una callback UI: dopo la chiusura del widget è no-op."""
            def _guarded(*args):
                if self._stopped:
                    return
                try:
                    fn(*args)
                except Exception as e:
                    _get_log(__name__).debug("Callback UI FTP fallita: %s", e)
            return _guarded

        self._worker = FtpTransferWorker(
            ftp_factory           = self._ftp_factory,
            callback_progress     = _cb(self._coda.aggiorna_progress),
            callback_done         = _cb(self._coda.segna_completato),
            callback_tutti_finiti = _cb(self._worker_finito),
            in_pausa              = self._coda.is_in_pausa,
        )
        for idx, job in jobs_in_attesa:
            self._worker.aggiungi(idx, job)
        self._worker.start()

    def _worker_finito(self):
        self._worker = None
        self._aggiorna_tutto()
        if self._riavvia_coda:
            self._riavvia_coda = False
            self._avvia_coda()

    def _esegui_jobs(self, jobs: list):
        """Aggiunge jobs alla coda e avvia subito il worker."""
        if not jobs or self._stopped:
            return
        for job in jobs:
            self._coda.aggiungi_in_attesa(job)
        self._avvia_coda()

    def _nuova_cartella_remota(self):
        if self._remote_panel:
            self._remote_panel._nuova_cartella()

    def _elimina_selezione(self):
        if self._remote_panel:
            sel = self._remote_panel.selezione()
            if sel:
                self._remote_panel._elimina(sel)
                return
        sel = self._local_panel.selezione()
        if sel:
            self._local_panel._elimina(sel)

    def _aggiorna_tutto(self):
        self._local_panel.aggiorna()
        if self._remote_panel:
            self._remote_panel.aggiorna()

    def _pulisci_coda(self):
        self._coda.pulisci()

    # ------------------------------------------------------------------
    # Espansione ricorsiva cartelle
    # ------------------------------------------------------------------

    def _jobs_upload_dir_ftp(self, local_dir: str, remote_dir: str) -> list:
        """Espande una cartella locale in lista di TransferJob per FTP."""
        jobs = []
        try:
            self._ftp.mkd(remote_dir)
        except Exception:
            pass  # directory già esistente
        for entry in os.scandir(local_dir):
            rp = remote_dir.rstrip("/") + "/" + entry.name
            if entry.is_dir(follow_symlinks=False):
                jobs += self._jobs_upload_dir_ftp(entry.path, rp)
            elif entry.is_file():   # esclude link rotti, socket e FIFO
                jobs.append(TransferJob("upload", entry.path, rp,
                                        size=entry.stat().st_size, nome=entry.name))
        return jobs

    def _jobs_download_dir_ftp(self, remote_dir: str, local_dir: str) -> list:
        """Espande una cartella remota in lista di TransferJob via LIST."""
        jobs = []
        os.makedirs(local_dir, exist_ok=True)
        righe = []
        self._ftp.retrlines(f"LIST {remote_dir}", righe.append)
        for riga in righe:
            v = FtpRemotePanel._parse_list_line(riga, remote_dir)
            if not v:
                continue
            lp = os.path.join(local_dir, v["nome"])
            if v["is_dir"]:
                jobs += self._jobs_download_dir_ftp(v["path"], lp)
            else:
                jobs.append(TransferJob("download", v["path"], lp,
                                        size=v["size"], nome=v["nome"]))
        return jobs

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def chiudi_processo(self):
        self._stopped = True
        if self._worker and self._worker.is_alive():
            self._worker.stop()
        if getattr(self, "_coda", None) is not None:
            self._coda.annulla_tutti(aggiorna_ui=False)
        if self._ftp:
            try:
                self._ftp.quit()
            except Exception as e:
                _get_log(__name__).debug("FTP quit fallito: %s", e)
            self._ftp = None


# ---------------------------------------------------------------------------
# _SyncDialog — dialog sincronizzazione cartella locale ↔ remota
# ---------------------------------------------------------------------------

class _SyncDialog(Gtk.Dialog):
    """
    Confronta una cartella locale con una remota (SFTP) e permette di
    scegliere quali file sincronizzare e in che direzione.

    Criteri di confronto: dimensione + data modifica (mtime).
    """

    # Colonne store
    _C_SEL, _C_NOME, _C_STATO, _C_L_SIZE, _C_R_SIZE, _C_L_MTIME, _C_R_MTIME, _C_DIR = range(8)

    def __init__(self, parent, sftp, local_path: str, remote_path: str):
        super().__init__(
            title="Sincronizza cartella",
            transient_for=parent,
            modal=True,
            destroy_with_parent=True,
        )
        self._sftp        = sftp
        self._local_path  = local_path
        self._remote_path = remote_path
        self._jobs: list[TransferJob] = []

        self.set_default_size(820, 520)
        self.add_buttons("Annulla", Gtk.ResponseType.CANCEL,
                         "Sincronizza selezionati", Gtk.ResponseType.OK)
        self.set_response_sensitive(Gtk.ResponseType.OK, False)

        self._build_ui()
        self.show_all()
        threading.Thread(target=self._confronta, daemon=True).start()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self):
        area = self.get_content_area()
        area.set_spacing(0)

        # Info percorsi
        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        info_box.set_margin_start(12); info_box.set_margin_end(12)
        info_box.set_margin_top(8);    info_box.set_margin_bottom(4)

        lbl_l = Gtk.Label()
        lbl_l.set_markup(f"<b>Locale:</b>  {GLib.markup_escape_text(self._local_path)}")
        lbl_l.set_xalign(0.0)
        lbl_l.set_hexpand(True)
        lbl_r = Gtk.Label()
        lbl_r.set_markup(f"<b>Remoto:</b>  {GLib.markup_escape_text(self._remote_path)}")
        lbl_r.set_xalign(0.0)
        lbl_r.set_hexpand(True)

        info_box.pack_start(lbl_l, True, True, 0)
        info_box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 0)
        info_box.pack_start(lbl_r, True, True, 0)
        area.pack_start(info_box, False, False, 0)

        # Toolbar filtri
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tb.set_margin_start(12); tb.set_margin_end(12)
        tb.set_margin_bottom(4)

        self._chk_local_only  = Gtk.CheckButton(label="Solo locale")
        self._chk_remote_only = Gtk.CheckButton(label="Solo remoto")
        self._chk_differ      = Gtk.CheckButton(label="Modificati")
        self._chk_equal       = Gtk.CheckButton(label="Uguali")
        for chk in (self._chk_local_only, self._chk_remote_only,
                    self._chk_differ, self._chk_equal):
            chk.set_active(True)
            chk.connect("toggled", self._on_filtro_cambiato)
            tb.pack_start(chk, False, False, 0)

        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        tb.pack_start(sep, False, False, 4)

        btn_sel_all  = Gtk.Button(label="Seleziona tutto")
        btn_desel    = Gtk.Button(label="Deseleziona tutto")
        btn_inv      = Gtk.Button(label="Inverti selezione")
        btn_sel_all.connect("clicked", lambda b: self._set_tutti(True))
        btn_desel.connect("clicked",   lambda b: self._set_tutti(False))
        btn_inv.connect("clicked",     lambda b: self._inverti_selezione())
        for b in (btn_sel_all, btn_desel, btn_inv):
            b.set_relief(Gtk.ReliefStyle.NONE)
            tb.pack_start(b, False, False, 0)

        area.pack_start(tb, False, False, 0)

        # TreeView
        # Store: sel(bool), nome, stato, l_size, r_size, l_mtime, r_mtime, dir
        self._store    = Gtk.ListStore(bool, str, str, str, str, str, str, str)
        self._filtered = Gtk.TreeModelFilter(child_model=self._store)
        self._filtered.set_visible_func(self._filtro_visibile)

        tv = Gtk.TreeView(model=self._filtered)
        tv.set_headers_visible(True)
        tv.set_headers_clickable(True)
        tv.get_selection().set_mode(Gtk.SelectionMode.NONE)

        # Colonna checkbox
        cell_toggle = Gtk.CellRendererToggle()
        cell_toggle.connect("toggled", self._on_toggled)
        col_sel = Gtk.TreeViewColumn("", cell_toggle, active=self._C_SEL)
        col_sel.set_min_width(28)
        tv.append_column(col_sel)

        col_defs = [
            ("File",            self._C_NOME,   True,  200),
            ("Stato",           self._C_STATO,  False, 110),
            ("Dim. locale",     self._C_L_SIZE, False,  90),
            ("Dim. remota",     self._C_R_SIZE, False,  90),
            ("Mod. locale",     self._C_L_MTIME,False, 140),
            ("Mod. remota",     self._C_R_MTIME,False, 140),
            ("Direzione",       self._C_DIR,    False,  90),
        ]
        for h, col_id, expand, min_w in col_defs:
            cell = Gtk.CellRendererText()
            col  = Gtk.TreeViewColumn(h, cell, text=col_id)
            col.set_resizable(True)
            col.set_expand(expand)
            col.set_min_width(min_w)
            if col_id == self._C_STATO:
                col.set_cell_data_func(cell, self._colorize_stato)
            tv.append_column(col)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.add(tv)
        area.pack_start(scroll, True, True, 0)
        self._tv = tv

        # Statusbar
        self._spinner = Gtk.Spinner()
        self._spinner.start()

        self._status = Gtk.Label(label="Scansione in corso…")
        self._status.set_xalign(0.0)

        sbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        sbar.set_margin_start(12); sbar.set_margin_end(12)
        sbar.set_margin_top(4);    sbar.set_margin_bottom(4)
        sbar.pack_start(self._spinner, False, False, 0)
        sbar.pack_start(self._status,  True,  True,  0)
        area.pack_start(sbar, False, False, 0)

    # ------------------------------------------------------------------
    # Colorazione stato
    # ------------------------------------------------------------------

    _COLORI = {
        "Solo locale":  "#6ba3ff",
        "Solo remoto":  "#ffa26b",
        "Modificato":   "#ffd93d",
        "Uguale":       "#888888",
    }

    def _colorize_stato(self, col, cell, model, it, _data):
        stato = model.get_value(it, self._C_STATO)
        cell.set_property("foreground", self._COLORI.get(stato, "#cccccc"))

    # ------------------------------------------------------------------
    # Confronto in thread
    # ------------------------------------------------------------------

    def _confronta(self):
        try:
            local_files  = self._scan_locale(self._local_path)
            remote_files = self._scan_remoto(self._remote_path)
            GLib.idle_add(self._popola, local_files, remote_files)
        except Exception as e:
            GLib.idle_add(self._set_status, f"✖ {e}")
            GLib.idle_add(self._spinner.stop)

    def _scan_locale(self, path: str) -> dict:
        """Ritorna {nome: (size, mtime)} per i file (non dir) in path.

        Gli errori si propagano: un elenco vuoto per errore farebbe apparire
        tutto come "solo sull'altro lato", già selezionato per la copia."""
        result = {}
        for entry in os.scandir(path):
            if entry.is_file(follow_symlinks=False):
                st = entry.stat()
                result[entry.name] = (st.st_size, st.st_mtime)
        return result

    def _scan_remoto(self, path: str) -> dict:
        result = {}
        for attr in self._sftp.listdir_attr(path):
            if stat.S_ISREG(attr.st_mode) and "/" not in attr.filename:
                result[attr.filename] = (attr.st_size or 0, attr.st_mtime or 0)
        return result

    # ------------------------------------------------------------------
    # Popolamento store
    # ------------------------------------------------------------------

    def _popola(self, local: dict, remote: dict):
        self._store.clear()
        self._locali, self._remoti = local, remote
        tutti = sorted(set(local) | set(remote))

        for nome in tutti:
            in_local  = nome in local
            in_remote = nome in remote

            if in_local and in_remote:
                l_size, l_mtime = local[nome]
                r_size, r_mtime = remote[nome]
                if l_size == r_size and abs(l_mtime - r_mtime) < 2:
                    stato  = "Uguale"
                    dir_s  = "—"
                    sel    = False
                else:
                    stato = "Modificato"
                    # Direzione suggerita: il più recente va verso il più vecchio
                    dir_s = "→ remoto" if l_mtime >= r_mtime else "← locale"
                    sel   = True
            elif in_local:
                l_size, l_mtime = local[nome]
                r_size, r_mtime = 0, 0
                stato  = "Solo locale"
                dir_s  = "→ remoto"
                sel    = True
            else:
                l_size, l_mtime = 0, 0
                r_size, r_mtime = remote[nome]
                stato  = "Solo remoto"
                dir_s  = "← locale"
                sel    = True

            self._store.append([
                sel,
                nome,
                stato,
                _fmt_size(l_size) if l_size else "—",
                _fmt_size(r_size) if r_size else "—",
                self._fmt_mtime(l_mtime),
                self._fmt_mtime(r_mtime),
                dir_s,
            ])

        self._spinner.stop()
        n_sel = sum(1 for row in self._store if row[self._C_SEL])
        self._set_status(f"{len(tutti)} file confrontati — {n_sel} selezionati per la sincronizzazione")
        self._aggiorna_btn_ok()

    @staticmethod
    def _fmt_mtime(ts: float) -> str:
        if not ts:
            return "—"
        try:
            from datetime import datetime
            return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M:%S")
        except Exception:
            return "—"

    # ------------------------------------------------------------------
    # Filtro visibilità
    # ------------------------------------------------------------------

    def _on_filtro_cambiato(self, _chk):
        self._filtered.refilter()
        self._aggiorna_btn_ok()

    def _filtro_visibile(self, model, it, _data):
        stato = model.get_value(it, self._C_STATO)
        if stato == "Solo locale"  and not self._chk_local_only.get_active():
            return False
        if stato == "Solo remoto"  and not self._chk_remote_only.get_active():
            return False
        if stato == "Modificato"   and not self._chk_differ.get_active():
            return False
        if stato == "Uguale"       and not self._chk_equal.get_active():
            return False
        return True

    # ------------------------------------------------------------------
    # Selezione
    # ------------------------------------------------------------------

    def _on_toggled(self, cell, path_str):
        it = self._filtered.get_iter_from_string(path_str)
        if it:
            child_it = self._filtered.convert_iter_to_child_iter(it)
            val = self._store.get_value(child_it, self._C_SEL)
            self._store.set_value(child_it, self._C_SEL, not val)
        self._aggiorna_btn_ok()

    def _righe_visibili(self):
        """Righe dello store che superano i filtri: le uniche su cui agire,
        perché l'utente non può controllare ciò che non vede."""
        return [row for row in self._store
                if self._filtro_visibile(self._store, row.iter, None)]

    def _set_tutti(self, val: bool):
        for row in self._righe_visibili():
            row[self._C_SEL] = val and row[self._C_STATO] != "Uguale"
        self._aggiorna_btn_ok()

    def _inverti_selezione(self):
        for row in self._righe_visibili():
            row[self._C_SEL] = not row[self._C_SEL] and row[self._C_STATO] != "Uguale"
        self._aggiorna_btn_ok()

    def _aggiorna_btn_ok(self):
        n = sum(1 for row in self._righe_visibili() if row[self._C_SEL])
        self.set_response_sensitive(Gtk.ResponseType.OK, n > 0)
        self._set_status(f"{self._store.iter_n_children(None)} file — {n} selezionati")

    def _set_status(self, msg: str):
        self._status.set_text(msg)

    # ------------------------------------------------------------------
    # Generazione job
    # ------------------------------------------------------------------

    def get_jobs(self) -> list:
        jobs = []
        for row in self._righe_visibili():
            if not row[self._C_SEL]:
                continue
            nome  = row[self._C_NOME]
            dir_s = row[self._C_DIR]
            local_file  = os.path.join(self._local_path, nome)
            remote_file = self._remote_path.rstrip("/") + "/" + nome

            if "→" in dir_s:  # locale → remoto (upload)
                size, mtime = self._locali[nome]
                job = TransferJob("upload", local_file, remote_file, size=size, nome=nome)
            elif "←" in dir_s:  # remoto → locale (download)
                size, mtime = self._remoti[nome]
                job = TransferJob("download", remote_file, local_file, size=size, nome=nome)
            else:
                continue
            # Senza la data originale il file appena copiato risulterebbe
            # "Modificato" al confronto successivo.
            job.mtime = int(mtime)
            jobs.append(job)
        return jobs


# ---------------------------------------------------------------------------
# apri_sessione_winscp / apri_sessione_ftp — factory per PCM.py
# ---------------------------------------------------------------------------

def apri_sessione_winscp(profilo: dict) -> WinScpWidget:
    return WinScpWidget(profilo)


def apri_sessione_ftp(profilo: dict) -> FtpWinScpWidget:
    return FtpWinScpWidget(profilo)
