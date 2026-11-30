import logging
import re
import shlex
import socket
import subprocess
import time

from core.database import get_db_connection
from core.sys import ping_check
from services.network import get_interface_status

logger = logging.getLogger(__name__)

# Constantes
RESCUE_SSID = "RPIRESCUE"
RESCUE_CON_NAME = "rpirescue"  # Correspond à ce qui existe déjà dans nmcli
WLAN_IFACE = "wlan0"

def run_wifi_manager():
    """
    Boucle principale de gestion du WiFi.
    Suit les règles de ``wifi.md``.
    """
    logger.info("Démarrage du gestionnaire WiFi robuste.")
    
    while True:
        try:
            manage_wifi(force=False)
        except Exception as e:
            logger.error(f"Erreur dans manage_wifi: {e}")
        try:
            manage_lan_secours()
        except Exception as e:
            logger.error(f"Erreur dans manage_lan_secours: {e}")
        time.sleep(60) # Vérification toutes les minutes

def manage_wifi(force=False):
    """Applique la logique de décision WiFi."""
    # 1. État de la 4G
    wwan_alive = ping_check(interface="wwan0")
    
    # 2. Récupérer le chantier actuel
    site_info = _get_current_site_info()
    site_id = site_info['id'] if site_info else None
    
    # 3. Récupérer la config WiFi du chantier
    wifi_config = _get_site_wifi_config(site_id) if site_id else None
    
    # LOGIQUE DE DÉCISION
    
    # RÈGLE A: Si wwan0 est perdu, on tente le Rescue WiFi
    if not wwan_alive:
        logger.warning("wwan0 (4G) hors ligne. Tentative de secours...")
        if _is_ssid_visible(RESCUE_SSID):
            logger.info(f"SSID {RESCUE_SSID} détecté. Activation du mode secours.")
            _ensure_client_mode(RESCUE_CON_NAME, force=force)
            return
        # Adaptation du 2026-10-25 (voir wifi.md) : sans 4G, le WiFi du chantier
        # courant, s'il est visible, est utilisé. Sinon un boîtier dont la SIM
        # est hors service reste sans Internet sur un chantier équipé.
        if wifi_config and wifi_config['ssid'] and _is_ssid_visible(wifi_config['ssid']):
            logger.info(f"wwan0 hors ligne. WiFi chantier {wifi_config['ssid']} visible, connexion.")
            _connect_site_wifi(site_id, wifi_config, force=force)
            return
        # Plus de point d'accès local depuis le 2026-10-27 (voir wifi.md) :
        # sur place, l'accès de secours est RPIRESCUE ou le Bluetooth.
        logger.info(f"Ni {RESCUE_SSID} ni WiFi chantier visible : wlan0 laissé tel quel.")
        return

    # RÈGLE B: wwan0 est OK. On regarde si on a une config chantier pour wlan0
    if wifi_config and wifi_config['ssid']:
        logger.info(f"wwan0 OK. Application de la config WiFi chantier: {wifi_config['ssid']}")
        _connect_site_wifi(site_id, wifi_config, force=force)
    else:
        # RÈGLE C: Pas de config chantier, la 4G suffit (plus de point d'accès).
        logger.debug("wwan0 OK et pas de config WiFi chantier : rien à faire sur wlan0.")

# --- Secours Internet par le LAN filaire (voir wifi.md, « SECOURS PAR LE LAN ») ---

# Cibles testées : Internet est joignable si l'une d'elles répond.
INTERNET_TARGETS = ("8.8.8.8", "1.1.1.1")
# Métrique de la route provisoire : sous celle du Wi-Fi (600), donc prioritaire.
LAN_SECOURS_METRIC = 50
# Nombre de vérifications consécutives avant de basculer (dans un sens ou l'autre).
LAN_SECOURS_CONFIRMATIONS = 2
# Mode « LAN préféré » : tours à attendre avant de retester le LAN après un échec
# (chaque essai fait passer tout le trafic par le LAN pendant quelques secondes).
LAN_PREFERE_REESSAI = 10

_secours_compteur = 0
_lan_reessai = 0


def internet_via(interface):
    """True si Internet répond en sortant par cette interface (ping lié à l'interface :
    il n'utilise que les routes de cette interface, pas la route par défaut)."""
    return any(ping_check(interface=interface, target=t) for t in INTERNET_TARGETS)


def _lan_gateway(dev):
    """Passerelle du LAN filaire, même quand le profil est en never-default :
    passerelle active, sinon option « routers » du bail DHCP, sinon celle du profil."""
    def nm_get(args):
        res = subprocess.run(["nmcli", "-g"] + args, capture_output=True, text=True, timeout=10)
        return res.stdout.strip() if res.returncode == 0 else ""

    gw = nm_get(["IP4.GATEWAY", "dev", "show", dev])
    if gw:
        return gw
    # « routers » seul : la liste contient aussi « requested_routers = 1 ».
    match = re.search(r"(?<!\w)routers = (\d+\.\d+\.\d+\.\d+)", nm_get(["DHCP4.OPTION", "dev", "show", dev]))
    if match:
        return match.group(1)
    con = nm_get(["GENERAL.CONNECTION", "dev", "show", dev])
    return nm_get(["ipv4.gateway", "con", "show", con]) if con else ""


def _secours_route_active(dev):
    res = subprocess.run(["ip", "-4", "route", "show", "default", "dev", dev, "metric", str(LAN_SECOURS_METRIC)],
                         capture_output=True, text=True, timeout=10)
    return bool(res.stdout.strip())


def _secours_route(action, dev, gateway=None):
    """Ajoute (replace) ou retire la route par défaut provisoire par le LAN. Elle est
    posée hors NetworkManager (non persistante) : un redémarrage la fait disparaître."""
    cmd = ["sudo", "ip", "-4", "route", action, "default"]
    if gateway:
        cmd += ["via", gateway]
    cmd += ["dev", dev, "metric", str(LAN_SECOURS_METRIC)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if res.returncode != 0:
        logger.error(f"ip route {action} (secours LAN) a échoué : {res.stderr.strip()}")
    return res.returncode == 0


def manage_lan_secours():
    """Secours Internet par le LAN filaire, si la config lan_internet_secours l'autorise.

    Sans Internet par la 4G (wwan0) ni par le Wi-Fi (wlan0) pendant
    LAN_SECOURS_CONFIRMATIONS vérifications, et si Internet répond par la passerelle
    du LAN, une route par défaut provisoire passe par le LAN. Elle est retirée dès
    que la 4G ou le Wi-Fi répondent de nouveau (même nombre de vérifications)."""
    global _secours_compteur
    from core.config import lan_interface, lan_internet_secours, lan_internet_prefere, lan_default_route

    dev = lan_interface()
    actif = _secours_route_active(dev)

    if not lan_internet_secours() or lan_default_route():
        # Désactivé (ou le LAN fournit déjà la route par défaut) : rien de provisoire.
        if actif:
            logger.info(f"Secours LAN désactivé dans la config : route provisoire par {dev} retirée.")
            _secours_route("del", dev)
        _secours_compteur = 0
        return

    if lan_internet_prefere():
        _lan_prefere(dev, actif)
        return

    acces_normal = internet_via("wwan0") or internet_via(WLAN_IFACE)

    if actif:
        if not acces_normal:
            _secours_compteur = 0
            return
        _secours_compteur += 1
        if _secours_compteur >= LAN_SECOURS_CONFIRMATIONS:
            logger.warning(f"Internet revenu par la 4G ou le Wi-Fi : fin du secours par le LAN {dev}.")
            _secours_route("del", dev)
            _secours_compteur = 0
        return

    if acces_normal:
        _secours_compteur = 0
        return
    _secours_compteur += 1
    if _secours_compteur < LAN_SECOURS_CONFIRMATIONS:
        return

    if _essayer_lan(dev, "Pas d'Internet par la 4G ni le Wi-Fi"):
        _secours_compteur = 0


def _lan_prefere(dev, actif):
    """Mode « LAN préféré » : la route provisoire par le LAN est posée dès qu'Internet
    y répond. Elle n'est retirée que si le LAN perd Internet pendant
    LAN_SECOURS_CONFIRMATIONS vérifications ET que la 4G ou le Wi-Fi répondent ;
    le LAN est alors retesté tous les LAN_PREFERE_REESSAI tours."""
    global _secours_compteur, _lan_reessai

    if actif:
        if internet_via(dev):
            _secours_compteur = 0
            return
        _secours_compteur += 1
        if _secours_compteur < LAN_SECOURS_CONFIRMATIONS:
            return
        if internet_via("wwan0") or internet_via(WLAN_IFACE):
            logger.warning(f"Plus d'Internet par le LAN {dev} : retour sur la 4G ou le Wi-Fi.")
            _secours_route("del", dev)
            _secours_compteur = 0
            _lan_reessai = LAN_PREFERE_REESSAI
        return

    if _lan_reessai > 0:
        _lan_reessai -= 1
        return
    if not _essayer_lan(dev, "LAN préféré"):
        _lan_reessai = LAN_PREFERE_REESSAI


def _essayer_lan(dev, motif):
    """Pose la route provisoire par la passerelle du LAN et la garde si Internet y
    répond ; sinon la retire. Retourne True si la route est en place."""
    gateway = _lan_gateway(dev)
    if not gateway:
        logger.info(f"{motif}, mais pas de passerelle connue sur {dev} : Internet par le LAN impossible.")
        return False
    if not _secours_route("replace", dev, gateway):
        return False
    if internet_via(dev):
        logger.warning(f"{motif} : Internet par le LAN {dev} (passerelle {gateway}).")
        return True
    logger.info(f"{motif}, mais pas d'Internet par la passerelle {gateway} du LAN : route retirée.")
    _secours_route("del", dev)
    return False


def _connect_site_wifi(site_id, wifi_config, force=False):
    # On utilise une connexion nommée d'après le chantier pour nmcli
    _ensure_client_mode(
        f"site-{site_id}-wifi",
        wifi_config['ssid'],
        wifi_config['psk'],
        method=wifi_config['method'],
        addresses=wifi_config['addresses'],
        gateway=wifi_config['gateway'],
        dhcp_range=wifi_config.get('dhcp_range'),
        force=force
    )

def _get_current_site_info():
    hostname = socket.gethostname()
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT s.id, s.name 
            FROM sites s
            JOIN node_presence p ON s.id = p.site_id
            JOIN nodes n ON p.node_id = n.id
            WHERE n.hostname = ? AND p.is_current = 1
            LIMIT 1
            """,
            (hostname,)
        )
        return cursor.fetchone()

def _get_site_wifi_config(site_id):
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ssid, psk, method, addresses, gateway, dhcp_range FROM site_network_profiles WHERE site_id = ? AND interface = 'wlan0'",
            (site_id,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

def get_visible_ssids():
    """Retourne une liste des SSIDs visibles sans doublons."""
    try:
        # On force un rescan léger
        subprocess.run(["sudo", "nmcli", "device", "wifi", "rescan"], timeout=5, capture_output=True)
        
        # On récupère la liste (SSID, BSSID, SIGNAL, BARS, SECURITY)
        # Mais on ne garde que le SSID pour la liste de choix
        cmd = ["nmcli", "-t", "-f", "SSID,SIGNAL", "dev", "wifi", "list"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        
        ssids = {}
        for line in res.stdout.splitlines():
            parts = line.split(':')
            if len(parts) >= 2:
                ssid = parts[0].strip()
                try:
                    signal = int(parts[1])
                except:
                    signal = 0
                
                if ssid and (ssid not in ssids or signal > ssids[ssid]):
                    ssids[ssid] = signal
        
        # Tri par signal décroissant
        sorted_ssids = sorted(ssids.keys(), key=lambda x: ssids[x], reverse=True)
        return sorted_ssids
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des SSIDs: {e}")
        return []

def _is_ssid_visible(ssid):
    try:
        subprocess.run(["sudo", "nmcli", "device", "wifi", "rescan"], timeout=5, capture_output=True)
        cmd = ["nmcli", "-t", "-f", "SSID", "dev", "wifi", "list"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        return ssid in [line.strip() for line in res.stdout.splitlines()]
    except:
        return False

def _normalize_addresses(addresses):
    """
    Normalise une valeur d'adresses IP (JSON list, JSON string, ou CSV) en une liste
    de chaînes CIDR propres. Protège contre un double encodage JSON en amont (ex.
    synchro flotte), qui produirait sinon une adresse invalide côté nmcli et
    laisserait l'interface sans IP.
    """
    import json
    try:
        parsed = json.loads(addresses) if addresses else []
        addrs_list = parsed if isinstance(parsed, list) else [parsed]
    except Exception:
        addrs_list = (addresses or "").split(",")

    addrs_list = [str(a).strip().strip('"').strip("'").strip() for a in addrs_list]
    return [a for a in addrs_list if a]

def _ensure_client_mode(con_name, ssid=None, psk=None, method="auto", addresses=None, gateway=None, dhcp_range=None, force=False):
    """S'assure que wlan0 est connecté à l'AP spécifié."""
    # 1. Vérifier si déjà connecté à cette connexion
    status = subprocess.run(["nmcli", "-t", "-f", "DEVICE,CONNECTION", "dev", "status"], capture_output=True, text=True)
    if f"wlan0:{con_name}" in status.stdout and not force:
        return # Déjà OK et pas de forçage

    logger.info(f"Configuration/Activation de la connexion client: {con_name} (SSID: {ssid})")
    
    # 2. Créer/Mettre à jour la connexion si c'est un site (on ne touche pas au rescue existant)
    if ssid:
        opts = f"802-11-wireless.ssid {shlex.quote(ssid)} connection.autoconnect yes connection.autoconnect-priority 50 "
        if psk:
            opts += f"wifi-sec.key-mgmt wpa-psk wifi-sec.psk {shlex.quote(psk)} "
        else:
            opts += "wifi-sec.key-mgmt none "
        
        # Gestion de l'IP
        if method == "manual" and addresses:
            addrs_nm = ",".join(_normalize_addresses(addresses))
            opts += f"ipv4.method manual ipv4.addresses {shlex.quote(addrs_nm)} "
            if gateway:
                opts += f"ipv4.gateway {shlex.quote(gateway)} "
            else:
                opts += "ipv4.gateway '' "
        elif method == "shared":
            addrs_nm = ",".join(_normalize_addresses(addresses))
            opts += f"ipv4.method shared ipv4.addresses {shlex.quote(addrs_nm)} "
            if gateway:
                opts += f"ipv4.gateway {shlex.quote(gateway)} "
            else:
                opts += "ipv4.gateway '' "
            if dhcp_range:
                opts += f"ipv4.shared-dhcp-range {shlex.quote(dhcp_range)} "
            else:
                opts += "ipv4.shared-dhcp-range '' "
        else:
            opts += "ipv4.method auto "
            
        # Métrique 600 pour laisser la 4G prioritaire si elle est UP,
        # tout en permettant au WiFi de fournir la passerelle par défaut en cas de coupure 4G.
        opts += "ipv4.never-default no ipv4.route-metric 600 "

        check = subprocess.run(["nmcli", "con", "show", con_name], capture_output=True)
        if check.returncode == 0:
            subprocess.run(f"sudo nmcli con mod '{con_name}' {opts}", shell=True)
        else:
            subprocess.run(f"sudo nmcli con add type wifi ifname wlan0 con-name '{con_name}' {opts}", shell=True)
    elif con_name == RESCUE_CON_NAME:
        subprocess.run(f"sudo nmcli con mod '{con_name}' ipv4.never-default no ipv4.route-metric 600", shell=True, capture_output=True)

    # 3. Basculer
    subprocess.run(["sudo", "nmcli", "con", "up", con_name], timeout=30)
