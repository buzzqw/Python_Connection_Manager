"""
exporter.py - Esportazione connessioni e inventario da PCM
Supporta:
  • OpenSSH Config  (~/.ssh/config)
  • CSV / Foglio di calcolo (.csv)
  • JSON Portabile / Backup (.json)
  • mRemoteNG XML (confCons.xml)
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from protocols import DEFAULT_PORT

_PROTO_TO_MREMOTENG: dict[str, str] = {
    "ssh": "SSH2",
    "rdp": "RDP",
    "vnc": "VNC",
    "telnet": "Telnet",
    "sftp": "SFTP",
    "ftp": "FTP",
    "file_transfer": "SFTP",
    "serial": "Serial",
}


def _protocollo_mremoteng(dati: dict) -> str:
    """Risolve il protocollo reale di una sessione di trasferimento file.

    In PCM i profili salvati usano ``file_transfer`` + ``ft_protocol``:
    mRemoteNG deve ricevere FTP/FTPS/SFTP, non sempre SFTP.
    """
    proto = dati.get("protocol", "ssh")
    if proto in ("file_transfer", "sftp", "ftp"):
        ft = str(dati.get("ft_protocol") or "").strip().upper()
        if ft in ("FTP", "FTPS", "SFTP"):
            return ft
        if proto == "sftp":
            return "SFTP"
        if proto == "ftp":
            return "FTPS" if dati.get("ftp_tls") else "FTP"
        return "SFTP"
    return _PROTO_TO_MREMOTENG.get(proto, "SSH2")


def _filtra_profili(profili: dict, gruppo: str | None = None) -> dict:
    """Filtra i profili in base al gruppo (se specificato). Include sottogruppi."""
    if not gruppo:
        return {k: dict(v) for k, v in profili.items() if isinstance(v, dict)}

    risultato = {}
    gruppo_slash = f"{gruppo}/"
    for nome, dati in profili.items():
        if not isinstance(dati, dict):
            continue
        g = dati.get("group", "")
        if g == gruppo or g.startswith(gruppo_slash):
            risultato[nome] = dict(dati)
    return risultato


def _formatta_jump(dati: dict) -> str:
    """Compone la specifica ProxyJump completa (utente, host, porta, IPv6)."""
    host = (dati.get("jump_host") or "").strip()
    if not host:
        return ""
    user = (dati.get("jump_user") or "").strip()
    port = str(dati.get("jump_port") or "22").strip()

    # Gli alias ssh_config non possono contenere spazi o slash
    host = host.replace(" ", "_").replace("/", "-")
    user = user.replace(" ", "_")
    if ":" in host and not host.startswith("["):     # IPv6 letterale
        host = f"[{host}]"

    spec = f"{user}@{host}" if user else host
    if port and port != "22":
        spec += f":{port}"
    return spec


def esporta_ssh_config(profili: dict, gruppo: str | None = None) -> tuple[str, int]:
    """
    Esporta le sessioni SSH compatibili in formato ~/.ssh/config di OpenSSH.
    Ritorna (testo_config, conteggio_sessioni).
    """
    filtrati = _filtra_profili(profili, gruppo)
    righe = [
        "# ==============================================================================",
        "# OpenSSH Configuration — Esportata da Python Connection Manager (PCM)",
        "# ==============================================================================",
        "",
    ]
    conteggio = 0

    for nome, dati in sorted(filtrati.items()):
        proto = dati.get("protocol", "ssh")
        # validate_profiles() normalizza "sftp" → "file_transfer": senza
        # questo controllo le sessioni SFTP salvate non venivano esportate.
        is_sftp = (proto == "sftp" or
                   (proto == "file_transfer" and
                    str(dati.get("ft_protocol") or "").strip().upper() == "SFTP"))
        if proto not in ("ssh", "mosh") and not is_sftp:
            continue

        host = (dati.get("host") or "").strip()
        if not host:
            continue

        # Alias SSH: rimuove caratteri non validi
        alias_clean = nome.replace(" ", "_").replace("/", "-")
        user = (dati.get("user") or "").strip()
        port = str(dati.get("port") or "22").strip()
        pkey = (dati.get("private_key") or "").strip()
        jump_spec = _formatta_jump(dati)
        notes = (dati.get("notes") or "").strip()
        compress = dati.get("compression", False)
        keepalive = dati.get("keepalive", False)

        righe.append(f"Host {alias_clean}")
        if alias_clean != nome:
            righe.append(f"    # Nome PCM: {nome}")
        if notes:
            for n_line in notes.splitlines():
                if n_line.strip():
                    righe.append(f"    # {n_line.strip()}")

        righe.append(f"    HostName {host}")
        if user:
            righe.append(f"    User {user}")
        if port and port != "22":
            righe.append(f"    Port {port}")
        if pkey:
            righe.append(f'    IdentityFile "{pkey}"' if " " in pkey
                         else f"    IdentityFile {pkey}")
        if jump_spec:
            righe.append(f"    ProxyJump {jump_spec}")
        if compress:
            righe.append("    Compression yes")
        if keepalive:
            righe.append("    ServerAliveInterval 30")
            righe.append("    ServerAliveCountMax 3")

        righe.append("")
        conteggio += 1

    return "\n".join(righe), conteggio


def esporta_csv(profili: dict, gruppo: str | None = None) -> tuple[str, int]:
    """
    Esporta le sessioni in formato CSV compatibile Excel / LibreOffice.
    Ritorna (testo_csv, conteggio_sessioni).
    """
    filtrati = _filtra_profili(profili, gruppo)
    output = io.StringIO()
    writer = csv.writer(output, dialect="excel")

    writer.writerow(["Nome", "Protocollo", "Host", "Porta", "Utente", "Gruppo", "Tag", "Note"])
    conteggio = 0

    for nome, dati in sorted(filtrati.items()):
        proto = dati.get("protocol", "ssh")
        host = dati.get("host", "")
        port = str(dati.get("port", ""))
        user = dati.get("user", "")
        grp = dati.get("group", "")
        tags_raw = dati.get("tags", [])
        if isinstance(tags_raw, list):
            tags_str = ", ".join(str(t).strip() for t in tags_raw if str(t).strip())
        else:
            tags_str = str(tags_raw).strip()
        notes = str(dati.get("notes") or "").replace("\r\n", " ").replace("\n", " ").strip()

        writer.writerow([nome, proto, host, port, user, grp, tags_str, notes])
        conteggio += 1

    return output.getvalue(), conteggio


def esporta_json(profili: dict, gruppo: str | None = None, include_passwords: bool = False) -> tuple[str, int]:
    """
    Esporta le sessioni in formato JSON portabile (sanificato).
    Ritorna (testo_json, conteggio_sessioni).
    """
    filtrati = _filtra_profili(profili, gruppo)
    puliti = {}
    conteggio = 0

    for nome, dati in sorted(filtrati.items()):
        copia = dict(dati)
        # Rimuove chiavi di runtime e metadati interni
        copia.pop("_inherits_from", None)
        copia.pop("_inherits_values", None)
        copia.pop("_sorgente", None)
        copia.pop("_ssh_alias", None)
        if not include_passwords:
            copia["password"] = ""
            # TOTP è una credenziale a tutti gli effetti: va escluso come la
            # password, altrimenti finirebbe in chiaro nel backup esportato.
            copia["totp_secret"] = ""
        puliti[nome] = copia
        conteggio += 1

    return json.dumps(puliti, indent=2, ensure_ascii=False), conteggio


def esporta_mremoteng(profili: dict, gruppo: str | None = None) -> tuple[str, int]:
    """
    Esporta le sessioni in formato mRemoteNG XML (confCons.xml).
    Organizza ricorsivamente le cartelle in base al gruppo.
    Ritorna (testo_xml, conteggio_sessioni).
    """
    filtrati = _filtra_profili(profili, gruppo)
    root = ET.Element("Connections")
    container_cache: dict[str, ET.Element] = {"": root}

    conteggio = 0
    for nome, dati in sorted(filtrati.items()):
        proto_pcm = dati.get("protocol", "ssh")
        proto_mrng = _protocollo_mremoteng(dati)
        host = (dati.get("host") or "").strip()
        port = str(dati.get("port") or DEFAULT_PORT.get(proto_pcm) or "22").strip()
        if proto_pcm == "serial":
            host = str(dati.get("device") or "").strip()
            port = str(dati.get("baud") or "9600").strip()
        user = (dati.get("user") or "").strip()
        notes = (dati.get("notes") or "").strip()
        grp = (dati.get("group") or "").strip()

        # Risolvi gerarchia cartelle container
        parent_el = root
        if grp:
            parti = [p.strip() for p in grp.split("/") if p.strip()]
            path_accum = ""
            for p in parti:
                prev_accum = path_accum
                path_accum = f"{path_accum}/{p}" if path_accum else p
                if path_accum not in container_cache:
                    p_node = ET.SubElement(container_cache[prev_accum], "Node")
                    p_node.attrib["Name"] = p
                    p_node.attrib["Type"] = "Container"
                    p_node.attrib["Expanded"] = "True"
                    container_cache[path_accum] = p_node
            parent_el = container_cache[path_accum]

        conn_node = ET.SubElement(parent_el, "Node")
        conn_node.attrib["Name"] = nome
        conn_node.attrib["Type"] = "Connection"
        conn_node.attrib["Protocol"] = proto_mrng
        conn_node.attrib["Hostname"] = host
        conn_node.attrib["Port"] = port
        conn_node.attrib["Username"] = user
        conn_node.attrib["Description"] = notes

        if proto_pcm == "rdp":
            conn_node.attrib["Domain"] = dati.get("rdp_domain", "")
            conn_node.attrib["RedirectClipboard"] = "True" if dati.get("redirect_clipboard", True) else "False"
            conn_node.attrib["RedirectDrives"] = "True" if dati.get("redirect_drives", False) else "False"

        conteggio += 1

    # Formatta XML con indentazione
    ET.indent(root, space="  ", level=0)
    xml_str = ET.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8")
    return xml_str, conteggio


def esporta_su_file(contenuto: str, percorso: str | Path) -> None:
    """Scrive il contenuto esportato su disco con codifica UTF-8.

    Il file può contenere credenziali o essere ~/.ssh/config: la scrittura è
    atomica (temp file + os.replace) così un errore durante la scrittura non
    lascia il file di destinazione troncato o vuoto. Il permesso finale è 0600.
    """
    # Un collegamento simbolico (es. ~/.ssh/config gestito tra i dotfile) va
    # seguito: os.replace() lo sostituirebbe con un file normale.
    p = Path(os.path.realpath(os.path.expanduser(str(percorso))))
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.pcm-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(contenuto)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
