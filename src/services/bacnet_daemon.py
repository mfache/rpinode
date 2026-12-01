import asyncio
import json
import logging
import os
import socket
import queue
import sys
from datetime import datetime

# Permettre à ce script qui tourne sous un virtualenv isolé (pour bacpypes3) 
# de quand même importer les paquets installés sur le système global (comme paho-mqtt)
sys.path.append("/usr/lib/python3/dist-packages")
try:
    import paho.mqtt.client as mqtt
except ImportError:
    import paho.mqtt.client as mqtt # Should fail if really missing

from bacpypes3.app import Application
from bacpypes3.argparse import SimpleArgumentParser
from bacpypes3.pdu import Address
from bacpypes3.apdu import ErrorRejectAbortNack
from bacpypes3.basetypes import ErrorType

try:  # lancé comme script (dossier services/ dans sys.path) ou importé par les tests
    from mstp_passerelle import parse_route_env as parse_mstp_route
except ImportError:
    from services.mstp_passerelle import parse_route_env as parse_mstp_route

logger = logging.getLogger(__name__)

MQTT_BROKER = "127.0.0.1"
MQTT_PORT = 1883
# Nombre max de lectures BACnet (read_property) en vol en même temps, tous appareils
# confondus. Évite de saturer un appareil distant (file APDU limitée) ou la pile
# BACpypes3 locale (pool d'invoke-ID / socket) quand un lot de dizaines de points est
# demandé d'un coup (ex: recherche dans le dictionnaire BACnet).
READ_CONCURRENCY_LIMIT = 4

#: Types d'objets commandables (priority-array), au format « type:instance ».
OBJETS_COMMANDABLES = ("analog-output", "analog-value", "binary-output", "binary-value",
                       "multi-state-output", "multi-state-value")

def pick_ipv4(ip_addr_output):
    """(ip, prefix) dans la sortie de `ip -o -4 addr show`, en préférant une adresse
    du chantier à une adresse de lien local 169.254.x.x (le pont br0 des boîtiers
    EDATEC garde les deux en permanence). None si aucune adresse."""
    import re
    found = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", ip_addr_output)
    for ip, prefix in found:
        if not ip.startswith("169.254."):
            return ip, prefix
    return found[0] if found else None


class BacnetMqttDaemon:
    def __init__(self, iface="auto", port=47808, bbmd_ttl=0):
        self.iface = iface
        self.port = port
        self.app = None
        try:
            self.mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bacnet_daemon_{os.getpid()}")
        except AttributeError:
            self.mqtt_client = mqtt.Client(client_id=f"bacnet_daemon_{os.getpid()}")
        self.mqtt_client.on_connect = self.on_mqtt_connect
        self.mqtt_client.on_message = self.on_mqtt_message
        self.msg_queue = queue.Queue()

    def get_iface_cidr(self):
        try:
            import subprocess, re
            # RPINODE_LAN_IFACE est transmis par main.py (config lan_interface : eth0 ou br0)
            lan = os.environ.get("RPINODE_LAN_IFACE") or "eth0"
            candidates = [self.iface] if self.iface and self.iface != "auto" else [lan, "wlan0"]
            
            # 1. On cherche d'abord une interface avec un câble / lien physique actif et une IP
            for cand in candidates:
                try:
                    with open(f"/sys/class/net/{cand}/carrier") as f:
                        if f.read().strip() == "1":
                            out = subprocess.check_output(["ip", "-o", "-4", "addr", "show", "dev", cand], stderr=subprocess.DEVNULL).decode()
                            m = pick_ipv4(out)
                            if m:
                                self.iface = cand
                                return f"{m[0]}/{m[1]}"
                except Exception:
                    pass

            # 2. Sinon, on prend la première interface candidate qui a une adresse IPv4 active
            for cand in candidates:
                try:
                    out = subprocess.check_output(["ip", "-o", "-4", "addr", "show", "dev", cand], stderr=subprocess.DEVNULL).decode()
                    m = pick_ipv4(out)
                    if m:
                        self.iface = cand
                        return f"{m[0]}/{m[1]}"
                except Exception:
                    pass
        except Exception:
            pass
        return "0.0.0.0/0"

    async def start(self):
        self.loop = asyncio.get_running_loop()
        
        # 1. Connexion MQTT
        self.mqtt_client.connect(MQTT_BROKER, MQTT_PORT, 60)
        self.mqtt_client.loop_start()

        # 2. Initialisation BACnet (BACpypes3)
        cidr = self.get_iface_cidr()
        parser = SimpleArgumentParser()
        # Instance unique pour le boitier (evite les conflits)
        args = parser.parse_args(["--name", "RPINode-Daemon", "--instance", "4194301", "--address", cidr])
        
        self.app = Application.from_args(args)
        logger.info(f"Démon BACnet démarré sur {cidr} (instance {args.instance})")

        # Passerelle MS/TP (services/mstp_passerelle.py) : routeur joignable sur la boucle
        # locale ; sans cette route statique, aucun Who-Is-Router ne le trouverait (il
        # n'écoute pas sur le LAN).
        self.mstp_network = None
        route = parse_mstp_route(os.environ.get("RPINODE_MSTP_ROUTE", ""))
        if route:
            router_addr, network = route
            try:
                await self.app.nsap.update_router_references(None, Address(router_addr), [network])
                self.mstp_network = network
                logger.info(f"Route vers le réseau MS/TP {network} par la passerelle {router_addr}")
            except Exception as e:
                logger.error(f"Route MS/TP {network} par {router_addr} impossible : {e}")

        # Hook pour écouter les I-Am passifs
        self.app.i_am = self.on_i_am_received

        # Boucle infinie pour maintenir le démon en vie et traiter les messages MQTT
        while True:
            while not self.msg_queue.empty():
                topic, payload = self.msg_queue.get()
                if topic == "rpinode/bacnet/cmd/whois":
                    low = payload.get("low")
                    high = payload.get("high")
                    asyncio.create_task(self.send_whois(low, high))
                elif topic == "rpinode/bacnet/cmd/write":
                    asyncio.create_task(self.process_writes(payload.get("job_id"), payload.get("points", [])))
                elif topic == "rpinode/bacnet/cmd/read":
                    job_id = payload.get("job_id", "default")
                    points = payload.get("points", [])
                    asyncio.create_task(self.process_reads(job_id, points))
                elif topic == "rpinode/bacnet/cmd/probe":
                    job_id = payload.get("job_id", "default")
                    ip = payload.get("ip")
                    if ip:
                        asyncio.create_task(self.process_probe(job_id, ip))
                elif topic == "rpinode/bacnet/cmd/discover":
                    job_id = payload.get("job_id", "default")
                    ip = payload.get("ip")
                    device_instance = payload.get("device_instance")
                    if ip and device_instance:
                        asyncio.create_task(self.process_discover(job_id, ip, device_instance))
                elif topic == "rpinode/bacnet/cmd/whohas":
                    job_id = payload.get("job_id", "default")
                    object_name = payload.get("object_name")
                    if object_name:
                        asyncio.create_task(self.process_whohas(job_id, object_name))
                elif topic == "rpinode/bacnet/cmd/catalog":
                    job_id = payload.get("job_id", "default")
                    ip = payload.get("ip")
                    device_instance = payload.get("device_instance")
                    if ip and device_instance:
                        asyncio.create_task(self.process_catalog(job_id, ip, device_instance))
            await asyncio.sleep(0.1)

    def on_mqtt_connect(self, client, userdata, flags, rc, properties=None):
        logger.info("Connecté au broker MQTT")
        client.subscribe("rpinode/bacnet/cmd/whois")
        client.subscribe("rpinode/bacnet/cmd/read")
        client.subscribe("rpinode/bacnet/cmd/write")
        client.subscribe("rpinode/bacnet/cmd/probe")
        client.subscribe("rpinode/bacnet/cmd/discover")
        client.subscribe("rpinode/bacnet/cmd/whohas")
        client.subscribe("rpinode/bacnet/cmd/catalog")

    def on_mqtt_message(self, client, userdata, msg):
        topic = msg.topic
        try:
            payload = json.loads(msg.payload.decode('utf-8'))
        except json.JSONDecodeError:
            return
        # Paho tourne dans un thread séparé. On transmet à la boucle asyncio via une Queue thread-safe
        self.msg_queue.put((topic, payload))

    def on_i_am_received(self, app, i_am):
        """Callback déclenché à chaque I-Am vu sur le réseau (passif ou en réponse à Who-Is)."""
        dev_id = i_am.iAmDeviceIdentifier[1]
        addr = str(i_am.pduSource)
        vendor_id = i_am.vendorID
        
        # addr contiendra "192.168.1.10" (IP) ou "2001:14" (MS/TP) automatiquement !
        evt = {
            "device_instance": dev_id,
            "address": addr,
            "vendor_id": vendor_id,
            "timestamp": datetime.now().isoformat()
        }
        self.mqtt_client.publish("rpinode/bacnet/evt/iam", json.dumps(evt))

    async def process_probe(self, job_id, ip):
        """Sonde un équipement IP pour lire son object-name, vendor-name et object-identifier."""
        info = {}
        try:
            # 1. Lire device object identifier (pour avoir l'instance)
            # En BACnet, on peut lire object-identifier de l'objet device sans connaitre son instance exacte
            # Mais souvent, on lit plutôt vendor-identifier, vendor-name, object-name.
            # En BACpypes3, faire un whois ciblé à l'IP est souvent plus sûr pour récupérer l'instance.
            # On va émettre un who-is unicast
            iam_list = await self.app.who_is(address=Address(ip), timeout=2.0)
            if iam_list:
                iam = iam_list[0]
                info["instance"] = iam.iAmDeviceIdentifier[1]
                info["vendor_id"] = iam.vendorID
                
                # Lire l'object-name
                objid = f"device:{info['instance']}"
                try:
                    name = await asyncio.wait_for(
                        self.app.read_property(Address(ip), objid, "object-name"),
                        timeout=2.0
                    )
                    info["name"] = str(name)
                except (Exception, ErrorRejectAbortNack):
                    pass
                    
        except (Exception, ErrorRejectAbortNack) as e:
            info["error"] = str(e)
            
        self.mqtt_client.publish(f"rpinode/bacnet/res/probe/{job_id}", json.dumps(info))

    # Lectures groupées (ReadPropertyMultiple) : indispensables sur MS/TP derrière la
    # passerelle (75 ms par lecture simple, une carte pCOnet de 670 objets = 1 400
    # lectures) ; les équipements sans segmentation refusent les grosses réponses, d'où
    # des lots modestes qui rétrécissent d'eux-mêmes en cas de refus.
    RPM_OBJECT_LIST_BATCH = 40
    RPM_OBJECTS_BATCH = 10

    async def _rpm(self, ip, spec, timeout=5.0):
        return await asyncio.wait_for(self.app.read_property_multiple(Address(ip), spec), timeout=timeout)

    async def _read_object_list(self, ip, device_instance, max_objs=400):
        """
        Lit la liste complète des identifiants d'objets d'un device. Tente d'abord une
        lecture globale de object-list, puis se replie sur une lecture des index par lots
        (ReadPropertyMultiple), et enfin index par index (limité à max_objs) si
        l'équipement ne connaît pas la lecture groupée (fréquent sur les petits automates).
        """
        objid = f"device:{device_instance}"
        try:
            obj_list_raw = await asyncio.wait_for(
                self.app.read_property(Address(ip), objid, "object-list"),
                timeout=5.0
            )
            return obj_list_raw
        except (Exception, ErrorRejectAbortNack) as e:
            logger.warning(f"Echec lecture globale object-list (timeout/invalid), lecture par index: {e}")
            try:
                length_raw = await asyncio.wait_for(
                    self.app.read_property(Address(ip), objid, "object-list", array_index=0),
                    timeout=5.0
                )
                return await self._read_object_list_indexed(ip, objid, int(length_raw), max_objs)
            except (Exception, ErrorRejectAbortNack) as ex2:
                raise Exception(f"Echec lecture index par index: {ex2}")

    async def _read_object_list_indexed(self, ip, objid, length, max_objs):
        obj_list = []
        batch = self.RPM_OBJECT_LIST_BATCH
        i = 1
        while i <= length:
            if batch:
                fin = min(length, i + batch - 1)
                try:
                    res = await self._rpm(ip, [objid, [f"object-list[{k}]" for k in range(i, fin + 1)]])
                    obj_list.extend(v for (_o, _p, _idx, v) in res if not isinstance(v, ErrorType))
                    i = fin + 1
                    continue
                except (Exception, ErrorRejectAbortNack) as e:
                    batch //= 2
                    if not batch:
                        logger.info(f"object-list par lots refusée ({e}) : lecture index par index")
                    continue
            # Repli sans lecture groupée : limité pour ne pas bloquer trop longtemps
            if i > max_objs:
                break
            try:
                obj_list.append(await asyncio.wait_for(
                    self.app.read_property(Address(ip), objid, "object-list", array_index=i),
                    timeout=2.0
                ))
            except (Exception, ErrorRejectAbortNack):
                pass
            i += 1
        return obj_list

    @staticmethod
    def _priorite_active(tableau):
        """{niveau, valeur} de la première case non vide du priority-array (celle
        qui commande l'objet), ou None si toutes sont vides (relinquish-default)."""
        for i, case in enumerate(tableau or []):
            choix = getattr(case, "_choice", None)
            if choix and choix != "null":
                return {"niveau": i + 1, "valeur": BacnetMqttDaemon._texte_valeur(getattr(case, choix))}
        return None

    @staticmethod
    def _texte_valeur(v):
        """Valeur lisible : un AnyAtomic (present-value d'un planning) s'affichait en repr Python."""
        if v is None:
            return None
        if hasattr(v, "get_value"):
            v = v.get_value()
        return str(v)

    async def _read_name_value(self, ip, obj_str):
        try:
            name = str(await asyncio.wait_for(
                self.app.read_property(Address(ip), obj_str, "object-name"), timeout=2.0))
        except (Exception, ErrorRejectAbortNack):
            name = "Inconnu"
        try:
            val = self._texte_valeur(await asyncio.wait_for(
                self.app.read_property(Address(ip), obj_str, "present-value"), timeout=2.0))
        except (Exception, ErrorRejectAbortNack):
            val = None
        return name, val

    async def _read_names_values(self, ip, obj_strs):
        """{"analog-value:1": (nom, valeur)} par lots ReadPropertyMultiple, repli objet par objet."""
        out = {}
        batch = self.RPM_OBJECTS_BATCH
        i = 0
        while i < len(obj_strs):
            if batch:
                chunk = obj_strs[i:i + batch]
                spec = []
                for o in chunk:
                    spec += [o, ["object-name", "present-value"]]
                try:
                    res = await self._rpm(ip, spec)
                except (Exception, ErrorRejectAbortNack) as e:
                    batch //= 2
                    if not batch:
                        logger.info(f"Lecture groupée refusée ({e}) : lecture objet par objet")
                    continue
                vals = {}
                for (oid, prop, _idx, v) in res:
                    if not isinstance(v, ErrorType):
                        vals.setdefault(f"{oid[0]}:{oid[1]}", {})[str(prop)] = v
                for o in chunk:
                    d = vals.get(o, {})
                    name = d.get("object-name")
                    val = d.get("present-value")
                    out[o] = (str(name) if name is not None else "Inconnu",
                              self._texte_valeur(val))
                i += len(chunk)
                continue
            out[obj_strs[i]] = await self._read_name_value(ip, obj_strs[i])
            i += 1
        return out

    async def process_discover(self, job_id, ip, device_instance):
        """Lit la propriété object-list du device et récupère le nom de chaque objet."""
        results = []
        try:
            obj_list = await self._read_object_list(ip, device_instance)

            if not obj_list:
                raise Exception("object-list vide ou illisible")

            # 2. Lire object-name et present-value de chaque objet
            obj_strs = [f"{obj[0]}:{obj[1]}" for obj in obj_list]
            names_values = await self._read_names_values(ip, obj_strs)
            for obj_str in obj_strs:
                name, val = names_values.get(obj_str, ("Inconnu", None))
                results.append({
                    "object_id": obj_str,
                    "name": name,
                    "value": val
                })
        except (Exception, ErrorRejectAbortNack) as e:
            results = [{"error": str(e)}]
            
        self.mqtt_client.publish(f"rpinode/bacnet/res/discover/{job_id}", json.dumps({"status": "ok" if "error" not in (results[0] if results else {}) else "error", "objects": results, "message": results[0].get("error") if results and "error" in results[0] else ""}))

    # Types d'objets considérés comme des "points" exploitables pour le dictionnaire
    # (on exclut les fichiers, journaux, classes de notification, vues structurées, etc.)
    CATALOG_POINT_PREFIXES = ("analog-", "binary-", "multi-state-", "loop")

    async def process_catalog(self, job_id, ip, device_instance):
        """
        Version légère de process_discover pour la construction du dictionnaire de points :
        ne lit que le nom (pas la valeur) et uniquement pour les types d'objets utiles,
        afin de rester rapide même appliqué à des centaines d'appareils.
        """
        results = []
        try:
            obj_list = await self._read_object_list(ip, device_instance)

            if not obj_list:
                raise Exception("object-list vide ou illisible")

            for obj in obj_list:
                obj_type_str = str(obj[0])
                obj_inst = obj[1]

                if not obj_type_str.startswith(self.CATALOG_POINT_PREFIXES):
                    continue

                obj_str = f"{obj_type_str}:{obj_inst}"
                try:
                    name_raw = await asyncio.wait_for(
                        self.app.read_property(Address(ip), obj_str, "object-name"),
                        timeout=2.0
                    )
                    results.append({"object_id": obj_str, "name": str(name_raw)})
                except (Exception, ErrorRejectAbortNack):
                    pass
        except (Exception, ErrorRejectAbortNack) as e:
            self.mqtt_client.publish(f"rpinode/bacnet/res/catalog/{job_id}", json.dumps({"status": "error", "message": str(e)}))
            return

        self.mqtt_client.publish(f"rpinode/bacnet/res/catalog/{job_id}", json.dumps({"status": "ok", "objects": results}))

    async def process_whohas(self, job_id, object_name):
        results = []
        try:
            logger.info(f"Envoi Who-Has pour: {object_name}")
            ihave_list = await self.app.who_has(object_name=object_name, timeout=5.0)
            for res in ihave_list:
                dev_id = res.deviceIdentifier[1]
                obj_id_type = res.objectIdentifier[0]
                obj_id_inst = res.objectIdentifier[1]
                obj_name = str(res.objectName)
                addr = str(res.pduSource)
                
                # Lire la valeur
                val = None
                try:
                    val_raw = await asyncio.wait_for(
                        self.app.read_property(res.pduSource, f"{obj_id_type}:{obj_id_inst}", "present-value"),
                        timeout=2.0
                    )
                    val = val_raw
                except (Exception, ErrorRejectAbortNack) as e:
                    val = f"Erreur: {e}"
                
                results.append({
                    "device_id": dev_id,
                    "address": addr,
                    "object_id": f"{obj_id_type}:{obj_id_inst}",
                    "object_name": obj_name,
                    "value": str(val) if val is not None else None
                })
        except (Exception, ErrorRejectAbortNack) as e:
            logger.error(f"Who-Has error: {e}")
            results = [{"error": str(e)}]
            
        self.mqtt_client.publish(f"rpinode/bacnet/res/whohas/{job_id}", json.dumps(results))

    async def send_whois(self, low=None, high=None):
        logger.info(f"Envoi Who-Is ({low} - {high})")
        try:
            iam_list = await self.app.who_is(low, high, timeout=4)
            for iam in iam_list:
                self.on_i_am_received(self.app, iam)
        except (Exception, ErrorRejectAbortNack) as e:
            logger.error(f"Erreur Who-Is: {e}")
        if self.mstp_network:
            # Diffusion sur le bus MS/TP derrière la passerelle (« réseau:* »)
            try:
                iam_list = await self.app.who_is(low, high, Address(f"{self.mstp_network}:*"), timeout=4)
                for iam in iam_list:
                    self.on_i_am_received(self.app, iam)
            except (Exception, ErrorRejectAbortNack) as e:
                logger.error(f"Erreur Who-Is MS/TP (réseau {self.mstp_network}): {e}")

    async def process_reads(self, job_id, points):
        """Lit une liste de points. Envoyer des dizaines de lectures BACnet en même temps
        peut saturer soit un appareil distant (file d'attente APDU très limitée sur la
        plupart des contrôleurs), soit la pile BACpypes3 locale elle-même (pool
        d'invoke-ID / socket UDP). On limite donc le nombre de lectures BACnet
        réellement en vol en même temps via un sémaphore global, quel que soit
        l'appareil ciblé, plutôt que de tout lancer en parallèle."""
        read_semaphore = asyncio.Semaphore(READ_CONCURRENCY_LIMIT)

        async def _read_one(p):
            addr = p.get("address")
            obj_id = p.get("object_id") # ex: "analogInput:1"
            dev_id = p.get("device_id")

            res_val = None
            err = None
            async with read_semaphore:
                try:
                    # BACpypes3 gère le routage si l'adresse est "2001:14"
                    res_val = await asyncio.wait_for(
                        self.app.read_property(Address(addr), obj_id, "present-value"),
                        timeout=3.0
                    )
                except ErrorRejectAbortNack as e:
                    err = f"BACnet Error: {e}"
                except asyncio.TimeoutError:
                    err = "Timeout"
                except (Exception, ErrorRejectAbortNack) as e:
                    err = str(e)

            out = {
                "device_id": dev_id,
                "address": addr,
                "object_id": obj_id,
                "value": str(res_val) if res_val is not None else None,
                "error": err
            }
            # Priorité active d'un objet commandable (demandée par les vues) : sert à
            # repérer les forçages posés par une autre GTC (Metasys : priorité 8).
            if p.get("priority") and err is None and str(obj_id).split(":")[0] in OBJETS_COMMANDABLES:
                async with read_semaphore:
                    try:
                        tableau = await asyncio.wait_for(
                            self.app.read_property(Address(addr), obj_id, "priority-array"), timeout=3.0)
                        out["priorite"] = self._priorite_active(tableau)
                    except (Exception, ErrorRejectAbortNack) as e:
                        logger.debug(f"priority-array {addr} {obj_id} illisible : {e}")
            return out

        results = list(await asyncio.gather(*(_read_one(p) for p in points))) if points else []
        self.mqtt_client.publish(f"rpinode/bacnet/res/read/{job_id}", json.dumps(results))

    @staticmethod
    def _valeur_bacnet(object_id, valeur):
        """Valeur Python adaptée au type d'objet pour write_property (bacpypes3 la
        convertit ensuite) ; None = relâcher (Null à la priorité donnée)."""
        from bacpypes3.primitivedata import Null
        if valeur is None:
            return Null(())
        type_obj = object_id.split(":")[0].lower()
        texte = str(valeur).strip().lower()
        if type_obj.startswith("binary"):
            if texte in ("1", "1.0", "active", "on", "true", "marche"):
                return "active"
            if texte in ("0", "0.0", "inactive", "off", "false", "arret", "arrêt"):
                return "inactive"
            raise ValueError(f"valeur binaire inconnue : {valeur}")
        if type_obj.startswith("multi"):
            return int(float(texte))
        return float(texte.replace(",", "."))

    async def process_writes(self, job_id, points):
        """Écrit la valeur actuelle (present-value) de points à une priorité donnée
        (forçage), ou y écrit Null pour relâcher, puis relit la valeur et
        l'entrée du tableau de priorités pour confirmer. Écritures une par une :
        c'est une action sur une installation en service."""
        resultats = []
        for p in points or []:
            addr, obj_id = p.get("address"), p.get("object_id")
            prio = int(p.get("priority") or 8)
            res = {"device_id": p.get("device_id"), "address": addr, "object_id": obj_id,
                   "ok": False, "error": None, "value_after": None, "slot_after": None}
            try:
                valeur = self._valeur_bacnet(obj_id, p.get("value"))
                rep = await asyncio.wait_for(
                    self.app.write_property(Address(addr), obj_id, "present-value", valeur, priority=prio),
                    timeout=5.0)
                if rep is not None:
                    res["error"] = f"Refus : {rep}"
                else:
                    res["ok"] = True
                    try:
                        res["value_after"] = str(await asyncio.wait_for(
                            self.app.read_property(Address(addr), obj_id, "present-value"), timeout=3.0))
                        res["slot_after"] = str(await asyncio.wait_for(
                            self.app.read_property(Address(addr), obj_id, "priority-array", prio), timeout=3.0))
                    except Exception as e:  # la relecture est un plus, l'écriture a réussi
                        res["value_after"] = res["value_after"] or f"relecture impossible : {e}"
            except ErrorRejectAbortNack as e:
                res["error"] = f"BACnet Error: {e}"
            except asyncio.TimeoutError:
                res["error"] = "Timeout"
            except Exception as e:
                res["error"] = str(e)
            logger.info(f"Écriture {obj_id}@{addr} prio {prio} valeur {p.get('value')!r} : "
                        f"{'OK' if res['ok'] else res['error']} (relu {res['value_after']})")
            resultats.append(res)
        self.mqtt_client.publish(f"rpinode/bacnet/res/write/{job_id}", json.dumps(resultats))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - BACnetDaemon - %(message)s")
    daemon = BacnetMqttDaemon()
    try:
        asyncio.run(daemon.start())
    except KeyboardInterrupt:
        logger.info("Arrêt du démon BACnet")
