"""Passerelle BACnet MS/TP -> BACnet/IP (routeur `router-mstp` de bacnet-stack).

bacpypes3 (démon BACnet de rpinode) ne parle que BACnet/IP. Pour lire les points d'un
équipement MS/TP (ex. carte pCOnet d'une PAC sur un port RS-485 intégré), on fait tourner
le routeur C de bacnet-stack entre le port série et une socket BACnet/IP **sur la boucle
locale** (127.0.0.1, port dédié) : rien n'est diffusé sur le LAN du chantier.

Le démon apprend la route au démarrage (variable RPINODE_MSTP_ROUTE, voir
`route_env()`) et lit alors l'équipement à l'adresse « réseau:mac » (ex. « 2001:0 »)
comme n'importe quel appareil BACnet/IP : découverte d'objets, suivi, enregistrement.

Configuration (data/config.json, absente = passerelle désactivée) :
    "mstp_passerelle": {"device": "/dev/ttyAMA5", "baud": 38400, "mac": 127,
                        "max_master": 127, "network": 2001, "ip_port": 47809}
"""
import logging
import os
import subprocess
import time

logger = logging.getLogger(__name__)

ROUTER_BIN = "/opt/rpinode-bacnet/mstp/bin/router-mstp"
ROUTER_PROC_NAME = "router-mstp"
ROUTER_IP = "127.0.0.1"
LOOPBACK_IFACE = "lo"

DEFAULTS = {"baud": 38400, "mac": 127, "max_master": 127, "network": 2001, "ip_port": 47809}
# Réseau BACnet (côté IP) de la boucle locale : distinct du réseau MS/TP
LOOPBACK_NET_OFFSET = 1000
RESTART_DELAY_S = 10


def _entier(valeur, defaut, mini, maxi):
    try:
        n = int(valeur)
    except (TypeError, ValueError):
        return defaut
    return n if mini <= n <= maxi else defaut


def normaliser(cfg) -> dict | None:
    """Config de la passerelle validée, ou None si absente / sans port série."""
    if not isinstance(cfg, dict) or not str(cfg.get("device") or "").strip():
        return None
    network = _entier(cfg.get("network"), DEFAULTS["network"], 1, 65534)
    return {
        "device": str(cfg["device"]).strip(),
        "baud": _entier(cfg.get("baud"), DEFAULTS["baud"], 9600, 115200),
        "mac": _entier(cfg.get("mac"), DEFAULTS["mac"], 0, 127),
        "max_master": _entier(cfg.get("max_master"), DEFAULTS["max_master"], 0, 127),
        "network": network,
        "ip_port": _entier(cfg.get("ip_port"), DEFAULTS["ip_port"], 1024, 65535),
        "loopback_net": (network + LOOPBACK_NET_OFFSET - 1) % 65534 + 1,
    }


def config_passerelle() -> dict | None:
    from core.config import load_config
    return normaliser(load_config().get("mstp_passerelle"))


def route_env(cfg: dict | None) -> str:
    """Valeur de RPINODE_MSTP_ROUTE pour le démon : « 127.0.0.1:47809=2001 » (vide si inactive)."""
    if not cfg:
        return ""
    return f"{ROUTER_IP}:{cfg['ip_port']}={cfg['network']}"


def parse_route_env(valeur: str):
    """(adresse du routeur, réseau MS/TP) depuis RPINODE_MSTP_ROUTE, ou None."""
    try:
        adresse, reseau = (valeur or "").strip().rsplit("=", 1)
        reseau = int(reseau)
    except ValueError:
        return None
    if not adresse or not 1 <= reseau <= 65534:
        return None
    return adresse, reseau


def adresse_bacnet(cfg: dict, mac) -> str:
    """Adresse routée d'un équipement du bus pour le démon (ex. « 2001:0 »)."""
    if isinstance(mac, str):
        mac = int(mac, 16)
    return f"{cfg['network']}:{int(mac)}"


def equipements_connus(cfg: dict, snapshot: dict) -> list:
    """Équipements vus par la dernière découverte MS/TP (bacwi) sur le port de la passerelle,
    avec leur adresse routée : [{"address": "2001:0", "device": 77000, "mac": "00"}]."""
    params = (snapshot or {}).get("params") or {}
    if params.get("device") and os.path.realpath(params["device"]) != os.path.realpath(cfg["device"]):
        return []
    out = []
    for d in (snapshot or {}).get("devices") or []:
        if d.get("device") is None or not d.get("mac"):
            continue
        try:
            out.append({"address": adresse_bacnet(cfg, d["mac"]), "device": int(d["device"]), "mac": d["mac"]})
        except (TypeError, ValueError):
            continue
    return out


def options_datalist_html() -> str:
    """<option> du champ adresse de l'onglet BACnet/IP pour les équipements de la passerelle."""
    from html import escape

    cfg = config_passerelle()
    if not cfg:
        return ""
    from services.bacnet_mstp import get_mstp_snapshot
    html = ""
    for e in equipements_connus(cfg, get_mstp_snapshot()):
        html += (f"<option value='{escape(e['address'])}'>Équipement MS/TP MAC {escape(e['mac'])} "
                 f"via passerelle (Inst: {e['device']})</option>")
    return html


def port_occupe(device: str) -> bool:
    """True si la passerelle est configurée sur ce port série (il est alors réservé au routeur)."""
    cfg = config_passerelle()
    if not cfg or not device:
        return False
    return os.path.realpath(cfg["device"]) == os.path.realpath(device)


def _router_env(cfg: dict) -> dict:
    env = dict(os.environ)
    env.update({
        "BACNET_IFACE": LOOPBACK_IFACE,
        "BACNET_IP_PORT": str(cfg["ip_port"]),
        "BACNET_IP_NET": str(cfg["loopback_net"]),
        "BACNET_MSTP_NET": str(cfg["network"]),
        "BACNET_MSTP_IFACE": cfg["device"],
        "BACNET_MSTP_BAUD": str(cfg["baud"]),
        "BACNET_MSTP_MAC": str(cfg["mac"]),
        "BACNET_MAX_MASTER": str(cfg["max_master"]),
        "BACNET_MAX_INFO_FRAMES": "10",
        "BACNET_MSTP_NPOLL": "2",
    })
    return env


def run_passerelle(cfg: dict):
    """Lance le routeur et le relance s'il s'arrête (boucle bloquante, à mettre dans un thread)."""
    import atexit

    if not os.path.exists(ROUTER_BIN):
        logger.error(f"Passerelle MS/TP : binaire introuvable ({ROUTER_BIN}), voir drivers/mstp/build_mstp.sh")
        return
    # Un routeur resté orphelin (main.py tué par run.sh) garde le port série : on le retire.
    subprocess.run(["pkill", "-x", ROUTER_PROC_NAME], check=False)
    time.sleep(0.5)

    state = {"proc": None}

    def cleanup():
        proc = state["proc"]
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    atexit.register(cleanup)
    while True:
        logger.info(
            f"Passerelle MS/TP : {cfg['device']} @ {cfg['baud']} bauds (MAC {cfg['mac']}, "
            f"réseau {cfg['network']}) <-> {ROUTER_IP}:{cfg['ip_port']}"
        )
        try:
            state["proc"] = subprocess.Popen(
                [ROUTER_BIN], env=_router_env(cfg),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            code = state["proc"].wait()
            logger.warning(f"Passerelle MS/TP arrêtée (code {code}), relance dans {RESTART_DELAY_S} s")
        except Exception as e:
            logger.error(f"Passerelle MS/TP : lancement impossible : {e}")
        time.sleep(RESTART_DELAY_S)
