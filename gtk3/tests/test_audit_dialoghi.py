"""test_audit_dialoghi.py - Dialoghi (sessione, rapidi, strumenti) con GTK reale."""

import os
import shutil
import time

import pytest
from gi.repository import Gdk, GLib, Gtk

import config_manager
import session_dialog
from session_dialog import SessionDialog


def gira(cond, secondi=5.0):
    fine = time.monotonic() + secondi
    while time.monotonic() < fine:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        if cond():
            return True
        time.sleep(0.01)
    return False


SSH = {"protocol": "ssh", "host": "h", "port": "22", "user": "u"}


@pytest.fixture
def casa(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir(mode=0o700)
    return tmp_path


@pytest.fixture
def sessione():
    aperti = []

    def _apri(nome="", **dati):
        dlg = SessionDialog(nome=nome, dati=dati or None)
        aperti.append(dlg)
        return dlg
    yield _apri
    for d in aperti:
        d.destroy()


class TestDialogoSessione:
    def test_chiave_fuori_da_ssh_non_viene_persa(self, casa, sessione):
        d = sessione("s", **SSH, private_key="/mnt/chiavi/id_lavoro")
        assert d.get_data()[1]["private_key"] == "/mnt/chiavi/id_lavoro"

    def test_chiave_omonima_in_ssh_non_sostituisce_quella_scelta(self, casa, sessione):
        (casa / ".ssh" / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        d = sessione("s", **SSH, private_key="/mnt/chiavi/id_rsa")
        assert d.get_data()[1]["private_key"] == "/mnt/chiavi/id_rsa"

    def test_chiave_in_ssh_viene_selezionata(self, casa, sessione):
        k = casa / ".ssh" / "id_rsa"
        k.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        d = sessione("s", **SSH, private_key=str(k))
        assert d.combo_chiavi.get_active_text() == "~/.ssh/id_rsa"
        assert d.get_data()[1]["private_key"] == str(k)

    def test_parametri_seriali_conservati(self, sessione):
        dati = {"protocol": "serial", "device": "/dev/ttyS1", "baud": "4800",
                "data_bits": "7", "parity": "Even", "stop_bits": "2"}
        out = sessione("s", **dati).get_data()[1]
        assert {k: out[k] for k in dati} == dati

    def test_campi_senza_controllo_conservati(self, sessione):
        out = sessione("s", **SSH, legacy_kex=True, legacy_cipher=True).get_data()[1]
        assert out["legacy_kex"] is True and out["legacy_cipher"] is True

    def test_profilo_credenziali_non_disponibile_conservato(self, sessione):
        out = sessione("s", **SSH, credential_profile="sparito").get_data()[1]
        assert out["credential_profile"] == "sparito"

    def test_client_non_installato_conservato(self, sessione):
        out = sessione("s", protocol="vnc", host="h", port="5900",
                       vnc_client="client-raro").get_data()[1]
        assert out["vnc_client"] == "client-raro"

    def test_chiudere_la_finestra_equivale_ad_annullare(self, sessione):
        d = sessione("s", **SSH)
        d.entry_host.set_text("modificato")
        GLib.idle_add(lambda: d.close() and False)
        assert d.run() == Gtk.ResponseType.CANCEL

    def test_chiudere_una_sessione_nuova_vuota(self, sessione):
        d = sessione()
        GLib.idle_add(lambda: d.close() and False)
        assert d.run() == Gtk.ResponseType.CANCEL

    def test_applica_salva_e_resta_aperto(self, sessione):
        d = sessione("s", **SSH)
        salvati = []
        d.on_applica = lambda: salvati.append(d.get_data())
        d.entry_host.set_text("nuovo")

        def _passi():
            d.response(Gtk.ResponseType.APPLY)
            GLib.idle_add(lambda: d.response(Gtk.ResponseType.CANCEL) and False)
            return False
        GLib.idle_add(_passi)
        assert d.run() == Gtk.ResponseType.CANCEL
        assert salvati[0][1]["host"] == "nuovo"

    def test_porta_del_modello_applicata(self, sessione):
        assert config_manager.save_profiles({
            "Modello": {**SSH, "host": "", "port": "2222", "is_template": True}})
        d = sessione()
        d.combo_template.set_active_id("Modello")
        assert d.entry_port.get_text() == "2222"
        d.combo_template.set_active_id("")
        assert d.get_data()[1]["template_name"] == ""

    @pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="ssh-keygen assente")
    def test_sovrascrittura_chiave(self, casa, sessione, monkeypatch):
        k = casa / ".ssh" / "id_x"
        k.write_text("vecchia")
        d = sessione("s", **SSH)
        msg = []
        monkeypatch.setattr(d, "_chiedi_testo", lambda *a: "id_x")
        monkeypatch.setattr(d, "_conferma", lambda m: True)
        monkeypatch.setattr(d, "_chiedi_password_dlg", lambda m: "")
        monkeypatch.setattr(d, "_alert", msg.append)
        d._genera_chiave_ssh()
        assert "PRIVATE KEY" in k.read_text(), msg
        assert (k.stat().st_mode & 0o777) == 0o600
        assert sorted(os.listdir(casa / ".ssh")) == ["id_x", "id_x.pub"]

    @pytest.mark.parametrize("modo", ["browser_int", "browser_ext", "term_int", "term_ext"])
    def test_modo_apertura_sftp_conservato(self, sessione, modo):
        out = sessione("s", protocol="file_transfer", ft_protocol="SFTP", host="h",
                       port="22", sftp_open_mode=modo, ftp_open_mode=modo).get_data()[1]
        assert (out["sftp_open_mode"], out["ftp_open_mode"]) == (modo, modo)

    def test_modifica_non_spezza_ereditarieta_dal_template(self, sessione):
        assert config_manager.save_profiles({
            "T": {**SSH, "is_template": True, "startup_cmd": "tmux"},
            "figlia": {"protocol": "ssh", "host": "f", "template_name": "T"}})
        p = config_manager.load_profiles()
        p["figlia"] = sessione("figlia", **p["figlia"]).get_data()[1]
        assert config_manager.save_profiles(p)
        p = config_manager.load_profiles()
        p["T"]["startup_cmd"] = "screen"
        assert config_manager.save_profiles(p)
        assert config_manager.load_profiles()["figlia"]["startup_cmd"] == "screen"


class TestRapidi:
    def _connessione(self, preparare):
        from quick_connect_dialog import QuickConnectDialog
        d = QuickConnectDialog(None)
        GLib.idle_add(lambda: preparare(d) and False)
        return d, d.run_and_get()

    def test_errore_non_chiude_e_non_perde_i_dati(self):
        visti = []

        def _passi(d):
            d._entry_user.set_text("mario")
            d.response(Gtk.ResponseType.OK)

            def _dopo():
                visti.append((d._lbl_err.get_text(), d._entry_user.get_text()))
                d._entry_host.set_text("srv")
                d.response(Gtk.ResponseType.OK)
                return False
            GLib.timeout_add(50, _dopo)
        _d, out = self._connessione(_passi)
        assert visti[0][0] and visti[0][1] == "mario"
        assert (out[2]["host"], out[2]["user"]) == ("srv", "mario")

    def test_solo_i_campi_del_protocollo_sono_visibili(self):
        import protocols
        visti = {}

        def _passi(d):
            for proto in ("ssh", "serial", "exec"):
                d._combo_proto.set_active(protocols.PROTOCOLS.index(proto))
                visti[proto] = (d._entry_host.get_visible(), d._entry_serial_dev.get_visible(),
                                d._entry_exec_cmd.get_visible(), d._chk_rdp_fs.get_mapped())
            d.response(Gtk.ResponseType.CANCEL)
        self._connessione(_passi)
        assert visti == {"ssh": (True, False, False, False), "serial": (False, True, False, False),
                         "exec": (False, False, True, False)}

    def test_invio_subito_dopo_la_digitazione(self):
        from quick_switcher_dialog import QuickSwitcherDialog
        assert config_manager.save_profiles({"alfa": dict(SSH), "zeta": dict(SSH)})
        aperte = []
        d = QuickSwitcherDialog(None, lambda n, _d: aperte.append(n))
        d._entry.set_text("zeta")
        ev = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        ev.keyval = Gdk.KEY_Return
        d._on_entry_key_press(d._entry, ev.key if hasattr(ev, "key") else ev)
        assert aperte == ["zeta"]


class TestStrumenti:
    def test_annulla_non_modifica_i_percorsi(self):
        from deps_dialog import DepsConfigDialog
        d = DepsConfigDialog()
        d._on_path_edited(None, "0", "/opt/ssh")
        d.destroy()
        assert "ssh" not in config_manager.load_settings()["tool_paths"]

    def test_aggiorna_non_chiude_la_verifica_del_gruppo(self):
        from group_health_dialog import GroupHealthDialog
        assert config_manager.save_profiles(
            {"r": {"protocol": "rdp", "host": "127.0.0.1", "port": "", "group": "g"}})
        d = GroupHealthDialog(None, "g")
        assert d._targets[0]["port"] == 3389
        risposte = []
        d.connect("response", lambda _d, r: risposte.append(r))
        btn = [b for b in d.get_action_area().get_children()
               if b.get_label() == session_dialog.t("ping_group.refresh")][0]
        for _ in range(3):
            btn.clicked()
        assert gira(lambda: d._lbl_status.get_text().startswith("✓"))
        assert risposte == [] and len(d._store) == 1
        d.destroy()

    def test_protocollo_dalla_porta(self):
        import port_scanner
        def proto(p):
            return port_scanner.profile_for_result({"host": "h", "port": p}, "auto")[1]["protocol"]
        assert [proto(p) for p in (22, 23, 3389, 5901, 8022)] == ["ssh", "telnet", "rdp", "vnc", "ssh"]

    def test_recenti_oltre_il_limite_restano_nel_menu(self):
        from tray_icon import session_menu_entries
        nomi = [f"S{i:02}" for i in range(12)]
        voci = session_menu_entries({n: dict(SSH) for n in nomi}, nomi, max_recent=8, max_total=20)
        assert sorted(v for k, v in voci if k == "session") == nomi

    def test_benvenuto_ignora_le_sessioni_eliminate(self):
        from welcome_widget import WelcomeWidget
        for i in range(12):
            config_manager.add_recent(f"via{i}", SSH)
        assert config_manager.save_profiles({"resta": dict(SSH)})
        config_manager.add_recent("resta", SSH)
        for i in range(12):
            config_manager.add_recent(f"via{i}", SSH)
        w = WelcomeWidget()
        w._popola_recenti()
        righe = [r for r in w._recent_list.get_children() if hasattr(r, "_pcm_nome")]
        assert [r._pcm_nome for r in righe] == ["resta"]
        w.destroy()

    def test_cluster_con_utente_speciale(self):
        from cluster_dialog import ClusterDialog
        d = ClusterDialog(None, {"s": {**SSH, "user": "a&b<c"}})
        assert d.get_cluster_plan()["s"]["hosts"] == ["h"]
        d.destroy()

    def test_password_con_tutte_le_classi(self):
        from password_tools import generate_password
        for _ in range(300):
            p = generate_password(8)
            assert any(c.isupper() for c in p) and any(c.islower() for c in p)
            assert any(c.isdigit() for c in p) and any(not c.isalnum() for c in p)

    def test_totp_accetta_i_separatori(self):
        from totp_manager import generate_totp, validate_secret
        assert validate_secret("JBSW-Y3DP-EHPK-3PXP")
        assert generate_totp("JBSW-Y3DP-EHPK-3PXP") == generate_totp("JBSWY3DPEHPK3PXP")


class TestServerFtp:
    def test_ogni_permesso_concede_solo_se_stesso(self):
        from ftp_server_dialog import _calcola_permessi
        no = {"perm_read": False}
        assert _calcola_permessi({"perm_read": True}) == "elr"
        assert _calcola_permessi({**no, "perm_write": True}) == "elaw"
        assert _calcola_permessi({**no, "perm_delete": True}) == "eld"
        assert _calcola_permessi({**no, "perm_rename": True}) == "elf"
        assert _calcola_permessi({**no, "perm_mkdir": True}) == "elm"

    def test_avvio_accesso_e_arresto(self, tmp_path):
        pytest.importorskip("pyftpdlib")
        import ftplib
        import socket
        import threading
        import ftp_server_dialog as fs
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            porta = s.getsockname()[1]
        radice = tmp_path / "ftp"
        radice.mkdir()
        (radice / "x.txt").write_text("ciao")
        d = fs.FtpServerDialog()
        d.spin_porta.set_value(porta)
        d._utenti.append({"tipo": "named", "nome": "u", "password": "p",
                          "cartella": str(radice), "perm_read": True, "perm_write": True})
        d._on_avvia()
        assert gira(lambda: d.lbl_url.get_text())
        assert d.lbl_url.get_text() == f"ftp://127.0.0.1:{porta}"
        esito = []

        def _cliente():
            f = ftplib.FTP()
            f.connect("127.0.0.1", porta, timeout=5)
            f.login("u", "p")
            esito.append(f.nlst())
            try:
                f.delete("x.txt")
            except ftplib.error_perm:
                esito.append("negato")
            f.close()
        th = threading.Thread(target=_cliente)
        th.start()
        assert gira(lambda: not th.is_alive(), 8)
        assert esito == [["x.txt"], "negato"]
        # Porta occupata: l'errore deve restare visibile.
        d2 = fs.FtpServerDialog()
        d2.spin_porta.set_value(porta)
        d2._utenti = d._utenti
        d2._on_avvia()
        assert gira(lambda: d2._in_errore)
        gira(lambda: False, 0.3)
        assert fs.t("ftp.status_error") in d2.lbl_stato.get_text()
        d2.destroy()
        d.destroy()
        assert gira(lambda: not d._server_thread.is_alive())
        gira(lambda: False, 0.1)


class TestImport:
    def test_putty(self, tmp_path):
        import importer
        (tmp_path / "Uffic%E8%20100%25").write_text(
            "HostName=h\nProtocol=ssh\nPublicKeyFile=/k/100%x\nPortNumber=2222\n")
        (tmp_path / "Console").write_text(
            "Protocol=serial\nSerialLine=/dev/ttyUSB3\nSerialSpeed=38400\n")
        p = importer.importa_putty(str(tmp_path))
        assert p["Console"]["device"] == "/dev/ttyUSB3" and p["Console"]["baud"] == "38400"
        altro = next(v for k, v in p.items() if k.endswith("100%"))
        assert altro["private_key"] == "/k/100%x" and altro["port"] == "2222"

    def test_rdm_json_con_null(self, tmp_path):
        import json
        import importer
        f = tmp_path / "x.json"
        f.write_text(json.dumps({"Connections": [
            {"ConnectionType": 77, "Name": "a", "Group": None, "Description": None,
             "Terminal": {"Host": "h", "HostPort": None, "Username": None}},
            {"ConnectionType": 1, "Name": "r", "Url": "w", "Port": None, "RDP": None},
            {"ConnectionType": 76, "Name": "t", "Terminal": {"Host": "g"}}]}))
        assert importer.unisci_in_pcm(importer.importa_rdm(str(f)))[0] == 3
        p = config_manager.load_profiles()
        assert (p["a"]["port"], p["r"]["port"], p["t"]["protocol"]) == ("22", "3389", "ssh")

    def test_mremoteng_andata_e_ritorno(self, tmp_path):
        import exporter
        import importer
        testo, _n = exporter.esporta_mremoteng({
            "ser": {"protocol": "serial", "device": "/dev/ttyS4", "baud": "57600"},
            "tls": {"protocol": "file_transfer", "ft_protocol": "FTPS", "host": "f", "port": "21"},
            "win": {"protocol": "rdp", "host": "w"}})
        f = tmp_path / "c.xml"
        f.write_text(testo)
        p = importer.importa_mremoteng(str(f))
        assert (p["ser"]["device"], p["ser"]["baud"]) == ("/dev/ttyS4", "57600")
        assert p["tls"]["ft_protocol"] == "FTPS"
        assert p["win"]["port"] == "3389"

    def test_salvataggio_fallito_segnalato(self, monkeypatch):
        import importer
        monkeypatch.setattr(config_manager, "save_profiles", lambda p: False)
        with pytest.raises(OSError):
            importer.unisci_in_pcm({"a": dict(SSH)})

    def test_export_segue_i_collegamenti(self, tmp_path):
        import exporter
        vero = tmp_path / "vero"
        vero.write_text("x")
        link = tmp_path / "config"
        link.symlink_to(vero)
        exporter.esporta_su_file("nuovo", link)
        assert link.is_symlink() and vero.read_text() == "nuovo"

    def test_export_chiave_con_spazi(self):
        import exporter
        testo, _n = exporter.esporta_ssh_config({"a": {**SSH, "private_key": "/k/la mia"}})
        assert 'IdentityFile "/k/la mia"' in testo
