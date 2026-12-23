import atexit
import os
import shutil
import sys
import tempfile

import gi
import pytest

# Prima di qualsiasi import da gi.repository: con GTK 4 installato verrebbe
# altrimenti caricata quella versione, secondo l'ordine dei file di test.
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config_manager  # noqa: E402

# I test non devono MAI leggere o scrivere la configurazione reale: in un
# checkout di sviluppo vive accanto al codice (connections.json,
# pcm_settings.json, backups/). L'isolamento avviene all'import, prima che i
# moduli di test possano toccare la configurazione durante la raccolta.
_TEST_CONFIG_DIR = tempfile.mkdtemp(prefix="pcm-test-config-")
atexit.register(shutil.rmtree, _TEST_CONFIG_DIR, ignore_errors=True)


def _use_config_dir(path):
    config_manager.SESSIONS_FILE = os.path.join(path, "connections.json")
    config_manager.SETTINGS_FILE = os.path.join(path, "pcm_settings.json")
    config_manager.CRYPTO_TRANSACTION_FILE = os.path.join(path, "crypto_transaction.json")
    config_manager._AUDIT_FILE = os.path.join(path, "audit_log.json")
    config_manager._invalidate_caches()


_use_config_dir(_TEST_CONFIG_DIR)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path):
    """Ogni test parte da una configurazione vuota e privata."""
    import crypto_manager

    config_dir = tmp_path / "pcm-config"
    config_dir.mkdir()
    _use_config_dir(str(config_dir))
    crypto_manager._KEY = None
    yield config_dir
    crypto_manager._KEY = None
    _use_config_dir(_TEST_CONFIG_DIR)
