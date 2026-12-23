"""
cron_widget.py — Gestione crontab remoto via SSH/paramiko per PCM (GTK3)

Stessa architettura di SysMonitorWidget: connessione paramiko in thread,
aggiornamenti UI via GLib.idle_add.
"""

import os
import re
import threading

import gi

gi.require_version("Gtk", "3.0")
from cron_explainer import spiega_cron
from gi.repository import GLib, Gtk
from pcm_logging import get_logger as _get_log
from translations import t

try:
    import paramiko
    PARAMIKO_OK = True
except ImportError:
    PARAMIKO_OK = False


# ---------------------------------------------------------------------------
# Parser crontab
# ---------------------------------------------------------------------------

_CRON_RE = re.compile(
    r'^(?P<min>\S+)\s+'
    r'(?P<hour>\S+)\s+'
    r'(?P<dom>\S+)\s+'
    r'(?P<mon>\S+)\s+'
    r'(?P<dow>\S+)\s+'
    r'(?P<cmd>.+)$'
)

# Campo cron valido: elenco di *, numeri o nomi di mese/giorno, con intervallo
# e passo facoltativi (es. 1-5, */15, mon-fri, jan,jul).
_NOMI = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|sun|mon|tue|wed|thu|fri|sat"
_VALORE = rf"(?:\*|(?:\d+|{_NOMI})(?:[-~](?:\d+|{_NOMI}))?)(?:/\d+)?"
_VALID_FIELD = re.compile(rf"^{_VALORE}(?:,{_VALORE})*$", re.IGNORECASE)

# Shortcut cron: @reboot, @daily, @weekly, @monthly, @yearly, @hourly, @annually
_SHORTCUT_RE = re.compile(r'^(?P<shortcut>@\w+)\s+(?P<cmd>.+)$')

# Assegnazione variabile ambiente: NOME=valore  (nessuno spazio prima di =)
_ENV_RE = re.compile(r'^\w+=')


def _is_cron_field(s: str) -> bool:
    """True se s è un campo cron valido (non una parola di testo libero)."""
    return bool(_VALID_FIELD.match(s))


def _parse_crontab(text: str) -> list:
    """
    Lista di dict {min,hour,dom,mon,dow,cmd,abilitata} + righe non-cron
    (commenti, variabili ambiente) come {"commento": riga}.

    Gestisce:
    - Voci standard a 5 campi con validazione — esclude righe di commento
      che per caso hanno 6+ token (es. "# Edit this file to introduce…")
    - Shortcut @reboot / @daily / @weekly / @monthly / @yearly / @hourly
    - Variabili ambiente (SHELL=, PATH=…) → preservate ma nascoste
    """
    rows = []
    for line in text.splitlines():
        stripped = line.strip()
        # Righe vuote e separatori "#" non compaiono in elenco ma vanno
        # conservati: il crontab viene riscritto per intero a ogni modifica.
        if not stripped:
            rows.append({"commento": line})
            continue

        enabled = not stripped.startswith("#")
        check   = stripped.lstrip("#").strip()

        if not check:
            rows.append({"commento": line})
            continue

        # Variabili ambiente (solo su righe non commentate)
        if enabled and _ENV_RE.match(check):
            rows.append({"commento": line})
            continue

        # Shortcut @reboot, @daily, ecc.
        m = _SHORTCUT_RE.match(check)
        if m:
            rows.append({
                "min":      m.group("shortcut"),
                "hour":     "",
                "dom":      "",
                "mon":      "",
                "dow":      "",
                "cmd":      m.group("cmd"),
                "abilitata": enabled,
                "shortcut": True,
            })
            continue

        # Formato standard a 5 campi
        m = _CRON_RE.match(check)
        if m:
            fields = [m.group(f) for f in ("min", "hour", "dom", "mon", "dow")]
            # Tutti e 5 i campi devono sembrare campi cron validi
            if all(_is_cron_field(f) for f in fields):
                rows.append({
                    "min":      m.group("min"),
                    "hour":     m.group("hour"),
                    "dom":      m.group("dom"),
                    "mon":      m.group("mon"),
                    "dow":      m.group("dow"),
                    "cmd":      m.group("cmd"),
                    "abilitata": enabled,
                })
                continue

        # Tutto il resto: riga di commento/testo libero
        rows.append({"commento": line})

    return rows


def _rows_to_crontab(rows: list) -> str:
    lines = []
    for r in rows:
        if "commento" in r:
            lines.append(r["commento"])
            continue
        if r.get("shortcut"):
            line = f"{r['min']} {r['cmd']}"
        else:
            line = f"{r['min']} {r['hour']} {r['dom']} {r['mon']} {r['dow']} {r['cmd']}"
        if not r.get("abilitata", True):
            line = "# " + line
        lines.append(line)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Dialog add/edit singola voce
# ---------------------------------------------------------------------------

class _CronEntryDialog(Gtk.Dialog):

    def __init__(self, parent, entry=None):
        title = t("cron.new_title") if entry is None else t("cron.edit_title")
        super().__init__(title=title, transient_for=parent, modal=True)
        self.add_buttons(t("cron.btn_cancel"), Gtk.ResponseType.CANCEL,
                         t("cron.btn_ok"),      Gtk.ResponseType.OK)
        self.set_default_size(520, 300)
        self._build(entry or {})

    def _build(self, e: dict):
        self._is_shortcut = e.get("shortcut", False)
        grid = Gtk.Grid(column_spacing=8, row_spacing=6,
                        margin_start=12, margin_end=12,
                        margin_top=8,   margin_bottom=8)

        def _lbl(txt):
            l = Gtk.Label(label=txt, xalign=1.0)
            l.set_width_chars(13)
            return l

        def _entry(val, ph=""):
            en = Gtk.Entry()
            en.set_text(val)
            en.set_placeholder_text(ph)
            en.set_hexpand(True)
            return en

        self._e_cmd = _entry(e.get("cmd", ""), "/usr/bin/backup.sh >> /var/log/backup.log 2>&1")

        if self._is_shortcut:
            # Solo shortcut + comando
            shortcuts = ["@reboot", "@hourly", "@daily", "@weekly", "@monthly", "@yearly"]
            self._combo_sc = Gtk.ComboBoxText.new_with_entry()
            for s in shortcuts:
                self._combo_sc.append_text(s)
            self._combo_sc.set_hexpand(True)
            child = self._combo_sc.get_child()
            if child:
                child.set_text(e.get("min", "@reboot"))
            grid.attach(_lbl(t("cron.field_shortcut")), 0, 0, 1, 1)
            grid.attach(self._combo_sc,    1, 0, 1, 1)
            grid.attach(_lbl(t("cron.field_cmd")),  0, 1, 1, 1)
            grid.attach(self._e_cmd,       1, 1, 1, 1)
            row_hint = 2
        else:
            self._e_min  = _entry(e.get("min",  "*"), "0-59, *, */5…")
            self._e_hour = _entry(e.get("hour", "*"), "0-23, *, */2…")
            self._e_dom  = _entry(e.get("dom",  "*"), "1-31, *…")
            self._e_mon  = _entry(e.get("mon",  "*"), "1-12, *…")
            self._e_dow  = _entry(e.get("dow",  "*"), "0-7 (0=dom), *…")
            for row, (label, widget) in enumerate([
                (t("cron.field_min"),       self._e_min),
                (t("cron.field_hour"),      self._e_hour),
                (t("cron.field_dom"),       self._e_dom),
                (t("cron.field_mon"),       self._e_mon),
                (t("cron.field_dow"),       self._e_dow),
                (t("cron.field_cmd"),       self._e_cmd),
            ]):
                grid.attach(_lbl(label), 0, row, 1, 1)
                grid.attach(widget,      1, row, 1, 1)
            row_hint = 6

        self._lbl_spiegazione = Gtk.Label()
        self._lbl_spiegazione.set_xalign(0.0)
        self._lbl_spiegazione.set_line_wrap(True)
        grid.attach(self._lbl_spiegazione, 0, row_hint, 2, 1)

        hint = Gtk.Label()
        hint.set_markup(
            "<small>Esempio: <tt>0 2 * * 0  /usr/bin/backup.sh</tt>"
            "  →  ogni domenica alle 02:00\n"
            "       <tt>*/15 * * * *  /check.sh</tt>"
            "  →  ogni 15 minuti\n"
            "       <tt>@reboot  /usr/bin/script.sh</tt>"
            "  →  ad ogni avvio</small>"
        )
        hint.set_xalign(0.0)
        grid.attach(hint, 0, row_hint + 1, 2, 1)

        chk_row = row_hint + 2
        self._chk = Gtk.CheckButton(label=t("cron.enabled"))
        self._chk.set_active(e.get("abilitata", True))
        grid.attach(self._chk, 0, chk_row, 2, 1)

        if self._is_shortcut:
            child = self._combo_sc.get_child()
            if child:
                child.connect("changed", self._aggiorna_spiegazione)
            self._combo_sc.connect("changed", self._aggiorna_spiegazione)
        else:
            for w in (self._e_min, self._e_hour, self._e_dom, self._e_mon, self._e_dow):
                w.connect("changed", self._aggiorna_spiegazione)

        self._aggiorna_spiegazione()

        self.get_content_area().add(grid)
        grid.show_all()
        self.set_default_response(Gtk.ResponseType.OK)

    def _aggiorna_spiegazione(self, *_args):
        if self._is_shortcut:
            child = self._combo_sc.get_child()
            sc = child.get_text().strip() if child else "@reboot"
            txt = spiega_cron(sc or "@reboot")
        else:
            txt = spiega_cron(
                self._e_min.get_text().strip() or "*",
                self._e_hour.get_text().strip() or "*",
                self._e_dom.get_text().strip() or "*",
                self._e_mon.get_text().strip() or "*",
                self._e_dow.get_text().strip() or "*",
            )
        prefix = t("cron.schedule_lbl")
        self._lbl_spiegazione.set_markup(f"🕒 <b>{prefix}:</b> <span foreground='#1a73e8'><b>{GLib.markup_escape_text(txt)}</b></span>")

    def get_entry(self) -> dict:
        if self._is_shortcut:
            child = self._combo_sc.get_child()
            sc = child.get_text().strip() if child else "@reboot"
            return {
                "min":      sc or "@reboot",
                "hour": "", "dom": "", "mon": "", "dow": "",
                "cmd":      self._e_cmd.get_text().strip(),
                "abilitata": self._chk.get_active(),
                "shortcut": True,
            }
        return {
            "min":      self._e_min.get_text().strip()  or "*",
            "hour":     self._e_hour.get_text().strip() or "*",
            "dom":      self._e_dom.get_text().strip()  or "*",
            "mon":      self._e_mon.get_text().strip()  or "*",
            "dow":      self._e_dow.get_text().strip()  or "*",
            "cmd":      self._e_cmd.get_text().strip(),
            "abilitata": self._chk.get_active(),
        }


# ---------------------------------------------------------------------------
# Widget principale
# ---------------------------------------------------------------------------

class CronWidget(Gtk.Box):
    """
    Tab gestione crontab remoto.
    Accetta un profilo sessione SSH e si connette via paramiko
    per leggere/scrivere il crontab utente.
    """

    def __init__(self, profilo: dict):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._profilo = profilo
        self._ssh: "paramiko.SSHClient | None" = None
        self._rows: list = []
        self._write_lock = threading.Lock()
        self._write_pending = False
        self._write_dirty = False
        self._chiuso = False
        # Finché il crontab remoto non è stato letto con successo, _rows non lo
        # rappresenta: salvarlo cancellerebbe tutte le voci esistenti.
        self._caricato = False

        self._build_ui()
        self.connect("destroy", lambda _: self._chiudi())

        if PARAMIKO_OK:
            threading.Thread(target=self._connetti, daemon=True).start()
        else:
            self._set_status("❌ paramiko non installato")

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self):
        host = self._profilo.get("host", "?")

        hdr = Gtk.Label()
        hdr.set_markup(f"<b>Cron: {GLib.markup_escape_text(str(host))}</b>")
        hdr.set_xalign(0.0)
        hdr.set_margin_start(8); hdr.set_margin_top(6); hdr.set_margin_bottom(4)
        self.pack_start(hdr, False, False, 0)
        self.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)

        # Toolbar
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        tb.set_margin_start(6); tb.set_margin_top(4); tb.set_margin_bottom(4)

        btn_add  = Gtk.Button(label="+ Aggiungi")
        btn_edit = Gtk.Button(label="✎ Modifica")
        btn_del  = Gtk.Button(label="✕ Elimina")
        btn_ref  = Gtk.Button()
        btn_ref.add(Gtk.Image.new_from_icon_name("view-refresh-symbolic",
                                                  Gtk.IconSize.SMALL_TOOLBAR))
        btn_ref.set_tooltip_text(t("cron.reload_tooltip"))

        btn_add.connect("clicked",  self._on_add)
        btn_edit.connect("clicked", self._on_edit)
        btn_del.connect("clicked",  self._on_delete)
        btn_ref.connect("clicked",  lambda _: threading.Thread(
            target=self._leggi_crontab, daemon=True).start())

        tb.pack_start(btn_add,  False, False, 0)
        tb.pack_start(btn_edit, False, False, 0)
        tb.pack_start(btn_del,  False, False, 0)
        tb.pack_end(btn_ref,    False, False, 0)
        self._btn_modifica = (btn_add, btn_edit, btn_del)
        for b in self._btn_modifica:
            b.set_sensitive(False)
        self.pack_start(tb, False, False, 0)
        self.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)

        # TreeView: abilitata(0), min(1), hour(2), dom(3), mon(4), dow(5), cmd(6)
        self._store = Gtk.ListStore(bool, str, str, str, str, str, str)
        self._view  = Gtk.TreeView(model=self._store)
        self._view.set_headers_visible(True)

        cell_toggle = Gtk.CellRendererToggle()
        cell_toggle.connect("toggled", self._on_toggled)
        col_en = Gtk.TreeViewColumn("On", cell_toggle, active=0)
        col_en.set_min_width(36); col_en.set_max_width(40)
        self._view.append_column(col_en)

        col_specs = [
            ("Min",     50, False),
            ("Ore",     50, False),
            ("G/M",     50, False),
            ("Mese",    50, False),
            ("G/S",     50, False),
            ("Comando", -1, True),
        ]
        for i, (h, w, expand) in enumerate(col_specs, start=1):
            cell = Gtk.CellRendererText()
            col  = Gtk.TreeViewColumn(h, cell, text=i)
            col.set_resizable(True)
            if expand:
                col.set_expand(True)
            else:
                col.set_min_width(w); col.set_max_width(w + 20)
            self._view.append_column(col)

        self._view.connect("row-activated", lambda _v, _p, _c: self._on_edit())

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._view)
        self.pack_start(scroll, True, True, 0)

        self._status_lbl = Gtk.Label(label=t("cron.connecting"))
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.set_margin_start(8)
        self._status_lbl.set_margin_top(3); self._status_lbl.set_margin_bottom(3)
        self.pack_start(self._status_lbl, False, False, 0)

    def _set_status(self, msg: str):
        self._status_lbl.set_text(msg)

    def grab_focus(self):
        self._view.grab_focus()

    # ------------------------------------------------------------------
    # Connessione SSH
    # ------------------------------------------------------------------

    def _connetti(self):
        try:
            from session_command import load_known_hosts, ssh_connect_kwargs
            host = self._profilo.get("host", "")

            ssh = paramiko.SSHClient()
            load_known_hosts(ssh)
            ssh.set_missing_host_key_policy(paramiko.RejectPolicy())

            ssh.connect(**ssh_connect_kwargs(self._profilo))
            if self._chiuso:   # scheda chiusa mentre connettevamo
                ssh.close()
                return
            self._ssh = ssh
            GLib.idle_add(self._set_status, f"✔ Connesso a {host}")
            self._leggi_crontab()
        except paramiko.ssh_exception.SSHException as e:
            msg = str(e)
            if "not found in known_hosts" in msg or "Unknown server" in msg.lower():
                GLib.idle_add(self._set_status,
                              f"Chiave host non in known_hosts.\n"
                              f"ssh-keyscan -H {self._profilo.get('host','')} >> ~/.ssh/known_hosts")
            else:
                GLib.idle_add(self._set_status, f"✖ {e}")
        except Exception as e:
            GLib.idle_add(self._set_status, f"✖ {e}")

    def _leggi_crontab(self):
        if not self._ssh:
            return
        try:
            _, stdout, stderr = self._ssh.exec_command("LC_ALL=C crontab -l", timeout=10)
            # surrogateescape: i byte non UTF-8 tornano identici al salvataggio
            text = stdout.read().decode("utf-8", errors="surrogateescape")
            err = stderr.read().decode("utf-8", errors="replace").strip()
            rc = stdout.channel.recv_exit_status()
            if rc != 0 and "no crontab" not in err.lower():
                raise RuntimeError(err or f"crontab -l: exit {rc}")
            GLib.idle_add(self._caricamento_riuscito, _parse_crontab(text))
        except Exception as e:
            GLib.idle_add(self._set_status, f"✖ Lettura crontab: {e}")

    def _caricamento_riuscito(self, rows: list):
        self._caricato = True
        for b in self._btn_modifica:
            b.set_sensitive(True)
        self._popola(rows)

    def _scrivi_crontab(self):
        with self._write_lock:
            if not self._ssh:
                return
            if self._write_pending:
                # Un'altra modifica è arrivata mentre scrivevamo: segnala
                # che serve un secondo giro, altrimenti l'edit va perso.
                self._write_dirty = True
                return
            self._write_pending = True
            self._write_dirty = False
        try:
            text = _rows_to_crontab(self._rows)
            stdin, stdout, stderr = self._ssh.exec_command("crontab -", timeout=10)
            stdin.write(text.encode("utf-8", errors="surrogateescape"))
            stdin.channel.shutdown_write()
            rc = stdout.channel.recv_exit_status()
            err = stderr.read().decode("utf-8", errors="replace").strip()
            if rc != 0 or err:
                GLib.idle_add(self._set_status, f"✖ {err or f'crontab: exit {rc}'}")
            else:
                GLib.idle_add(self._set_status, "✔ Crontab salvato")
        except Exception as e:
            GLib.idle_add(self._set_status, f"✖ Salvataggio: {e}")
        finally:
            with self._write_lock:
                self._write_pending = False
                riscrivi = self._write_dirty
                self._write_dirty = False
            if riscrivi:
                threading.Thread(target=self._scrivi_crontab, daemon=True).start()

    def _chiudi(self):
        self._chiuso = True
        if self._ssh:
            try:
                self._ssh.close()
            except Exception as e:
                _get_log(__name__).debug("SSH connection close failed: %s", e)
            self._ssh = None

    # ------------------------------------------------------------------
    # UI update
    # ------------------------------------------------------------------

    def _popola(self, rows: list):
        self._rows = rows
        self._store.clear()
        cron_rows = [r for r in rows if "commento" not in r]
        for r in cron_rows:
            self._store.append([
                r.get("abilitata", True),
                r.get("min",  "*"), r.get("hour", "*"),
                r.get("dom",  "*"), r.get("mon",  "*"),
                r.get("dow",  "*"), r.get("cmd",  ""),
            ])
        self._set_status(t("cron.entries_count", n=len(cron_rows)))

    def _cron_rows(self) -> list:
        """Sottolista di _rows senza commenti puri."""
        return [r for r in self._rows if "commento" not in r]

    def _sel_idx_and_row(self) -> tuple:
        model, it = self._view.get_selection().get_selected()
        if it is None:
            return -1, None
        idx = model.get_path(it).get_indices()[0]
        cron = self._cron_rows()
        return (idx, cron[idx]) if idx < len(cron) else (-1, None)

    def _find_rows_index(self, cron_idx: int) -> int:
        """Converte indice in cron_rows → indice in self._rows."""
        ci = 0
        for i, r in enumerate(self._rows):
            if "commento" in r:
                continue
            if ci == cron_idx:
                return i
            ci += 1
        return -1

    # ------------------------------------------------------------------
    # Azioni
    # ------------------------------------------------------------------

    def _on_toggled(self, _cell, path_str):
        store_idx = int(path_str)
        it = self._store.get_iter_from_string(path_str)
        old = self._store.get_value(it, 0)
        self._store.set_value(it, 0, not old)
        cron = self._cron_rows()
        if store_idx < len(cron):
            cron[store_idx]["abilitata"] = not old
        threading.Thread(target=self._scrivi_crontab, daemon=True).start()

    def _on_add(self, _btn=None):
        if not self._caricato:
            return
        dlg = _CronEntryDialog(parent=self.get_toplevel())
        if dlg.run() == Gtk.ResponseType.OK:
            entry = dlg.get_entry()
            if entry["cmd"]:
                self._rows.append(entry)
                self._popola(self._rows)
                threading.Thread(target=self._scrivi_crontab, daemon=True).start()
        dlg.destroy()

    def _on_edit(self, _btn=None):
        if not self._caricato:
            return
        idx, row = self._sel_idx_and_row()
        if row is None:
            return
        dlg = _CronEntryDialog(parent=self.get_toplevel(), entry=row)
        if dlg.run() == Gtk.ResponseType.OK:
            nuovo = dlg.get_entry()
            ri = self._find_rows_index(idx)
            if ri >= 0:
                self._rows[ri] = nuovo
            self._popola(self._rows)
            threading.Thread(target=self._scrivi_crontab, daemon=True).start()
        dlg.destroy()

    def _on_delete(self, _btn=None):
        idx, row = self._sel_idx_and_row()
        if row is None:
            return
        schedule = f"{row['min']} {row['hour']} {row['dom']} {row['mon']} {row['dow']}"
        dlg = Gtk.MessageDialog(
            transient_for=self.get_toplevel(),
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=t("cron.delete_title"),
            secondary_text=f"{schedule}  {row['cmd']}"
        )
        if dlg.run() == Gtk.ResponseType.YES:
            ri = self._find_rows_index(idx)
            if ri >= 0:
                del self._rows[ri]
            self._popola(self._rows)
            threading.Thread(target=self._scrivi_crontab, daemon=True).start()
        dlg.destroy()
