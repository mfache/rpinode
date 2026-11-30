CONCERNE LA CONFIGURATION WIFI

En cas de problème de connection au réseau wwan0 (4G), le boîtier doit scruter le ssid RPIRESCUE, si il est détecté, il doit se connecter en mode client, ceci pour permettre de récupérer une connection au rpinode et débloquer l'accès au réseau wwan0.
Si le wlan0 est configuré pour un chantier, et que donc il doit reprendre la configuration précedente du chantier, il doit le faire sauf perte de wwan0.
Si il n'y a pas de configuration de chantier, wlan0 n'est pas utilisé.

SUPPRESSION DU POINT D'ACCÈS (2026-10-27)

Le boîtier ne se transforme plus en point d'accès WiFi (`RPINODE-<boîtier>`, mot de passe `deltathermic` partagé par toute la flotte) : sur un chantier, n'importe qui connaissant ce mot de passe tombait sur l'interface web, qui n'a pas d'authentification. Les accès de secours sur place sont `RPIRESCUE` (partage de connexion d'un téléphone, puis SSH) et le terminal Bluetooth (`drivers/bluetooth_terminal/`). Sans 4G, sans WiFi chantier et sans RPIRESCUE, il ne reste que le Bluetooth.

ADAPTATION DU 2026-10-25 (à réévaluer)

Contexte : la SIM de rpi01 est rejetée par l'opérateur, donc wwan0 est hors ligne en permanence. Avec la règle ci-dessus, le boîtier ne reprenait jamais le WiFi du chantier : il alternait entre RPIRESCUE et son propre AP, et restait sans Internet (donc sans Tailscale) alors que le WiFi du chantier H66 était à portée.
Changement (services/wifi_mgr.py, règle A) : en cas de perte de wwan0, l'ordre est désormais
1. RPIRESCUE s'il est visible (intervention volontaire, inchangé) ;
2. le WiFi du chantier courant s'il est configuré ET visible ;
3. sinon rien (plus de point d'accès depuis le 2026-10-27).
Le chantier courant vient de la base (node_presence.is_current). Sans 4G il n'y a pas d'antenne pour le déterminer : il a été désigné à la main avec `python3 src/services/presence.py H66` (effacé au redémarrage du boîtier, conservé lors d'une simple relance de rpinode depuis le 2026-10-25).
À revoir quand la 4G fonctionnera : garder cet ordre, ou revenir à « sauf perte de wwan0 ».

SECOURS INTERNET PAR LE LAN FILAIRE (2026-11-30)

Contexte : sur CCSE, le Wi-Fi `INBW-External` reste associé mais n'a Internet qu'en journée (semaine 07:31-18:00, samedi jusqu'à 14:00, rien le dimanche). Le LAN GTB (eth0, `never-default`) a sa propre sortie Internet par sa passerelle. Le boîtier restait hors ligne (Tailscale, synchro docs) toute la nuit et le week-end, alors qu'il avait Internet par le câble.
Fonctionnement (services/wifi_mgr.py, `manage_lan_secours`, à chaque tour de la boucle, après `manage_wifi`) :
1. Seulement si la config `lan_internet_secours` vaut true (false par défaut : le client doit accepter que le boîtier sorte par son réseau) et `lan_default_route` vaut false.
2. Internet est testé par interface (`ping -I`, 8.8.8.8 ou 1.1.1.1) : 4G (wwan0) puis Wi-Fi (wlan0). L'association à la borne ne suffit pas.
3. Après 2 vérifications sans Internet par la 4G ni le Wi-Fi, une route par défaut provisoire passe par la passerelle du LAN (passerelle active, sinon option `routers` du bail DHCP, sinon celle du profil), métrique 50, posée par `ip route` hors NetworkManager. Si Internet ne répond pas non plus par le LAN, elle est retirée aussitôt.
4. Dès que la 4G ou le Wi-Fi répondent de nouveau pendant 2 vérifications (le test par interface passe par leur propre route, même quand celle du LAN est prioritaire), la route provisoire est retirée.
La route n'est pas persistante : un redémarrage ou une réapplication du profil LAN la font disparaître ; elle est reposée au tour suivant si besoin (environ 2 minutes).

Mode « LAN préféré » (config `lan_internet_prefere` = true, en plus de `lan_internet_secours`), demandé par Marc le 2026-11-30 pour CCSE : le câble passe en premier, la 4G et le Wi-Fi ne servent que de secours.
1. La route provisoire est posée dès le premier tour si Internet répond par le LAN, même si le Wi-Fi fonctionne.
2. Elle est retirée seulement si le LAN perd Internet pendant 2 vérifications ET que la 4G ou le Wi-Fi répondent (sinon rien de mieux : elle reste).
3. Après un retrait ou un essai raté, le LAN est retesté tous les 10 tours (environ 10 minutes) : chaque essai fait passer tout le trafic par le LAN pendant quelques secondes.
