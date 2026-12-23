"""test_audit_finestra.py - Finestra principale, tunnel e terminale (GTK reale)."""

import csv
import os
import signal
import subprocess
import sys
import time

import pytest
from gi.repository import Gio, Gtk

import PCM
import config_manager
import session_command
import tunnel_manager as tm
from terminal_widget import TerminalWidget


def gira(cond, secondi=5.0):
    """Fa girare il main loop finche' cond() e' vera."""
    fine = time.monotonic() + secondi
    while time.monotonic() < fine:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        if cond():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture(scope="module")
def app():
    a = Gtk.Application(application_id=None, flags=Gio.ApplicationFlags.NON_UNIQUE)
    a.register(None)
    return a


@pytest.fixture
def win(monkeypatch, app):
    monkeypatch.setattr(PCM.MainWindow, "_startup_chain", lambda self, step: False)
    monkeypatch.setattr(PCM.MainWindow, "_setup_tray", lambda self: None)
    w = PCM.MainWindow(app)
    w.avvisi = []
    monkeypatch.setattr(w, "_warn", w.avvisi.append)
    yield w
    for nb in (w._notebook, w._notebook2):
        for i in range(nb.get_n_pages()):
            w._libera_risorse(nb.get_nth_page(i))
    for e in w._parcheggiate:
        w._libera_risorse(e["widget"])
    w.destroy()


def salva(**profili):
    assert config_manager.save_profiles(profili)


SSH = {"protocol": "ssh", "host": "h", "port": "22", "user": "u"}


class TestConnessione:
    def test_utente_e_porta_della_uri_prevalgono(self, win, monkeypatch):
        salva(srv=dict(SSH))
        aperte = []
        monkeypatch.setattr(win, "_apri_protocollo", lambda p, n, d: aperte.append(d))
        win.apri_da_cli("ssh://alice@srv:2222")
        assert (aperte[0]["user"], aperte[0]["port"]) == ("alice", "2222")
        assert "_uri_override" not in aperte[0]
        assert config_manager.load_profiles()["srv"]["user"] == "u"

    def test_pre_cmd_terminale_non_eseguito_due_volte(self, win, monkeypatch, tmp_path):
        out = tmp_path / "n"
        salva(srv=dict(SSH, pre_cmd=f"echo x >> {out}"))
        aperte = []
        monkeypatch.setattr(win, "_apri_protocollo", lambda p, n, d: aperte.append(d))
        win._on_connetti(None, "srv", config_manager.load_profiles()["srv"])
        assert gira(lambda: aperte)
        assert not out.exists()
        assert session_command.build_command(aperte[0])[0].startswith("echo x")

    def test_pre_cmd_fallito_blocca_la_connessione(self, win, monkeypatch):
        salva(srv={"protocol": "rdp", "host": "h", "pre_cmd": "cd / && exit 3"})
        aperte = []
        monkeypatch.setattr(win, "_apri_protocollo", lambda p, n, d: aperte.append(d))
        win._on_connetti(None, "srv", config_manager.load_profiles()["srv"])
        assert gira(lambda: win.avvisi)
        assert "exit code 3" in win.avvisi[0] and not aperte

    @pytest.mark.parametrize("modo,atteso", [
        ("term_int", "terminale"), ("browser_int", "sftp"), ("Internal browser", "sftp")])
    def test_modalita_sftp_rispettata(self, win, monkeypatch, modo, atteso):
        aperte = []
        monkeypatch.setattr(win, "_apri_terminale", lambda n, d: aperte.append("terminale"))
        monkeypatch.setattr(win, "_apri_sftp", lambda n, d: aperte.append("sftp"))
        win._apri_protocollo("file_transfer", "x", {
            "protocol": "file_transfer", "ft_protocol": "SFTP", "host": "h",
            "sftp_open_mode": modo})
        assert aperte == [atteso]

    def test_plugin_con_client_esterno(self, win, monkeypatch):
        monkeypatch.setattr(PCM, "pcm_create_widget", lambda *a: None)
        monkeypatch.setattr(PCM, "pcm_build_command", lambda *a: ("true", "external"))
        avviati = []
        monkeypatch.setattr(TerminalWidget, "avvia", lambda self, c, env_extra=None: avviati.append(c))
        win._apri_protocollo_plugin("spice", "vm", {"protocol": "spice", "host": "h"})
        assert avviati and avviati[0].startswith("true;")
        assert not win.avvisi

    def test_gateway_non_instrada_il_pannello_sftp_al_pc_locale(self):
        d = {"protocol": "rdp", "host": "vm", "port": "3389", "sftp_browser": True,
             "_gateway_local_port": "4000", "_gateway_target_host": "vm",
             "_gateway_target_port": "3389"}
        inoltrati = PCM.MainWindow._apply_ssh_gateway(d)
        assert inoltrati["host"] == "127.0.0.1" and not inoltrati["sftp_browser"]
        originali = PCM.MainWindow._dati_senza_gateway(inoltrati)
        assert (originali["host"], originali["port"]) == ("vm", "3389")

    def test_mac_wol_incompleto(self, win):
        assert "MAC" in win._invia_wol("AA:BB:CC", 0)


class TestSchede:
    def _scheda(self, win, nome="s", paned=False, reconnect=False):
        tw = TerminalWidget()
        page = tw
        if paned:
            page = Gtk.Paned()
            page.pack1(tw, True, True)
            page.pack2(Gtk.Label(), False, False)
        page._pcm_dati = dict(SSH, term_confirm_close=False)
        if reconnect:
            tw.riconnessioni = 0
            def _r():
                tw.riconnessioni += 1
            tw._pcm_reconnect = _r
            tw._pcm_reconnect_delay = 0
        page.show_all()
        win._append_tab(page, nome)
        return page, tw

    def test_home_resta_prima(self, win):
        page, _ = self._scheda(win)
        win._notebook.reorder_child(page, 0)
        assert isinstance(win._notebook.get_nth_page(0), PCM.WelcomeWidget)

    @pytest.mark.parametrize("paned", [False, True])
    def test_chiudere_annulla_la_riconnessione(self, win, paned):
        page, tw = self._scheda(win, paned=paned, reconnect=True)
        tw._pcm_reconnect_delay = 1
        win._on_processo_terminato(tw)
        assert tw._pcm_reconnect_timer
        win._chiudi_tab(page)
        assert not tw._pcm_reconnect_timer
        gira(lambda: False, 1.3)
        assert tw.riconnessioni == 0

    def test_parcheggiata_con_pannello_segnala_la_fine(self, win):
        page, tw = self._scheda(win, paned=True)
        win._parcheggia_tab(win._notebook, win._notebook.page_num(page))
        win._on_processo_terminato(tw)
        assert win._parcheggiate[0]["nome"].startswith("✖")

    def test_parcheggiata_si_riconnette(self, win):
        page, tw = self._scheda(win, reconnect=True)
        win._parcheggia_tab(win._notebook, win._notebook.page_num(page))
        win._on_processo_terminato(tw)
        assert gira(lambda: tw.riconnessioni == 1)

    def test_chiudere_parcheggiata_ferma_il_gateway(self, win):
        page, _ = self._scheda(win)
        fermati = []
        page._pcm_dati["_gateway_tunnel"] = type(
            "P", (), {"terminate": lambda self: fermati.append(1)})()
        win._libera_risorse(page)
        assert fermati == [1]

    def test_ripristino_per_nome(self, win, monkeypatch):
        # Due profili sullo stesso host: solo il nome li distingue.
        salva(a=dict(SSH), b=dict(SSH))
        s = config_manager.load_settings()
        s["_restore_sessions"] = [dict(SSH, nome="a")]
        config_manager.save_settings(s)
        aperte = []
        monkeypatch.setattr(win, "_on_connetti", lambda p, n, d: aperte.append(n))
        win._ripristina_sessioni()
        assert gira(lambda: aperte)
        assert aperte == ["a"]


class TestProfili:
    def test_duplicare_due_volte_non_sovrascrive(self, win):
        salva(srv=dict(SSH))
        win._on_duplica_sessione(None, "srv")
        win._on_duplica_sessione(None, "srv")
        assert set(config_manager.load_profiles()) == {"srv", "srv (copia)", "srv (copia) 2"}

    def test_salvataggio_fallito_segnalato(self, win, monkeypatch):
        salva(srv=dict(SSH))
        monkeypatch.setattr(config_manager, "save_profiles", lambda p: False)
        win._on_elimina_sessione(None, "srv")
        assert win.avvisi

    def test_annullare_lo_sblocco_non_chiude_dopo_il_blocco_automatico(self, win, monkeypatch):
        class Dlg:
            def __init__(self, parent): pass
            def run(self): return Gtk.ResponseType.CANCEL
            def get_password(self): return ""
            def destroy(self): pass
        chiuse = []
        monkeypatch.setattr(PCM, "_CryptoUnlockDialog", Dlg)
        monkeypatch.setattr(win, "get_application",
                            lambda: type("A", (), {"quit": lambda self: chiuse.append(1)})())
        win._gia_sbloccato = True
        win._esegui_unlock_dialog()
        assert not chiuse
        win._gia_sbloccato = False
        win._esegui_unlock_dialog()
        assert chiuse == [1]

    def test_selezione_cluster_sopravvive_al_filtro(self, win):
        dlg = PCM._SessionPickerDialog(win, {"alfa": dict(SSH), "beta": dict(SSH)})
        dlg._on_toggle(None, 0, dlg._store)
        dlg._rebuild("beta")
        dlg._on_toggle(None, 0, dlg._store)
        assert dlg.get_selected() == ["alfa", "beta"]
        dlg.destroy()


class TestComandi:
    def test_legacy_hostkey_accettato_dall_ssh_installato(self):
        cmd, _ = session_command.build_command(dict(SSH, legacy_hostkey=True))
        opzione = cmd.split("HostKeyAlgorithms=")[1].split()[0]
        try:
            r = subprocess.run(["ssh", "-F", "none", "-G", "-o",
                                f"HostKeyAlgorithms={opzione}", "h"], capture_output=True)
        except FileNotFoundError:
            pytest.skip("ssh assente")
        assert r.returncode == 0, r.stderr

    def test_ipv6_tra_quadre(self):
        d = dict(SSH, host="fe80::1", jump_host="2001:db8::2")
        assert "[2001:db8::2]:22" in session_command.build_command(d)[0]
        assert session_command._build_sftp(d) == "sftp://u@[fe80::1]:22"
        from rdp_widget import build_rdp_args
        assert "/v:[fe80::1]:3389" in build_rdp_args(
            {"host": "fe80::1"}, "xfreerdp3", exe="xfreerdp3", freerdp_ver=3)


class TestTerminale:
    @pytest.fixture
    def term(self, monkeypatch):
        class FakeVte:
            def connect(self, _segnale, cb):
                self.nuovo_output = cb
                return 1
            def disconnect(self, *a): pass
            def feed_child(self, data): inviati.append(data.decode().strip())
        inviati = []
        w = TerminalWidget()
        w._vte = FakeVte()
        w._pid = 0
        w._stato_terminato = False
        w.inviati = inviati
        w.testo = ""
        monkeypatch.setattr(w, "_testo_recente", lambda righe=20: w.testo)
        return w

    def test_regole_utente_attive_dopo_il_login(self, term):
        term.testo = "user@host:~$ "
        term.imposta_credenziali(password="segreta", expect_rules=[
            {"pattern": "Continuare\\?", "command": "si", "delay": 0.05}])
        term.testo = "u@h's password: "      # prompt tardivo: niente password
        term._vte.nuovo_output(None)
        assert not gira(lambda: term.inviati, 0.4)
        term.testo = "Continuare?"
        term._vte.nuovo_output(None)
        assert gira(lambda: term.inviati == ["si"], 2)

    def test_regola_utente_inviata_con_ritardo(self, term):
        term.testo = "Continuare?"
        term.imposta_expect([{"pattern": "Continuare\\?", "command": "si", "delay": 0.3}])
        assert term.inviati == []
        assert gira(lambda: term.inviati == ["si"], 2)

    def test_regex_non_valida_non_blocca(self, term):
        term.imposta_expect([{"pattern": "(", "command": "x"}])
        assert term._expect_cleanup is None


class TestTunnel:
    TUN = {"nome": "t", "tipo": "Locale (-L)", "ssh_user": "u", "ssh_host": "h",
           "ssh_port": "22", "local_port": "15999", "remote_host": "db", "remote_port": "5432"}

    @pytest.fixture(autouse=True)
    def _pulisci(self):
        tm._active_procs.clear()
        yield
        tm._active_procs.clear()

    def _finto_ssh(self, args):
        """Processo innocuo la cui riga di comando e' quella indicata."""
        return subprocess.Popen(
            ["bash", "-c", 'exec -a ssh "$0" -c "import time; time.sleep(30)" "$@"',
             sys.executable, *args], start_new_session=True)

    def test_pid_riusato_non_adottato_ne_ucciso(self):
        estraneo = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            config_manager.save_tunnels([dict(self.TUN, pid=estraneo.pid)])
            tm.reattach_tunnels()
            assert tm._active_procs == {}
            assert config_manager.load_tunnels()[0]["pid"] is None
            assert estraneo.poll() is None
        finally:
            os.killpg(estraneo.pid, signal.SIGKILL)
            estraneo.wait()

    @pytest.mark.parametrize("tipo", ["Locale (-L)", "Remoto (-R)", "Proxy SOCKS (-D)"])
    def test_tunnel_vero_riagganciato(self, tipo):
        tun = dict(self.TUN, tipo=tipo)
        p = self._finto_ssh(tm.TunnelManagerDialog._build_cmd(tun)[1:])
        try:
            assert gira(lambda: tm._e_nostro_tunnel(p.pid, tun), 3)
            assert not tm._e_nostro_tunnel(p.pid, dict(tun, ssh_host="altro"))
            config_manager.save_tunnels([dict(tun, pid=p.pid)])
            tm.reattach_tunnels()
            assert tm._active_procs[0].pid == p.pid
            tm.stop_tunnel(0)
            assert p.wait(timeout=5) is not None
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()

    def test_zombie_non_e_vivo(self):
        p = subprocess.Popen(["true"])
        try:
            assert gira(lambda: not tm._proc_vivo(p.pid), 3)
        finally:
            p.wait()

    def test_eliminare_scala_gli_indici(self):
        config_manager.save_tunnels([dict(self.TUN, nome=n) for n in "abc"])
        dlg = tm.TunnelManagerDialog()
        vivo = tm._PidProxy(os.getpid())
        tm._active_procs[2] = vivo
        dlg._elimina_idx(0)
        assert tm._active_procs == {1: vivo}
        tm._active_procs.clear()
        dlg.destroy()

    @pytest.mark.parametrize("campo", [{"local_port": "abc"}, {"password": "ENC:xyz"}])
    def test_dati_non_validi_errore_leggibile(self, monkeypatch, campo):
        monkeypatch.setattr(config_manager, "load_tunnels", lambda: [dict(self.TUN, **campo)])
        ok, err = tm.start_tunnel(0)
        assert not ok and err


def test_audit_csv_esportato_dal_dialogo(win, monkeypatch, tmp_path):
    imp = config_manager.load_settings()
    imp.setdefault("general", {})["audit_log_enabled"] = True
    config_manager.save_settings(imp)
    config_manager.audit_append({"ts": "t", "session": "s", "host": "h",
                                 "proto": "ssh", "duration": 1, "status": "ok"})
    out = tmp_path / "a.csv"

    class Scelta:
        def __init__(self, **k): pass
        def add_button(self, *a): pass
        def set_current_name(self, n): pass
        def run(self): return Gtk.ResponseType.OK
        def get_filename(self): return str(out)
        def destroy(self): pass

    def run(dlg):
        def cerca(w):
            if isinstance(w, Gtk.Button) and w.get_label() == PCM.t("audit.export_csv"):
                w.clicked()
            elif isinstance(w, Gtk.Container):
                for c in w.get_children():
                    cerca(c)
        cerca(dlg)
    monkeypatch.setattr(PCM.Gtk, "FileChooserDialog", Scelta)
    monkeypatch.setattr(PCM.Gtk.Dialog, "run", run)
    win._on_audit_log()
    with open(out, newline="") as f:
        assert next(csv.DictReader(f))["session"] == "s"


def test_aws_ssm_comando_con_apici():
    import importlib.util
    import json
    import shlex
    path = os.path.join(os.path.dirname(PCM.__file__), "plugins/builtins/aws_ssm/__init__.py")
    spec = importlib.util.spec_from_file_location("ssm_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cmd, _ = mod.plugin.build_command({"host": "i-1", "startup_cmd": 'echo "a b"'})
    assert json.loads(shlex.split(cmd)[-1]) == {"command": ['echo "a b"']}


class TestSidebar:
    @pytest.fixture
    def pannello(self):
        from session_panel import SessionPanel
        salva(a=dict(SSH, group="G"), b=dict(SSH, group="G"), c=dict(SSH, group="H"))
        p = SessionPanel()
        finestra = Gtk.Window()
        finestra.add(p)
        finestra.show_all()
        yield p
        finestra.destroy()

    @staticmethod
    def _percorso(p, chiave):
        trovati = []
        p._store.foreach(lambda m, path, it: trovati.append(path.copy())
                         if m[path][2] == chiave else None)
        return trovati[0]

    def test_selezione_conservata(self, pannello):
        sel = pannello._tree.get_selection()
        sel.select_path(self._percorso(pannello, "b"))
        pannello.aggiorna_sessioni_aperte({"a"})
        model, righe = sel.get_selected_rows()
        assert [model[r][2] for r in righe] == ["b"]

    def test_gruppo_chiuso_resta_chiuso_dopo_una_ricerca(self, pannello):
        tree = pannello._tree
        tree.collapse_row(self._percorso(pannello, "G"))
        pannello._search.set_text("b")
        pannello._ricostruisci("b")
        assert tree.row_expanded(self._percorso(pannello, "G"))
        pannello._search.set_text("")
        pannello._ricostruisci("")
        assert not tree.row_expanded(self._percorso(pannello, "G"))
        assert tree.row_expanded(self._percorso(pannello, "H"))


class TestDialogoSessione:
    def test_salva_rinomina_e_annulla(self, win, monkeypatch):
        from gi.repository import GLib
        import session_dialog
        salva(T={**SSH, "is_template": True, "favorite": True},
              figlia={"protocol": "ssh", "host": "f", "template_name": "T"})
        config_manager.add_recent("T", SSH)
        config_manager.save_workspace("w", ["T", "figlia"])

        def _run(dlg):
            def _passi():
                dlg.entry_nome.set_text("Nuovo")
                dlg.response(Gtk.ResponseType.APPLY)
                dlg.entry_host.set_text("non-salvare")
                dlg.close()
                return False
            GLib.idle_add(_passi)
            return session_dialog.SessionDialog._run_vero(dlg)
        monkeypatch.setattr(session_dialog.SessionDialog, "_run_vero",
                            session_dialog.SessionDialog.run, raising=False)
        monkeypatch.setattr(session_dialog.SessionDialog, "run", _run)
        win._on_modifica_sessione(None, "T", config_manager.load_profiles()["T"])
        p = config_manager.load_profiles()
        assert set(p) == {"Nuovo", "figlia"}
        assert p["Nuovo"]["host"] == "h" and p["Nuovo"]["favorite"] is True
        assert p["figlia"]["template_name"] == "Nuovo"
        assert config_manager.load_recent()[0]["name"] == "Nuovo"
        assert config_manager.load_settings()["workspaces"]["w"] == ["Nuovo", "figlia"]
