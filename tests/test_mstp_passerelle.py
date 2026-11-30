import unittest
from unittest.mock import patch

from src.services import mstp_passerelle as mp


class TestMstpPasserelle(unittest.TestCase):
    def test_normaliser_absente_ou_sans_port(self):
        self.assertIsNone(mp.normaliser(None))
        self.assertIsNone(mp.normaliser({}))
        self.assertIsNone(mp.normaliser({"device": "  "}))

    def test_normaliser_valeurs_par_defaut_et_bornes(self):
        cfg = mp.normaliser({"device": "/dev/ttyAMA5", "mac": 200, "network": "abc"})
        self.assertEqual(cfg["device"], "/dev/ttyAMA5")
        self.assertEqual(cfg["baud"], 38400)
        self.assertEqual(cfg["mac"], 127)          # 200 hors bornes -> défaut
        self.assertEqual(cfg["network"], 2001)     # invalide -> défaut
        self.assertEqual(cfg["ip_port"], 47809)
        self.assertNotEqual(cfg["loopback_net"], cfg["network"])

    def test_reseau_boucle_locale_jamais_hors_bornes(self):
        cfg = mp.normaliser({"device": "/dev/ttyAMA5", "network": 65534})
        self.assertTrue(1 <= cfg["loopback_net"] <= 65534)
        self.assertNotEqual(cfg["loopback_net"], 65534)

    def test_route_env_aller_retour(self):
        cfg = mp.normaliser({"device": "/dev/ttyAMA5", "network": 2001, "ip_port": 47809})
        valeur = mp.route_env(cfg)
        self.assertEqual(valeur, "127.0.0.1:47809=2001")
        self.assertEqual(mp.parse_route_env(valeur), ("127.0.0.1:47809", 2001))
        self.assertEqual(mp.route_env(None), "")
        self.assertIsNone(mp.parse_route_env(""))
        self.assertIsNone(mp.parse_route_env("127.0.0.1:47809=0"))
        self.assertIsNone(mp.parse_route_env("n'importe quoi"))

    def test_adresse_bacnet(self):
        cfg = mp.normaliser({"device": "/dev/ttyAMA5", "network": 2001})
        self.assertEqual(mp.adresse_bacnet(cfg, "00"), "2001:0")
        self.assertEqual(mp.adresse_bacnet(cfg, "1A"), "2001:26")
        self.assertEqual(mp.adresse_bacnet(cfg, 5), "2001:5")

    def test_equipements_connus(self):
        cfg = mp.normaliser({"device": "/dev/ttyAMA5", "network": 2001})
        snap = {"params": {"device": "/dev/ttyAMA5"},
                "devices": [{"mac": "00", "device": 77000}, {"mac": "05", "device": None}]}
        self.assertEqual(mp.equipements_connus(cfg, snap),
                         [{"address": "2001:0", "device": 77000, "mac": "00"}])
        # découverte faite sur un autre port : rien à proposer
        autre = dict(snap, params={"device": "/dev/ttyUSB0"})
        self.assertEqual(mp.equipements_connus(cfg, autre), [])
        self.assertEqual(mp.equipements_connus(cfg, {}), [])

    def test_port_occupe(self):
        cfg = mp.normaliser({"device": "/dev/ttyAMA5"})
        with patch.object(mp, "config_passerelle", return_value=cfg):
            self.assertTrue(mp.port_occupe("/dev/ttyAMA5"))
            self.assertFalse(mp.port_occupe("/dev/ttyAMA4"))
        with patch.object(mp, "config_passerelle", return_value=None):
            self.assertFalse(mp.port_occupe("/dev/ttyAMA5"))


if __name__ == "__main__":
    unittest.main()
