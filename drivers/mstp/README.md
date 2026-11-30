# Outil de Découverte BACnet MS/TP (`bacwi`)

## Contexte
`bacpypes3` n'implémente pas la couche de liaison série MS/TP (RS-485 à jeton tournant). L'outil utilise le binaire `bacwi` issu de la référence C `bacnet-stack`.

## Correctifs appliqués (`bacnet-stack-mstp.patch`)
1. **Npoll configurable** via `BACNET_MSTP_NPOLL` (accélère l'intégration dans l'anneau à jeton en mise en service : ~15s avec Npoll=2 au lieu de 90-140s avec Npoll=50).
2. **Sortie I-Am en temps réel** : émission d'une ligne `IAM;<device>;<mac>;<apdu>` dès réception d'une réponse avec flush immédiat pour le rafraîchissement live dans l'interface web.

## Compilation et Installation
```bash
sudo bash drivers/mstp/build_mstp.sh
```
Le binaire est installé dans `/opt/rpinode-bacnet/mstp/bin/bacwi`.

## Passerelle MS/TP → BACnet/IP (`router-mstp`)
La découverte (`bacwi`) trouve les équipements MS/TP mais ne lit pas leurs points :
le démon BACnet de rpinode (bacpypes3) ne parle que BACnet/IP. Pour lire, suivre et
enregistrer les points d'un équipement MS/TP, `build_mstp.sh` installe aussi le routeur
de bacnet-stack, `/opt/rpinode-bacnet/mstp/bin/router-mstp`, lancé et relancé par
rpinode (`src/services/mstp_passerelle.py`) quand `data/config.json` contient :

```json
"mstp_passerelle": {"device": "/dev/ttyAMA5", "baud": 38400, "mac": 127,
                    "max_master": 127, "network": 2001, "ip_port": 47809}
```

- Côté IP, le routeur n'écoute que sur la **boucle locale** (127.0.0.1:`ip_port`) :
  rien n'est diffusé sur le LAN du chantier. Le démon reçoit la route par
  `RPINODE_MSTP_ROUTE` et la déclare dans bacpypes3 (`update_router_references`).
- Les équipements du bus se lisent dans l'onglet **BACnet/IP** à l'adresse
  `network:mac` (ex. `2001:0` pour la MAC 0), avec leur instance : découverte des
  objets, templates, suivi, enregistrement. La liste propose ceux qu'a trouvés la
  dernière découverte MS/TP sur ce port.
- Le port est réservé au routeur : la découverte MS/TP y est refusée tant que la
  passerelle est configurée (la retirer de config.json et relancer pour y revenir).
- Premier usage : rpi03, PAC Trane (carte Carel pCOnet, instance 77000), COM2 RS-485.
