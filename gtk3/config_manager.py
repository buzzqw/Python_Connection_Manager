"""
config_manager.py - Gestione profili sessioni e impostazioni globali PCM
"""

import copy
import hashlib
import json
import os
import glob
import shutil
import tempfile
import time
from datetime import datetime

from pcm_logging import get_logger as _get_log

# Import lazy: crypto_manager potrebbe non avere cryptography installato
def _crypto():
    try:
        import crypto_manager
        return crypto_manager
    except ImportError:
        return None

# Percorsi di configurazione.
# Dentro AppImage la AppDir è read-only: i file vengono spostati in
# $XDG_CONFIG_HOME/pcm/ (default ~/.config/pcm/).
# In installazione normale si usa la stessa cartella del modulo.
def _resolve_config_dir() -> str:
    module_dir = os.path.dirname(os.path.abspath(__file__))
    try:
        module_owned_by_user = os.stat(module_dir).st_uid == os.getuid()
        module_writable = os.access(module_dir, os.W_OK)
    except OSError:
        module_owned_by_user = False
        module_writable = False

    # Installed packages are normally root-owned/read-only. Never create
    # user credentials beside code in /usr/lib (or another system directory).
    if os.environ.get("APPIMAGE") or not (module_owned_by_user and module_writable):
        xdg = os.environ.get(
            "XDG_CONFIG_HOME",
            os.path.join(os.path.expanduser("~"), ".config")
        )
        config_dir = os.path.join(xdg, "pcm")
        os.makedirs(config_dir, mode=0o700, exist_ok=True)
        return config_dir
    return module_dir

_HERE          = _resolve_config_dir()
SESSIONS_FILE  = os.path.join(_HERE, "connections.json")
SETTINGS_FILE  = os.path.join(_HERE, "pcm_settings.json")
CRYPTO_TRANSACTION_FILE = os.path.join(_HERE, "crypto_transaction.json")

# ---------------------------------------------------------------------------
# Sessioni
# ---------------------------------------------------------------------------

_cache_profiles: dict | None = None
_cache_settings: dict | None = None
_decrypt_failures: list = []


def _invalidate_caches():
    global _cache_profiles, _cache_settings
    _cache_profiles = None
    _cache_settings = None


def decrypt_failures() -> list:
    """Nomi dei profili il cui campo cifrato non è stato decifrabile
    nell'ultima load_profiles() (token corrotto o chiave sbagliata),
    a differenza del caso "crypto ancora bloccato" che non viene segnalato."""
    return list(_decrypt_failures)


def load_profiles() -> dict:
    global _cache_profiles, _decrypt_failures
    if _cache_profiles is not None:
        return _cache_profiles
    _decrypt_failures = []
    if first_run := not os.path.exists(SESSIONS_FILE):
        _create_default_sessions()
        s = load_settings()
        s.setdefault("crypto", {})["primo_avvio"] = True
        save_settings(s)

    try:
        profili = _load_json_or_recover(SESSIONS_FILE, "connections")
        if profili is None:
            # Nessun backup utilizzabile: il file danneggiato è stato comunque
            # messo da parte, quindi ripartire da vuoto non distrugge nulla.
            _invalidate_caches()
            return {}
    except FileNotFoundError:
        _invalidate_caches()
        return {}
    except Exception as e:
        from pcm_logging import get_logger
        _log = get_logger(__name__)
        _log.warning("Errore lettura sessioni: %s", e)
        _invalidate_caches()
        return {}

    cm = _crypto()
    if cm and cm.is_enabled() and cm.is_unlocked():
        decifrati = {}
        for nome, p in profili.items():
            try:
                decifrati[nome] = cm.decrypt_profile(p)
            except (cm.CryptoError, cm.InvalidTokenError):
                decifrati[nome] = p
                _decrypt_failures.append(nome)
        profili = decifrati
        if _decrypt_failures:
            from pcm_logging import get_logger
            get_logger(__name__).warning(
                "Impossibile decifrare i campi di %d profilo/i: %s",
                len(_decrypt_failures), ", ".join(_decrypt_failures)
            )
    # Se il crypto è abilitato ma ancora bloccato, i profili restano cifrati
    # (ENC:...): verranno ridecifrati automaticamente alla prossima
    # load_profiles() dopo unlock() (che invalida la cache).

    from protocols import validate_profiles
    profili = validate_profiles(profili)

    profili = _resolve_template_inheritance(profili)

    _cache_profiles = profili
    return profili


# Proprietà del template stesso, prive di senso su chi ne eredita i valori.
_NOT_INHERITED = frozenset({"is_template", "template_name", "favorite"})


def _strip_inherited(profile: dict, profiles: dict) -> dict:
    """Copia del profilo senza metadati runtime né valori ancora ereditati."""
    clean = {k: v for k, v in profile.items() if not k.startswith("_inherits_")}
    template_name = profile.get("_inherits_from")
    template = profiles.get(template_name)
    # Se il template è sparito o il profilo è stato scollegato, i valori
    # ereditati vanno materializzati: sono l'unica copia rimasta.
    if (template_name and profile.get("template_name") == template_name
            and isinstance(template, dict) and template.get("is_template")):
        for k, v in (profile.get("_inherits_values") or {}).items():
            if k in clean and clean[k] == v:
                del clean[k]
    return clean


def _discarded_profiles() -> dict:
    """Voci su disco che validate_profiles() scarta (es. plugin disattivato).

    Non sono visibili nell'interfaccia, quindi chi salva non può averle
    eliminate di proposito: vanno riscritte così come sono."""
    raw = _read_json(SESSIONS_FILE, {})
    if not raw:
        return {}
    from protocols import validate_profiles
    valid = validate_profiles(raw)
    return {nome: p for nome, p in raw.items() if nome not in valid}


def _resolve_template_inheritance(profiles: dict) -> dict:
    """Resolve template inheritance, including chains, without mutating input."""
    templates = {n: d for n, d in profiles.items()
                 if isinstance(d, dict) and d.get("is_template")}
    if not templates:
        return profiles

    resolved: dict = {}
    resolving: set[str] = set()

    def resolve(name: str) -> dict:
        if name in resolved:
            return resolved[name]
        data = dict(profiles[name])
        template_name = str(data.get("template_name", "") or "").strip()
        if not template_name or template_name not in templates:
            resolved[name] = data
            return data
        if name in resolving:
            _get_log(__name__).warning("Ciclo di ereditarietà template rilevato: %s", name)
            resolved[name] = data
            return data

        resolving.add(name)
        parent = resolve(template_name)
        inherited = {k: v for k, v in parent.items()
                     if k not in data and k not in _NOT_INHERITED
                     and not k.startswith("_inherits_")}
        merged = {**inherited, **data}
        merged["_inherits_from"] = template_name
        # Ricorda cosa arriva dal template: save_profiles() non lo scrive nel
        # figlio, altrimenti il primo salvataggio spezzerebbe l'ereditarietà.
        merged["_inherits_values"] = inherited
        resolving.discard(name)
        resolved[name] = merged
        return merged

    for name in profiles:
        resolve(name)
    return resolved


def get_templates() -> dict:
    """Return all sessions marked as templates."""
    profili = load_profiles()
    return {n: d for n, d in profili.items()
            if isinstance(d, dict) and d.get("is_template")}


def save_profiles(profiles: dict) -> bool:
    """
    Salva i profili su connections.json.
    Se la cifratura è attiva e sbloccata, cifra automaticamente user/password
    prima di scrivere su disco.
    """
    clean_profiles = {
        nome: _strip_inherited(p, profiles) if isinstance(p, dict) else p
        for nome, p in profiles.items()
    }
    for nome, p in _discarded_profiles().items():
        clean_profiles.setdefault(nome, p)

    cm = _crypto()
    if cm and cm.is_enabled():
        # Cifratura attiva ma bloccata: i profili in ingresso possono essere in
        # chiaro (es. riferimento tenuto prima del lock). Non scrivere mai in
        # chiaro: annulla il salvataggio finché l'app non è di nuovo sbloccata.
        if not cm.is_unlocked():
            _get_log(__name__).error(
                "Cifratura attiva ma bloccata: salvataggio sessioni annullato "
                "per evitare di riscrivere le credenziali in chiaro"
            )
            return False
        try:
            to_save = {nome: cm.encrypt_profile(p) if isinstance(p, dict) else p
                       for nome, p in clean_profiles.items()}
        except Exception as e:
            _get_log(__name__).error("Cifratura fallita, salvataggio annullato: %s", e)
            return False
    else:
        to_save = clean_profiles

    try:
        _backup_config_file(SESSIONS_FILE, "connections")
        _write_json_secure(SESSIONS_FILE, to_save)
        _invalidate_caches()
        return True
    except Exception as e:
        _get_log(__name__).error("Errore salvataggio sessioni: %s", e)
        return False


def _create_default_sessions():
    default = {
        "Esempio SSH": {
            "protocol": "ssh",
            "host": "192.168.1.100",
            "port": "22",
            "user": "utente",
            "password": "",
            "private_key": "",
            "x11": False,
            "compression": False,
            "keepalive": False,
            "startup_cmd": "",
            "term_theme": "Scuro (Default)",
            "term_font": "Monospace",
            "term_size": "11",
            "jump_host": "",
            "jump_user": "",
            "jump_port": "22",
            "sftp_browser": True,
            "notes": "Sessione SSH di esempio"
        },
        "Esempio RDP": {
            "protocol": "rdp",
            "host": "10.0.0.50",
            "port": "3389",
            "user": "amministratore",
            "password": "",
            "rdp_client": "xfreerdp",
            "fullscreen": True,
            "redirect_drives": False,
            "redirect_clipboard": True,
            "notes": ""
        },
        "Esempio VNC": {
            "protocol": "vnc",
            "host": "192.168.1.20",
            "port": "5900",
            "password": "",
            "vnc_client": "vncviewer",
            "vnc_color": "Truecolor (32 bpp)",
            "vnc_quality": "Buona",
            "notes": ""
        },
        "Esempio SFTP": {
            "protocol": "file_transfer",
            "ft_protocol": "SFTP",
            "host": "192.168.1.100",
            "port": "22",
            "user": "utente",
            "password": "",
            "private_key": "",
            "notes": ""
        },
        "Esempio FTP": {
            "protocol": "file_transfer",
            "ft_protocol": "FTP",
            "host": "192.168.1.100",
            "port": "21",
            "user": "utente",
            "password": "",
            "ftp_tls": False,
            "ftp_passive": True,
            "notes": "FTP plain — usa FTPS per cifrare il traffico"
        },
        "Esempio Telnet": {
            "protocol": "telnet",
            "host": "192.168.1.200",
            "port": "23",
            "user": "",
            "notes": ""
        },
        "Esempio Mosh": {
            "protocol": "mosh",
            "host": "192.168.1.100",
            "port": "22",
            "user": "utente",
            "password": "",
            "private_key": "",
            "notes": ""
        },
        "Esempio Seriale": {
            "protocol": "serial",
            "device": "/dev/ttyUSB0",
            "baud": "115200",
            "data_bits": "8",
            "stop_bits": "1",
            "parity": "None",
            "notes": ""
        },
    }
    save_profiles(default)


# ---------------------------------------------------------------------------
# Impostazioni globali
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    "general": {
        "home_dir": os.path.expanduser("~"),
        "default_editor": "nano",
        "confirm_on_exit": True,
        "tray_enabled": True,
        "language": "it",
        "protected_mode": False,
        "audit_log_enabled": False,
        "log_level": "INFO",
        "auto_lock_minutes": 15,
        "sidebar_status": True,
        "sidebar_status_minutes": 10,
    },
    "backups": {
        "enabled": True,
        "max_files": 10,
        "directory": "",
    },
    "terminal": {
        "default_theme": "Dark (Default)",
        "default_font": "Monospace",
        "default_font_size": 11,
        "scrollback_lines": 10000,
        "infinite_scrollback": False,
        "confirm_on_close": True,
        "log_output": False,
        "log_dir": os.path.join(os.path.expanduser("~"), ".local", "share", "pcm", "logs"),
        "word_delimiters": "/~+-.&?$%",
        "warn_multiline_paste": True,
        "paste_on_right_click": False,
        "copy_on_select": False,
        "follow_cwd": False,
    },
    "ssh": {
        "keepalive_interval": 60,
        "strict_host_check": False,
        "default_sftp_browser": True,
    },
    "tunnels": [],
    "variables": {},
    "tool_paths": {},
    "trusted_plugins": {},
    "recent_sessions": [],   # lista di {name, ts} — max 20 voci
    "display": {
        "sidebar_visible": True,
        "toolbar_visible": True,
        "statusbar_visible": True,
        "split_mode": "single",
    },
    "shortcuts": {
        "new_terminal": "Ctrl+Alt+T",
        "close_tab": "Ctrl+Alt+Q",
        "prev_tab": "Ctrl+Alt+Left",
        "next_tab": "Ctrl+Alt+Right",
        "new_session": "Ctrl+Shift+N",
        "toggle_sidebar": "Ctrl+Shift+B",
        "toggle_zen": "Ctrl+Shift+Z",
        "find": "Ctrl+Shift+F",
        "quick_switcher": "Ctrl+Shift+P",
        "fullscreen": "F11",
    },
    "credential_profiles": [],
    "snippets": [],
}


def load_raw_profiles() -> dict:
    """Sessioni esattamente come sono su disco (non validate né decifrate)."""
    return _read_json(SESSIONS_FILE, {})


def load_settings() -> dict:
    global _cache_settings
    if _cache_settings is not None:
        return _cache_settings
    _recover_crypto_transaction()
    if not os.path.exists(SETTINGS_FILE):
        save_settings(DEFAULT_SETTINGS)
        _cache_settings = copy.deepcopy(DEFAULT_SETTINGS)
        return copy.deepcopy(DEFAULT_SETTINGS)
    try:
        saved = _load_json_or_recover(SETTINGS_FILE, "pcm_settings")
        merged = _deep_merge(DEFAULT_SETTINGS, saved or {})
        _cache_settings = merged
        return merged
    except Exception as e:
        _get_log(__name__).error("Errore lettura settings: %s", e)
        _cache_settings = None
        return copy.deepcopy(DEFAULT_SETTINGS)


def _write_json_secure(path: str, data: dict):
    """Scrive JSON atomicamente con permessi 0600 (solo proprietario).

    Usa un file temporaneo a nome unico nella stessa directory (due writer
    concorrenti non si pestano), fa fsync prima della rename e fsync della
    directory, così un crash non lascia un file troncato o una rename persa."""
    dirname = os.path.dirname(path) or "."
    os.makedirs(dirname, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=dirname)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        try:
            dir_fd = os.open(dirname, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _fix_permissions():
    """Corregge i permessi dei file e directory di configurazione all'avvio."""
    from pcm_logging import get_logger
    _log = get_logger(__name__)
    config_dir = os.path.dirname(SESSIONS_FILE) or "."
    os.makedirs(config_dir, mode=0o700, exist_ok=True)
    os.chmod(config_dir, 0o700)
    for f in (SESSIONS_FILE, SETTINGS_FILE):
        if os.path.isfile(f):
            st = os.stat(f)
            if st.st_mode & 0o077:
                os.chmod(f, 0o600)
                _log.info("Permessi corretti per %s (era 0%o)", f, st.st_mode & 0o777)
    audit = os.path.join(config_dir, "audit_log.json")
    if os.path.isfile(audit):
        st = os.stat(audit)
        if st.st_mode & 0o077:
            os.chmod(audit, 0o600)
            _log.info("Permessi corretti per %s", audit)


def cleanup_stale_temp_files(max_age_seconds: int = 86400) -> int:
    """Rimuove i file temporanei residui (script askpass, file VNC/SFTP) dalla
    cache ~/.cache/pcm più vecchi di max_age_seconds.

    Serve a ripulire i residui di un crash/kill; NON tocca i file recenti, così
    i processi/tunnel ancora in corso non vengono disturbati. Ritorna il numero
    di file rimossi."""
    cache = os.path.join(os.path.expanduser("~"), ".cache", "pcm")
    if not os.path.isdir(cache):
        return 0
    now = time.time()
    removed = 0
    prefixes = (".pcm_ask_", "pcm_vnc_", "pcm_sftp_", "pcm_lftp_", "pcm_ftp_")
    try:
        names = os.listdir(cache)
    except OSError:
        return 0
    for name in names:
        if not name.startswith(prefixes):
            continue
        path = os.path.join(cache, name)
        try:
            if os.path.isfile(path) and now - os.path.getmtime(path) > max_age_seconds:
                os.unlink(path)
                removed += 1
        except OSError:
            pass
    return removed


def save_settings(settings: dict) -> bool:
    try:
        _backup_config_file(SETTINGS_FILE, "pcm_settings")
        _write_json_secure(SETTINGS_FILE, settings)
        _invalidate_caches()
        return True
    except Exception as e:
        _get_log(__name__).error("Errore salvataggio settings: %s", e)
        return False


def _backup_config_file(path: str, stem: str) -> None:
    """Create and rotate a private backup before replacing a config file."""
    if not os.path.isfile(path):
        return

    settings = _cache_settings if isinstance(_cache_settings, dict) else _read_json(
        SETTINGS_FILE, DEFAULT_SETTINGS
    )
    settings = _deep_merge(DEFAULT_SETTINGS, settings)
    backup_settings = settings.get("backups", {})
    if not backup_settings.get("enabled", True):
        return

    try:
        max_files = max(1, min(1000, int(backup_settings.get("max_files", 10))))
    except (TypeError, ValueError):
        max_files = 10

    configured_dir = str(backup_settings.get("directory", "") or "").strip()
    backup_dir = os.path.expanduser(configured_dir) if configured_dir else os.path.join(
        os.path.dirname(path), "backups"
    )
    pattern = os.path.join(backup_dir, f"{stem}-*.json")

    try:
        os.makedirs(backup_dir, mode=0o700, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        destination = os.path.join(backup_dir, f"{stem}-{timestamp}.json")
        shutil.copy2(path, destination)
        os.chmod(destination, 0o600)

        backups = sorted(
            glob.glob(pattern),
            key=lambda item: os.path.getmtime(item),
            reverse=True,
        )
        for old_backup in backups[max_files:]:
            try:
                os.unlink(old_backup)
            except OSError:
                pass
    except OSError as exc:
        _get_log(__name__).warning("Impossibile creare backup di %s: %s", path, exc)


def _backup_dirs(path: str) -> list[str]:
    """Cartelle in cui cercare i backup: quella predefinita e quella scelta."""
    dirs = [os.path.join(os.path.dirname(path), "backups")]
    if isinstance(_cache_settings, dict) or path != SETTINGS_FILE:
        settings = _cache_settings if isinstance(_cache_settings, dict) else _read_json(
            SETTINGS_FILE, {})
        backups = settings.get("backups", {})
        custom = str(backups.get("directory", "") or "").strip() if isinstance(backups, dict) else ""
        if custom:
            dirs.append(os.path.expanduser(custom))
    return dirs


def _load_json_or_recover(path: str, stem: str) -> dict | None:
    """Legge un file di configurazione; se è danneggiato lo mette da parte e
    ripristina il backup valido più recente.

    Senza la copia, il primo salvataggio successivo sovrascriverebbe il file
    danneggiato cancellando per sempre sessioni (o il sale della cifratura).
    Ritorna None se il file è danneggiato e non esistono backup validi."""
    with open(path, "rb") as f:
        raw = f.read()
    try:
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict):
            return data
        reason = "la radice non è un oggetto JSON"
    except ValueError as e:   # JSONDecodeError e UnicodeDecodeError
        reason = str(e)

    log = _get_log(__name__)
    backup_dir = os.path.join(os.path.dirname(path), "backups")
    digest = hashlib.sha256(raw).hexdigest()[:12]
    copy_path = os.path.join(backup_dir, f"{stem}.corrupt-{digest}.json")
    if not os.path.exists(copy_path):
        os.makedirs(backup_dir, mode=0o700, exist_ok=True)
        fd = os.open(copy_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
    log.error("%s danneggiato (%s): copia conservata in %s", path, reason, copy_path)

    candidates = [b for d in _backup_dirs(path)
                  for b in glob.glob(os.path.join(glob.escape(d), f"{stem}-*.json"))]
    for candidate in sorted(candidates, key=os.path.getmtime, reverse=True):
        data = _read_json(candidate, {})
        if data:
            _write_json_secure(path, data)
            log.warning("%s ripristinato dal backup %s", path, candidate)
            return data
    return None


def _read_json(path: str, default: dict) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else copy.deepcopy(default)
    except (OSError, ValueError):
        return copy.deepcopy(default)


def _recover_crypto_transaction():
    """Rollback an interrupted crypto change before either config is read."""
    if not os.path.exists(CRYPTO_TRANSACTION_FILE):
        return
    try:
        transaction = _read_json(CRYPTO_TRANSACTION_FILE, {})
        old_profiles = transaction["profiles"]
        old_settings = transaction["settings"]
        if not isinstance(old_profiles, dict) or not isinstance(old_settings, dict):
            raise ValueError("transaction data non validi")
        _write_json_secure(SESSIONS_FILE, old_profiles)
        _write_json_secure(SETTINGS_FILE, old_settings)
        os.unlink(CRYPTO_TRANSACTION_FILE)
        # I file su disco sono cambiati: le cache in memoria (se già popolate)
        # non devono più essere usate o verrebbero riscritte sul ripristino.
        _invalidate_caches()
        _get_log(__name__).warning("Operazione di cifratura interrotta: ripristinato lo stato precedente")
    except Exception as e:
        _get_log(__name__).error("Impossibile recuperare la transazione crypto: %s", e)


def replace_crypto_state(profiles: dict, settings: dict) -> bool:
    """Atomically recoverable replacement of encrypted profiles and settings.

    Two files cannot be replaced atomically together. A private rollback journal
    makes an interrupted password change recover to the last coherent state.
    """
    old_profiles = _read_json(SESSIONS_FILE, {})
    old_settings = _read_json(SETTINGS_FILE, DEFAULT_SETTINGS)
    transaction = {"profiles": old_profiles, "settings": old_settings}
    # Un file sessioni mancante deve restare tale: è il segnale di primo avvio.
    write_profiles = bool(profiles) or os.path.exists(SESSIONS_FILE)
    try:
        _write_json_secure(CRYPTO_TRANSACTION_FILE, transaction)
        if write_profiles:
            _write_json_secure(SESSIONS_FILE, profiles)
        _write_json_secure(SETTINGS_FILE, settings)
        os.unlink(CRYPTO_TRANSACTION_FILE)
        _invalidate_caches()
        return True
    except Exception as e:
        _get_log(__name__).error("Errore aggiornamento transazionale crypto: %s", e)
        _recover_crypto_transaction()
        return False


def _deep_merge(base: dict, override: dict) -> dict:
    # deepcopy: senza di esso i sottodict non sovrascritti resterebbero alias
    # dell'oggetto base (spesso DEFAULT_SETTINGS) e le mutazioni a valle
    # sporcherebbero i default globali per tutta la sessione.
    result = copy.deepcopy(base)
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


# ---------------------------------------------------------------------------
# Tunnel manager
# ---------------------------------------------------------------------------

def load_tunnels() -> list:
    s = load_settings()
    tunnels = s.get("tunnels", [])
    cm = _crypto()
    if cm and cm.is_enabled() and cm.is_unlocked():
        decifrati = []
        for t in tunnels:
            try:
                decifrati.append(cm.decrypt_profile(t))
            except (cm.CryptoError, cm.InvalidTokenError):
                decifrati.append(t)
        tunnels = decifrati
    return tunnels


def save_tunnels(tunnels: list) -> bool:
    s = load_settings()
    cm = _crypto()
    if cm and cm.is_enabled():
        if not cm.is_unlocked():
            _get_log(__name__).error(
                "Cifratura attiva ma bloccata: salvataggio tunnel annullato "
                "per evitare di riscrivere le credenziali in chiaro"
            )
            return False
        to_save = [cm.encrypt_profile(t) for t in tunnels]
    else:
        to_save = tunnels
    s["tunnels"] = to_save
    return save_settings(s)


# ---------------------------------------------------------------------------
# Strumenti personalizzati (client VNC/RDP custom)
# ---------------------------------------------------------------------------

def load_custom_tools() -> dict:
    """Restituisce il dizionario {"vnc": [...], "rdp": [...]} dei tool personalizzati."""
    s = load_settings()
    return s.get("custom_tools", {"vnc": [], "rdp": []})


# ---------------------------------------------------------------------------
# Variabili globali
# ---------------------------------------------------------------------------

def load_variables() -> dict:
    """Restituisce il dizionario {NOME: valore} delle variabili globali."""
    s = load_settings()
    return s.get("variables", {})


def save_variables(variables: dict):
    """Salva il dizionario variabili globali."""
    s = load_settings()
    s["variables"] = variables
    save_settings(s)


def expand_variables(testo: str) -> str:
    """Sostituisce {NOME} con il valore dalla tabella variabili globali."""
    vars_ = load_variables()
    for nome, valore in vars_.items():
        testo = testo.replace(f"{{{nome}}}", str(valore))
    return testo


# ---------------------------------------------------------------------------
# Sessioni recenti
# ---------------------------------------------------------------------------

_MAX_RECENT = 20


def load_recent() -> list:
    """Restituisce la lista dei recenti: [{name, ts, proto, host}, ...]."""
    s = load_settings()
    recenti = s.get("recent_sessions", [])
    # Filtra voci nel formato vecchio (stringhe) — compatibilità backward
    return [r for r in recenti if isinstance(r, dict)]


def add_recent(nome: str, dati: dict):
    """Aggiunge/aggiorna la sessione in cima alla lista recenti."""
    from datetime import datetime
    s = load_settings()
    recenti = [r for r in s.get("recent_sessions", []) if isinstance(r, dict) and r.get("name") != nome]
    recenti.insert(0, {
        "name":  nome,
        "ts":    datetime.now().strftime("%Y-%m-%d %H:%M"),
        "proto": dati.get("protocol", ""),
        "host":  dati.get("host", ""),
    })
    s["recent_sessions"] = recenti[:_MAX_RECENT]
    st = s.setdefault("session_stats", {}).setdefault(nome, {})
    st["count"] = int(st.get("count", 0)) + 1
    st["last"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    save_settings(s)


def get_session_stats(nome: str) -> dict:
    """Statistiche d'uso: {'count': int, 'last': 'YYYY-MM-DD HH:MM'} (vuoto se mai usata)."""
    st = load_settings().get("session_stats", {}).get(nome, {})
    return st if isinstance(st, dict) else {}


def load_workspaces() -> dict:
    """Workspace salvati: {nome: [nomi sessione, ...]}."""
    ws = load_settings().get("workspaces", {})
    return ws if isinstance(ws, dict) else {}


def save_workspace(nome: str, sessioni: list):
    s = load_settings()
    s.setdefault("workspaces", {})[nome] = list(sessioni)
    save_settings(s)


def delete_workspace(nome: str):
    s = load_settings()
    s.get("workspaces", {}).pop(nome, None)
    save_settings(s)


def rename_session_refs(vecchio: str, nuovo: str):
    """Aggiorna recenti, statistiche, workspace e cluster che citano per nome
    una sessione appena rinominata."""
    s = load_settings()
    for r in s.get("recent_sessions", []):
        if isinstance(r, dict) and r.get("name") == vecchio:
            r["name"] = nuovo
    stat = s.get("session_stats", {})
    if vecchio in stat:
        stat[nuovo] = stat.pop(vecchio)
    elenchi = [v for v in s.get("workspaces", {}).values() if isinstance(v, list)]
    elenchi += [c["sessions"] for c in s.get("saved_clusters", {}).values()
                if isinstance(c, dict) and isinstance(c.get("sessions"), list)]
    for elenco in elenchi:
        elenco[:] = [nuovo if n == vecchio else n for n in elenco]
    save_settings(s)


def remove_recent(nome: str):
    """Rimuove una singola sessione dalla lista dei recenti."""
    s = load_settings()
    s["recent_sessions"] = [r for r in s.get("recent_sessions", [])
                            if not (isinstance(r, dict) and r.get("name") == nome)]
    save_settings(s)


def session_search_text(nome: str, dati: dict) -> str:
    """Testo minuscolo su cui cercare una sessione (nome, host, utente, porta,
    protocollo, gruppo, tag). Usato da sidebar e quick switcher."""
    tags = dati.get("tags", [])
    if isinstance(tags, str):
        tags = [x.strip() for x in tags.split(",")]
    elif not isinstance(tags, list):
        tags = []
    user = str(dati.get("user") or "")
    if user.startswith("ENC:"):
        user = ""
    parts = [nome, dati.get("host", ""), user, dati.get("port", ""),
             dati.get("protocol", ""), dati.get("group", "")] + [str(x) for x in tags]
    return " ".join(str(x) for x in parts if x).lower()


def is_favorite(dati: dict) -> bool:
    return bool(dati.get("favorite"))


def toggle_favorite(nome: str) -> dict | None:
    """Inverte il flag preferito della sessione. Restituisce i profili aggiornati."""
    profili = load_profiles()
    if nome not in profili or not isinstance(profili[nome], dict):
        return None
    # Lavora su una copia: load_profiles() restituisce la cache, che non deve
    # mostrare un preferito mai arrivato su disco.
    profilo = dict(profili[nome])
    if not profilo.pop("favorite", None):
        profilo["favorite"] = True
    profili = {**profili, nome: profilo}
    return profili if save_profiles(profili) else None


def clear_recent():
    s = load_settings()
    s["recent_sessions"] = []
    save_settings(s)


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

_AUDIT_FILE = os.path.join(_HERE, "audit_log.json")

# Chiavi considerate sensibili: i loro valori vengono oscurati prima di
# scrivere nel log e prima del calcolo dell'hash di integrità.
_SENSITIVE_KEYS: frozenset = frozenset({
    "password", "passwd", "pwd", "secret", "token", "credential",
    "private_key", "pkey", "key", "passphrase", "pass",
    "auth", "authorization", "api_key", "apikey",
})


def _sanitize_audit_entry(obj):
    """Restituisce una copia dell'oggetto con i valori sensibili oscurati.

    Ricorre ricorsivamente su dict e list; qualsiasi chiave il cui nome
    (in minuscolo) sia in ``_SENSITIVE_KEYS`` viene sostituita con la
    stringa ``"[REDACTED]"``.
    """
    if isinstance(obj, dict):
        return {
            k: "[REDACTED]" if k.lower() in _SENSITIVE_KEYS else _sanitize_audit_entry(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_sanitize_audit_entry(item) for item in obj]
    return obj


def _audit_hash(entry: dict, prev_hash: str) -> str:
    """Calcola l'SHA-256 di una voce incluso l'hash della voce precedente (hash chaining).

    L'entry passata qui deve essere già sanificata (nessun valore sensibile).
    SHA-256 è usato esclusivamente per garantire l'integrità della catena,
    non per derivare o proteggere segreti.
    """
    raw = json.dumps(entry, sort_keys=True, ensure_ascii=False) + prev_hash
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def audit_append(entry: dict):
    """Aggiunge una voce all'audit log con hash chaining (integrità) e permessi 0600.

    Non scrive nulla se audit_log_enabled è False nelle impostazioni.
    I valori sensibili (password, token, chiavi) vengono rimossi dalla copia
    che viene scritta su disco e usata per il calcolo dell'hash, così da
    evitare che dati riservati transitino nell'audit log.
    """
    if not load_settings().get("general", {}).get("audit_log_enabled", False):
        return
    try:
        if os.path.exists(_AUDIT_FILE):
            with open(_AUDIT_FILE, "r", encoding="utf-8") as f:
                log = json.load(f)
        else:
            log = []
        # Sanifica prima di toccare il log: nessun dato sensibile su disco
        safe_entry = _sanitize_audit_entry(entry)
        prev_hash = log[-1].get("_hash", "") if log else ""
        safe_entry["_hash"] = _audit_hash(safe_entry, prev_hash)
        log.append(safe_entry)
        # Scrittura atomica: un crash a metà non tronca più l'intero log.
        _write_json_secure(_AUDIT_FILE, log)
    except Exception as e:
        _get_log(__name__).error("Errore scrittura audit_log: %s", e)


def audit_load() -> list:
    if not os.path.exists(_AUDIT_FILE):
        return []
    try:
        with open(_AUDIT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError as e:
        _get_log(__name__).warning("audit_log.json corrotto o troncato: %s", e)
        return []
    except Exception as e:
        _get_log(__name__).warning("Errore lettura audit_log: %s", e)
        return []


def audit_verify() -> bool:
    """Verify the on-disk audit hash chain without trusting stored hashes.

    Un log corrotto o illeggibile è considerato NON integro (un [] silenzioso
    farebbe passare la verifica per buona)."""
    if not os.path.exists(_AUDIT_FILE):
        return True
    try:
        with open(_AUDIT_FILE, "r", encoding="utf-8") as f:
            log = json.load(f)
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(log, list):
        return False
    prev_hash = ""
    for entry in log:
        if not isinstance(entry, dict):
            return False
        stored_hash = entry.get("_hash")
        data = {key: value for key, value in entry.items() if key != "_hash"}
        if not isinstance(stored_hash, str) or _audit_hash(data, prev_hash) != stored_hash:
            return False
        prev_hash = stored_hash
    return True


def audit_clear():
    try:
        fd = os.open(_AUDIT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump([], f)
    except Exception as e:
        _get_log(__name__).error("Errore cancellazione audit_log: %s", e)


def load_credential_profiles() -> list:
    """Load credential profiles with passwords decrypted."""
    cm = _crypto()
    profiles = load_settings().get("credential_profiles", [])
    if not cm:
        return list(profiles)
    out = []
    for p in profiles:
        try:
            out.append({**p, "password": cm.decrypt_field(p.get("password", ""))})
        except (cm.CryptoError, cm.InvalidTokenError):
            # Token corrotto o crypto bloccato: non far fallire l'intera lista.
            out.append(dict(p))
    return out


def save_credential_profiles(profiles: list) -> bool:
    """Save credential profiles encrypting passwords if crypto is active."""
    cm = _crypto()
    s = load_settings()
    if not cm:
        s["credential_profiles"] = list(profiles)
        return save_settings(s)
    try:
        s["credential_profiles"] = [
            {**p, "password": cm.encrypt_field(p.get("password", ""))}
            for p in profiles
        ]
    except cm.CryptoError as e:
        _get_log(__name__).error("Cifratura profili credenziali fallita: %s", e)
        return False
    return save_settings(s)


if __name__ == "__main__":
    p = load_profiles()
    _get_log(__name__).debug("Sessioni caricate: %d", len(p))
    s = load_settings()
    _get_log(__name__).debug("Impostazioni caricate: %s", list(s.keys()))
