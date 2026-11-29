#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""app.web.guard -- the dashboard's cross-site / DNS-rebinding checks.

Imports only the pure module, never ``app.web.server`` (which reads the real
config and opens ``data/logs/web.log`` at import time).
"""

import unittest

import tests  # noqa: F401  (installs the no-network guard)
from app.web import guard


class SplitHost(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(guard.split_host('127.0.0.1:5000'), '127.0.0.1')
        self.assertEqual(guard.split_host('LocalHost'), 'localhost')
        self.assertEqual(guard.split_host('[::1]:5000'), '::1')
        self.assertEqual(guard.split_host('evil.example:5000'), 'evil.example')
        self.assertEqual(guard.split_host(None), '')


class HostAllowed(unittest.TestCase):
    def test_loopback_and_ip_literals_pass(self):
        for host in ('127.0.0.1:5000', 'localhost:5000', 'LOCALHOST', '[::1]:5000',
                     '192.168.1.20:5000', '127.0.0.1'):
            self.assertTrue(guard.host_allowed(host), host)

    def test_foreign_dns_name_is_refused(self):
        # the DNS-rebinding shape: an attacker's name pointing at 127.0.0.1
        for host in ('evil.example:5000', 'evil.example', '127.0.0.1.evil.example:5000',
                     'localhost.evil.example'):
            self.assertFalse(guard.host_allowed(host, 'MYPC'), host)

    def test_missing_host_is_refused(self):
        self.assertFalse(guard.host_allowed(''))
        self.assertFalse(guard.host_allowed(None))

    def test_own_machine_name_passes_for_lan_use(self):
        self.assertTrue(guard.host_allowed('mypc:5000', 'MYPC'))
        self.assertTrue(guard.host_allowed('MyPC.local:5000', 'mypc'))
        self.assertFalse(guard.host_allowed('otherpc:5000', 'MYPC'))
        self.assertFalse(guard.host_allowed('mypc:5000', ''))


class OriginAllowed(unittest.TestCase):
    HOST = '127.0.0.1:5000'

    def test_same_origin_post_passes(self):
        self.assertTrue(guard.origin_allowed('POST', 'http://127.0.0.1:5000', 'same-origin', self.HOST))
        self.assertTrue(guard.origin_allowed('POST', 'https://MyPC:5000', None, 'mypc:5000'))

    def test_cross_origin_post_is_refused(self):
        self.assertFalse(guard.origin_allowed('POST', 'https://evil.example', None, self.HOST))
        # another local app on a different port is a different origin too
        self.assertFalse(guard.origin_allowed('POST', 'http://127.0.0.1:3000', 'same-site', self.HOST))
        # same host, but reached as localhost vs 127.0.0.1: different origin
        self.assertFalse(guard.origin_allowed('POST', 'http://localhost:5000', None, self.HOST))

    def test_null_origin_is_a_mismatch(self):
        self.assertFalse(guard.origin_allowed('POST', 'null', None, self.HOST))

    def test_cross_site_fetch_metadata_is_refused_even_without_origin(self):
        self.assertFalse(guard.origin_allowed('POST', None, 'cross-site', self.HOST))

    def test_non_browser_client_without_origin_passes(self):
        # shells/desktop.py LoginApi._post_cookie (urllib) and curl send no Origin
        self.assertTrue(guard.origin_allowed('POST', None, None, self.HOST))
        self.assertTrue(guard.origin_allowed('POST', '', None, self.HOST))

    def test_read_only_methods_always_pass(self):
        for method in ('GET', 'HEAD', 'OPTIONS', 'get'):
            self.assertTrue(guard.origin_allowed(method, 'https://evil.example', 'cross-site', self.HOST))


class CrossSiteReadAllowed(unittest.TestCase):
    def test_own_and_typed_requests_pass(self):
        self.assertTrue(guard.cross_site_read_allowed('same-origin', 'cors', 'empty'))
        self.assertTrue(guard.cross_site_read_allowed('none', 'navigate', 'document'))   # typed URL

    def test_headers_absent_pass(self):
        # curl, urllib, browsers without Fetch Metadata
        self.assertTrue(guard.cross_site_read_allowed(None, None, None))

    def test_cross_site_link_navigation_passes(self):
        self.assertTrue(guard.cross_site_read_allowed('cross-site', 'navigate', 'document'))

    def test_cross_site_subresource_and_fetch_are_refused(self):
        self.assertFalse(guard.cross_site_read_allowed('cross-site', 'no-cors', 'image'))
        self.assertFalse(guard.cross_site_read_allowed('cross-site', 'cors', 'empty'))
        self.assertFalse(guard.cross_site_read_allowed('Cross-Site', 'no-cors', 'script'))

    def test_cross_site_iframe_is_refused(self):
        self.assertFalse(guard.cross_site_read_allowed('cross-site', 'navigate', 'iframe'))

    def test_same_site_other_port_is_not_this_check(self):
        # another local port is same-site; origin_allowed already covers writes
        self.assertTrue(guard.cross_site_read_allowed('same-site', 'no-cors', 'image'))


if __name__ == '__main__':
    unittest.main()
