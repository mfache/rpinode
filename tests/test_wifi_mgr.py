import unittest
from unittest.mock import Mock, patch

from services import wifi_mgr

H66 = {"ssid": "H66", "psk": "x", "method": "auto", "addresses": None, "gateway": None, "dhcp_range": None}


@patch("services.wifi_mgr._connect_site_wifi")
@patch("services.wifi_mgr._ensure_client_mode")
@patch("services.wifi_mgr._get_site_wifi_config", return_value=H66)
@patch("services.wifi_mgr._get_current_site_info", return_value={"id": 3, "name": "H66"})
@patch("services.wifi_mgr.ping_check", return_value=False)
class TestSans4G(unittest.TestCase):
    """Règle A de manage_wifi quand wwan0 est hors ligne (voir core/wifi.md).

    Uniquement des simulations : ni base, ni nmcli, sans risque sur un boîtier en service.
    """

    def test_rpirescue_visible_reste_prioritaire(self, _ping, _site, _cfg, client, chantier):
        with patch("services.wifi_mgr._is_ssid_visible", return_value=True):
            wifi_mgr.manage_wifi()
        client.assert_called_once_with(wifi_mgr.RESCUE_CON_NAME, force=False)
        chantier.assert_not_called()

    def test_wifi_du_chantier_visible(self, _ping, _site, _cfg, client, chantier):
        with patch("services.wifi_mgr._is_ssid_visible", side_effect=lambda ssid: ssid == "H66"):
            wifi_mgr.manage_wifi()
        chantier.assert_called_once_with(3, H66, force=False)
        client.assert_not_called()

    def test_rien_de_visible_ne_touche_pas_au_wifi(self, _ping, _site, _cfg, client, chantier):
        with patch("services.wifi_mgr._is_ssid_visible", return_value=False):
            wifi_mgr.manage_wifi()
        client.assert_not_called()
        chantier.assert_not_called()

    def test_sans_chantier_courant_ne_touche_pas_au_wifi(self, _ping, site, _cfg, client, chantier):
        site.return_value = None
        with patch("services.wifi_mgr._is_ssid_visible", side_effect=lambda ssid: ssid == "H66"):
            wifi_mgr.manage_wifi()
        client.assert_not_called()
        chantier.assert_not_called()

    def test_plus_de_point_d_acces(self, *_):
        self.assertFalse(hasattr(wifi_mgr, "_ensure_ap_mode"))
        self.assertFalse(hasattr(wifi_mgr, "get_ap_config"))


@patch("core.config.lan_default_route", return_value=False)
@patch("core.config.lan_internet_secours", return_value=True)
@patch("core.config.lan_interface", return_value="eth0")
@patch("services.wifi_mgr._lan_gateway", return_value="10.103.40.1")
@patch("services.wifi_mgr._secours_route", return_value=True)
class TestSecoursLan(unittest.TestCase):
    """Secours Internet par le LAN filaire (voir core/wifi.md). Simulations seulement."""

    def setUp(self):
        wifi_mgr._secours_compteur = 0

    def _tour(self, internet, actif=False):
        """Un passage de manage_lan_secours ; internet = {interface: bool}."""
        with patch("services.wifi_mgr._secours_route_active", return_value=actif), \
             patch("services.wifi_mgr.internet_via", side_effect=lambda i: internet.get(i, False)):
            wifi_mgr.manage_lan_secours()

    def test_wifi_ok_pas_de_secours(self, route, *_):
        for _ in range(3):
            self._tour({"wlan0": True})
        route.assert_not_called()

    def test_bascule_apres_deux_echecs(self, route, *_):
        self._tour({"eth0": True})
        route.assert_not_called()
        self._tour({"eth0": True})
        route.assert_called_once_with("replace", "eth0", "10.103.40.1")

    def test_lan_sans_internet_route_retiree(self, route, *_):
        self._tour({})
        self._tour({})
        self.assertEqual([c.args[0] for c in route.call_args_list], ["replace", "del"])

    def test_retour_du_wifi_retire_la_route(self, route, *_):
        self._tour({"wlan0": True, "eth0": True}, actif=True)
        route.assert_not_called()
        self._tour({"wlan0": True, "eth0": True}, actif=True)
        route.assert_called_once_with("del", "eth0")

    def test_secours_actif_et_wifi_toujours_coupe(self, route, *_):
        for _ in range(3):
            self._tour({"eth0": True}, actif=True)
        route.assert_not_called()

    def test_sans_passerelle_rien(self, route, gw, *_):
        gw.return_value = ""
        self._tour({})
        self._tour({})
        route.assert_not_called()

    def test_desactive_retire_une_route_restee(self, route, _gw, _iface, secours, _ldr):
        secours.return_value = False
        self._tour({}, actif=True)
        route.assert_called_once_with("del", "eth0")
        route.reset_mock()
        self._tour({}, actif=False)
        route.assert_not_called()


@patch("core.config.lan_default_route", return_value=False)
@patch("core.config.lan_internet_prefere", return_value=True)
@patch("core.config.lan_internet_secours", return_value=True)
@patch("core.config.lan_interface", return_value="eth0")
@patch("services.wifi_mgr._lan_gateway", return_value="10.103.40.1")
@patch("services.wifi_mgr._secours_route", return_value=True)
class TestLanPrefere(unittest.TestCase):
    """Mode « LAN préféré » : le câble d'abord, 4G et Wi-Fi en secours. Simulations."""

    def setUp(self):
        wifi_mgr._secours_compteur = 0
        wifi_mgr._lan_reessai = 0

    _tour = TestSecoursLan._tour

    def test_cable_pris_tout_de_suite_meme_si_wifi_ok(self, route, *_):
        self._tour({"wlan0": True, "eth0": True})
        route.assert_called_once_with("replace", "eth0", "10.103.40.1")

    def test_cable_ok_route_gardee(self, route, *_):
        for _ in range(3):
            self._tour({"wlan0": True, "eth0": True}, actif=True)
        route.assert_not_called()

    def test_cable_perdu_retour_wifi_apres_deux_echecs(self, route, *_):
        self._tour({"wlan0": True}, actif=True)
        route.assert_not_called()
        self._tour({"wlan0": True}, actif=True)
        route.assert_called_once_with("del", "eth0")
        self.assertEqual(wifi_mgr._lan_reessai, wifi_mgr.LAN_PREFERE_REESSAI)

    def test_cable_perdu_et_rien_d_autre_route_gardee(self, route, *_):
        for _ in range(3):
            self._tour({}, actif=True)
        route.assert_not_called()

    def test_cable_sans_internet_retente_plus_tard(self, route, *_):
        self._tour({"wlan0": True})
        self.assertEqual([c.args[0] for c in route.call_args_list], ["replace", "del"])
        route.reset_mock()
        for _ in range(wifi_mgr.LAN_PREFERE_REESSAI):
            self._tour({"wlan0": True})
        route.assert_not_called()
        self._tour({"wlan0": True, "eth0": True})
        route.assert_called_once_with("replace", "eth0", "10.103.40.1")


class TestPasserelleLan(unittest.TestCase):
    # Sortie réelle de « nmcli -g DHCP4.OPTION dev show eth0 » sur rpi01 (CCSE, never-default).
    DHCP = ("dhcp_client_identifier = 01\\:dc\\:a6\\:32\\:c6\\:b0\\:87 | dhcp_lease_time = 86400 | "
            "requested_routers = 1 | requested_static_routes = 1 | routers = 10.103.40.1 | "
            "subnet_mask = 255.255.255.0")

    def _nmcli(self, sorties):
        def run(cmd, **_):
            champ = cmd[2]
            return Mock(returncode=0, stdout=sorties.get(champ, ""))
        return patch("services.wifi_mgr.subprocess.run", side_effect=run)

    def test_routers_du_bail_dhcp_pas_requested_routers(self):
        with self._nmcli({"DHCP4.OPTION": self.DHCP}):
            self.assertEqual(wifi_mgr._lan_gateway("eth0"), "10.103.40.1")

    def test_passerelle_active_prioritaire(self):
        with self._nmcli({"IP4.GATEWAY": "192.168.1.1", "DHCP4.OPTION": self.DHCP}):
            self.assertEqual(wifi_mgr._lan_gateway("eth0"), "192.168.1.1")

    def test_passerelle_du_profil_en_dernier(self):
        with self._nmcli({"GENERAL.CONNECTION": "eth0-manual", "ipv4.gateway": "172.16.0.1"}):
            self.assertEqual(wifi_mgr._lan_gateway("eth0"), "172.16.0.1")


if __name__ == "__main__":
    unittest.main()
