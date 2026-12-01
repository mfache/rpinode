"""Bloc « Points suivis » de l'accueil : un onglet par appareil."""
import re
import unittest
from unittest import mock

from src.web.server import WebAdminHandler


def point_modbus(pid, device, name, function=3, reg=10):
    return {"id": pid, "device_name": device, "name": name, "unit": "°C", "last_value": "21.0",
            "function": function, "reg": reg, "scale": 0.1, "access": "r"}


def point_bacnet(pid, device, name):
    return {"id": pid, "device_name": device, "name": name, "object_id": f"analog-input:{pid}", "last_value": 4.5}


class TestOngletsTableauDeBord(unittest.TestCase):
    def rendre(self, modbus, bacnet, site_id=1):
        with mock.patch("services.presence.get_current_site_id", return_value=site_id), \
             mock.patch("services.modbus_mgr.get_dashboard_points", return_value=modbus), \
             mock.patch("services.modbus_mgr.is_point_writable", return_value=False), \
             mock.patch("services.bacnet_mgr.get_dashboard_points", return_value=bacnet):
            return WebAdminHandler._render_dashboard_points(None, "")

    def test_un_onglet_par_appareil_dans_l_ordre_alphabetique(self):
        html = self.rendre(
            [point_modbus(1, "GPE2", "CO2"), point_modbus(2, "GF", "Etat"), point_modbus(3, "GPE2", "Consigne CO2")],
            [point_bacnet(7, "NC001", "APU-T GPE7")])
        onglets = re.findall(r"data-device='([^']*)'[^>]*>[^<]*<span class='dash-tab-count'>(\d+)</span>", html)
        self.assertEqual(onglets, [("GF", "1"), ("GPE2", "2"), ("NC001", "1")])
        self.assertEqual(html.count("class='dash-panel"), 3)
        # Seul le premier panneau est visible
        self.assertEqual(html.count("role='tabpanel' data-panel="), 3)
        self.assertEqual(len(re.findall(r"data-panel='\d+' hidden", html)), 2)

    def test_points_dans_le_panneau_de_leur_appareil(self):
        html = self.rendre([point_modbus(1, "GPE2", "CO2"), point_modbus(2, "GF", "Etat")],
                           [point_bacnet(7, "GPE2", "Soufflage")])
        panneaux = dict(re.findall(r"data-panel='(\d+)'[^>]*>(.*?)</table></div>", html))
        self.assertIn("dash-row-2", panneaux["0"])                 # GF
        self.assertIn("dash-row-1", panneaux["1"])                 # GPE2, Modbus
        self.assertIn("dash-row-bac-7", panneaux["1"])             # GPE2, BACnet : même onglet
        self.assertNotIn("dash-row-1", panneaux["0"])
        # Identifiants des valeurs inchangés pour les flux SSE
        self.assertIn("id='val-1'", html)
        self.assertIn("id='val-bac-7'", html)

    def test_aucun_point(self):
        html = self.rendre([], [])
        self.assertIn("Aucun point choisi", html)
        self.assertNotIn("role='tablist'", html)

    def test_nom_d_appareil_echappe(self):
        html = self.rendre([point_modbus(1, "<GPE&7>", "T")], [])
        self.assertIn("&lt;GPE&amp;7&gt;", html)
        self.assertNotIn("<GPE&7>", html)


if __name__ == "__main__":
    unittest.main()
