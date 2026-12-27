import csv
import io
from types import SimpleNamespace

from django.test import SimpleTestCase
from openpyxl import Workbook
from rest_framework import serializers

from common.drf.parsers import CSVFileParser, ExcelFileParser


class RowSerializer(serializers.Serializer):
    name = serializers.CharField(label='Name')
    secret = serializers.CharField(label='Secret')
    tags = serializers.ListField(child=serializers.CharField(), label='Tags')


class FileParserQuoteTests(SimpleTestCase):
    header = ['name', 'secret', 'tags']

    def parse(self, parser: CSVFileParser | ExcelFileParser, content: bytes) -> list[dict]:
        view = SimpleNamespace(
            request=SimpleNamespace(META={}), get_serializer_class=lambda: RowSerializer
        )
        return parser.parse(io.BytesIO(content), parser_context={'view': view})

    def parse_csv(self, row: list[str]) -> dict:
        content = io.StringIO()
        csv.writer(content).writerows([self.header, row])
        return self.parse(CSVFileParser(), content.getvalue().encode('utf-8-sig'))[0]

    def parse_excel(self, row: list[str]) -> dict:
        workbook = Workbook(write_only=True)
        sheet = workbook.create_sheet()
        for values in (self.header, row):
            sheet.append(values)
        content = io.BytesIO()
        workbook.save(content)
        return self.parse(ExcelFileParser(), content.getvalue())[0]

    def test_text_keeps_its_quotes(self) -> None:
        for secret in ("pa'ss", 'pa\u2018s\u2019s', 'pa\u201cs\u201ds', "{it's}"):
            row = ["O'Brien", secret, '["a"]']
            expected = {'name': "O'Brien", 'secret': secret, 'tags': ['a']}
            for parse in (self.parse_csv, self.parse_excel):
                with self.subTest(secret=secret, parse=parse.__name__):
                    self.assertEqual(parse(row), expected)

    def test_lists_accept_any_quote_style(self) -> None:
        cases = (
            ('["a", "b"]', ['a', 'b']),
            ("['a', 'b']", ['a', 'b']),
            ('[\u201ca\u201d, \u201cb\u201d]', ['a', 'b']),
            ('["O\'Brien"]', ["O'Brien"]),
        )
        for text, expected in cases:
            for parse in (self.parse_csv, self.parse_excel):
                with self.subTest(text=text, parse=parse.__name__):
                    self.assertEqual(parse(['web', 'x', text])['tags'], expected)
