"""
sftp_editor.py — Editor file remoti SFTP per PCM (GTK3)

Modalità automatica:
  - Se in Settings è configurato un editor GUI (mousepad, gedit, kate, code…):
      scarica in file temp → apre l'editor esterno → al termine del processo
      ricarica il temp e ricarica le modifiche sul server se il file è cambiato.
  - Se l'editor configurato è un editor da terminale (nano, vim…) oppure non è
      configurato: usa il widget interno GtkSource.View / GtkTextView.
"""

import hashlib
import io
import os
import shlex
import subprocess
import tempfile
import threading

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Pango

try:
    gi.require_version("GtkSource", "3.0")
    from gi.repository import GtkSource
    _GTKSOURCE = True
except (ValueError, ImportError):
    _GTKSOURCE = False

from pcm_logging import get_logger as _get_log

# Editor che richiedono un terminale — non apribili come processo GUI standalone
_TERM_EDITORS = {
    "nano", "vi", "vim", "nvim", "neovim", "emacs", "pico",
    "micro", "mcedit", "joe", "jed", "ne", "mg", "ed",
}

# Mappa estensione → id linguaggio GtkSource
_EXT_LANG = {
    ".py": "python",    ".sh": "sh",      ".bash": "sh",    ".zsh": "sh",
    ".js": "js",        ".ts": "typescript", ".json": "json",
    ".yaml": "yaml",    ".yml": "yaml",   ".toml": "toml",
    ".xml": "xml",      ".html": "html",  ".css": "css",
    ".c": "c",          ".h": "c",        ".cpp": "cpp",    ".hpp": "cpp",
    ".rs": "rust",      ".go": "go",      ".rb": "ruby",
    ".sql": "sql",      ".md": "markdown",
    ".conf": "ini",     ".ini": "ini",    ".cfg": "ini",
    ".dockerfile": "dockerfile",
}


def _get_configured_editor() -> str:
    """
    Ritorna il comando editor da Settings, vuoto se non configurato o da terminale.
    Gestisce:
      - editor binari nel PATH ("mousepad", "gedit", "NotePadPQ" …)
      - script Python ("python3 /path/to/main.py")
      - percorsi assoluti a script/eseguibili

    Se il valore salvato è solo un nome (es. "NotePadPQ"), cerca nel PATH con
    shutil.which; se non è trovato nel PATH viene comunque accettato come editor
    GUI (l'utente sa cosa fa) purché non sia un editor da terminale.
    """
    try:
        import shutil as _shutil
        import config_manager
        ed = config_manager.load_settings().get("general", {}).get("default_editor", "").strip()
        if not ed:
            return ""
        parts = ed.split()
        # Caso "python3 /path/script.py"
        if parts[0] in ("python3", "python") and len(parts) >= 2:
            return ed
        binary = os.path.basename(parts[0])
        # Scarta editor da terminale (nano, vim, vi, …)
        if binary in _TERM_EDITORS:
            return ""
        # Accetta se trovato nel PATH oppure se è un percorso assoluto valido
        if _shutil.which(parts[0]) or os.path.isfile(parts[0]):
            return ed
        # Nome non nel PATH (es. "NotePadPQ" non installato come comando) —
        # accettalo comunque come editor GUI: sarà subprocess a dare errore
        # se davvero non esiste, con un messaggio chiaro all'utente.
        if binary:
            return ed
    except Exception as e:
        _get_log(__name__).debug("GUI editor detection failed: %s", e)
    return ""


def _file_hash(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).digest()
    except Exception:
        return b""


# ---------------------------------------------------------------------------
# Helpers view interna
# ---------------------------------------------------------------------------

def _make_view() -> tuple:
    """Ritorna (view, buffer). Usa GtkSource se disponibile."""
    if _GTKSOURCE:
        buf  = GtkSource.Buffer()
        sm   = GtkSource.StyleSchemeManager.get_default()
        for sid in ("oblivion", "dark", "classic"):
            scheme = sm.get_scheme(sid)
            if scheme:
                buf.set_style_scheme(scheme)
                break
        view = GtkSource.View.new_with_buffer(buf)
        view.set_show_line_numbers(True)
        view.set_auto_indent(True)
        view.set_tab_width(4)
        view.set_insert_spaces_instead_of_tabs(True)
        view.set_highlight_current_line(True)
    else:
        buf  = Gtk.TextBuffer()
        view = Gtk.TextView.new_with_buffer(buf)
    view.set_monospace(True)
    view.set_wrap_mode(Gtk.WrapMode.NONE)
    return view, buf


def _set_language(buf, remote_path: str):
    if not _GTKSOURCE:
        return
    _, ext = os.path.splitext(remote_path.lower())
    lang_id = _EXT_LANG.get(ext)
    if lang_id:
        lang = GtkSource.LanguageManager.get_default().get_language(lang_id)
        if lang:
            buf.set_language(lang)


# ---------------------------------------------------------------------------
# Widget principale
# ---------------------------------------------------------------------------

class SftpEditorWidget(Gtk.Box):
    """
    Tab editor file remoto SFTP.
        sftp        — paramiko.SFTPClient già aperto
        remote_path — percorso assoluto sul server
    """

    def __init__(self, sftp, remote_path: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._sftp        = sftp
        self._remote_path = remote_path
        self._chiuso      = False
        self._modified    = False
        self._encoding    = "utf-8"
        self._tmp_path    = None   # solo in modalità editor esterno
        self._hash_remoto = b""    # contenuto del file temporaneo già sul server
        self._stat_visto  = None
        self._caricando   = False
        self._timer_modifiche = 0
        self._ext_editor  = _get_configured_editor()

        self._build_ui()
        self.connect("destroy", lambda w: self._cleanup_tmp())
        threading.Thread(target=self._load, daemon=True).start()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self):
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        tb.set_margin_start(6); tb.set_margin_end(6)
        tb.set_margin_top(4);   tb.set_margin_bottom(4)

        lbl = Gtk.Label(label=self._remote_path)
        lbl.set_xalign(0.0)
        lbl.set_hexpand(True)
        lbl.set_ellipsize(Pango.EllipsizeMode.START)
        lbl.set_selectable(True)
        tb.pack_start(lbl, True, True, 0)

        if self._ext_editor:
            # Modalità editor esterno: bottone "Riapri" + info editor
            editor_name = os.path.basename(self._ext_editor.split()[0])
            lbl_ed = Gtk.Label()
            lbl_ed.set_markup(f"<small>Editor: <b>{editor_name}</b></small>")
            lbl_ed.set_margin_end(6)
            tb.pack_start(lbl_ed, False, False, 0)

            self._btn_reopen = Gtk.Button(label="↗ Riapri")
            self._btn_reopen.set_tooltip_text(f"Riapre il file in {editor_name}")
            self._btn_reopen.connect("clicked", self._on_reopen)
            self._btn_reopen.set_sensitive(False)
            tb.pack_start(self._btn_reopen, False, False, 0)
        else:
            # Modalità built-in: bottone "Salva"
            self._btn_save = Gtk.Button(label="💾 Salva")
            self._btn_save.connect("clicked", self._on_save)
            self._btn_save.set_sensitive(False)
            tb.pack_start(self._btn_save, False, False, 0)

        self.pack_start(tb, False, False, 0)
        self.pack_start(
            Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0
        )

        if self._ext_editor:
            # Area informativa (non editabile)
            self._info_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            self._info_area.set_valign(Gtk.Align.CENTER)
            self._info_area.set_halign(Gtk.Align.CENTER)
            self._info_area.set_vexpand(True)

            self._info_icon = Gtk.Label()
            self._info_icon.set_markup('<span font="32">📝</span>')
            self._info_lbl = Gtk.Label(label="Scaricamento in corso…")
            self._info_lbl.set_justify(Gtk.Justification.CENTER)

            self._info_area.pack_start(self._info_icon, False, False, 0)
            self._info_area.pack_start(self._info_lbl,  False, False, 0)
            self.pack_start(self._info_area, True, True, 0)
        else:
            self._view, self._buf = _make_view()
            # Modificabile solo a caricamento riuscito: salvare un buffer mai
            # riempito svuoterebbe il file sul server.
            self._view.set_editable(False)
            _set_language(self._buf, self._remote_path)
            self._buf.connect("changed", self._on_changed)

            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            scroll.add(self._view)
            self.pack_start(scroll, True, True, 0)

        self._status = Gtk.Label(label="Caricamento…")
        self._status.set_xalign(0.0)
        self._status.set_margin_start(6)
        self._status.set_margin_top(2); self._status.set_margin_bottom(2)
        self.pack_start(self._status, False, False, 0)

    def _on_changed(self, _buf):
        self._modified = True
        self._btn_save.set_sensitive(True)

    # ------------------------------------------------------------------
    # Download
    # ------------------------------------------------------------------

    def _load(self):
        try:
            if self._ext_editor:
                self._load_to_temp()
            else:
                self._load_to_buf()
        except Exception as e:
            GLib.idle_add(self._set_status, f"✖ Errore caricamento: {e}")

    def _load_to_buf(self):
        buf_io = io.BytesIO()
        self._sftp.getfo(self._remote_path, buf_io)
        raw = buf_io.getvalue()
        if b"\0" in raw:
            raise ValueError("è un file binario, non modificabile come testo")
        # Mai errors="replace": al salvataggio i caratteri sostituiti
        # finirebbero nel file. latin-1 riproduce qualunque byte com'era.
        try:
            content, self._encoding = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            content, self._encoding = raw.decode("latin-1"), "latin-1"
        GLib.idle_add(self._set_content_buf, content)

    def _load_to_temp(self):
        fname = os.path.basename(self._remote_path)
        # Mantieni l'estensione originale così l'editor rileva il tipo
        suffix = os.path.splitext(fname)[1] or ".txt"
        # Directory privata (non /tmp condivisa): il file scaricato può
        # contenere segreti.
        tmp_dir = os.path.join(os.path.expanduser("~"), ".cache", "pcm")
        os.makedirs(tmp_dir, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=suffix, prefix="pcm_sftp_", dir=tmp_dir)
        os.close(fd)
        self._sftp.get(self._remote_path, tmp)
        self._tmp_path = tmp
        self._hash_remoto = _file_hash(tmp)
        GLib.idle_add(self._after_download)

    def _after_download(self):
        editor_name = os.path.basename(self._ext_editor.split()[0])
        self._info_lbl.set_text(
            f"File scaricato — si aprirà in {editor_name}.\n"
            "Al salvataggio nell'editor, le modifiche verranno caricate sul server."
        )
        self._btn_reopen.set_sensitive(True)
        self._set_status(f"✔ Pronto — {self._remote_path}")
        if not self._timer_modifiche:
            self._timer_modifiche = GLib.timeout_add_seconds(1, self._controlla_modifiche)
        self._open_ext_editor()

    # ------------------------------------------------------------------
    # Editor esterno
    # ------------------------------------------------------------------

    def _open_ext_editor(self):
        if not self._tmp_path:
            return
        cmd_parts = shlex.split(self._ext_editor)
        binary = os.path.basename(cmd_parts[0])
        # Aggiungi --wait per editor come VS Code o Sublime che altrimenti ritornano subito
        if binary in ("code", "codium", "subl", "sublime_text") and "--wait" not in cmd_parts and "-w" not in cmd_parts:
            cmd = [cmd_parts[0], "--wait"] + cmd_parts[1:] + [self._tmp_path]
        else:
            cmd = cmd_parts + [self._tmp_path]
        try:
            proc = subprocess.Popen(cmd)
        except OSError:
            GLib.idle_add(self._set_status,
                          f"✖ Editor non trovato: {self._ext_editor}")
            return

        GLib.idle_add(self._set_status,
                      f"✎ {os.path.basename(self._ext_editor.split()[0])} aperto…")

        # Evita processi zombie; le modifiche le rileva _controlla_modifiche().
        threading.Thread(target=proc.wait, daemon=True).start()

    def _controlla_modifiche(self) -> bool:
        """Carica il file ogni volta che l'editor lo salva.

        Aspettare la fine del processo non basta: gedit, kate, mousepad e
        simili, se già aperti, passano il file all'istanza esistente ed escono
        subito, e le modifiche non arriverebbero mai sul server."""
        if self._chiuso:
            self._timer_modifiche = 0
            return False
        if self._caricando or not self._tmp_path:
            return True
        try:
            st = os.stat(self._tmp_path)
        except OSError:        # salvataggio via rename in corso
            return True
        visto = (st.st_mtime_ns, st.st_size, st.st_ino)
        if visto != self._stat_visto:
            self._stat_visto = visto     # ricontrolla quando è stabile
            return True
        nuovo = _file_hash(self._tmp_path)
        if nuovo and nuovo != self._hash_remoto:
            self._caricando = True
            self._set_status("⬆ Caricamento modifiche…")
            threading.Thread(target=self._upload_from_temp, args=(nuovo,), daemon=True).start()
        return True

    def _on_reopen(self, _btn=None):
        if self._tmp_path and os.path.exists(self._tmp_path):
            threading.Thread(target=self._open_ext_editor, daemon=True).start()
        else:
            threading.Thread(target=self._reload_and_open, daemon=True).start()

    def _reload_and_open(self):
        GLib.idle_add(self._set_status, "Riscaricamento…")
        try:
            self._load_to_temp()
        except Exception as e:
            GLib.idle_add(self._set_status, f"✖ {e}")

    def _upload_from_temp(self, hash_locale: bytes):
        try:
            self._sftp.put(self._tmp_path, self._remote_path)
            self._hash_remoto = hash_locale
            GLib.idle_add(self._set_status, f"✔ Salvato: {self._remote_path}")
        except Exception as e:
            # Non riprovare ogni secondo: si ritenta al prossimo salvataggio.
            GLib.idle_add(self._set_status, f"✖ Errore upload: {e}")
            GLib.idle_add(self._attendi_nuovo_salvataggio)
            return
        self._caricando = False

    def _attendi_nuovo_salvataggio(self):
        fallito = self._stat_visto

        def _riarma():
            if self._chiuso:
                return False
            try:
                st = os.stat(self._tmp_path)
            except (OSError, TypeError):
                return True
            if (st.st_mtime_ns, st.st_size, st.st_ino) == fallito:
                return True
            self._caricando = False
            return False

        GLib.timeout_add_seconds(1, _riarma)

    # ------------------------------------------------------------------
    # Modalità built-in: salvataggio
    # ------------------------------------------------------------------

    def _set_content_buf(self, text: str):
        self._buf.handler_block_by_func(self._on_changed)
        self._buf.set_text(text)
        self._buf.handler_unblock_by_func(self._on_changed)
        self._modified = False
        self._view.set_editable(True)
        self._btn_save.set_sensitive(False)
        self._set_status(f"✔ {self._remote_path}")

    def _on_save(self, _btn=None):
        if not self._sftp:
            return
        start, end = self._buf.get_bounds()
        text = self._buf.get_text(start, end, True)
        self._modified = False   # le modifiche fatte da qui in poi contano
        self._btn_save.set_sensitive(False)
        self._set_status("Salvataggio…")
        threading.Thread(target=self._save_remote, args=(text,), daemon=True).start()

    def _save_remote(self, text: str):
        try:
            try:
                raw = text.encode(self._encoding)
            except UnicodeEncodeError:
                raw = text.encode("utf-8")   # aggiunto un carattere non latin-1
                self._encoding = "utf-8"
            self._sftp.putfo(io.BytesIO(raw), self._remote_path)
            GLib.idle_add(self._set_status, f"✔ Salvato: {self._remote_path}")
        except Exception as e:
            GLib.idle_add(self._salvataggio_fallito, str(e))

    def _salvataggio_fallito(self, msg: str):
        self._modified = True
        self._btn_save.set_sensitive(True)
        self._set_status(f"✖ Errore salvataggio: {msg}")

    def ha_modifiche(self) -> bool:
        """True se chiudere la scheda perderebbe testo non ancora sul server."""
        if self._ext_editor:
            return bool(self._tmp_path) and _file_hash(self._tmp_path) not in (
                b"", self._hash_remoto)
        return self._modified

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def _cleanup_tmp(self):
        self._chiuso = True
        if self._tmp_path:
            try:
                os.unlink(self._tmp_path)
            except Exception:
                from pcm_logging import get_logger
                get_logger(__name__).warning("Impossibile cancellare file temporaneo '%s'", self._tmp_path, exc_info=True)
            self._tmp_path = None

    def _set_status(self, msg: str):
        self._status.set_text(msg)

    def grab_focus(self):
        if self._ext_editor:
            self._info_area.grab_focus()
        else:
            self._view.grab_focus()
