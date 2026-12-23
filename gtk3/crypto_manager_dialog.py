import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

import os

import config_manager
from translations import t
from crypto_manager import is_enabled, setup, change_password, disable


class CryptoManagerDialog(Gtk.Dialog):
    def __init__(self, parent=None):
        super().__init__(
            title=t("crypto.custom.title"),
            transient_for=parent,
            modal=True,
            destroy_with_parent=True
        )
        self.set_default_size(400, 0)
        self._init_ui()
        self.show_all()

    def _init_ui(self):
        area = self.get_content_area()
        area.set_spacing(10)
        area.set_margin_start(16)
        area.set_margin_end(16)
        area.set_margin_top(16)
        area.set_margin_bottom(16)

        self.attiva = is_enabled()

        lbl = Gtk.Label()
        lbl.set_xalign(0.0)
        area.pack_start(lbl, False, False, 0)

        self.entry_pwd1 = Gtk.Entry()
        self.entry_pwd1.set_visibility(False)
        area.pack_start(self.entry_pwd1, False, False, 0)

        self.entry_pwd2 = Gtk.Entry()
        self.entry_pwd2.set_visibility(False)

        # La password master non è recuperabile: un errore di battitura
        # renderebbe illeggibili tutte le credenziali.
        self.entry_conferma = Gtk.Entry()
        self.entry_conferma.set_visibility(False)
        self.entry_conferma.set_placeholder_text(t("crypto.custom.confirm_ph"))

        if not self.attiva:
            lbl.set_markup(f"<b>{t('crypto.custom.disabled_title')}</b>\n{t('crypto.custom.disabled_desc')}")
            self.entry_pwd1.set_placeholder_text(t("crypto.custom.new_pwd_ph"))
        else:
            lbl.set_markup(f"<b>{t('crypto.custom.active_title')}</b>\n{t('crypto.custom.active_desc')}")
            self.entry_pwd1.set_placeholder_text(t("crypto.custom.old_pwd_ph"))
            self.entry_pwd2.set_placeholder_text(t("crypto.custom.new_pwd_opt_ph"))
            area.pack_start(self.entry_pwd2, False, False, 0)
        area.pack_start(self.entry_conferma, False, False, 0)
        for entry in (self.entry_pwd1, self.entry_pwd2, self.entry_conferma):
            entry.set_activates_default(True)

        self.add_button(t("sd.cancel"), Gtk.ResponseType.CANCEL)
        btn_ok = self.add_button(t("crypto.custom.btn_apply"), Gtk.ResponseType.OK)
        btn_ok.get_style_context().add_class("suggested-action")
        self.set_default_response(Gtk.ResponseType.OK)

    def run(self):
        resp = super().run()
        if resp == Gtk.ResponseType.OK and self.entry_pwd1.get_text():
            try:
                ok, messaggio = self._applica()
            except Exception as e:
                ok, messaggio = False, t("crypto.custom.msg_failed", e=e)
            self._mostra_msg(
                t("crypto.custom.success") if ok else t("crypto.custom.error"), messaggio)
        return resp

    def _applica(self) -> tuple[bool, str]:
        """Esegue l'operazione richiesta. Ritorna (riuscita, messaggio)."""
        p1 = self.entry_pwd1.get_text()
        p2 = self.entry_pwd2.get_text() if self.attiva else ""
        conferma = self.entry_conferma.get_text()

        nuova = p2 if self.attiva else p1
        if nuova != conferma and (nuova or conferma):
            return False, t("crypto.custom.msg_mismatch")

        if not self.attiva:
            setup(p1)
            messaggio = t("crypto.custom.msg_enabled")
            cartella = os.path.join(os.path.dirname(config_manager.SESSIONS_FILE), "backups")
            if os.path.isdir(cartella) and os.listdir(cartella):
                messaggio += "\n\n" + t("crypto.custom.backup_note", path=cartella)
            return True, messaggio
        if p2:
            ok = change_password(p1, p2)
            return ok, t("crypto.custom.msg_changed" if ok else "crypto.custom.msg_wrong_old")
        ok = disable(p1)
        return ok, t("crypto.custom.msg_disabled" if ok else "crypto.custom.msg_wrong")

    def _mostra_msg(self, titolo, testo):
        m_type = Gtk.MessageType.INFO if titolo == t("crypto.custom.success") else Gtk.MessageType.ERROR
        dlg = Gtk.MessageDialog(
            transient_for=self, modal=True, message_type=m_type,
            buttons=Gtk.ButtonsType.OK, text=titolo
        )
        dlg.format_secondary_text(testo)
        dlg.run()
        dlg.destroy()
