"""Regressioni: nessuna operazione deve far perdere sessioni o credenziali."""

import json
from pathlib import Path

import pytest

import config_manager as cm
import crypto_manager
import keepassxc_manager


def _leggi(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _scrivi(path, dati):
    Path(path).write_text(json.dumps(dati), encoding="utf-8")
    cm._invalidate_caches()


@pytest.fixture
def segreti():
    """Una credenziale per ogni posto in cui PCM ne salva una."""
    _scrivi(cm.SESSIONS_FILE, {
        "srv": {"protocol": "ssh", "host": "h", "user": "ada", "password": "p-sess"},
    })
    s = cm.load_settings()
    s["tunnels"] = [{"name": "t", "user": "tu", "password": "p-tun"}]
    s["credential_profiles"] = [{"name": "c", "user": "u", "password": "p-cred"}]
    s["keepassxc_assoc"] = {"id": "pcm", "idKey": "p-kpx"}
    assert cm.save_settings(s)


def _verifica_segreti():
    assert cm.load_profiles()["srv"]["password"] == "p-sess"
    assert cm.load_tunnels()[0]["password"] == "p-tun"
    assert cm.load_credential_profiles()[0]["password"] == "p-cred"
    assert keepassxc_manager._load_assoc()["idKey"] == "p-kpx"


def _testo_su_disco():
    return (Path(cm.SESSIONS_FILE).read_text(encoding="utf-8")
            + Path(cm.SETTINGS_FILE).read_text(encoding="utf-8"))


class TestCifratura:
    def test_setup_cifra_subito_tutto(self, segreti):
        crypto_manager.setup("m1")
        testo = _testo_su_disco()
        for segreto in ("p-sess", "p-tun", "p-cred", "p-kpx"):
            assert segreto not in testo
        _verifica_segreti()

    def test_cambio_password_conserva_ogni_credenziale(self, segreti):
        crypto_manager.setup("m1")
        assert crypto_manager.change_password("m1", "m2")
        _verifica_segreti()
        crypto_manager.lock()
        assert not crypto_manager.unlock("m1")
        assert crypto_manager.unlock("m2")
        _verifica_segreti()

    def test_disabilitazione_conserva_ogni_credenziale(self, segreti):
        crypto_manager.setup("m1")
        assert crypto_manager.disable("m1")
        _verifica_segreti()
        assert "ENC:" not in _testo_su_disco()

    def test_cambio_password_ricifra_anche_i_profili_non_validi(self):
        _scrivi(cm.SESSIONS_FILE, {
            "plug": {"protocol": "plugin-assente", "user": "u", "password": "p-plug"}})
        crypto_manager.setup("m1")
        assert crypto_manager.change_password("m1", "m2")
        raw = _leggi(cm.SESSIONS_FILE)["plug"]
        assert crypto_manager.decrypt_field(raw["password"]) == "p-plug"

    def test_setup_non_crea_un_file_sessioni_vuoto(self):
        crypto_manager.setup("m1")
        assert not Path(cm.SESSIONS_FILE).exists()


class TestProfiliNonPersi:
    def test_salvataggio_conserva_i_profili_scartati_dalla_validazione(self):
        scartato = {"protocol": "plugin-assente", "host": "h", "campo": 1}
        _scrivi(cm.SESSIONS_FILE, {
            "ok": {"protocol": "ssh", "host": "h"},
            "plug": scartato,
            "porta": {"protocol": "ssh", "host": "h", "port": "abc"},
        })
        profili = dict(cm.load_profiles())
        assert "plug" not in profili
        del profili["ok"]
        assert cm.save_profiles(profili)
        raw = _leggi(cm.SESSIONS_FILE)
        assert raw["plug"] == scartato
        assert raw["porta"]["port"] == "abc"
        assert "ok" not in raw

    def test_connections_corrotto_viene_messo_da_parte(self):
        Path(cm.SESSIONS_FILE).write_text('{"srv": {"host": "prezioso"', encoding="utf-8")
        cm.load_profiles()
        cm.load_profiles()
        assert cm.save_profiles({"n": {"protocol": "ssh", "host": "h"}})
        copie = list(Path(cm.SESSIONS_FILE).parent.glob("backups/*corrupt*"))
        assert len(copie) == 1
        assert "prezioso" in copie[0].read_text(encoding="utf-8")

    def test_connections_corrotto_riparte_dal_backup_piu_recente(self):
        assert cm.save_profiles({"srv": {"protocol": "ssh", "host": "h1"}})
        assert cm.save_profiles({"srv": {"protocol": "ssh", "host": "h2"}})
        Path(cm.SESSIONS_FILE).write_text("", encoding="utf-8")
        cm._invalidate_caches()
        assert cm.load_profiles()["srv"]["host"] == "h1"

    def test_settings_corrotto_non_perde_il_sale(self):
        crypto_manager.setup("m1")
        assert cm.save_settings(cm.load_settings())
        Path(cm.SETTINGS_FILE).write_text("{ rotto", encoding="utf-8")
        cm._invalidate_caches()
        assert cm.save_settings(cm.load_settings())
        crypto_manager.lock()
        assert crypto_manager.unlock("m1")

    def test_json_con_radice_non_oggetto(self):
        Path(cm.SESSIONS_FILE).write_text("[]", encoding="utf-8")
        assert cm.load_profiles() == {}

    def test_preferito_non_resta_in_memoria_se_il_salvataggio_fallisce(self, monkeypatch):
        _scrivi(cm.SESSIONS_FILE, {"s": {"protocol": "ssh", "host": "h"}})
        cm.load_profiles()
        monkeypatch.setattr(cm, "_write_json_secure",
                            lambda *a: (_ for _ in ()).throw(OSError("disco pieno")))
        assert cm.toggle_favorite("s") is None
        assert not cm.is_favorite(cm.load_profiles()["s"])


class TestTemplate:
    def _prepara(self):
        _scrivi(cm.SESSIONS_FILE, {
            "T": {"protocol": "ssh", "user": "ops", "is_template": True, "favorite": True},
            "F": {"protocol": "ssh", "host": "h", "template_name": "T"},
        })

    def test_ereditarieta_sopravvive_al_salvataggio(self):
        self._prepara()
        profili = cm.load_profiles()
        assert profili["F"]["user"] == "ops"
        assert cm.save_profiles(profili)
        profili = {n: dict(d) for n, d in cm.load_profiles().items()}
        profili["T"]["user"] = "nuovo"
        assert cm.save_profiles(profili)
        assert cm.load_profiles()["F"]["user"] == "nuovo"

    def test_figlio_non_diventa_template_ne_preferito(self):
        self._prepara()
        figlio = cm.load_profiles()["F"]
        assert not figlio.get("is_template")
        assert not figlio.get("favorite")

    def test_eliminare_il_template_non_svuota_i_figli(self):
        self._prepara()
        profili = dict(cm.load_profiles())
        del profili["T"]
        assert cm.save_profiles(profili)
        assert cm.load_profiles()["F"]["user"] == "ops"


def test_pulizia_script_ftp_residui(tmp_path, monkeypatch):
    import os
    monkeypatch.setenv("HOME", str(tmp_path))
    cache = tmp_path / ".cache" / "pcm"
    cache.mkdir(parents=True)
    for nome in ("pcm_lftp_x", "pcm_ftp_y"):
        (cache / nome).write_text("password")
        os.utime(cache / nome, (0, 0))
    assert cm.cleanup_stale_temp_files() == 2


class TestDialogCifratura:
    def _dialog(self, p1, p2, conferma):
        from crypto_manager_dialog import CryptoManagerDialog
        dlg = CryptoManagerDialog()
        dlg.entry_pwd1.set_text(p1)
        dlg.entry_pwd2.set_text(p2)
        dlg.entry_conferma.set_text(conferma)
        return dlg

    def test_errore_di_battitura_non_attiva_la_cifratura(self):
        ok, _ = self._dialog("password", "", "passwrod")._applica()
        assert not ok
        assert not crypto_manager.is_enabled()

    def test_attiva_cambia_e_disattiva(self, segreti):
        assert self._dialog("m1", "", "m1")._applica()[0]
        assert not self._dialog("m1", "m2", "m3")._applica()[0]
        assert self._dialog("m1", "m2", "m2")._applica()[0]
        assert self._dialog("m2", "", "")._applica()[0]
        _verifica_segreti()


def test_impostazioni_si_aprono_con_credenziali_bloccate(segreti):
    from settings_dialog import SettingsDialog
    crypto_manager.setup("m1")
    crypto_manager.lock()
    dlg = SettingsDialog()
    dlg.spin_auto_lock.set_value(3)
    dlg._salva()
    assert cm.load_settings()["general"]["auto_lock_minutes"] == 3
    assert crypto_manager.unlock("m1")
    _verifica_segreti()
