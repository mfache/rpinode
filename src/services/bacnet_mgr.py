import json
import logging
import uuid
import socket

from core.database import get_db_connection

logger = logging.getLogger(__name__)

def get_all_templates(include_hidden=False):
    """Récupère tous les templates BACnet disponibles."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        where = "" if include_hidden else "WHERE is_local_hidden = 0"
        cursor.execute(f"SELECT * FROM bacnet_templates {where} ORDER BY name")
        return [dict(row) for row in cursor.fetchall()]

def get_template(template_id):
    """Récupère un template spécifique."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM bacnet_templates WHERE id = ?", (template_id,))
        row = cursor.fetchone()
        return dict(row) if row else None

def save_template(name, manufacturer, objects, template_id=None, is_shared=None, external_id=None):
    """Crée ou met à jour un template BACnet, gère le versioning immuable et synchronise les points des appareils liés."""
    objects_json = json.dumps(objects, ensure_ascii=False)
    hostname = socket.gethostname()

    with get_db_connection() as conn:
        cursor = conn.cursor()
        if template_id:
            cursor.execute("SELECT * FROM bacnet_templates WHERE id = ?", (template_id,))
            existing = cursor.fetchone()
            if existing:
                existing = dict(existing)
                t_uuid = existing.get("template_uuid") or str(uuid.uuid5(uuid.NAMESPACE_DNS, f"bacnet-template-{name}"))
                prev_rev_uuid = existing.get("revision_uuid")
                current_version = int(existing.get("version") or 1)
                shared_val = existing.get("is_shared", 0) if is_shared is None else (1 if is_shared else 0)

                # Si le template est partagé, toute modification incrémente la version et génère un nouveau revision_uuid
                if shared_val == 1:
                    new_version = current_version + 1
                    new_rev_uuid = str(uuid.uuid4())
                    parent_rev = prev_rev_uuid
                else:
                    new_version = current_version
                    new_rev_uuid = str(uuid.uuid4())
                    parent_rev = existing.get("parent_revision_uuid")

                cursor.execute(
                    """
                    UPDATE bacnet_templates 
                    SET name = ?, manufacturer = ?, objects_json = ?, external_id = COALESCE(?, external_id),
                        template_uuid = ?, revision_uuid = ?, parent_revision_uuid = ?,
                        version = ?, is_shared = ?, is_local_hidden = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (name, manufacturer, objects_json, external_id, t_uuid, new_rev_uuid, parent_rev, new_version, shared_val, template_id)
                )
            else:
                template_id = None

        if not template_id:
            t_uuid = str(uuid.uuid4())
            rev_uuid = str(uuid.uuid4())
            shared_val = 1 if is_shared else 0
            cursor.execute(
                """
                INSERT INTO bacnet_templates 
                (template_uuid, revision_uuid, parent_revision_uuid, name, manufacturer, version, is_shared, is_local_hidden, created_by_node, objects_json, external_id)
                VALUES (?, ?, NULL, ?, ?, 1, ?, 0, ?, ?, ?)
                """,
                (t_uuid, rev_uuid, name, manufacturer, shared_val, hostname, objects_json, external_id)
            )
            template_id = cursor.lastrowid

        # Synchroniser les points pour tous les appareils utilisant ce template
        cursor.execute("SELECT id, site_id FROM bacnet_devices WHERE template_id = ?", (template_id,))
        devices = cursor.fetchall()

        tpl_map = {r.get("obj"): r for r in objects}

        for dev in devices:
            dev_id = dev["id"]
            cursor.execute("SELECT * FROM bacnet_points WHERE device_id = ?", (dev_id,))
            current_points = [dict(p) for p in cursor.fetchall()]

            for p in current_points:
                pkey = p["object_id"]
                if pkey in tpl_map:
                    tr = tpl_map[pkey]
                    cursor.execute(
                        """
                        UPDATE bacnet_points
                        SET name = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (tr.get("name", p["name"]), p["id"])
                    )
                else:
                    if not p.get("is_recorded"):
                        cursor.execute("DELETE FROM bacnet_points WHERE id = ?", (p["id"],))
        conn.commit()

    # Si le template est partagé, on notifie la flotte immédiatement si possible
    tpl = get_template(template_id)
    if tpl and tpl.get("is_shared") == 1:
        try:
            from services.fleet import fleet
            if fleet.is_registered():
                payload_def = format_local_template_for_fleet(tpl)
                fleet.sync_bacnet_templates({tpl["template_uuid"] or tpl["name"]: payload_def})
        except Exception as e:
            logger.debug(f"Notification flotte ignorée : {e}")

    return template_id

def delete_template(template_id):
    """
    Supprime ou masque un template BACnet localement s'il n'est utilisé par aucun appareil.
    Si partagé avec la flotte, marque is_local_hidden = 1 pour éviter sa réinjection automatique.
    """
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT count(*) as cnt FROM bacnet_devices WHERE template_id = ?", (template_id,))
        row = cursor.fetchone()
        if row and row["cnt"] > 0:
            return False, f"Impossible de supprimer ce template : il est utilisé par {row['cnt']} appareil(s)."

        cursor.execute("SELECT is_shared FROM bacnet_templates WHERE id = ?", (template_id,))
        tpl = cursor.fetchone()
        if tpl and tpl["is_shared"] == 1:
            cursor.execute("UPDATE bacnet_templates SET is_local_hidden = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (template_id,))
        else:
            cursor.execute("DELETE FROM bacnet_templates WHERE id = ?", (template_id,))
        conn.commit()
        return True, None

def normalize_fleet_definition_to_local(name, definition):
    """Convertit la définition JSON reçue de docs vers le format de template local rpinode."""
    manufacturer = definition.get("notes") or definition.get("manufacturer") or ""
    reads = definition.get("reads", [])
    objects = []
    for r in reads:
        objects.append({
            "obj": r.get("obj"),
            "name": r.get("label") or r.get("name")
        })

    return {
        "name": name,
        "manufacturer": manufacturer,
        "objects": objects
    }

def format_local_template_for_fleet(tpl):
    """Convertit un template local rpinode vers le format versionné attendu par docs."""
    try:
        objects = json.loads(tpl.get("objects_json", "[]"))
    except Exception:
        objects = []

    reads = []
    for r in objects:
        reads.append({
            "obj": r.get("obj", ""),
            "name": r.get("name", "")
        })

    definition = {
        "name": tpl["name"],
        "notes": tpl.get("manufacturer", "") or "",
        "objects": reads
    }
    return {
        "template_uuid": tpl.get("template_uuid"),
        "revision_uuid": tpl.get("revision_uuid"),
        "parent_revision_uuid": tpl.get("parent_revision_uuid"),
        "name": tpl["name"],
        "manufacturer": tpl.get("manufacturer", "") or "",
        "notes": tpl.get("manufacturer", "") or "",
        "version": int(tpl.get("version") or 1),
        "created_by_node": tpl.get("created_by_node"),
        "definition": definition,
        "objects": reads
    }

def import_template_from_fleet(template_name_or_uuid):
    """Télécharge un template depuis la flotte docs et l'installe/met à jour en local."""
    from services.fleet import fleet
    remote_templates = fleet.get_remote_bacnet_templates()

    definition = None
    tpl_key = None
    for k, defn in remote_templates.items():
        if k == template_name_or_uuid or defn.get("template_uuid") == template_name_or_uuid or defn.get("name") == template_name_or_uuid:
            definition = defn
            tpl_key = k
            break

    if not definition:
        return False, f"Template '{template_name_or_uuid}' non trouvé sur le serveur distant."

    norm = normalize_fleet_definition_to_local(definition.get("name") or tpl_key, definition)
    tpl_uuid = definition.get("template_uuid")
    rev_uuid = definition.get("revision_uuid")
    parent_rev_uuid = definition.get("parent_revision_uuid")
    version = int(definition.get("version") or 1)
    created_by_node = definition.get("created_by_node") or "Flotte"

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM bacnet_templates WHERE template_uuid = ? OR name = ?", (tpl_uuid, norm["name"]))
        existing = cursor.fetchone()
        local_id = existing["id"] if existing else None

        objects_json = json.dumps(norm["objects"], ensure_ascii=False)

        if local_id:
            cursor.execute("""
                UPDATE bacnet_templates
                SET name = ?, manufacturer = ?, objects_json = ?,
                    template_uuid = ?, revision_uuid = ?, parent_revision_uuid = ?,
                    version = ?, is_shared = 1, is_local_hidden = 0,
                    created_by_node = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (norm["name"], norm["manufacturer"], objects_json, tpl_uuid, rev_uuid, parent_rev_uuid, version, created_by_node, local_id))
        else:
            cursor.execute("""
                INSERT INTO bacnet_templates
                (template_uuid, revision_uuid, parent_revision_uuid, name, manufacturer, version, is_shared, is_local_hidden, created_by_node, objects_json)
                VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?, ?)
            """, (tpl_uuid, rev_uuid, parent_rev_uuid, norm["name"], norm["manufacturer"], version, created_by_node, objects_json))
            local_id = cursor.lastrowid
        conn.commit()

    return True, None

def share_template_to_fleet(template_id):
    """Pousse un template local vers la bibliothèque de la flotte docs."""
    from services.fleet import fleet
    tpl = get_template(template_id)
    if not tpl:
        return False, "Template local introuvable."

    with get_db_connection() as conn:
        conn.execute("UPDATE bacnet_templates SET is_shared = 1 WHERE id = ?", (template_id,))
        conn.commit()

    tpl = get_template(template_id)
    payload_def = format_local_template_for_fleet(tpl)
    success = fleet.sync_bacnet_templates({tpl["template_uuid"] or tpl["name"]: payload_def})
    if success:
        return True, None
    return False, "Échec lors de l'envoi vers le serveur distant."

def get_templates_overview():
    """
    Récupère la liste des templates locaux (non masqués) et des templates distants.
    """
    local_templates = get_all_templates(include_hidden=False)
    local_uuid_map = {t["template_uuid"]: t for t in local_templates if t.get("template_uuid")}
    local_name_map = {t["name"]: t for t in local_templates}

    from services.fleet import fleet
    remote_templates = fleet.get_remote_bacnet_templates() if fleet.is_registered() else {}

    fleet_list = []
    for name, definition in remote_templates.items():
        t_uuid = definition.get("template_uuid")
        local_match = local_uuid_map.get(t_uuid) or local_name_map.get(name)
        is_installed = local_match is not None
        local_id = local_match["id"] if local_match else None
        local_version = local_match.get("version") if local_match else None
        fleet_version = definition.get("version", 1)

        objects = definition.get("objects") or definition.get("reads", [])
        fleet_list.append({
            "name": name,
            "template_uuid": t_uuid,
            "revision_uuid": definition.get("revision_uuid"),
            "notes": definition.get("notes") or definition.get("manufacturer") or "—",
            "version": fleet_version,
            "local_version": local_version,
            "needs_update": is_installed and local_version is not None and local_version < fleet_version,
            "objects_count": len(objects),
            "created_by": definition.get("created_by_node") or definition.get("created_by") or "Flotte",
            "is_installed": is_installed,
            "local_id": local_id
        })

    return local_templates, fleet_list

def get_site_devices(site_id):
    """Récupère les appareils BACnet configurés pour un chantier."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT d.*, t.name as template_name, t.manufacturer as template_manufacturer
            FROM bacnet_devices d
            JOIN bacnet_templates t ON d.template_id = t.id
            WHERE d.site_id = ?
            """,
            (site_id,)
        )
        return [dict(row) for row in cursor.fetchall()]

def add_device_to_site(site_id, template_id, name, device_instance, network_address):
    """Ajoute un appareil BACnet à un chantier."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO bacnet_devices (site_id, template_id, name, device_instance, network_address)
            VALUES (?, ?, ?, ?, ?)
            """,
            (site_id, template_id, name, device_instance, network_address)
        )
        conn.commit()
        return cursor.lastrowid

def delete_device_from_site(device_id):
    """Supprime un appareil BACnet et ses points associés."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM bacnet_points WHERE device_id = ?", (device_id,))
        cursor.execute("DELETE FROM bacnet_devices WHERE id = ?", (device_id,))
        conn.commit()

# ---------------------------------------------------------------------------
# Gestion des Points BACnet Suivis / Enregistrés
# ---------------------------------------------------------------------------

def get_device_points(device_id):
    """Récupère les points configurés dans bacnet_points pour un appareil donné."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM bacnet_points WHERE device_id = ?",
            (device_id,)
        )
        return [dict(row) for row in cursor.fetchall()]

def save_device_points_selection(device_id, site_id, selected_points):
    """
    Met à jour la sélection des points à suivre pour un appareil BACnet.
    selected_points: list of dict {object_id, name, is_monitored}
    """
    with get_db_connection() as conn:
        cursor = conn.cursor()
        
        cursor.execute("SELECT network_address, device_instance FROM bacnet_devices WHERE id = ?", (device_id,))
        dev_row = cursor.fetchone()
        if not dev_row:
            return
        net_addr = dev_row["network_address"]
        dev_inst = dev_row["device_instance"]
        
        cursor.execute("SELECT * FROM bacnet_points WHERE device_id = ?", (device_id,))
        existing = {r['object_id']: dict(r) for r in cursor.fetchall()}
        
        for p in selected_points:
            obj_id = p.get("object_id") or p.get("obj")
            if not obj_id:
                continue
            name = p.get("name", obj_id)
            is_monitored = 1 if p.get("is_monitored") else 0
            
            if obj_id in existing:
                if not is_monitored:
                    cursor.execute("DELETE FROM bacnet_points WHERE id = ?", (existing[obj_id]["id"],))
                else:
                    cursor.execute(
                        """
                        UPDATE bacnet_points 
                        SET is_monitored = 1, name = ?, network_address = ?, device_instance = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (name, net_addr, dev_inst, existing[obj_id]["id"])
                    )
            else:
                if is_monitored:
                    cursor.execute(
                        """
                        INSERT INTO bacnet_points (site_id, device_id, network_address, device_instance, object_id, name, is_monitored, is_recorded, cadence)
                        VALUES (?, ?, ?, ?, ?, ?, 1, 0, '1m')
                        """,
                        (site_id, device_id, net_addr, dev_inst, obj_id, name)
                    )
        conn.commit()

def get_site_bacnet_points(site_id, only_monitored=False):
    """Récupère les points BACnet d'un chantier avec les infos de l'appareil."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        where_clause = "WHERE p.site_id = ?"
        if only_monitored:
            where_clause += " AND p.is_monitored = 1"
            
        cursor.execute(
            f"""
            SELECT p.*, COALESCE(
                       d.name,
                       (SELECT d2.name FROM bacnet_devices d2 WHERE d2.site_id = p.site_id AND d2.device_instance = p.device_instance AND d2.name IS NOT NULL AND d2.name != '' LIMIT 1),
                       (SELECT dd.bacnet_name FROM discovered_devices dd WHERE dd.site_id = p.site_id AND dd.bacnet_instance = p.device_instance AND dd.bacnet_name IS NOT NULL AND dd.bacnet_name != '' LIMIT 1),
                       (SELECT dd.bacnet_name FROM discovered_devices dd WHERE dd.site_id = p.site_id AND dd.last_ip = p.network_address AND dd.bacnet_name IS NOT NULL AND dd.bacnet_name != '' LIMIT 1),
                       'Appareil BACnet'
                   ) as device_name,
                   COALESCE(p.network_address, d.network_address) as network_address,
                   COALESCE(p.device_instance, d.device_instance) as device_instance,
                   COALESCE(t.name, 'Générique') as template_name,
                   t.manufacturer as template_manufacturer
            FROM bacnet_points p
            LEFT JOIN bacnet_devices d ON p.device_id = d.id
            LEFT JOIN bacnet_templates t ON d.template_id = t.id
            {where_clause}
            ORDER BY device_name, p.object_id
            """,
            (site_id,)
        )
        return [dict(row) for row in cursor.fetchall()]

def add_points_to_suivi(site_id, points):
    """
    Ajoute ou met à jour une liste de points BACnet pour les marquer comme suivis (is_monitored=1).
    Associe automatiquement l'appareil bacnet_devices s'il existe pour ce site et cette instance/adresse.
    Retourne le nombre de points traités.
    """
    if not site_id or not points:
        return 0

    count = 0
    with get_db_connection() as conn:
        cursor = conn.cursor()

        # Récupérer les appareils existants pour ce site (pour lier device_id si possible)
        cursor.execute("SELECT id, device_instance, network_address FROM bacnet_devices WHERE site_id = ?", (site_id,))
        devices = cursor.fetchall()
        dev_by_instance = {d["device_instance"]: d["id"] for d in devices if d["device_instance"] is not None}
        dev_by_addr = {d["network_address"]: d["id"] for d in devices if d["network_address"]}

        for p in points:
            net_addr = p.get("network_address") or p.get("address")
            dev_inst = p.get("device_instance") or p.get("device_id")
            obj_id = p.get("object_id")
            name = p.get("name") or p.get("object_name") or obj_id

            if not net_addr or not obj_id:
                continue

            try:
                dev_inst = int(dev_inst) if dev_inst is not None else None
            except (ValueError, TypeError):
                dev_inst = None

            device_id = None
            if dev_inst is not None and dev_inst in dev_by_instance:
                device_id = dev_by_instance[dev_inst]
            elif net_addr in dev_by_addr:
                device_id = dev_by_addr[net_addr]

            # Vérifier si le point existe déjà pour ce site
            if dev_inst is not None:
                cursor.execute(
                    """
                    SELECT id FROM bacnet_points 
                    WHERE site_id = ? AND (device_instance = ? OR (device_instance IS NULL AND network_address = ?)) AND object_id = ?
                    """,
                    (site_id, dev_inst, net_addr, obj_id)
                )
            else:
                cursor.execute(
                    """
                    SELECT id FROM bacnet_points 
                    WHERE site_id = ? AND network_address = ? AND object_id = ?
                    """,
                    (site_id, net_addr, obj_id)
                )

            existing = cursor.fetchone()
            if existing:
                cursor.execute(
                    """
                    UPDATE bacnet_points
                    SET is_monitored = 1,
                        name = COALESCE(?, name),
                        device_id = COALESCE(device_id, ?),
                        network_address = ?,
                        device_instance = COALESCE(?, device_instance),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (name, device_id, net_addr, dev_inst, existing["id"])
                )
            else:
                cursor.execute(
                    """
                    INSERT INTO bacnet_points (site_id, device_id, network_address, device_instance, object_id, name, is_monitored, is_recorded, cadence)
                    VALUES (?, ?, ?, ?, ?, ?, 1, 0, '1m')
                    """,
                    (site_id, device_id, net_addr, dev_inst if dev_inst is not None else 0, obj_id, name)
                )
            count += 1

        conn.commit()
    return count

def remove_points_from_suivi(site_id, points):
    """
    Retire le tag "suivi" d'une liste de points BACnet identifiés par leur adresse
    réseau/instance et leur object_id (mêmes clés que celles envoyées par la page
    /bacnet/tools : address/network_address, device_id/device_instance, object_id).
    Comme un point non suivi ne peut pas être enregistré, la ligne correspondante est
    supprimée de bacnet_points. Retourne le nombre de points effectivement retirés.
    """
    if not site_id or not points:
        return 0

    count = 0
    with get_db_connection() as conn:
        cursor = conn.cursor()

        for p in points:
            net_addr = p.get("network_address") or p.get("address")
            dev_inst = p.get("device_instance") or p.get("device_id")
            obj_id = p.get("object_id")

            if not net_addr or not obj_id:
                continue

            try:
                dev_inst = int(dev_inst) if dev_inst is not None else None
            except (ValueError, TypeError):
                dev_inst = None

            if dev_inst is not None:
                cursor.execute(
                    """
                    DELETE FROM bacnet_points
                    WHERE site_id = ? AND (device_instance = ? OR (device_instance IS NULL AND network_address = ?)) AND object_id = ?
                    """,
                    (site_id, dev_inst, net_addr, obj_id)
                )
            else:
                cursor.execute(
                    """
                    DELETE FROM bacnet_points
                    WHERE site_id = ? AND network_address = ? AND object_id = ?
                    """,
                    (site_id, net_addr, obj_id)
                )
            count += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

        conn.commit()
    return count

def update_point_settings(point_id, is_monitored=None, is_recorded=None, cadence=None, on_dashboard=None):
    """Met à jour le statut de suivi/enregistrement, la cadence et la présence
    sur le tableau de bord (on_dashboard) d'un point BACnet."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM bacnet_points WHERE id = ?", (point_id,))
        row = cursor.fetchone()
        if not row:
            return False
            
        cur_mon = row["is_monitored"] if is_monitored is None else (1 if is_monitored else 0)
        cur_rec = row["is_recorded"] if is_recorded is None else (1 if is_recorded else 0)
        cur_cad = row["cadence"] if cadence is None else cadence
        cur_dash = (row["on_dashboard"] or 0) if on_dashboard is None else (1 if on_dashboard else 0)

        if not cur_mon:
            cursor.execute("DELETE FROM bacnet_points WHERE id = ?", (point_id,))
        else:
            cursor.execute(
                """
                UPDATE bacnet_points
                SET is_monitored = 1, is_recorded = ?, cadence = ?, on_dashboard = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (cur_rec, cur_cad, cur_dash, point_id)
            )
        conn.commit()
        return True

def delete_bacnet_point(point_id):
    """Supprime un point de bacnet_points."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM bacnet_points WHERE id = ?", (point_id,))
        conn.commit()
        return True

def format_display(val):
    """Valeur BACnet pour l'affichage : entier sans décimales, sinon 2 décimales
    au plus ; texte tel quel ; « — » si absente."""
    if val is None:
        return "—"
    try:
        fval = float(val)
    except (ValueError, TypeError):
        return str(val)
    if fval.is_integer():
        return str(int(fval))
    return f"{fval:.2f}".rstrip('0').rstrip('.')


def read_bacnet_points_live_raw(points, timeout=4.0):
    """
    Lit une liste de points BACnet [{'key': ..., 'address': ..., 'object_id': ..., 'device_id': ...}, ...]
    via MQTT et retourne un dict:
    {key: {"value": val, "display": display_val, "error": err, "ts": now}}
    """
    if not points:
        return {}

    import time
    import queue
    import threading
    import paho.mqtt.client as mqtt
    from services.mqtt_service import mqtt_client

    now = int(time.time())
    results = {}

    req_points = []
    key_by_pair = {}
    for p in points:
        addr = p.get("address")
        obj_id = p.get("object_id")
        dev_id = p.get("device_id")
        key = p.get("key") or f"{addr}_{obj_id}"
        key_by_pair[(addr, obj_id)] = key
        req = {"address": addr, "object_id": obj_id, "device_id": dev_id}
        if p.get("priority"):
            req["priority"] = True  # priorité active en plus (objets commandables)
        req_points.append(req)

    job_id = str(uuid.uuid4())
    res_queue = queue.Queue()
    sub_event = threading.Event()

    def on_msg(client, userdata, msg):
        try:
            res_queue.put(json.loads(msg.payload.decode('utf-8')))
        except Exception:
            pass

    def on_sub(client, userdata, mid, reason_code_list=None, properties=None):
        sub_event.set()

    read_results = []
    try:
        try:
            temp_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        except AttributeError:
            temp_client = mqtt.Client()

        temp_client.on_message = on_msg
        temp_client.on_subscribe = on_sub
        temp_client.connect("127.0.0.1", 1883, 60)
        temp_client.loop_start()
        temp_client.subscribe(f"rpinode/bacnet/res/read/{job_id}")
        sub_event.wait(timeout=1.0)

        mqtt_client.publish("rpinode/bacnet/cmd/read", {"job_id": job_id, "points": req_points})

        try:
            read_results = res_queue.get(timeout=timeout)
        except queue.Empty:
            read_results = []
        finally:
            temp_client.loop_stop()
            temp_client.disconnect()
    except Exception as e:
        logger.debug(f"Erreur communication MQTT pour live BACnet: {e}")
        read_results = []

    for r in (read_results or []):
        if isinstance(r, dict):
            addr = r.get("address")
            obj_id = r.get("object_id")
            key = key_by_pair.get((addr, obj_id)) or f"{addr}_{obj_id}"
            val = r.get("value")
            err = r.get("error")

            results[key] = {
                "value": val,
                "display": format_display(val),
                "error": err,
                "ts": now
            }
            if r.get("priorite") is not None:
                results[key]["priorite"] = r["priorite"]

    for p in points:
        addr = p.get("address")
        obj_id = p.get("object_id")
        key = p.get("key") or f"{addr}_{obj_id}"
        if key not in results:
            results[key] = {
                "value": None,
                "display": "—",
                "error": "Timeout",
                "ts": now
            }

    return results

def read_single_point_live(point_id):
    """Lit un seul point BACnet a la demande (identifie par son point_id
    local), sans lire tout le chantier. Utilise par l'endpoint mobile
    /api/points/value (voir docs/mobile/CAHIER_DES_CHARGES_APP_MOBILE.md
    section 14.2). Retourne un dict {value, display, error, ts}, ou None
    si le point est introuvable.
    """
    import time

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM bacnet_points WHERE id = ?", (point_id,))
        row = cursor.fetchone()
    if not row:
        return None
    p = dict(row)

    now = int(time.time())
    raw_results = read_bacnet_points_live_raw(
        [{
            "key": str(p["id"]),
            "address": p["network_address"],
            "object_id": p["object_id"],
            "device_id": p["device_instance"],
        }],
        timeout=6.0,
    )
    item = raw_results.get(str(p["id"]))

    if item and item.get("value") is not None:
        with get_db_connection() as conn:
            conn.execute(
                "UPDATE bacnet_points SET last_value = ?, last_read_ts = ? WHERE id = ?",
                (str(item["value"]), now, point_id),
            )
        return item
    if p.get("last_value") is not None:
        return {
            "value": p["last_value"],
            "display": str(p["last_value"]),
            "error": None,
            "retained": True,
            "ts": p.get("last_read_ts") or now,
        }
    return item or {"value": None, "display": "—", "error": "Lecture impossible", "ts": now}


def read_site_monitored_points_live(site_id):
    """
    Lit tous les points BACnet suivis (is_monitored=1) pour un chantier et renvoie un dict:
    {point_id: {"value": val, "display": display_val, "error": err, "ts": ts}}
    """
    import time

    points = get_site_bacnet_points(site_id, only_monitored=True)
    if not points:
        return {}

    now = int(time.time())
    points_to_read = [
        {
            "key": str(p["id"]),
            "address": p["network_address"],
            "object_id": p["object_id"],
            "device_id": p["device_instance"]
        }
        for p in points
    ]

    raw_results = read_bacnet_points_live_raw(points_to_read, timeout=10.0)
    results = {}

    with get_db_connection() as conn:
        cursor = conn.cursor()
        for p in points:
            pid = str(p["id"])
            item = raw_results.get(pid)
            if item and item.get("value") is not None:
                results[pid] = item
                cursor.execute(
                    "UPDATE bacnet_points SET last_value = ?, last_read_ts = ? WHERE id = ?",
                    (str(item["value"]), now, p["id"])
                )
            elif p.get("last_value") is not None:
                results[pid] = {
                    "value": p["last_value"],
                    "display": str(p["last_value"]),
                    "error": None,
                    "retained": True,
                    "ts": p.get("last_read_ts") or now
                }
            else:
                results[pid] = item or {
                    "value": None,
                    "display": "—",
                    "error": "Non lu",
                    "ts": now
                }
        conn.commit()

    return results

def get_dashboard_points(site_id):
    """Points BACnet suivis du chantier choisis pour le tableau de bord."""
    return [p for p in get_site_bacnet_points(site_id, only_monitored=True) if p.get("on_dashboard")]


def read_dashboard_points_live(site_id, timeout=6.0):
    """Lit en direct les seuls points BACnet du tableau de bord (pas tout le
    suivi) et mémorise les valeurs lues. Renvoie {point_id: {value, display,
    error, ts}} ; une lecture ratée garde la dernière valeur connue."""
    import time

    points = get_dashboard_points(site_id)
    if not points:
        return {}
    raw = read_bacnet_points_live_raw(
        [{"key": str(p["id"]), "address": p["network_address"], "object_id": p["object_id"],
          "device_id": p["device_instance"]} for p in points],
        timeout=timeout)
    now = int(time.time())
    results = {}
    with get_db_connection() as conn:
        for p in points:
            pid = str(p["id"])
            item = raw.get(pid) or {}
            if item.get("value") is not None:
                results[pid] = item
                conn.execute("UPDATE bacnet_points SET last_value = ?, last_read_ts = ? WHERE id = ?",
                             (str(item["value"]), now, p["id"]))
            else:
                results[pid] = {
                    "value": p.get("last_value"),
                    "display": format_display(p.get("last_value")),
                    "error": item.get("error") or "Non lu",
                    "retained": p.get("last_value") is not None,
                    "ts": p.get("last_read_ts") or now,
                }
        conn.commit()
    return results


#: Secondes entre deux lectures des points BACnet de l'accueil (flux SSE).
PERIODE_ACCUEIL = 30


def dashboard_display_updates(values):
    """Mise en forme des valeurs lues par read_dashboard_points_live pour le
    flux SSE de l'accueil : {point_id: {texte, classe, titre}}. Une lecture
    ratée qui garde la dernière valeur connue reste en gris."""
    import time
    out = {}
    for pid, v in (values or {}).items():
        if v.get("error"):
            classe = "badge-gray" if v.get("retained") else "badge-error"
            titre = f"Lecture BACnet : {v['error']}" + (" (dernière valeur connue)" if v.get("retained") else "")
        else:
            classe = "badge-success"
            titre = "Lu à " + time.strftime("%H:%M:%S", time.localtime(v.get("ts") or time.time()))
        out[str(pid)] = {"texte": v.get("display") if v.get("display") is not None else "—",
                         "classe": f"live-val {classe}", "titre": titre}
    return out


def get_site_monitored_cached_values(site_id):
    """
    Renvoie les dernières valeurs connues des points BACnet suivis depuis la base locale.
    """
    import time
    points = get_site_bacnet_points(site_id, only_monitored=True)
    results = {}
    now = int(time.time())
    for p in points:
        pid = p["id"]
        val_str = p.get("last_value")
        if val_str is not None:
            results[str(pid)] = {
                "value": val_str,
                "display": str(val_str),
                "error": None,
                "ts": p.get("last_read_ts") or now
            }
        else:
            results[str(pid)] = {
                "value": None,
                "display": "—",
                "error": None,
                "ts": now
            }
    return results
