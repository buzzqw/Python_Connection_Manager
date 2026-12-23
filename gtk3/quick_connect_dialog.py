"""
quick_connect_dialog.py - Quick connect dialog for PCM (GTK3)

Gtk.Dialog that lets the user pick a protocol, host, port, username and password
without saving a session.  Returns the connection data tuple or None.
Includes an expandable advanced options section with protocol-specific fields.
"""

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from translations import t
import protocols


class QuickConnectDialog(Gtk.Dialog):
    def __init__(self, parent):
        super().__init__(
            title=t("quickconn.title"), transient_for=parent,
            modal=True, destroy_with_parent=True,
        )
        self.set_default_size(460, 0)

        area = self.get_content_area()
        area.set_spacing(8)
        area.set_margin_start(16)
        area.set_margin_end(16)
        area.set_margin_top(12)
        area.set_margin_bottom(8)

        lbl = Gtk.Label()
        lbl.set_markup(f"<b>{t('quickconn.title')}</b>\n<small>{t('quickconn.subtitle')}</small>")
        lbl.set_xalign(0.0)
        area.pack_start(lbl, False, False, 0)

        self._grid = Gtk.Grid()
        self._grid.set_row_spacing(6)
        self._grid.set_column_spacing(8)
        self._row = 0

        def _nascondibile(*widgets):
            """show_all() non deve far riapparire le righe nascoste."""
            for w in widgets:
                w.show_all()
                w.set_no_show_all(True)

        def _add_row(label, widget):
            lbl = Gtk.Label(label=label)
            lbl.set_xalign(1.0)
            self._grid.attach(lbl, 0, self._row, 1, 1)
            self._grid.attach(widget, 1, self._row, 1, 1)
            self._row += 1
            _nascondibile(lbl, widget)
            return (lbl, widget)

        self._combo_proto = Gtk.ComboBoxText()
        for k in protocols.PROTOCOLS:
            self._combo_proto.append_text(protocols.PROTO_LABEL[k])
        self._combo_proto.set_active(0)
        self._combo_proto.set_hexpand(True)

        self._entry_host = Gtk.Entry()
        self._entry_host.set_hexpand(True)
        self._entry_host.set_placeholder_text("hostname / IP")

        self._entry_port = Gtk.Entry()
        self._entry_port.set_text("22")
        self._entry_port.set_width_chars(6)

        self._entry_user = Gtk.Entry()
        self._entry_user.set_hexpand(True)

        self._entry_pass = Gtk.Entry()
        self._entry_pass.set_visibility(False)
        self._entry_pass.set_hexpand(True)

        # Rows base
        self._row_proto = _add_row(t("quickconn.proto_lbl"), self._combo_proto)
        self._row_host  = _add_row(t("quickconn.host_lbl"), self._entry_host)
        self._row_port  = _add_row(t("quickconn.port_lbl"), self._entry_port)
        self._row_user  = _add_row(t("quickconn.user_lbl"), self._entry_user)
        self._row_pass  = _add_row(t("quickconn.pass_lbl"), self._entry_pass)

        area.pack_start(self._grid, False, False, 0)

        # ── Opzioni avanzate (expander) ────────────────────────────────
        exp = Gtk.Expander(label=t("quickconn.advanced"))
        exp.set_margin_top(4)
        adv = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        adv.set_margin_start(8)
        adv.set_margin_end(8)
        adv.set_margin_top(4)
        adv.set_margin_bottom(4)

        def _adv_add(label, widget):
            riga = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            if label:
                riga.pack_start(Gtk.Label(label=label), False, False, 0)
            riga.pack_start(widget, True, True, 0)
            adv.pack_start(riga, False, False, 0)
            _nascondibile(riga)
            return riga

        # SSH / SFTP
        self._entry_ssh_pkey = Gtk.Entry()
        self._entry_ssh_pkey.set_placeholder_text("~/.ssh/id_ed25519")
        self._adv_pkey = _adv_add(t("sd.private_key"), self._entry_ssh_pkey)

        # RDP
        self._chk_rdp_fs = Gtk.CheckButton(label=t("sd.rdp.fullscreen"))
        self._chk_rdp_fs.set_active(True)
        self._adv_rdp_fs = _adv_add("", self._chk_rdp_fs)

        # VNC
        self._chk_vnc_internal = Gtk.CheckButton(label=t("sd.vnc.novnc"))
        self._adv_vnc_int = _adv_add("", self._chk_vnc_internal)

        # Seriale
        self._entry_serial_dev = Gtk.Entry()
        self._entry_serial_dev.set_text("/dev/ttyUSB0")
        self._row_serial_dev = _add_row(t("sd.serial.device"), self._entry_serial_dev)

        self._combo_serial_baud = Gtk.ComboBoxText()
        for b in ["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"]:
            self._combo_serial_baud.append_text(b)
        self._combo_serial_baud.set_active(4)
        self._row_serial_baud = _add_row(t("sd.serial.baud"), self._combo_serial_baud)

        # Exec
        self._entry_exec_cmd = Gtk.Entry()
        self._entry_exec_cmd.set_placeholder_text("htop")
        self._row_exec_cmd = _add_row(t("sd.exec.cmd"), self._entry_exec_cmd)

        self._exp = exp
        exp.add(adv)
        area.pack_start(exp, False, False, 0)
        _nascondibile(exp)

        self._lbl_err = Gtk.Label(label="")
        self._lbl_err.set_xalign(0.0)
        area.pack_start(self._lbl_err, False, False, 0)

        btn_conn = self.add_button(t("quickconn.connect"), Gtk.ResponseType.OK)
        btn_conn.get_style_context().add_class("suggested-action")
        self.add_button(t("dialog.cancel"), Gtk.ResponseType.CANCEL)

        # Invio in un campo = Connetti
        self.set_default_response(Gtk.ResponseType.OK)
        for e in (self._entry_host, self._entry_port, self._entry_user,
                  self._entry_pass, self._entry_ssh_pkey, self._entry_serial_dev,
                  self._entry_exec_cmd):
            e.set_activates_default(True)

        self._combo_proto.connect("changed", self._on_proto_changed)
        self._on_proto_changed(self._combo_proto)

    def _on_proto_changed(self, combo):
        proto = protocols.PROTOCOLS[combo.get_active()]
        is_net = proto not in ("serial", "exec")
        is_serial = proto == "serial"
        is_exec = proto == "exec"
        is_ssh = proto in ("ssh", "mosh", "file_transfer")
        is_rdp = proto == "rdp"
        is_vnc = proto == "vnc"

        def _mostra(widgets, visibile):
            for w in widgets:
                w.set_visible(visibile)

        for riga in (self._row_host, self._row_port, self._row_user, self._row_pass):
            _mostra(riga, is_net)
        for riga in (self._row_serial_dev, self._row_serial_baud):
            _mostra(riga, is_serial)
        _mostra(self._row_exec_cmd, is_exec)

        self._adv_pkey.set_visible(is_ssh)
        self._adv_rdp_fs.set_visible(is_rdp)
        self._adv_vnc_int.set_visible(is_vnc)
        self._exp.set_visible(is_ssh or is_rdp or is_vnc)

        if combo.get_active() >= 0:
            default = protocols.DEFAULT_PORT.get(proto, "")
            self._entry_port.set_text(default)
        self.resize(460, 1)      # si adatta alle righe rimaste

    def _errore(self, proto: str) -> str:
        """Messaggio per il primo dato mancante o non valido, "" se va bene."""
        if proto == "serial":
            return "" if self._entry_serial_dev.get_text().strip() else t("quickconn.no_field", field=t("sd.serial.device"))
        if proto == "exec":
            return "" if self._entry_exec_cmd.get_text().strip() else t("quickconn.no_field", field=t("sd.exec.cmd"))
        if not self._entry_host.get_text().strip():
            self._entry_host.grab_focus()
            return t("quickconn.no_host")
        porta = self._entry_port.get_text().strip()
        if porta and not (porta.isdecimal() and 1 <= int(porta) <= 65535):
            self._entry_port.grab_focus()
            return t("sd.val.port_range")
        return ""

    def run_and_get(self):
        self.show_all()
        while True:
            if self.run() != Gtk.ResponseType.OK:
                self.destroy()
                return None
            proto = protocols.PROTOCOLS[max(0, self._combo_proto.get_active())]
            errore = self._errore(proto)
            if not errore:
                break
            # Il dialogo resta aperto: quanto già scritto non va perso.
            self._lbl_err.set_markup(
                f"<span foreground='red'>{GLib.markup_escape_text(errore)}</span>")

        proto_lbl = protocols.PROTO_LABEL.get(proto, proto)
        host = self._entry_host.get_text().strip()

        dati = {
            "protocol": proto,
            "host": host,
            "port": self._entry_port.get_text().strip(),
            "user": self._entry_user.get_text().strip(),
            "password": self._entry_pass.get_text(),
            "sftp_browser": False,
        }

        if proto in ("ssh", "mosh", "file_transfer"):
            pkey = self._entry_ssh_pkey.get_text().strip()
            if pkey:
                dati["private_key"] = pkey
        if proto == "rdp":
            dati["fullscreen"] = self._chk_rdp_fs.get_active()
        if proto == "vnc":
            dati["vnc_internal"] = self._chk_vnc_internal.get_active()
        if proto == "serial":
            dati["device"] = self._entry_serial_dev.get_text().strip()
            dati["baud"] = self._combo_serial_baud.get_active_text() or "115200"
            nome_tab = f"{proto_lbl}: {dati['device']}"
        elif proto == "exec":
            dati["exec_cmd"] = self._entry_exec_cmd.get_text().strip()
            nome_tab = f"Exec: {dati['exec_cmd'][:30]}" if dati["exec_cmd"] else "Exec"
        else:
            nome_tab = f"{proto_lbl}: {host}"

        self.destroy()
        return proto, nome_tab, dati
