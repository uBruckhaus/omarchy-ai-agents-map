import string
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import i18n  # noqa: E402

SOURCES = sorted(p.name for p in Path(__file__).resolve().parent.parent.glob("*.py") if p.name != "i18n.py")


class I18nTest(unittest.TestCase):
    def msgids(self):
        """Every _("…") and N_("…") text, also one written over several lines (the parser joins them)."""
        import ast
        root = Path(__file__).resolve().parent.parent
        found = set()
        for name in SOURCES:
            for node in ast.walk(ast.parse((root / name).read_text())):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("_", "N_") and node.args \
                        and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    found.add(node.args[0].value)
        return found

    def test_every_msgid_translated(self):
        for code, _name in i18n.LANGUAGES:
            if code == "en":
                continue
            missing = self.msgids() - set(i18n.STRINGS[code])
            self.assertFalse(missing, (code, missing))

    def test_placeholders_match(self):
        def fields(text):
            return sorted((name, spec, conversion) for _, name, spec, conversion
                          in string.Formatter().parse(text) if name is not None)

        for code, table in i18n.STRINGS.items():
            for key, value in table.items():
                with self.subTest(language=code, key=key):
                    expected = fields(key)
                    if isinstance(value, list):
                        # Plural forms may replace the literal 1 with a count parameter.
                        for form in value:
                            extra = set(fields(form)) - set(expected)
                            self.assertLessEqual(len(extra), 1)
                            for name, spec, conversion in extra:
                                self.assertTrue(name.isdecimal() and not spec and not conversion)
                    else:
                        self.assertEqual(expected, fields(value))

    def test_budget_and_hardware_units(self):
        for code, table in i18n.STRINGS.items():
            with self.subTest(language=code):
                for key in ("Spent ${0:.2f}", "Spent ${0:.2f} / ${1:.2f}"):
                    rendered = table[key].format(1.25, 20)
                    self.assertIn("$1.25", rendered)
                    if "/" in key:
                        self.assertIn("$20.00", rendered)
                hardware = table["{0} · {1:.1f} GiB video memory · {2:.1f} GiB RAM · {3} physical / {4} logical cores"]
                summary = hardware.format("CPU", 8.5, 16, 4, 8)
                self.assertIn("8.5 GiB", summary)
                self.assertIn("16.0 GiB RAM", summary)


if __name__ == "__main__":
    unittest.main()
