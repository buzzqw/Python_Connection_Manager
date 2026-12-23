"""Regressioni su trasferimenti, editor remoto, crontab e monitor."""

import os
import stat
import threading
import time
from types import SimpleNamespace

import pytest
from gi.repository import Gtk

import cron_widget
import panel_monitor
import session_command
import sftp_browser
import sftp_editor
import winscp_widget as w


def gira(condizione, timeout=5.0):
    """Fa girare il main loop GTK finché la condizione è vera."""
    fine = time.monotonic() + timeout
    while not condizione():
        assert time.monotonic() < fine, "condizione mai raggiunta"
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(0.005)


class SftpLocale:
    """SFTPClient minimo che opera su una cartella locale."""

    def __init__(self, radice):
        self.radice = str(radice)
        self.errore_scrittura = None

    def _p(self, path):
        return self.radice + "/" + path.lstrip("/")

    def normalize(self, path):
        return "/" if path == "." else os.path.normpath(path)

    def listdir_attr(self, path):
        out = []
        for nome in os.listdir(self._p(path)):
            st = os.lstat(os.path.join(self._p(path), nome))
            out.append(SimpleNamespace(filename=nome, st_mode=st.st_mode,
                                       st_size=st.st_size, st_mtime=int(st.st_mtime)))
        return out

    def stat(self, path):
        return os.stat(self._p(path))

    def open(self, path, mode):
        f = open(self._p(path), mode)
        if self.errore_scrittura and "w" in mode:
            vero = f.write
            errore = self.errore_scrittura

            class _Rotto:
                def write(self, dati):
                    vero(dati[:3])
                    raise errore

                def close(self):
                    f.close()
            return _Rotto()
        return f

    def remove(self, path): os.remove(self._p(path))
    def rmdir(self, path): os.rmdir(self._p(path))
    def mkdir(self, path): os.mkdir(self._p(path))
    def utime(self, path, tempi): os.utime(self._p(path), tempi)

    def get(self, remoto, locale, callback=None):
        with open(self._p(remoto), "rb") as a, open(locale, "wb") as b:
            b.write(a.read())

    def put(self, locale, remoto, callback=None):
        self.get_inverso(locale, remoto)

    def get_inverso(self, locale, remoto):
        with open(locale, "rb") as a, open(self._p(remoto), "wb") as b:
            b.write(a.read())

    def getfo(self, remoto, fo):
        with open(self._p(remoto), "rb") as a:
            fo.write(a.read())

    def putfo(self, fo, remoto):
        with open(self._p(remoto), "wb") as b:
            b.write(fo.read())


@pytest.fixture
def remoto(tmp_path):
    d = tmp_path / "remoto"
    d.mkdir()
    return d


@pytest.fixture
def widget(monkeypatch, remoto):
    monkeypatch.setattr(w, "PARAMIKO_OK", False)
    wid = w.WinScpWidget({"host": "x"})
    wid._sftp = wid._sftp_transfer = SftpLocale(remoto)
    return wid


class TestPannelli:
    def test_seleziona_tutto_esclude_la_cartella_superiore(self, tmp_path):
        d = tmp_path / "dir"
        d.mkdir()
        (d / "a").write_text("x")
        p = w.LocalPanel()
        p.naviga(str(d))
        p._view.get_selection().select_all()
        assert [v["nome"] for v in p.selezione()] == ["a"]

    def test_link_a_cartella_viene_scollegato_non_svuotato(self, tmp_path, monkeypatch):
        vera = tmp_path / "vera"
        vera.mkdir()
        (vera / "f").write_text("x")
        d = tmp_path / "dir"
        d.mkdir()
        (d / "link").symlink_to(vera)
        p = w.LocalPanel()
        p.naviga(str(d))
        monkeypatch.setattr(p, "_conferma", lambda _m: True)
        monkeypatch.setattr(p, "_errore", lambda m: pytest.fail(m))
        p._view.get_selection().select_all()
        p._elimina(p.selezione())
        assert not (d / "link").exists()
        assert (vera / "f").exists()

    def test_elenco_in_ritardo_non_sovrascrive_quello_nuovo(self, remoto):
        (remoto / "lenta").mkdir()
        (remoto / "nuova").mkdir()
        sblocca = threading.Event()
        sftp = SftpLocale(remoto)
        vero = sftp.listdir_attr

        def listdir(path):
            if path == "/lenta":
                sblocca.wait(5)
            return vero(path)
        sftp.listdir_attr = listdir
        p = w.RemotePanel(sftp)
        p.naviga("/lenta")
        p.naviga("/nuova")
        gira(lambda: p.path == "/nuova")
        sblocca.set()
        time.sleep(0.05)
        gira(lambda: not Gtk.events_pending())
        assert p.path == "/nuova"

    def test_cartella_inesistente_lascia_il_percorso_valido(self, remoto):
        p = w.RemotePanel(SftpLocale(remoto))
        p.naviga("/non-esiste")
        gira(lambda: "✖" in p._status.get_text())
        assert p.path == "/"
        assert p.path_entry.get_text() == "/"

    def test_errore_di_eliminazione_viene_riferito(self, remoto, monkeypatch):
        (remoto / "d").mkdir()
        sftp = SftpLocale(remoto)
        sftp.rmdir = lambda _p: (_ for _ in ()).throw(OSError("negato"))
        p = w.RemotePanel(sftp)
        errori = []
        monkeypatch.setattr(p, "_conferma", lambda _m: True)
        monkeypatch.setattr(p, "_mostra_errore", errori.append)
        p._elimina([{"nome": "d", "is_dir": True, "path": "/d", "size": 0}])
        gira(lambda: errori)
        assert "negato" in errori[0]


class TestTrasferimenti:
    def test_download_annullato_conserva_il_file_locale(self, widget, remoto, tmp_path):
        (remoto / "f").write_bytes(b"nuovo")
        locale = tmp_path / "f"
        locale.write_bytes(b"vecchio")
        job = w.TransferJob("download", "/f", str(locale), size=5)
        job.annulla = True
        with pytest.raises(w._Annullato):
            widget._trasferisci_chunk(job, job)
        assert locale.read_bytes() == b"vecchio"
        assert not list(tmp_path.glob(".pcm-part-*"))

    def test_download_riuscito_conserva_i_permessi(self, widget, remoto, tmp_path):
        (remoto / "f").write_bytes(b"nuovo")
        locale = tmp_path / "f"
        locale.write_bytes(b"vecchio")
        locale.chmod(0o755)
        job = w.TransferJob("download", "/f", str(locale), size=5)
        widget._trasferisci_chunk(job, job)
        assert locale.read_bytes() == b"nuovo"
        assert stat.S_IMODE(locale.stat().st_mode) == 0o755

    @pytest.mark.parametrize("esisteva", [True, False])
    def test_upload_fallito(self, widget, remoto, tmp_path, esisteva):
        if esisteva:
            (remoto / "f").write_bytes(b"vecchio")
        (tmp_path / "f").write_bytes(b"contenuto")
        widget._sftp_transfer.errore_scrittura = OSError("rete")
        job = w.TransferJob("upload", str(tmp_path / "f"), "/f")
        with pytest.raises(OSError, match="rete"):
            widget._trasferisci_chunk(job, job)
        # Il parziale di un file nuovo sparisce; uno esistente non si elimina.
        assert (remoto / "f").exists() is esisteva

    def test_cartella_con_link_rotto(self, widget, tmp_path):
        d = tmp_path / "d"
        d.mkdir()
        (d / "ok").write_text("x")
        (d / "rotto").symlink_to(tmp_path / "manca")
        jobs = widget._jobs_upload_dir(str(d), "/d")
        assert [j.nome for j in jobs] == ["ok"]

    def test_sincronizzazione_ripetuta_non_trova_differenze(self, widget, remoto, tmp_path):
        d = tmp_path / "loc"
        d.mkdir()
        (d / "f").write_text("ciao")
        os.utime(d / "f", (1_000_000, 1_000_000))
        dlg = w._SyncDialog(None, widget._sftp, str(d), "/")
        gira(lambda: len(dlg._store) == 1)
        jobs = dlg.get_jobs()
        assert len(jobs) == 1
        widget._trasferisci_chunk(jobs[0], jobs[0])
        dlg._popola(dlg._scan_locale(str(d)), dlg._scan_remoto("/"))
        assert dlg._store[0][dlg._C_STATO] == "Uguale"

    def test_sincronizzazione_ignora_le_righe_nascoste(self, widget, tmp_path):
        d = tmp_path / "a & b"
        d.mkdir()
        (d / "f").write_text("x")
        dlg = w._SyncDialog(None, widget._sftp, str(d), "/")
        gira(lambda: len(dlg._store) == 1)
        dlg._chk_local_only.set_active(False)
        assert dlg.get_jobs() == []

    def test_sincronizzazione_errore_remoto_non_propone_copie(self, widget, tmp_path):
        d = tmp_path / "d"
        d.mkdir()
        (d / "f").write_text("x")
        dlg = w._SyncDialog(None, widget._sftp, str(d), "/manca")
        gira(lambda: "✖" in dlg._status.get_text())
        assert len(dlg._store) == 0


class TestFtp:
    @pytest.mark.parametrize("riga,atteso", [
        ("total 12", None),
        ("-rw-r--r-- 1 u g 5 Jan 1 12:00 perché.txt", ("perché.txt", False, 5)),
        ("-rw-r--r-- 1 u g 5 Jan 1 12:00 perchÃ©.txt", ("perché.txt", False, 5)),
        ("-rw-r--r-- 1 u g 5 Jan 1 12:00 ../../fuori", None),
        ("01-23-26  10:15AM       <DIR>          Program Files", ("Program Files", True, 0)),
        ("01-23-26  10:15AM                 1234 a b.txt", ("a b.txt", False, 1234)),
    ])
    def test_riga_list(self, riga, atteso):
        v = w.FtpRemotePanel._parse_list_line(riga, "/d")
        assert (v and (v["nome"], v["is_dir"], v["size"])) == atteso

    def test_connessione_fallita_segna_i_job_in_errore(self):
        esiti, finito = [], []

        def factory():
            raise OSError("rifiutata")
        worker = w.FtpTransferWorker(factory, lambda *a: None,
                                     lambda job, ok, msg: esiti.append((ok, msg)),
                                     lambda: finito.append(1))
        worker.aggiungi(0, w.TransferJob("download", "/f", "/tmp/f"))
        worker.start()
        gira(lambda: finito)
        assert esiti == [(False, "rifiutata")]

    def test_job_aggiunti_a_worker_attivo_partono_dopo(self, monkeypatch):
        monkeypatch.setattr(w.FtpWinScpWidget, "_connetti", lambda self: None)
        wid = w.FtpWinScpWidget({"host": "x"})
        avviati = []
        monkeypatch.setattr(w, "FtpTransferWorker", lambda **k: SimpleNamespace(
            aggiungi=lambda i, j: avviati.append(j), start=lambda: None,
            is_alive=lambda: True, stop=lambda: None))
        a, b = w.TransferJob("upload", "/a", "/a"), w.TransferJob("upload", "/b", "/b")
        wid._esegui_jobs([a])
        a.stato = "finito"
        wid._esegui_jobs([b])
        assert avviati == [a]
        wid._worker_finito()
        assert avviati == [a, b]


def test_sftp_rmtree_non_segue_i_link(remoto, tmp_path):
    fuori = tmp_path / "fuori"
    fuori.mkdir()
    (fuori / "f").write_text("x")
    (remoto / "d" / "sub").mkdir(parents=True)
    (remoto / "d" / "link").symlink_to(fuori)
    sftp_browser.sftp_rmtree(SftpLocale(remoto), "/d")
    assert not (remoto / "d").exists()
    assert (fuori / "f").exists()


class TestEditor:
    def _apri(self, remoto, monkeypatch, contenuto, editor=""):
        (remoto / "f.txt").write_bytes(contenuto)
        monkeypatch.setattr(sftp_editor, "_get_configured_editor", lambda: editor)
        return sftp_editor.SftpEditorWidget(SftpLocale(remoto), "/f.txt")

    def test_file_latin1_non_viene_corrotto(self, remoto, monkeypatch):
        ed = self._apri(remoto, monkeypatch, "perché\n".encode("latin-1"))
        gira(lambda: ed._view.get_editable())
        ed._buf.insert(ed._buf.get_end_iter(), "x")
        ed._on_save()
        gira(lambda: "Salvato" in ed._status.get_text())
        assert (remoto / "f.txt").read_bytes() == "perché\nx".encode("latin-1")

    def test_file_binario_o_mancante_non_e_modificabile(self, remoto, monkeypatch):
        ed = self._apri(remoto, monkeypatch, b"\x7fELF\0\0")
        gira(lambda: "✖" in ed._status.get_text())
        assert not ed._view.get_editable()

    def test_editor_a_istanza_singola_carica_le_modifiche(self, remoto, monkeypatch):
        """'true' esce subito, come gedit quando è già aperto."""
        ed = self._apri(remoto, monkeypatch, b"uno", editor="true")
        gira(lambda: ed._timer_modifiche)
        time.sleep(0.02)
        with open(ed._tmp_path, "w") as f:
            f.write("due!")
        assert ed.ha_modifiche()
        gira(lambda: "Salvato" in ed._status.get_text())
        assert (remoto / "f.txt").read_bytes() == b"due!"
        assert not ed.ha_modifiche()
        ed._cleanup_tmp()


class _SshCron:
    def __init__(self, out=b"", err=b"", rc=0):
        self.out, self.err, self.rc = out, err, rc
        self.scritto = None

    def exec_command(self, cmd, timeout=10):
        canale = SimpleNamespace(recv_exit_status=lambda: self.rc, shutdown_write=lambda: None)

        def scrivi(dati):
            self.scritto = dati
        return (SimpleNamespace(write=scrivi, channel=canale),
                SimpleNamespace(read=lambda: self.out, channel=canale),
                SimpleNamespace(read=lambda: self.err))

    def close(self):
        pass


class TestCron:
    @pytest.fixture
    def cron(self, monkeypatch):
        monkeypatch.setattr(cron_widget, "PARAMIKO_OK", False)
        return cron_widget.CronWidget({"host": "h"})

    def test_lettura_fallita_non_permette_di_sovrascrivere(self, cron):
        cron._ssh = _SshCron(err=b"crontab: permission denied", rc=1)
        cron._leggi_crontab()
        gira(lambda: "permission denied" in cron._status_lbl.get_text())
        assert not cron._caricato
        assert not any(b.get_sensitive() for b in cron._btn_modifica)

    def test_nessun_crontab_e_un_elenco_vuoto_valido(self, cron):
        cron._ssh = _SshCron(err=b"no crontab for ada", rc=1)
        cron._leggi_crontab()
        gira(lambda: cron._caricato)
        assert cron._rows == []

    def test_riscrittura_identica(self):
        testo = ("# Titolo\n#\nMAILTO = root\nPATH=/bin\n\n"
                 "0 9 * * mon-fri /x\n*/5 1-3,7 * jan 0 /y %\n@daily /z\n")
        assert cron_widget._rows_to_crontab(cron_widget._parse_crontab(testo)) == testo

    @pytest.mark.parametrize("campo,ok", [
        ("*", True), ("*/15", True), ("1-5", True), ("mon-fri", True), ("jan,jul", True),
        ("0-59/2", True), ("Edit", False), ("this", False), ("*5x", False), ("", False)])
    def test_campi(self, campo, ok):
        assert cron_widget._is_cron_field(campo) is ok


class _SshMonitor:
    chiuse = 0

    def load_system_host_keys(self): pass
    def set_missing_host_key_policy(self, _p): pass
    def connect(self, **k): self.kwargs = k
    def close(self): type(self).chiuse += 1

    def get_transport(self):
        dati = [b"===TICK\n===MEM\nMemTotal: 2048 kB\nMemAvailable: 1024 kB\n===END\n"]
        attesa = threading.Event()

        def recv(_n):
            if dati:
                return dati.pop(0)
            attesa.wait(0.02)
            raise TimeoutError
        canale = SimpleNamespace(exec_command=lambda c: None, settimeout=lambda s: None,
                                 recv=recv, close=lambda: None)
        return SimpleNamespace(open_session=lambda: canale, is_active=lambda: False)


def test_monitor_si_avvia_e_mostra_i_dati(monkeypatch):
    monkeypatch.setattr(panel_monitor.paramiko, "SSHClient", _SshMonitor)
    pannello = panel_monitor.InfoPanelWidget()
    pannello.aggiorna_per_sessione(
        {"protocol": "ssh", "host": "h", "user": "u", "panel_cpu_mem": True})
    gira(lambda: "1 MB / 2 MB" in (pannello._sys._ram_bar.get_text() or ""))
    pannello.nascondi()


class TestSsh:
    def test_chiave_e_password_insieme(self, tmp_path):
        chiave = tmp_path / "id"
        chiave.write_text("k")
        kw = session_command.ssh_connect_kwargs(
            {"host": "[::1]", "port": "", "user": "u", "password": "p",
             "private_key": str(chiave)})
        assert kw == {"hostname": "::1", "port": 22, "username": "u", "timeout": 10,
                      "key_filename": str(chiave), "password": "p"}

    def test_nuova_host_key_non_riscrive_known_hosts(self, tmp_path, monkeypatch):
        paramiko = pytest.importorskip("paramiko")
        monkeypatch.setenv("HOME", str(tmp_path))
        kh = tmp_path / ".ssh" / "known_hosts"
        kh.parent.mkdir()
        prima = "# commento\n@cert-authority *.lan ssh-ed25519 AAAA"
        kh.write_text(prima)
        client = session_command.make_ssh_client({"strict_host": False}, lambda h, k: True)
        chiave = paramiko.ECDSAKey.generate()
        client._policy.missing_host_key(client, "[h]:2222", chiave)
        righe = kh.read_text().splitlines()
        assert "\n".join(righe[:2]) == prima
        assert righe[2] == f"[h]:2222 {chiave.get_name()} {chiave.get_base64()}"



    def test_known_hosts_con_marcatori_openssh(self, tmp_path, monkeypatch):
        paramiko = pytest.importorskip("paramiko")
        monkeypatch.setenv("HOME", str(tmp_path))
        buona, revocata = paramiko.ECDSAKey.generate(), paramiko.ECDSAKey.generate()
        kh = tmp_path / ".ssh" / "known_hosts"
        kh.parent.mkdir()
        tipo = buona.get_name()
        kh.write_text(f"@cert-authority *.lan {tipo} {buona.get_base64()}\n"
                      f"@revoked * {tipo} {revocata.get_base64()}\n"
                      f"srv {tipo} {buona.get_base64()}\n"
                      f"vecchio {tipo} {revocata.get_base64()}\n")
        client = session_command.make_ssh_client({})
        assert client._system_host_keys.check("srv", buona)
        assert not client._system_host_keys.check("vecchio", revocata)
