from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils.translation import gettext

from common.utils.ip import utils as ip_utils
from common.utils.ip.geoip import utils as geoip_utils
from common.utils.ip.geoip.const import DB_FILENAME as GEOLITE_FILENAME
from common.utils.ip.ip2region import utils as ip2region_utils
from common.utils.ip.ip2region.const import get_db_filename


@override_settings(LANGUAGE_CODE='zh-hans')
class IpCityLookupTests(SimpleTestCase):
    def test_domestic_city_uses_ip2region(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher') as factory, \
                patch.object(ip_utils, 'get_ip_city_by_geoip') as geoip:
            factory.return_value.search.return_value = '中国|广东省|广州市|移动|CN'
            self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), '广州')
            factory.assert_called_once_with(4)
            geoip.assert_not_called()

    def test_domestic_ipv6_city_uses_ipv6_database(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher') as factory:
            factory.return_value.search.return_value = '中国|广东省|深圳市|电信|CN'
            self.assertEqual(ip_utils.get_ip_city('240e:3b7:3272:d8d0::1'), '深圳')
            factory.assert_called_once_with(6)

    def test_missing_overseas_or_incomplete_result_falls_back(self) -> None:
        for region in ('', 'United States|California|San Jose|0|US', '中国|0|0|移动|CN', 'invalid'):
            with self.subTest(region=region), \
                    patch.object(ip2region_utils, 'get_ip2region_searcher') as factory, \
                    patch.object(ip_utils, 'get_ip_city_by_geoip', return_value='GeoLite city'):
                factory.return_value.search.return_value = region
                self.assertEqual(ip_utils.get_ip_city('8.8.8.8'), 'GeoLite city')

    def test_missing_city_uses_province(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher') as factory:
            factory.return_value.search.return_value = '中国|广东省|0|移动|CN'
            self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), '广东省')

    def test_unavailable_database_falls_back(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher', side_effect=FileNotFoundError), \
                patch.object(ip_utils, 'get_ip_city_by_geoip', return_value='GeoLite city'), \
                self.assertLogs(ip2region_utils.logger, level='WARNING'):
            self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), 'GeoLite city')

    @override_settings(LANGUAGE_CODE='en')
    def test_non_chinese_language_keeps_geolite(self) -> None:
        with patch.object(ip_utils, 'get_ip_city_by_ip2region') as ip2region, \
                patch.object(ip_utils, 'get_ip_city_by_geoip', return_value='Guangzhou'):
            self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), 'Guangzhou')
            ip2region.assert_not_called()

    @override_settings(LANGUAGE_CODE='en')
    def test_private_and_invalid_addresses_do_not_open_database(self) -> None:
        with patch.object(ip_utils, 'get_ip_city_by_ip2region') as ip2region, \
                patch.object(ip_utils, 'get_ip_city_by_geoip') as geoip:
            for ip in ('10.0.0.1', '127.0.0.1', '::1', 'fd00::1'):
                city = ip_utils.get_ip_city(ip)
                self.assertIsInstance(city, str)
                self.assertEqual(city, gettext('LAN'))
            for ip in ('bad-address', '999.0.0.1'):
                city = ip_utils.get_ip_city(ip)
                self.assertIsInstance(city, str)
                self.assertEqual(city, gettext('Invalid ip'))
            city = ip_utils.get_ip_city('')
            self.assertIsInstance(city, str)
            self.assertEqual(city, gettext('Invalid address'))
            ip2region.assert_not_called()
            geoip.assert_not_called()

    def test_system_database_takes_precedence(self) -> None:
        for version in (4, 6):
            with self.subTest(version=version), TemporaryDirectory() as directory, \
                    override_settings(DATA_DIR=directory), \
                    patch.object(ip2region_utils.util, 'verify_from_file') as verify, \
                    patch.object(ip2region_utils.util, 'load_content_from_file', return_value=b'data'), \
                    patch.object(ip2region_utils.searcher, 'new_with_buffer'):
                path = Path(directory) / 'system' / get_db_filename(version)
                path.parent.mkdir()
                path.touch()
                ip2region_utils.get_ip2region_searcher.cache_clear()
                try:
                    ip2region_utils.get_ip2region_searcher(version)
                    verify.assert_called_once_with(str(path))
                finally:
                    ip2region_utils.get_ip2region_searcher.cache_clear()


class GeoIpDatabaseTests(SimpleTestCase):
    def test_versioned_system_database_takes_precedence(self) -> None:
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
                patch.object(geoip_utils, 'reader', None), \
                patch.object(geoip_utils.geoip2.database, 'Reader') as factory:
            path = Path(directory) / 'system' / GEOLITE_FILENAME
            path.parent.mkdir()
            path.touch()
            geoip_utils.init_ip_reader()
            factory.assert_called_once_with(str(path))

    def test_legacy_database_does_not_shadow_new_snapshot(self) -> None:
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
                patch.object(geoip_utils, 'reader', None), \
                patch.object(geoip_utils.geoip2.database, 'Reader') as factory:
            root = Path(directory)
            old = root / 'system' / 'GeoLite2-City.mmdb'
            old.parent.mkdir()
            old.touch()
            bundled = root / 'geoip' / GEOLITE_FILENAME
            bundled.parent.mkdir()
            bundled.touch()
            with patch.object(geoip_utils, '__file__', str(bundled.parent / 'utils.py')):
                geoip_utils.init_ip_reader()
            factory.assert_called_once_with(str(bundled))
