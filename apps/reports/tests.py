from django.test import SimpleTestCase
from django.urls import NoReverseMatch, Resolver404, resolve, reverse

from reports import views as report_views
from reports.api.report import get_report_chart_info


class RetiredReportPdfRoutesTests(SimpleTestCase):
    def test_legacy_report_pdf_and_mail_routes_are_removed(self):
        for path in ('/core/reports/export-pdf/', '/core/reports/send-mail/'):
            with self.subTest(path=path):
                with self.assertRaises(Resolver404):
                    resolve(path)

    def test_legacy_report_url_names_cannot_be_reversed(self):
        for name in ('reports:export-pdf', 'reports:send-mail'):
            with self.subTest(name=name):
                with self.assertRaises(NoReverseMatch):
                    reverse(name)

    def test_charts_map_preserved_for_report_api(self):
        info = get_report_chart_info('UserLoginReport')
        self.assertEqual(info['path'], '/ui/#/reports/users/user-activity')
        self.assertTrue(info['title'])

        for retired_symbol in ('ExportPdfView', 'SendMailView', 'export_chart_to_pdf'):
            with self.subTest(symbol=retired_symbol):
                self.assertFalse(hasattr(report_views, retired_symbol))
