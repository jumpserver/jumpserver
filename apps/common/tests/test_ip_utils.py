from django.test import SimpleTestCase

from common.utils.ip.utils import (
    contains_ip,
    in_ip_segment,
    is_ip_address,
    is_ip_network,
    is_ip_segment,
)


class IpSegmentAndContainsIpTests(SimpleTestCase):
    def test_is_ip_address_and_network_reject_non_strings_and_zone_ids(self) -> None:
        self.assertTrue(is_ip_address('192.168.10.1'))
        self.assertTrue(is_ip_address('2001:db8::1'))
        self.assertTrue(is_ip_network('192.168.1.0/24'))
        self.assertTrue(is_ip_network('2001:db8::/32'))

        for invalid in ('fe80::1%eth0', '', None, 1, False):
            with self.subTest(address=invalid):
                self.assertFalse(is_ip_address(invalid))

        for invalid in ('fe80::1%eth0', 'fe80::1%eth0/128', 'fe80::/64%eth0', '', None, 1, False):
            with self.subTest(network=invalid):
                self.assertFalse(is_ip_network(invalid))

    def test_is_ip_segment_requires_matching_ip_version(self) -> None:
        self.assertTrue(is_ip_segment('10.0.0.1-10.0.0.20'))
        self.assertTrue(is_ip_segment('10.0.0.20-10.0.0.1'))
        self.assertTrue(is_ip_segment('10.0.0.1-10.0.0.1'))
        self.assertTrue(is_ip_segment('2001:db8::1-2001:db8::20'))
        self.assertTrue(is_ip_segment('2001:db8::20-2001:db8::1'))
        self.assertTrue(is_ip_segment('::1-::10'))

        for invalid in (
            '10.0.0.1-::1',
            '::1-10.0.0.1',
            '0.0.0.0-ffff::',
            'fe80::1%eth0-fe80::10%wlan0',
            'fe80::1%eth0-fe80::10',
            '10.0.0.1',
            '10.0.0.1-10.0.0.2-10.0.0.3',
            '10.0.0.1-not-an-ip',
            ' 10.0.0.1 - 10.0.0.20 ',
            '',
            None,
        ):
            with self.subTest(segment=invalid):
                self.assertFalse(is_ip_segment(invalid))

    def test_in_ip_segment_rejects_cross_version_and_invalid_inputs(self) -> None:
        self.assertTrue(in_ip_segment('10.0.0.1', '10.0.0.1-10.0.0.20'))
        self.assertTrue(in_ip_segment('10.0.0.5', '10.0.0.1-10.0.0.20'))
        self.assertTrue(in_ip_segment('10.0.0.20', '10.0.0.1-10.0.0.20'))
        self.assertTrue(in_ip_segment('10.0.0.5', '10.0.0.20-10.0.0.1'))
        self.assertTrue(in_ip_segment('10.0.0.1', '10.0.0.1-10.0.0.1'))
        self.assertTrue(in_ip_segment('2001:0db8::5', '2001:db8::1-2001:db8::10'))
        self.assertTrue(in_ip_segment('2001:0db8::5', '2001:db8::10-2001:db8::1'))
        self.assertFalse(in_ip_segment('10.0.0.21', '10.0.0.1-10.0.0.20'))
        self.assertFalse(in_ip_segment('2001:db8::11', '2001:db8::1-2001:db8::10'))

        # Cross-family comparisons must never match even when numeric values overlap.
        self.assertFalse(in_ip_segment('::1', '0.0.0.0-255.255.255.255'))
        self.assertFalse(in_ip_segment('::1', '0.0.0.1-10.0.0.1'))
        self.assertFalse(in_ip_segment('10.0.0.1', '::0-ffff::'))
        self.assertFalse(in_ip_segment('10.0.0.1', '10.0.0.1-::1'))
        self.assertFalse(in_ip_segment('::1', '10.0.0.1-::1'))

        # Zone-scoped IPv6 and non-string inputs must be rejected consistently.
        self.assertFalse(in_ip_segment('fe80::1%eth0', 'fe80::1-fe80::10'))
        self.assertFalse(in_ip_segment('fe80::2%eth0', 'fe80::1-fe80::10'))
        self.assertFalse(in_ip_segment(1, '0.0.0.0-0.0.0.10'))
        self.assertFalse(in_ip_segment(False, '0.0.0.0-0.0.0.10'))
        self.assertFalse(in_ip_segment(None, '0.0.0.0-0.0.0.10'))
        self.assertFalse(in_ip_segment('not-an-ip', '10.0.0.1-10.0.0.20'))
        self.assertFalse(in_ip_segment('10.0.0.1', 'bad-segment'))

    def test_contains_ip_enforces_ip_version_and_canonical_ipv6_equality(self) -> None:
        self.assertTrue(contains_ip('10.0.0.5', ['10.0.0.1-10.0.0.20']))
        self.assertTrue(contains_ip('2001:db8::5', ['2001:db8::1-2001:db8::20']))
        self.assertFalse(contains_ip('::1', ['0.0.0.0-255.255.255.255']))
        self.assertFalse(contains_ip('::1', ['0.0.0.1-10.0.0.1']))
        self.assertFalse(contains_ip('10.0.0.1', ['::0-ffff::']))
        self.assertFalse(contains_ip('10.0.0.1', ['10.0.0.1-::1']))

        # Canonical IPv6 exact-match rules should match equivalent notations.
        self.assertTrue(contains_ip('2001:0db8::1', ['2001:db8::1']))
        self.assertTrue(contains_ip('2001:DB8::1', ['2001:db8::1']))
        self.assertTrue(contains_ip('0:0:0:0:0:0:0:1', ['::1']))
        self.assertFalse(contains_ip('not-an-ip', ['10.0.0.1', '::1']))

        # CIDR and segment rules must not match literal non-IP strings via hostname fallback.
        self.assertFalse(contains_ip('192.168.1.0/24', ['192.168.1.0/24']))
        self.assertFalse(contains_ip('10.0.0.1-10.0.0.20', ['10.0.0.1-10.0.0.20']))
        self.assertFalse(contains_ip('fe80::1%eth0', ['fe80::1', 'fe80::/64', 'fe80::1-fe80::10']))
        self.assertFalse(contains_ip('fe80::2%eth0', ['fe80::1', 'fe80::/64', 'fe80::1-fe80::10']))
        self.assertFalse(contains_ip(1, ['0.0.0.1', '0.0.0.0/24', '0.0.0.0-0.0.0.10']))
        self.assertFalse(contains_ip(False, ['0.0.0.0', '0.0.0.0/24', '0.0.0.0-0.0.0.10']))

        # Preserve CIDR, wildcard, and hostname matching.
        self.assertTrue(contains_ip('192.168.1.42', ['192.168.1.0/24']))
        self.assertFalse(contains_ip('::1', ['0.0.0.0/0']))
        self.assertTrue(contains_ip('2001:db8:1a:1110::5', ['2001:db8:1a:1110::/64']))
        self.assertTrue(contains_ip('::1', ['*']))
        self.assertTrue(contains_ip('app.example.com', ['app.example.com']))
        self.assertFalse(contains_ip('other.example.com', ['app.example.com']))
