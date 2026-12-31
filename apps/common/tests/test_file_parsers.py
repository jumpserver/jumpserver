import csv
import io
from types import SimpleNamespace

from django.test import SimpleTestCase
from openpyxl import Workbook
from rest_framework import serializers

from common.drf.parsers import CSVFileParser, ExcelFileParser
from common.drf.renders.csv import CSVFileRenderer
from common.serializers.fields import PhoneField


class RowSerializer(serializers.Serializer):
    name = serializers.CharField(label='Name')
    secret = serializers.CharField(label='Secret')
    tags = serializers.ListField(child=serializers.CharField(), label='Tags')
    phone = PhoneField(label='Phone')
    meta = serializers.DictField(label='Meta')


class FileParserQuoteTests(SimpleTestCase):
    header = ['name', 'secret', 'tags']

    def parse(self, parser: CSVFileParser | ExcelFileParser, content: bytes) -> list[dict]:
        view = SimpleNamespace(
            request=SimpleNamespace(META={}), get_serializer_class=lambda: RowSerializer
        )
        return parser.parse(io.BytesIO(content), parser_context={'view': view})

    def parse_csv(self, row: list[str], header: list[str] | None = None) -> dict:
        content = io.StringIO()
        csv.writer(content).writerows([header or self.header, row])
        return self.parse(CSVFileParser(), content.getvalue().encode('utf-8-sig'))[0]

    def parse_excel(self, row: list[str], header: list[str] | None = None) -> dict:
        workbook = Workbook(write_only=True)
        sheet = workbook.create_sheet()
        for values in (header or self.header, row):
            sheet.append(values)
        content = io.BytesIO()
        workbook.save(content)
        return self.parse(ExcelFileParser(), content.getvalue())[0]

    def test_text_keeps_its_quotes(self) -> None:
        secrets = (
            "pa'ss", 'pa\u2018s\u2019s', 'pa\u201cs\u201ds', "{it's}",
            "['abc']", '["abc"]', '[\u201cabc\u201d]', '{"a": 1}',
        )
        for secret in secrets:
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

    def test_exported_structured_values_still_import(self) -> None:
        fields = RowSerializer().fields
        values = {
            'tags': ['a', "O'Brien"],
            'phone': {'code': '+86', 'phone': '13800138000'},
            'meta': {'a': "it's"},
        }
        header = list(values)
        row = [CSVFileRenderer().render_value(fields[k], v) for k, v in values.items()]
        for parse in (self.parse_csv, self.parse_excel):
            with self.subTest(parse=parse.__name__):
                data = parse(row, header)
                self.assertEqual(data['tags'], values['tags'])
                self.assertEqual(data['meta'], values['meta'])
                self.assertEqual(fields['phone'].run_validation(data['phone']), '+8613800138000')

    def test_unknown_column_is_still_read_as_json(self) -> None:
        for parse in (self.parse_csv, self.parse_excel):
            with self.subTest(parse=parse.__name__):
                self.assertEqual(parse(["['a']"], ['other']), {'': ['a']})

    def test_last_character_survives_without_a_final_newline(self) -> None:
        # The last byte of each text (0xBF) is also a byte of the UTF-8 BOM.
        cases = (
            ('办公专线', 'utf-8'), ('办公专线', 'utf-8-sig'), ('模仿', 'utf-8'),
            ('办公网络设备管理员账号测试可靠', 'gbk'),
        )
        for text, encoding in cases:
            with self.subTest(text=text, encoding=encoding):
                content = f'name,secret\nweb,{text}'.encode(encoding)
                data = self.parse(CSVFileParser(), content)
                self.assertEqual(data, [{'name': 'web', 'secret': text}])

    def test_leading_bom_is_not_part_of_the_first_title(self) -> None:
        content = 'name,secret\nweb,abc\n'.encode('utf-8-sig')
        self.assertEqual(self.parse(CSVFileParser(), content), [{'name': 'web', 'secret': 'abc'}])
