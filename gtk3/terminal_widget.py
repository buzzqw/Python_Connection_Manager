"""
terminal_widget.py - Widget terminale VTE per PCM (GTK3)

Sostituisce l'embedding xterm (X11-only) con Vte.Terminal, che:
  - funziona nativamente su Wayland
  - supporta resize automatico
  - permette feed_child() invece di xdotool
  - supporta temi colore, font, scrollback via API diretta
  - è disponibile su FreeBSD (vte3) e Linux

Dipendenze:
  python3-gi, gir1.2-vte-2.91   (Debian/Ubuntu)
  py311-gobject3, vte3           (FreeBSD)
"""

import os
import shlex
import shutil
import signal
import socket
import sys
import threading
import time
import contextlib
from datetime import datetime

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Vte", "2.91")
from gi.repository import Gtk, Gdk, GLib, Vte, GObject

from pcm_logging import get_logger
from translations import t

_log = get_logger(__name__)

# Prompt di shell riconosciuto a fine riga: usato per fermare il watcher
# dell'auto-password una volta completato il login.
_SHELL_PROMPT_RE = r"^[^\n]{0,160}[$#%]\s*$"

# Prompt di autenticazione SSH noti. Il generico "Password:" è incluso perché
# alcuni server non mostrano il formato user@host, ma il watcher è a colpo
# singolo e limitato nel tempo (vedi imposta_auto_password).
_SSH_PASSWORD_RE = (
    r"\S+@\S+'s password:\s*$"
    r"|(?:^|\n)[^\n]{0,80}[Pp]assword[^\n:]{0,40}:\s*$"
    r"|(?:^|\n)[Pp]asswd:\s*$"
    r"|(?:^|\n)[Ss]ecret[^\n:]{0,15}:\s*$"
    r"|(?:^|\n)[Ee]nter .*[Pp]assword[^\n:]{0,20}:\s*$"
    r"|(?:^|\n)[Aa]uthentication [Pp]assword:\s*$"
)

# Prompt per codici monouso TOTP / 2FA / MFA (Google Authenticator, Duo, PAM, ecc.)
# Ancorata a inizio riga: senza ancoraggio un banner che termina con ':' poteva
# far digitare l'OTP al prompt della shell. "Authentication" è escluso perché
# "Authentication password:" è un prompt di password, non un codice OTP.
_OTP_PROMPT_RE = (
    r"^[^\n]*(?:[Vv]erification|[Tt]wo-[Ff]actor|[Oo]ne-[Tt]ime|[Oo][Tt][Pp]|"
    r"[Aa]uthenticator|[Pp]asscode)\s*(?:[Cc]ode|[Pp]asscode)?[^:\n]*:\s*$"
)


def _hex_to_rgba(hex_color: str) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    rgba.parse(hex_color)
    return rgba


class TerminalWidget(Gtk.Box):
    """
    Widget terminale basato su VTE.
    Segnale: 'processo-terminato' emesso quando il processo figlio esce.
    I temi sono definiti in themes.TERMINAL_THEMES — unica fonte di verità.
    """

    __gsignals__ = {
        "processo-terminato": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "attivita": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "campanello": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "titolo-cambiato": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self, bg="#1e1e1e", fg="#cccccc", font="Monospace",
                 font_size=11, log_dir="", paste_on_right_click=False,
                 warn_paste=False, encoding="UTF-8", bell="none",
                 scrollback_lines=10000, infinite_scrollback=False,
                 word_char_exceptions=None, copy_on_select=False,
                 follow_cwd=False, parent=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._bg = bg
        self._fg = fg
        self._font = font
        self._font_size = self._parse_int(font_size, 11)
        self._font_size_base = self._font_size  # per Ctrl+0 (reset zoom)
        self._log_dir = log_dir
        self._paste_on_right_click = paste_on_right_click
        self._warn_paste = warn_paste
        self._copy_on_select = bool(copy_on_select)
        self._follow_cwd = bool(follow_cwd)
        self._follow_timer = None
        self._ultima_dir_seguita = ""
        self._encoding = encoding
        self._bell = bell
        self._scrollback_lines = self._parse_int(scrollback_lines, 10000)
        self._infinite_scrollback = bool(infinite_scrollback)
        self._word_char_exceptions = word_char_exceptions
        self._pid = -1
        self._comando_corrente = ""
        self._keepalive_tick = 0
        self._keepalive_source = None
        self._expect_cleanup = None
        self._t_connessione = None
        self._char_inviati = 0
        self._comandi_inviati: list = []
        self._tipo_sessione = "locale"
        self._exit_code: int | None = None
        self._sola_lettura = False
        self._cwd_uri = ""
        self._titolo_remoto = ""
        self._ultimo_segnale_attivita = 0
        self._search_timer = None
        self._ultima_ricerca = None
        # Monitor latenza (SSH/Mosh): host/porta impostati da da_profilo,
        # eventuale probe preferito (SFTP via paramiko) impostato da PCM.
        self._ssh_host = ""
        self._ssh_port = 22
        self._ssh_protocol = ""
        self._ssh_jump = False
        self._latency_probe = None
        self._latenza_ms = None
        self._latenza_attiva = True
        self._latency_timer = None
        self._latency_in_corso = False

        self._init_ui()

        # Timer keepalive / statistiche ogni 3 secondi. Viene riavviato da
        # avvia() dopo un'eventuale riconnessione automatica.
        self._avvia_keepalive()
        self.connect("destroy", self._on_destroy)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _init_ui(self):
        self._vte = Vte.Terminal()
        self._vte.set_scrollback_lines(
            -1 if self._infinite_scrollback else max(0, self._scrollback_lines))
        self._applica_tema()
        self._applica_font()

        # Link OSC 8 e URL cliccabili (Ctrl+clic, vedi _apri_link_evento)
        with contextlib.suppress(Exception):
            self._vte.set_allow_hyperlink(True)

        # Delimitatori di parola configurabili (Impostazioni → Terminale)
        if self._word_char_exceptions:
            with contextlib.suppress(Exception):
                self._vte.set_word_char_exceptions(self._word_char_exceptions)

        self._highlighter = None
        self._init_highlighter()

        # Encoding (deprecato in VTE 0.54 ma ancora funzionante)
        if self._encoding and self._encoding.upper() != "UTF-8":
            try:
                self._vte.set_encoding(self._encoding)
            except Exception as e:
                _log.debug("Encoding %r non supportato: %s", self._encoding, e)

        # Bell (il segnale serve anche per l'indicatore di attività/notifica)
        self._vte.set_audible_bell(self._bell == "audible")
        self._vte.connect("bell", self._on_bell)

        # Padding sinistro: impedisce che il primo carattere finisca
        # sotto il cursore di resize del Paned
        _css = Gtk.CssProvider()
        _css.load_from_data(b"vte-terminal { padding-left: 8px; }")
        self._vte.get_style_context().add_provider(
            _css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        # Provider unico riutilizzato dal visual bell (evita di crearne uno
        # nuovo a ogni campanello).
        self._bell_css = Gtk.CssProvider()
        self._bell_css.load_from_data(
            b"vte-terminal { background-color: #888888; }")

        # Cursore I-beam (testo) sull'intera area VTE
        self._vte.connect("realize", self._on_vte_realize)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._vte)
        self.pack_start(scroll, True, True, 0)

        # Barra di ricerca (nascosta di default, Ctrl+F per aprirla)
        self._init_search_bar()

        # _stato_testo: testo live letto dalla statusbar di PCM via get_stato()
        self._stato_testo = ""
        self._stato_terminato = False

        # Segnale fine processo e selezione testo
        self._vte.connect("child-exited", self._on_child_exited)
        self._vte.connect("selection-changed", self._on_selection_changed)

        # Attività, titolo remoto e directory corrente (OSC 7)
        self._vte.connect("contents-changed", self._on_contents_changed)
        self._vte.connect("window-title-changed", self._on_window_title_changed)
        self._vte.connect("current-directory-uri-changed",
                          self._on_cwd_changed)
        self._vte.connect("hyperlink-hover-uri-changed",
                          self._on_hyperlink_hover)

        # Clic destro → incolla; Ctrl+Shift+V → incolla esplicito
        self._vte.connect("button-press-event", self._on_button_press)
        self._vte.connect("key-press-event", self._on_key_press)

        # Ctrl+rotella → zoom font
        self._vte.add_events(Gdk.EventMask.SCROLL_MASK)
        self._vte.connect("scroll-event", self._on_scroll)

        # F3/Shift+F3 raggiunge questo gestore anche quando il focus è sui
        # pulsanti della barra di ricerca (es. "Aa"): la ricerca deve
        # proseguire finché la barra è aperta.
        self.connect("key-press-event", self._on_searchbar_key_press)
        # Drag & drop: testo o file locali → percorso quotato nel terminale
        self._init_drag_drop()

    def _init_search_bar(self):
        self._search_bar = Gtk.SearchBar()
        self._search_bar.set_show_close_button(True)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)

        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text(t("term.search.placeholder"))
        self._search_entry.set_width_chars(35)
        self._search_entry.connect("search-changed",
                                   lambda _: self._programma_ricerca())
        self._search_entry.connect("activate", lambda _: self._cerca_avanti())
        self._search_entry.connect("key-press-event", self._on_search_key_press)
        box.pack_start(self._search_entry, True, True, 0)

        self._lbl_count = Gtk.Label(label="")
        self._lbl_count.set_width_chars(9)
        self._lbl_count.get_style_context().add_class("dim-label")
        box.pack_start(self._lbl_count, False, False, 0)

        btn_prev = Gtk.Button.new_from_icon_name("go-up-symbolic", Gtk.IconSize.BUTTON)
        btn_prev.set_tooltip_text(t("term.search.prev_tt"))
        btn_prev.connect("clicked", lambda _: self._cerca_indietro())
        box.pack_start(btn_prev, False, False, 0)

        btn_next = Gtk.Button.new_from_icon_name("go-down-symbolic", Gtk.IconSize.BUTTON)
        btn_next.set_tooltip_text(t("term.search.next_tt"))
        btn_next.connect("clicked", lambda _: self._cerca_avanti())
        box.pack_start(btn_next, False, False, 0)

        self._chk_case = Gtk.CheckButton(label="Aa")
        self._chk_case.set_tooltip_text(t("term.search.case_tt"))
        self._chk_case.connect("toggled", lambda _: self._programma_ricerca())
        box.pack_start(self._chk_case, False, False, 0)

        self._chk_regex = Gtk.CheckButton(label=".*")
        self._chk_regex.set_tooltip_text(t("term.search.regex_tt"))
        self._chk_regex.connect("toggled", lambda _: self._programma_ricerca())
        box.pack_start(self._chk_regex, False, False, 0)

        self._search_bar.add(box)
        self._search_bar.connect_entry(self._search_entry)
        self.pack_start(self._search_bar, False, False, 0)
        self.reorder_child(self._search_bar, 0)

    def _on_vte_realize(self, widget):
        cursor = Gdk.Cursor.new_for_display(widget.get_display(), Gdk.CursorType.XTERM)
        widget.get_window().set_cursor(cursor)

    def _init_drag_drop(self):
        """Accetta file locali o testo trascinati sul terminale."""
        targets = [
            Gtk.TargetEntry.new("text/uri-list", 0, 0),
            Gtk.TargetEntry.new("text/plain;charset=utf-8", 0, 1),
            Gtk.TargetEntry.new("text/plain", 0, 2),
            Gtk.TargetEntry.new("application/x-pcm-remote-path", 0, 3),
        ]
        self._vte.drag_dest_set(
            Gtk.DestDefaults.ALL, targets, Gdk.DragAction.COPY)
        self._vte.connect("drag-data-received", self._on_drag_data_received)

    def _on_drag_data_received(self, _widget, context, _x, _y, data,
                               _info, _time):
        if self._sola_lettura:
            Gtk.drag_finish(context, False, False, _time)
            return
        from urllib.parse import unquote, urlparse
        testo = ""
        upload_avviato = False
        browser = self._browser_sftp()
        if _info == 0:
            percorsi = []
            for uri in data.get_uris():
                parsed = urlparse(uri)
                if parsed.scheme != "file":
                    percorsi.append(uri)
                    continue
                locale = unquote(parsed.path)
                # File locale trascinato sul terminale SSH: se c'è il
                # pannello SFTP/FTP affiancato, caricalo nella cwd remota.
                if (os.path.isfile(locale) and browser is not None
                        and hasattr(browser, "carica_file")):
                    try:
                        if browser.carica_file(locale):
                            upload_avviato = True
                            continue
                    except Exception as e:
                        _log.debug("Upload via drag fallito per %r: %s",
                                   locale, e)
                percorsi.append(_shell_quote(locale))
            testo = " ".join(percorsi)
        elif _info == 3:
            raw = data.get_data()
            if raw:
                testo = _shell_quote(raw.decode("utf-8", errors="replace"))
        else:
            raw = data.get_data()
            if raw:
                testo = raw.decode("utf-8", errors="replace")
        if testo:
            self._vte.paste_text(testo)
        Gtk.drag_finish(context, bool(testo) or upload_avviato, False, _time)

    def _on_contents_changed(self, _terminal):
        """Emette 'attivita' con throttle (max ~3 volte al secondo)."""
        adesso = GLib.get_monotonic_time() // 1000
        if adesso - self._ultimo_segnale_attivita >= 350:
            self._ultimo_segnale_attivita = adesso
            self.emit("attivita")

    def _on_window_title_changed(self, terminal):
        titolo = (terminal.get_window_title() or "").strip()
        self._titolo_remoto = titolo
        self.emit("titolo-cambiato", titolo)

    def _on_cwd_changed(self, terminal):
        self._cwd_uri = terminal.get_current_directory_uri() or ""
        if self._follow_cwd:
            self._programma_segui_cwd()

    # ------------------------------------------------------------------
    # Auto-follow della working directory (OSC 7) → pannello SFTP/FTP
    # ------------------------------------------------------------------

    def _programma_segui_cwd(self):
        """Debounce: la shell può emettere OSC 7 più volte in raffica."""
        if self._follow_timer:
            with contextlib.suppress(Exception):
                GLib.source_remove(self._follow_timer)
        self._follow_timer = GLib.timeout_add(500, self._segui_cwd)

    def _segui_cwd(self):
        self._follow_timer = None
        if not self._cwd_uri.startswith("file:"):
            return False
        percorso = self._percorso_corrente()
        if not percorso or percorso == self._ultima_dir_seguita:
            return False
        browser = self._browser_sftp()
        if browser is None:
            return False
        try:
            if hasattr(browser, "_naviga"):
                browser._naviga(percorso)
            elif getattr(browser, "_remote_panel", None) is not None:
                browser._remote_panel.naviga(percorso)
            else:
                return False
            self._ultima_dir_seguita = percorso
        except Exception as e:
            _log.debug("Auto-follow cwd fallito per %r: %s", percorso, e)
        return False

    def _on_hyperlink_hover(self, _terminal, uri, _bbox=None):
        self._vte.set_tooltip_text(uri or None)

    def _on_selection_changed(self, terminal):
        """Copia la selezione nella PRIMARY (selezione X11), non nella CLIPBOARD.

        Il comportamento standard dei terminali è: selezione → PRIMARY,
        Ctrl+Shift+C / menu → CLIPBOARD. Così selezionare per errore non
        sovrascrive gli appunti espliciti dell'utente.

        Se l'opzione *copy_on_select* è attiva la selezione viene copiata
        anche nella CLIPBOARD, così è subito disponibile con Ctrl+V.
        """
        if terminal.get_has_selection():
            with contextlib.suppress(Exception):
                terminal.copy_primary()
                if self._copy_on_select:
                    terminal.copy_clipboard()

    def imposta_copia_selezione(self, attivo: bool):
        """Abilita/disabilita la copia automatica della selezione in CLIPBOARD."""
        self._copy_on_select = bool(attivo)

    def _avvia_keepalive(self):
        """Attiva il timer di stato se non è già in esecuzione."""
        if self._keepalive_source is None:
            self._keepalive_source = GLib.timeout_add(
                3000, self._controlla_processo)

    def _on_destroy(self, _widget):
        """Ferma timer e watcher quando il tab viene chiuso (evita leak)."""
        if self._keepalive_source:
            with contextlib.suppress(Exception):
                GLib.source_remove(self._keepalive_source)
            self._keepalive_source = None
        if self._expect_cleanup:
            with contextlib.suppress(Exception):
                self._expect_cleanup()
            self._expect_cleanup = None
        if self._search_timer:
            with contextlib.suppress(Exception):
                GLib.source_remove(self._search_timer)
            self._search_timer = None
        if self._follow_timer:
            with contextlib.suppress(Exception):
                GLib.source_remove(self._follow_timer)
            self._follow_timer = None
        self._ferma_latenza()

    # ------------------------------------------------------------------
    # Monitor latenza SSH
    # ------------------------------------------------------------------

    def _avvia_latenza(self):
        if (not self._latenza_attiva or self._latency_timer is not None
                or self._ssh_protocol not in ("ssh", "mosh")
                or not self._ssh_host):
            return
        # Primo campione subito, poi ogni 10 secondi.
        self._latency_tick()
        self._latency_timer = GLib.timeout_add(10000, self._latency_tick)

    def _ferma_latenza(self):
        if self._latency_timer is not None:
            with contextlib.suppress(Exception):
                GLib.source_remove(self._latency_timer)
            self._latency_timer = None
        self._latenza_ms = None

    def _latency_tick(self) -> bool:
        if (not self._latenza_attiva or self._stato_terminato
                or self._latency_in_corso):
            return True
        self._latency_in_corso = True
        threading.Thread(target=self._misura_latenza_worker,
                         daemon=True).start()
        return True

    def _misura_latenza_worker(self):
        """Misura RTT: usa la connessione SSH del pannello SFTP se c'è,
        altrimenti un connect TCP verso la porta SSH."""
        ms = None
        probe = self._latency_probe
        if callable(probe):
            try:
                ms = probe()
            except Exception as e:
                _log.debug("Probe latenza SSH (SFTP) fallito: %s", e)
        if ms is None and not self._ssh_jump:
            try:
                t0 = time.monotonic()
                with socket.create_connection(
                        (self._ssh_host, int(self._ssh_port)), timeout=3):
                    pass
                ms = int((time.monotonic() - t0) * 1000)
            except OSError as e:
                _log.debug("Probe latenza TCP fallito per %s:%s: %s",
                           self._ssh_host, self._ssh_port, e)
        GLib.idle_add(self._aggiorna_latenza, ms)

    def _aggiorna_latenza(self, ms):
        self._latency_in_corso = False
        self._latenza_ms = None if ms is None else max(0, int(ms))
        return False

    def _imposta_latenza(self, attivo: bool):
        self._latenza_attiva = bool(attivo)
        if self._latenza_attiva:
            self._avvia_latenza()
        else:
            self._ferma_latenza()

    def get_stato(self) -> tuple[str, bool]:
        """Restituisce (testo_stato, è_terminato) per la statusbar di PCM."""
        return self._stato_testo, self._stato_terminato



    # ------------------------------------------------------------------
    # Avvio
    # ------------------------------------------------------------------

    def avvia(self, comando: str, env_extra: dict = None):
        """
        Avvia il comando nella VTE.
        Il comando viene passato a /bin/sh -c per supportare pipeline e opzioni.
        env_extra: variabili d'ambiente aggiuntive da iniettare (es. SSH_ASKPASS).
        """
        self._comando_corrente = comando
        cmd_show = getattr(self, "comando_display", comando)
        self._stato_testo = f"▶  {cmd_show}"
        self._stato_terminato = False

        # Logging: redirige output su file tramite script(1) se richiesto.
        # Se script(1) non è disponibile la sessione parte comunque, senza log.
        argv = ["/bin/sh", "-c", comando]
        if self._log_dir:
            try:
                os.makedirs(self._log_dir, mode=0o700, exist_ok=True)
                st = os.stat(self._log_dir)
                if st.st_uid != os.getuid():
                    self._log_dir = None
                elif not shutil.which("script"):
                    _log.warning(
                        "Log output richiesto ma 'script(1)' non trovato: "
                        "la sessione parte senza registrazione")
                else:
                    os.chmod(self._log_dir, 0o700)
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    log_file = os.path.join(self._log_dir, f"pcm_{ts}.log")
                    with open(log_file, "a"):
                        pass
                    os.chmod(log_file, 0o600)
                    if sys.platform.startswith(("freebsd", "openbsd",
                                                "netbsd", "darwin")):
                        # BSD/macOS: script [-q] file [command ...]
                        argv = ["/bin/sh", "-c",
                                f"script -q {_shell_quote(log_file)} "
                                f"/bin/sh -c {_shell_quote(comando)}"]
                    else:
                        # util-linux: script -q -c command file
                        argv = ["/bin/sh", "-c",
                                f"script -q -c {_shell_quote(comando)} "
                                f"{_shell_quote(log_file)}"]
            except OSError as e:
                _log.error("Impossibile preparare il log in %r: %s",
                           self._log_dir, e)
                self._log_dir = None

        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        if env_extra:
            env.update(env_extra)

        try:
            result = self._vte.spawn_sync(
                Vte.PtyFlags.DEFAULT,
                None,          # working dir (None = home)
                argv,
                [f"{k}={v}" for k, v in env.items()],
                GLib.SpawnFlags(0),   # VTE gestisce da sé il figlio
                None, None,    # child setup
                None           # cancellable
            )
            # spawn_sync ritorna una _ResultTuple: estraiamo solo il pid intero
            # In VTE ≥ 0.62 ritorna (pid,), in alcune versioni (bool, pid)
            if isinstance(result, (tuple, list)):
                self._pid = int(result[-1])  # l'ultimo elemento è sempre il pid
            else:
                self._pid = int(result)
        except GLib.Error as e:
            self._stato_testo = f"✖  Errore avvio: {e.message}"
            self._stato_terminato = True
            return

        self._t_connessione = datetime.now()
        self._char_inviati = 0
        # Avvia (o riavvia dopo auto-reconnect) il timer di stato.
        self._avvia_keepalive()
        self._latenza_ms = None
        self._avvia_latenza()

        # Registra startup_cmd se presente nel comando SSH
        coda = "; exec $SHELL -l"
        if comando.rstrip().endswith(coda + "'"):
            with contextlib.suppress(ValueError):
                remoto = shlex.split(comando)[-1]
                self._registra_comando(remoto.removesuffix(coda), sorgente="startup_cmd")

    def avvia_locale(self):
        """Avvia la shell di login dell'utente."""
        shell = os.environ.get("SHELL", "/bin/bash")
        self.avvia(shell)

    # ------------------------------------------------------------------
    # Invio testo al terminale
    # ------------------------------------------------------------------

    def invia_testo(self, testo: str, invio=True, sorgente: str = "macro"):
        """
        Invia testo direttamente al processo VTE tramite feed_child().
        Molto più pulito e affidabile rispetto a xdotool.
        """
        if self._sola_lettura:
            return
        self._char_inviati += len(testo)
        self._registra_comando(testo, sorgente=sorgente)

        payload = testo
        if invio:
            payload += "\n"

        try:
            encoded = payload.encode("utf-8")
            self._vte.feed_child(encoded)
        except Exception as e:
            from pcm_logging import get_logger
            get_logger(__name__).error("Errore feed_child: %s", e)

    def _registra_comando(self, testo: str, sorgente: str = "macro"):
        # Non registrare le password inviate automaticamente (sorgente "auto_password")
        if sorgente == "auto_password":
            return
        self._comandi_inviati.append({
            "ts":       datetime.now().isoformat(timespec="seconds"),
            "cmd":      testo,
            "sorgente": sorgente,
        })
        # Evita crescita illimitata in sessioni di lunga durata.
        if len(self._comandi_inviati) > 1000:
            del self._comandi_inviati[:-1000]

    def imposta_credenziali(self, password: str = "", otp_code: str = "",
                            expect_rules: list | None = None):
        """Configura un unico watcher composito per password, TOTP 2FA e regole expect.

        Unifica tutte le regole in un unico watcher per evitare che chiamate successive
        sovrascrivano i watcher precedenti (Bug P0 2.1 e 8.2).
        """
        rules = []
        # L'OTP va valutato prima della password: alcuni prompt OTP contengono
        # la parola "password" (es. "One-time password:") e la regola password
        # generica li intercetterebbe, inviando la password dell'account nel
        # campo sbagliato. La regola password ha quindi uno skip_pattern.
        if otp_code:
            rules.append({
                "pattern": _OTP_PROMPT_RE,
                "command": otp_code,
                "max_trigger": 1,
                "delay": 0.08,
                "timeout": 60,
                "stop_on_prompt": True,
            })
        if password:
            rules.append({
                "pattern": _SSH_PASSWORD_RE,
                "command": password,
                "max_trigger": 1,
                "delay": 0.08,
                "timeout": 60,
                "stop_on_prompt": True,
                "skip_pattern": _OTP_PROMPT_RE if otp_code else "",
            })
        if expect_rules:
            rules.extend(expect_rules)

        if rules:
            self._setup_expect_watcher(rules)

    def imposta_auto_password(self, password: str):
        """Invia automaticamente la password al prompt di autenticazione.

        Sicurezza: il watcher è a colpo singolo e scade dopo 60 secondi,
        inoltre si ferma quando compare il prompt della shell. In questo modo
        la password SSH non viene più digitata in prompt successivi (sudo,
        ssh verso altri host) nella stessa tab.
        """
        if not password:
            return
        self.imposta_credenziali(password=password)

    def imposta_expect(self, rules: list[dict]):
        if not rules:
            return
        self.imposta_credenziali(expect_rules=rules)

    def _testo_completo(self, max_righe: int | None = None) -> str:
        """Restituisce il testo del buffer (o delle ultime `max_righe`)."""
        try:
            col, row = self._vte.get_cursor_position()
            start = 0 if not max_righe else max(0, row - int(max_righe))
            if hasattr(self._vte, "get_text_range_format"):
                text, _attrs = self._vte.get_text_range_format(
                    Vte.Format.TEXT, start, 0, row, col)
                return text or ""
            return self._vte.get_text(lambda *_: True)[0] or ""
        except Exception as e:
            _log.debug("Lettura buffer fallita: %s", e, exc_info=True)
            return ""

    def _testo_recente(self, righe: int = 20) -> str:
        """Legge solo le ultime `righe` del buffer, non tutto lo scrollback.

        Su scrollback enormi (100000 righe o illimitato) get_text() copiava
        l'intero buffer a ogni contents-changed, causando lag della UI.
        """
        try:
            col, row = self._vte.get_cursor_position()
            start = max(0, row - max(1, int(righe)))
            if hasattr(self._vte, "get_text_range_format"):
                text, _attrs = self._vte.get_text_range_format(
                    Vte.Format.TEXT, start, 0, row, col)
                return text or ""
            # Fallback per VTE molto vecchie prive di get_text_range_format.
            return self._vte.get_text(lambda *_: True)[0] or ""
        except Exception as e:
            _log.debug("Lettura testo recente fallita: %s", e, exc_info=True)
            return ""

    def _setup_expect_watcher(self, rules: list[dict]):
        import re as _re
        import time as _time
        # Se un watcher precedente è ancora attivo, rimuovilo (evita handler
        # "contents-changed" duplicati e l'invio doppio della password).
        if self._expect_cleanup:
            self._expect_cleanup()
        compiled = []
        for r in rules:
            pat = r.get("pattern", "")
            cmd = r.get("command", "")
            try:
                max_t = int(r.get("max_trigger", 1))
                delay = max(0.05, float(r.get("delay", 0.5)))
                pat_re = _re.compile(pat, _re.MULTILINE)
            except (TypeError, ValueError, _re.error) as e:
                # Una regola scritta male non deve impedire la connessione.
                _log.warning("Regola expect ignorata (%r): %s", pat, e)
                continue
            if pat and cmd:
                compiled.append({
                    "re": pat_re,
                    "skip_re": (_re.compile(r["skip_pattern"], _re.MULTILINE)
                                if r.get("skip_pattern") else None),
                    "command": cmd,
                    "max_trigger": max_t,
                    "delay": delay,
                    "sent": 0,
                    "last_prompt": None,
                    "stop_on_prompt": bool(r.get("stop_on_prompt", False)),
                    "timeout": float(r.get("timeout", 0) or 0),
                })

        if not compiled:
            return

        _timer_id = [None]
        _conn_id  = [None]
        _done     = [False]
        _debounce = 80  # ms
        _start    = _time.monotonic()
        _prompt_re = _re.compile(_SHELL_PROMPT_RE)

        def _cleanup():
            _done[0] = True
            if _timer_id[0] is not None:
                with contextlib.suppress(Exception):
                    GLib.source_remove(_timer_id[0])
                _timer_id[0] = None
            if _conn_id[0] is not None:
                with contextlib.suppress(Exception):
                    self._vte.disconnect(_conn_id[0])
                _conn_id[0] = None
            if self._expect_cleanup is _cleanup:
                self._expect_cleanup = None

        self._expect_cleanup = _cleanup

        def _invia_ritardato(cmd, pid):
            # Il processo puo' essere terminato (o ripartito) nel frattempo.
            if self._pid == pid and not self._stato_terminato:
                self._vte.feed_child(cmd.encode("utf-8"))
            return False

        def _do_check():
            _timer_id[0] = None
            if _done[0]:
                return False
            # Limite temporale: un prompt tardivo (sudo, ssh successivo) non
            # deve più ricevere la credenziale della connessione. Riguarda solo
            # le regole con timeout: quelle dell'utente restano attive.
            trascorsi = _time.monotonic() - _start
            for c in compiled:
                if c["timeout"] and trascorsi > c["timeout"]:
                    c["sent"] = c["max_trigger"]
            active = any(c["sent"] < c["max_trigger"] for c in compiled)
            if not active:
                _cleanup()
                return False

            tail = self._testo_recente(righe=20).rstrip()[-600:]
            if not tail:
                return False

            # Login completato: la shell ha stampato il suo prompt.
            # Si controlla solo l'ultima riga, altrimenti un banner che
            # termina con '#' o '%' fermerebbe il watcher troppo presto.
            ultima_riga = tail.rsplit("\n", 1)[-1]
            if any(c["stop_on_prompt"] and c["sent"] < c["max_trigger"]
                   for c in compiled) and _prompt_re.search(ultima_riga):
                _log.debug("Prompt di shell rilevato: credenziali disattivate")
                for c in compiled:
                    if c["stop_on_prompt"]:
                        c["sent"] = c["max_trigger"]

            for c in compiled:
                if c["sent"] >= c["max_trigger"]:
                    continue
                # Prompt già riconosciuto da una regola più specifica (es. OTP
                # prima della password: "One-time password:" non deve ricevere
                # anche la password dell'account).
                if c["skip_re"] is not None and c["skip_re"].search(tail):
                    continue
                match = c["re"].search(tail)
                if not match:
                    continue

                # Il prompt resta nello scrollback anche dopo feed_child().
                # Senza una chiave, ogni output successivo (per esempio il
                # banner SSH) faceva reinviare la password nel nuovo shell.
                prompt_key = tail[:match.end()]
                if prompt_key == c["last_prompt"]:
                    continue
                c["last_prompt"] = prompt_key
                c["sent"] += 1
                cmd = c["command"]
                if not cmd.endswith("\n"):
                    cmd += "\n"
                if c["stop_on_prompt"]:
                    self._vte.feed_child(cmd.encode("utf-8"))
                else:
                    GLib.timeout_add(int(c["delay"] * 1000), _invia_ritardato,
                                     cmd, self._pid)
            if not any(c["sent"] < c["max_trigger"] for c in compiled):
                # Tutte le regole hanno raggiunto max_trigger: chiudi subito
                # il watcher (niente invii su prompt successivi).
                _cleanup()
            return False

        def _on_changed(_vte):
            if _timer_id[0] is not None:
                GLib.source_remove(_timer_id[0])
            _timer_id[0] = GLib.timeout_add(_debounce, _do_check)

        _conn_id[0] = self._vte.connect("contents-changed", _on_changed)
        _do_check()

    # ------------------------------------------------------------------
    # Tema e font
    # ------------------------------------------------------------------

    def _applica_tema(self):
        fg = _hex_to_rgba(self._fg)
        bg = _hex_to_rgba(self._bg)
        self._vte.set_colors(fg, bg, [])

    # ------------------------------------------------------------------
    # Syntax highlighting
    # ------------------------------------------------------------------

    def _init_highlighter(self):
        try:
            from terminal_highlight import Highlighter
            self._highlighter = Highlighter(self._vte)
        except Exception as e:
            _log.debug("Highlighter non disponibile: %s", e, exc_info=True)
            self._highlighter = None

    def toggle_highlight(self, enabled: bool = None):
        if self._highlighter is None:
            return
        if enabled is None:
            enabled = not self._highlighter.is_enabled()
        self._highlighter.set_enabled(enabled)

    def has_highlight(self) -> bool:
        return self._highlighter is not None and self._highlighter.is_enabled()

    def _applica_font(self):
        import gi
        gi.require_version("Pango", "1.0")
        from gi.repository import Pango
        font_desc = Pango.FontDescription(f"{self._font} {self._font_size}")
        self._vte.set_font(font_desc)

    def imposta_tema(self, tema_nome: str):
        """Cambia tema a runtime."""
        from themes import TERMINAL_THEMES
        bg, fg = TERMINAL_THEMES.get(tema_nome, ("#1e1e1e", "#cccccc"))
        self._bg = bg
        self._fg = fg
        self._applica_tema()

    def imposta_scrollback(self, righe: int):
        self._vte.set_scrollback_lines(righe)

    def grab_focus(self):
        self._vte.grab_focus()

    # ------------------------------------------------------------------
    # Keepalive / statistiche
    # ------------------------------------------------------------------

    def _controlla_processo(self) -> bool:
        """Chiamato ogni 3 secondi da GLib.timeout_add. Ritorna True per continuare."""
        if self._pid <= 0:
            return True  # nessun processo avviato ancora

        DOTS = ["●○○", "○●○", "○○●", "○●○"]
        dot = DOTS[self._keepalive_tick % len(DOTS)]
        self._keepalive_tick += 1

        if self._t_connessione:
            delta = int((datetime.now() - self._t_connessione).total_seconds())
            if delta < 60:
                durata = f"{delta}s"
            elif delta < 3600:
                durata = f"{delta//60}m{delta%60:02d}s"
            else:
                durata = f"{delta//3600}h{(delta%3600)//60:02d}m"
        else:
            durata = ""

        if self._char_inviati > 0:
            if self._char_inviati < 1024:
                chars = f"  📤 {self._char_inviati}B"
            else:
                chars = f"  📤 {self._char_inviati/1024:.1f}KB"
        else:
            chars = ""

        cmd_show = getattr(self, "comando_display",
                   getattr(self, "comando_originale", self._comando_corrente))
        stat = f"  ⏱ {durata}{chars}" if durata else ""
        lat = (f"  ↔ {self._latenza_ms}ms"
               if self._latenza_ms is not None else "")
        self._stato_testo = f"{dot}  {cmd_show}{stat}{lat}"
        return True  # continua il timer

    def _on_child_exited(self, terminal, status):
        """Chiamato da VTE quando il processo figlio termina."""
        self._pid = -1
        if self._keepalive_source:
            GLib.source_remove(self._keepalive_source)
            self._keepalive_source = None
        self._ferma_latenza()
        # Un eventuale watcher expect non deve sopravvivere al processo.
        if self._expect_cleanup:
            with contextlib.suppress(Exception):
                self._expect_cleanup()
            self._expect_cleanup = None

        if os.WIFEXITED(status):
            self._exit_code = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            self._exit_code = -(os.WTERMSIG(status))
        else:
            self._exit_code = None

        if self._exit_code and self._exit_code != 0 and self._tipo_sessione != "locale":
            msg = self._exit_msg(self._exit_code)
            self._vte.feed(f"\r\n\x1b[1;33m[PCM] {msg}\x1b[0m\r\n".encode("utf-8"))
            self._stato_testo = f"✖  {msg}"
        else:
            self._stato_testo = t("terminal.session_ended")

        self._stato_terminato = True
        self.emit("processo-terminato")

    def _exit_msg(self, code: int) -> str:
        if self._tipo_sessione == "ssh":
            if code == 255:
                return t("terminal.exit.ssh_connection_error")
            if code < 0:
                return t("terminal.exit.signal", sig=-code)
            return t("terminal.exit.error_code", code=code)
        if code < 0:
            return t("terminal.exit.signal", sig=-code)
        return t("terminal.exit.error_code", code=code)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def chiudi_processo(self):
        if getattr(self, "_expect_cleanup", None):
            self._expect_cleanup()
            self._expect_cleanup = None
        if self._keepalive_source:
            GLib.source_remove(self._keepalive_source)
            self._keepalive_source = None
        self._ferma_latenza()
        if self._pid > 0:
            try:
                pgid = os.getpgid(self._pid)
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pgid = None
                if pgid is not None:
                    def _sigkill(gid):
                        try:
                            os.killpg(gid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        return False  # non ripetere
                    GLib.timeout_add(500, _sigkill, pgid)
            except Exception as e:
                from pcm_logging import get_logger
                get_logger(__name__).error("Errore chiusura processo: %s", e)
            finally:
                self._pid = -1

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_int(val, default):
        try:
            return int(val)
        except (ValueError, TypeError):
            return default

    def _on_button_press(self, terminal, event):
        """Tasto destro → incolla/menu; Ctrl+clic → apre URL."""
        if event.button == 1 and (event.state & Gdk.ModifierType.CONTROL_MASK):
            if self._apri_link_evento(event):
                return True
        if event.button == 3:
            if self._paste_on_right_click:
                self._incolla_clipboard()
            else:
                self._mostra_menu_contestuale(event)
            return True
        return False

    def _apri_link_evento(self, event) -> bool:
        """Apre URL, link OSC 8 o percorsi sotto il puntatore.

        Ctrl+clic su un URL → browser; su un path → editor SFTP remoto
        (se il pannello è aperto) oppure file manager locale.
        """
        uri = None
        testo_match = ""
        tag_match = -1
        with contextlib.suppress(Exception):
            uri = self._vte.hyperlink_check_event(event)
        if not uri:
            with contextlib.suppress(Exception):
                testo_match, tag_match = self._vte.match_check_event(event)
            if testo_match:
                categoria = (self._highlighter.category_for_tag(tag_match)
                             if self._highlighter is not None else None)
                if categoria == "url" or testo_match.lower().startswith(
                        ("http://", "https://", "ftp://", "ftps://")):
                    uri = testo_match.strip()
        if uri and uri.lower().startswith(
                ("http://", "https://", "ftp://", "ftps://")):
            try:
                from gi.repository import Gio
                Gio.AppInfo.launch_default_for_uri(uri, None)
                return True
            except Exception as e:
                _log.warning("Impossibile aprire l'URL %r: %s", uri, e)
                return False

        # Path (categoria dell'highlighter) → editor/file manager
        if not testo_match:
            return False
        categoria = (self._highlighter.category_for_tag(tag_match)
                     if self._highlighter is not None else None)
        if categoria != "path":
            return False
        percorso = testo_match.strip()
        if not percorso:
            return False
        if percorso.startswith("~"):
            percorso = os.path.expanduser(percorso)
        elif not percorso.startswith("/") and self._percorso_corrente():
            percorso = os.path.join(self._percorso_corrente(), percorso)
        if self._cwd_uri.startswith("file:") or self._tipo_sessione == "locale":
            try:
                from gi.repository import Gio
                gfile = Gio.File.new_for_path(percorso)
                Gio.AppInfo.launch_default_for_uri(gfile.get_uri(), None)
                return True
            except Exception as e:
                _log.debug("Apertura percorso locale %r fallita: %s",
                           percorso, e)
            return False
        browser = self._browser_sftp()
        if browser is not None:
            try:
                cb = getattr(browser, "_on_apri_editor", None)
                if callable(cb):
                    cb(getattr(browser, "_sftp", None), percorso)
                else:
                    browser._naviga(percorso)
                return True
            except Exception as e:
                _log.debug("Apertura percorso remoto %r fallita: %s",
                           percorso, e)
        return False

    def _mostra_menu_contestuale(self, event):
        menu = Gtk.Menu()

        def _voce(label, callback, sensitive=True):
            mi = Gtk.MenuItem(label=label)
            mi.set_sensitive(sensitive)
            mi.connect("activate", lambda _: callback())
            menu.append(mi)
            return mi

        ha_selezione = self._vte.get_has_selection()
        _voce(t("term.context.copy"), self._copia_selezione, ha_selezione)
        if not ha_selezione:
            # Mc/htop/vim/tmux catturano il mouse: il drag evidenzia nel
            # programma remoto ma non crea una selezione VTE. Il suggerimento
            # compare solo quando "Copia" è disabilitato, cioè quando serve.
            hint = Gtk.MenuItem(label=t("term.context.copy_hint"))
            hint.set_sensitive(False)
            menu.append(hint)
        _voce(t("term.context.paste"), self._incolla_clipboard,
              not self._sola_lettura)
        menu.append(Gtk.SeparatorMenuItem())
        _voce(t("term.context.select_all"), self._seleziona_tutto)
        _voce(t("term.context.copy_all"), self._copia_tutto)
        _voce(t("term.context.save_output"), self._salva_scrollback)
        menu.append(Gtk.SeparatorMenuItem())
        _voce(t("term.context.snippet"), self._apri_snippet_picker,
              not self._sola_lettura)
        _voce(t("term.context.history"), self._mostra_cronologia,
              not self._sola_lettura)
        _voce(t("term.context.search"), self.mostra_cerca)

        percorso = self._percorso_corrente()
        if percorso:
            menu.append(Gtk.SeparatorMenuItem())
            _voce(t("term.context.copy_path"),
                  lambda: self._copia_testo(percorso))
            puo_aprire = (self._cwd_uri.startswith("file:")
                          or self._browser_sftp() is not None)
            _voce(t("term.context.open_dir"), self._apri_directory_corrente,
                  puo_aprire)

        menu.append(Gtk.SeparatorMenuItem())
        _voce(t("term.context.clear"), self._pulisci_schermo)
        _voce(t("term.context.reset"), self._reset_terminale)

        mi_ro = Gtk.CheckMenuItem(label=t("term.context.read_only"))
        mi_ro.set_active(self._sola_lettura)
        mi_ro.connect("toggled",
                      lambda w: self._imposta_sola_lettura(w.get_active()))
        menu.append(mi_ro)

        if self._ssh_protocol in ("ssh", "mosh") and self._ssh_host:
            mi_lat = Gtk.CheckMenuItem(label=t("term.context.latency"))
            mi_lat.set_active(self._latenza_attiva)
            mi_lat.connect("toggled",
                           lambda w: self._imposta_latenza(w.get_active()))
            menu.append(mi_lat)

        if self._highlighter is not None:
            menu.append(Gtk.SeparatorMenuItem())
            mi_hl = Gtk.CheckMenuItem(label=t("term.context.highlight"))
            mi_hl.set_active(self._highlighter.is_enabled())
            mi_hl.connect("toggled", lambda w: self.toggle_highlight(w.get_active()))
            menu.append(mi_hl)

        menu.show_all()
        menu.popup_at_pointer(event)

    # ------------------------------------------------------------------
    # Azioni del menu contestuale
    # ------------------------------------------------------------------

    def _seleziona_tutto(self):
        self._vte.select_all()

    def _copia_tutto(self):
        testo = self._testo_completo()
        if testo:
            self._copia_testo(testo)

    def _copia_testo(self, testo: str):
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(testo, -1)
        clipboard.store()

    def _salva_scrollback(self):
        testo = self._testo_completo()
        if not testo:
            return
        parent = self.get_toplevel()
        if not isinstance(parent, Gtk.Window):
            parent = None
        dlg = Gtk.FileChooserDialog(
            title=t("term.save.title"), transient_for=parent,
            action=Gtk.FileChooserAction.SAVE)
        dlg.add_button(t("sd.cancel"), Gtk.ResponseType.CANCEL)
        dlg.add_button(t("sd.ok"), Gtk.ResponseType.OK)
        dlg.set_do_overwrite_confirmation(True)
        dlg.set_current_name(
            f"pcm_scrollback_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
        filtro = Gtk.FileFilter()
        filtro.set_name(t("term.save.filter"))
        filtro.add_pattern("*.txt")
        filtro.add_pattern("*.log")
        dlg.add_filter(filtro)
        try:
            if dlg.run() == Gtk.ResponseType.OK:
                with open(dlg.get_filename(), "w", encoding="utf-8") as f:
                    f.write(testo)
        except OSError as e:
            _log.error("Salvataggio scrollback fallito: %s", e)
            err = Gtk.MessageDialog(
                transient_for=parent, modal=True,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.CLOSE,
                text=t("term.save.error", error=str(e)))
            err.run()
            err.destroy()
        finally:
            dlg.destroy()

    def _pulisci_schermo(self):
        # Sequenza ANSI equivalente a `clear`: svuota lo schermo visibile
        # lasciando intatto lo scrollback.
        self._vte.feed(b"\x1b[H\x1b[2J")

    def _reset_terminale(self):
        self._vte.reset(True, True)

    def _imposta_sola_lettura(self, attivo: bool):
        self._sola_lettura = bool(attivo)
        self._vte.set_input_enabled(not self._sola_lettura)
        self._vte.set_tooltip_text(
            t("term.read_only_tooltip") if self._sola_lettura else None)

    def _percorso_corrente(self) -> str:
        if not self._cwd_uri:
            return ""
        from urllib.parse import unquote, urlparse
        parsed = urlparse(self._cwd_uri)
        return unquote(parsed.path) or self._cwd_uri

    def _browser_sftp(self):
        """Restituisce il browser SFTP/FTP affiancato al terminale, se c'è."""
        parent = self.get_parent()
        if isinstance(parent, Gtk.Paned):
            altro = (parent.get_child2() if parent.get_child1() is self
                     else parent.get_child1())
            if hasattr(altro, "_naviga"):
                return altro
        return None

    def _apri_directory_corrente(self):
        percorso = self._percorso_corrente()
        if not percorso:
            return
        # In SSH/mosh la directory (OSC 7) e' quella del server, anche se l'URI
        # inizia con file: va aperta nel pannello remoto, non sul PC locale.
        if (self._cwd_uri.startswith("file:")
                and self._ssh_protocol not in ("ssh", "mosh")):
            try:
                from gi.repository import Gio
                Gio.AppInfo.launch_default_for_uri(self._cwd_uri, None)
            except Exception as e:
                _log.warning("Apertura directory locale fallita: %s", e)
            return
        browser = self._browser_sftp()
        if browser is not None:
            with contextlib.suppress(Exception):
                browser._naviga(percorso)

    def _mostra_cronologia(self):
        """Finestra con i comandi inviati nella sessione, filtrabili."""
        voci = list(reversed(self._comandi_inviati))
        parent = self.get_toplevel()
        if not isinstance(parent, Gtk.Window):
            parent = None
        dlg = Gtk.Dialog(title=t("term.history.title"), transient_for=parent,
                         modal=True, destroy_with_parent=True)
        dlg.set_default_size(620, 420)
        area = dlg.get_content_area()
        area.set_margin_start(10)
        area.set_margin_end(10)
        area.set_margin_top(8)
        area.set_margin_bottom(8)

        filtro = Gtk.SearchEntry()
        filtro.set_placeholder_text(t("term.history.filter"))
        area.pack_start(filtro, False, False, 0)

        store = Gtk.ListStore(str, str, str)
        view = Gtk.TreeView(model=store)
        for idx, titolo in enumerate((t("term.history.col_time"),
                                      t("term.history.col_source"),
                                      t("term.history.col_command"))):
            renderer = Gtk.CellRendererText()
            renderer.set_property("ellipsize", 3)  # Pango.EllipsizeMode.END
            colonna = Gtk.TreeViewColumn(titolo, renderer, text=idx)
            colonna.set_resizable(True)
            view.append_column(colonna)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw.add(view)
        area.pack_start(sw, True, True, 0)

        def _popola():
            q = filtro.get_text().strip().lower()
            store.clear()
            for v in voci:
                cmd = v.get("cmd", "")
                if q and q not in cmd.lower():
                    continue
                store.append([v.get("ts", ""), v.get("sorgente", ""), cmd])

        def _invia(_view=None, path=None, _col=None):
            model, it = view.get_selection().get_selected()
            if it is None:
                return
            cmd = model[it][2]
            if cmd:
                self.invia_testo(cmd, invio=True, sorgente="history")

        filtro.connect("search-changed", lambda _: _popola())
        view.connect("row-activated", _invia)
        _popola()
        area.show_all()

        dlg.add_button(t("dialog.close"), Gtk.ResponseType.CLOSE)
        btn = dlg.add_button(t("term.history.send"), Gtk.ResponseType.OK)
        btn.get_style_context().add_class("suggested-action")
        dlg.set_default_response(Gtk.ResponseType.OK)
        while True:
            resp = dlg.run()
            if resp != Gtk.ResponseType.OK:
                break
            _invia()
        dlg.destroy()

    def _apri_snippet_picker(self):
        try:
            from snippets_dialog import SnippetsDialog
            dlg = SnippetsDialog(
                parent=self.get_toplevel(),
                on_invia=lambda cmd: self.invia_testo(cmd, sorgente="snippet"),
            )
            dlg.run()
            dlg.destroy()
        except Exception as e:
            _log.debug("Impossibile aprire lo snippet picker: %s", e,
                       exc_info=True)

    def _on_scroll(self, terminal, event):
        """Ctrl+rotella → aumenta/diminuisce dimensione font."""
        if not (event.state & Gdk.ModifierType.CONTROL_MASK):
            return False
        direction = event.direction
        if direction == Gdk.ScrollDirection.SMOOTH:
            if event.delta_y < 0:
                direction = Gdk.ScrollDirection.UP
            elif event.delta_y > 0:
                direction = Gdk.ScrollDirection.DOWN
            else:
                return False
        if direction == Gdk.ScrollDirection.UP:
            self._zoom_font(+1)
        elif direction == Gdk.ScrollDirection.DOWN:
            self._zoom_font(-1)
        else:
            return False
        return True

    def _zoom_font(self, delta: int):
        """Varia la dimensione font di delta punti (0 → reset al valore della sessione)."""
        if delta == 0:
            nuova = self._font_size_base
        else:
            nuova = max(4, min(self._font_size + delta, 72))
        if nuova != self._font_size:
            self._font_size = nuova
            self._applica_font()

    # Ctrl(+Shift) + tasto → zoom font. Si confronta il keyval *senza* Shift,
    # così Ctrl+Shift funziona su ogni layout (IT: '+' diretto, US: '=').
    _ZOOM_KEYS = {
        "PLUS": +1, "EQUAL": +1, "KP_ADD": +1,
        "MINUS": -1, "KP_SUBTRACT": -1,
        "0": 0, "KP_0": 0,
    }

    def _zoom_da_tasto(self, terminal, event):
        """Ritorna il delta di zoom per l'evento, o None se non è un tasto zoom."""
        keymap = Gdk.Keymap.get_for_display(terminal.get_display())
        ok, keyval, *_ = keymap.translate_keyboard_state(
            event.hardware_keycode,
            event.state & ~Gdk.ModifierType.SHIFT_MASK,
            event.group)
        nome = Gdk.keyval_name(keyval if ok else event.keyval) or ""
        return self._ZOOM_KEYS.get(nome.upper())

    def _on_key_press(self, terminal, event):
        """Scorciatoie: copia/incolla, seleziona tutto, salva output,
        pulisci/reset, ricerca e zoom font."""
        ctrl  = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        key   = (Gdk.keyval_name(event.keyval) or "").upper()
        alt   = bool(event.state & Gdk.ModifierType.MOD1_MASK)
        if ctrl and not alt:
            delta = self._zoom_da_tasto(terminal, event)
            if delta is not None:
                self._zoom_font(delta)
                return True
        if ctrl and shift and key == "V":
            self._incolla_clipboard()
            return True
        if ctrl and shift and key == "C":
            self._copia_selezione()
            return True
        if ctrl and key == "INSERT":
            self._copia_selezione()
            return True
        if shift and key == "INSERT":
            self._incolla_primary()
            return True
        if ctrl and shift and not alt:
            if key == "A":
                self._seleziona_tutto()
                return True
            if key == "S":
                self._salva_scrollback()
                return True
            if key == "K":
                self._pulisci_schermo()
                return True
            if key == "R":
                self._reset_terminale()
                return True
        # F3/Shift+F3 → successivo/precedente, solo a barra di ricerca aperta:
        # altrimenti il tasto deve arrivare ai programmi nel terminale (es. mc).
        if (key == "F3" and not ctrl and not alt
                and self._search_bar.get_search_mode()):
            if shift:
                self._cerca_indietro()
            else:
                self._cerca_avanti()
            return True
        if ctrl and not shift and key == "F":
            self.mostra_cerca()
            return True
        return False

    def _on_searchbar_key_press(self, widget, event):
        """F3/Shift+F3 con la barra di ricerca aperta: successivo/precedente,
        qualunque sia il widget della barra che ha il focus. A barra chiusa
        il tasto passa invariato (es. F3 in Midnight Commander)."""
        if not self._search_bar.get_search_mode():
            return False
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(event.state & Gdk.ModifierType.MOD1_MASK)
        key = (Gdk.keyval_name(event.keyval) or "").upper()
        if key != "F3" or ctrl or alt:
            return False
        if event.state & Gdk.ModifierType.SHIFT_MASK:
            self._cerca_indietro()
        else:
            self._cerca_avanti()
        return True

    def _on_search_key_press(self, widget, event):
        """Shift+Enter → cerca indietro; F3/Shift+F3 → successivo/precedente;
        Escape → chiudi."""
        shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        key   = (Gdk.keyval_name(event.keyval) or "").upper()
        if key == "RETURN" and shift:
            self._cerca_indietro()
            return True
        if key == "F3":
            if shift:
                self._cerca_indietro()
            else:
                self._cerca_avanti()
            return True
        if key == "ESCAPE":
            self._search_bar.set_search_mode(False)
            self._vte.grab_focus()
            return True
        return False

    def mostra_cerca(self):
        """Attiva/disattiva la search bar (Ctrl+F)."""
        attiva = not self._search_bar.get_search_mode()
        self._search_bar.set_search_mode(attiva)
        if attiva:
            self._search_entry.grab_focus()
        else:
            if self._search_timer:
                with contextlib.suppress(Exception):
                    GLib.source_remove(self._search_timer)
                self._search_timer = None
            self._ultima_ricerca = None
            self._vte.search_set_regex(None, 0)
            self._vte.grab_focus()

    def _programma_ricerca(self):
        """Debounce della ricerca: evita di scansionare il buffer a ogni tasto."""
        if self._search_timer:
            with contextlib.suppress(Exception):
                GLib.source_remove(self._search_timer)
        self._search_timer = GLib.timeout_add(180, self._ricerca_debounce)

    def _ricerca_debounce(self):
        self._search_timer = None
        self._aggiorna_ricerca()
        return False

    def _aggiorna_ricerca(self):
        pattern = self._search_entry.get_text()
        self._lbl_count.set_text("")
        if not pattern:
            self._ultima_ricerca = None
            self._vte.search_set_regex(None, 0)
            self._search_entry.get_style_context().remove_class("error")
            return
        import re as _re
        regex_mode = self._chk_regex.get_active()
        escaped = pattern if regex_mode else _re.escape(pattern)
        PCRE2_CASELESS = 0x00000008
        PCRE2_MULTILINE = 0x00000400
        flags = PCRE2_MULTILINE
        if not self._chk_case.get_active():
            flags |= PCRE2_CASELESS
        try:
            regex = Vte.Regex.new_for_search(escaped, len(escaped.encode("utf-8")), flags)
            self._vte.search_set_regex(regex, 0)
            self._vte.search_set_wrap_around(True)
            self._search_entry.get_style_context().remove_class("error")
            self._ultima_ricerca = (pattern,
                                    self._chk_case.get_active(),
                                    regex_mode)
        except Exception:
            self._ultima_ricerca = None
            self._search_entry.get_style_context().add_class("error")
            self._lbl_count.set_text(t("term.search.invalid"))
            return

        # Conteggio risultati (limite per non bloccare la UI su buffer enormi)
        try:
            testo = self._testo_completo(max_righe=5000)
            py_flags = 0 if self._chk_case.get_active() else _re.IGNORECASE
            n = sum(1 for _ in _re.finditer(escaped, testo, py_flags))
            if n:
                self._lbl_count.set_text(t("term.search.count", n=n))
            else:
                self._lbl_count.set_text(t("term.search.no_match"))
        except _re.error:
            self._lbl_count.set_text(t("term.search.invalid"))
        except Exception as e:
            _log.debug("Conteggio risultati ricerca fallito: %s", e)

    def _flush_ricerca(self):
        """Applica subito la ricerca corrente (Invio/F3), senza attendere il
        debounce. Gtk.SearchEntry emette 'search-changed' con ~150 ms di
        ritardo: non basta annullare il timer, va confrontata la firma."""
        if self._search_timer:
            with contextlib.suppress(Exception):
                GLib.source_remove(self._search_timer)
            self._search_timer = None
        firma = (self._search_entry.get_text(),
                 self._chk_case.get_active(),
                 self._chk_regex.get_active())
        if firma != self._ultima_ricerca:
            self._aggiorna_ricerca()

    def _cerca_avanti(self):
        self._flush_ricerca()
        if not self._vte.search_find_next():
            self._search_entry.get_style_context().add_class("error")
        else:
            self._search_entry.get_style_context().remove_class("error")

    def _cerca_indietro(self):
        self._flush_ricerca()
        if not self._vte.search_find_previous():
            self._search_entry.get_style_context().add_class("error")
        else:
            self._search_entry.get_style_context().remove_class("error")

    def _on_bell(self, terminal):
        """Bell: flash visivo se configurato + notifica di attenzione."""
        self.emit("campanello")
        self.emit("attivita")
        if self._bell != "visual":
            return
        ctx = self._vte.get_style_context()
        ctx.add_provider(self._bell_css,
                         Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        def _ripristina():
            ctx.remove_provider(self._bell_css)
            return False
        GLib.timeout_add(120, _ripristina)

    def _copia_selezione(self) -> bool:
        """Copia la selezione VTE nella clipboard (Ctrl+Shift+C, Ctrl+Insert, menu).

        Nei programmi a schermo intero che catturano il mouse (mc, htop, vim,
        tmux) il drag NON crea una selezione VTE: l'evidenziazione è disegnata
        dal programma remoto, quindi non c'è nulla da copiare. Per selezionare
        davvero il testo occorre tenere premuto Shift mentre si trascina.
        """
        if self._vte.get_has_selection():
            self._vte.copy_clipboard()
            return True
        return False

    def _incolla_clipboard(self):
        """Incolla dalla CLIPBOARD (Ctrl+Shift+V, menu contestuale)."""
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        # request_text è asincrono: wait_for_text() poteva bloccare la UI se
        # il proprietario degli appunti non rispondeva.
        clipboard.request_text(self._on_clipboard_testo, None)

    def _incolla_primary(self):
        """Incolla dalla PRIMARY selection (selezione mouse, Shift+Insert)."""
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY)
        clipboard.request_text(self._on_clipboard_testo, None)

    def _on_clipboard_testo(self, _clipboard, testo, _user_data=None):
        if testo:
            self._incolla_testo(testo)

    def _incolla_testo(self, testo: str):
        """Punto di ingresso unico per ogni incolla: applica warn_paste se attivo."""
        if self._sola_lettura:
            return
        if self._warn_paste and len(testo.splitlines()) > 1:
            if not self._conferma_incolla(testo):
                return
        # paste_text() rispetta il bracketed paste mode: incollando più righe
        # la shell non le esegue immediatamente.
        self._vte.paste_text(testo)

    def _conferma_incolla(self, testo: str) -> bool:
        righe = testo.splitlines()
        n = len(righe)
        parent = self.get_toplevel()
        if not isinstance(parent, Gtk.Window):
            parent = None

        dlg = Gtk.MessageDialog(
            transient_for=parent,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.NONE,
            text=t("paste_warn.title"),
        )
        dlg.format_secondary_text(t("paste_warn.body", n=n))
        dlg.set_default_size(700, 350)
        dlg.set_resizable(True)

        preview_lines = []
        for line in righe[:5]:
            preview_lines.append(line[:100] + ("…" if len(line) > 100 else ""))
        if n > 5:
            preview_lines.append(f"… ({n - 5} {t('paste_warn.more_lines')})")

        buf = Gtk.TextBuffer()
        buf.set_text("\n".join(preview_lines))
        tv = Gtk.TextView(buffer=buf)
        tv.set_editable(False)
        tv.set_cursor_visible(False)
        tv.set_monospace(True)
        tv.set_margin_start(4)
        tv.set_margin_end(4)
        tv.set_margin_top(4)
        tv.set_margin_bottom(4)

        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw.set_min_content_height(200)
        sw.set_min_content_width(500)
        sw.add(tv)
        sw.set_margin_start(12)
        sw.set_margin_end(12)
        sw.set_margin_bottom(8)

        dlg.get_content_area().pack_start(sw, True, True, 0)
        sw.show_all()

        dlg.add_button(t("paste_warn.cancel"), Gtk.ResponseType.CANCEL)
        btn_ok = dlg.add_button(t("paste_warn.confirm"), Gtk.ResponseType.OK)
        btn_ok.get_style_context().add_class("destructive-action")
        dlg.set_default_response(Gtk.ResponseType.CANCEL)

        resp = dlg.run()
        dlg.destroy()
        return resp == Gtk.ResponseType.OK

    @classmethod
    def da_profilo(cls, profilo: dict, log_dir="") -> "TerminalWidget":
        """Factory: crea un TerminalWidget dai parametri di un profilo sessione."""
        from themes import TERMINAL_THEMES, migrate_theme_name
        tema = migrate_theme_name(profilo.get("term_theme", "Dark (Default)"))
        bg, fg = TERMINAL_THEMES.get(tema, ("#1e1e1e", "#cccccc"))
        font = profilo.get("term_font", "Monospace")
        size = profilo.get("term_size", 11)
        paste_right = profilo.get("paste_on_right_click", False)
        warn_paste  = profilo.get("term_warn_paste", False)
        encoding    = profilo.get("term_encoding", "UTF-8")
        bell        = profilo.get("term_bell", "none")
        scrollback = profilo.get("term_scrollback_lines", 10000)
        infinite_sb = profilo.get("term_infinite_scrollback", False)
        # word_delimiters e copy_on_select sono impostazioni globali
        # (non per-sessione).
        try:
            from config_manager import load_settings
            st_terminal = load_settings().get("terminal", {})
            word_chars = st_terminal.get("word_delimiters", "")
            copy_on_select = bool(st_terminal.get("copy_on_select", False))
            follow_cwd = bool(st_terminal.get("follow_cwd", False))
        except Exception as e:
            _log.debug("Impossibile leggere le impostazioni del terminale: %s", e)
            word_chars = ""
            copy_on_select = False
            follow_cwd = False
        widget = cls(bg=bg, fg=fg, font=font, font_size=size, log_dir=log_dir,
                     paste_on_right_click=paste_right, warn_paste=warn_paste,
                     encoding=encoding, bell=bell,
                     scrollback_lines=scrollback,
                     infinite_scrollback=infinite_sb,
                     word_char_exceptions=word_chars or None,
                     copy_on_select=copy_on_select,
                     follow_cwd=follow_cwd)
        widget._ssh_host = str(profilo.get("host", "") or "").strip()
        widget._ssh_protocol = str(profilo.get("protocol", "") or "").lower()
        with contextlib.suppress(TypeError, ValueError):
            widget._ssh_port = int(profilo.get("port", 22) or 22)
        widget._ssh_jump = bool(profilo.get("jump_host"))
        return widget

    @classmethod
    def da_impostazioni(cls, log_dir="") -> "TerminalWidget":
        """Factory: terminale locale basato sulle impostazioni globali."""
        from config_manager import load_settings
        s = load_settings().get("terminal", {})
        profilo = {
            "term_theme": s.get("default_theme", "Dark (Default)"),
            "term_font": s.get("default_font", "Monospace"),
            "term_size": s.get("default_font_size", 11),
            "term_scrollback_lines": s.get("scrollback_lines", 10000),
            "term_infinite_scrollback": s.get("infinite_scrollback", False),
            "term_warn_paste": s.get("warn_multiline_paste", True),
            "paste_on_right_click": s.get("paste_on_right_click", False),
            "term_encoding": "UTF-8",
            "term_bell": "none",
        }
        return cls.da_profilo(profilo, log_dir=log_dir)


# ---------------------------------------------------------------------------
# Helper quoting shell-safe
# ---------------------------------------------------------------------------

def _shell_quote(s: str) -> str:
    return shlex.quote(s)
