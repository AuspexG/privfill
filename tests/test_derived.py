"""Derived values (issue #25): the birthday and sex held in an ID number, computed when filling.

Fake data only. Every run uses a temporary vault and a temporary HOME, so nothing here can reach
the person's own files.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from privfill.derive import birthday, derivation, sex  # noqa: E402
from privfill.sensitivity import items_used  # noqa: E402
from privfill.vault import PassphraseUnlock, VaultStore  # noqa: E402

TOOL = os.path.join(ROOT, "privfill.py")
PASSPHRASE = "derived values 口令"  # made up; typed by the test hook
SAMPLE_ID = "11010519491231002X"  # the specimen number used in published examples; belongs to no one
BAD_DATE_ID = "990101202302300014"  # region 99 is not assigned; 30 February; check digit valid
ITEMS = [  # name, type, value, sensitivity
    ("name", "text", "Jane Roe", None),
    ("birthday", "date", "2005-03-04", None),
    ("id number", "id_card", SAMPLE_ID, None),
    ("odd id", "id_card", BAD_DATE_ID, None),
    ("passport", "text", "E99887766", "high"),
]
VALUES = ["Jane Roe", "2005-03-04", SAMPLE_ID, BAD_DATE_ID, "E99887766", "1949", "12-31"]
SEX_WORD = re.compile(r"(?<![a-z])(fe)?male(?![a-z])|[男女]", re.I)


class TestDerive(unittest.TestCase):
    def test_birthday_and_sex(self):
        self.assertEqual(birthday(SAMPLE_ID), "1949-12-31")
        self.assertEqual(sex(SAMPLE_ID), "女")
        self.assertEqual(sex(SAMPLE_ID, "en"), "female")
        self.assertEqual(sex("990101198706151239", "en"), "male")
        self.assertEqual(sex("990101198706151239"), "男")

    def test_no_real_date_gives_nothing(self):
        for value in (BAD_DATE_ID, "2005-03-04", "1101051949123100", "", None):
            self.assertIsNone(birthday(value))
            self.assertIsNone(sex(value))

    def test_step_names(self):
        self.assertEqual(derivation("生日"), ("birthday", "zh"))
        self.assertEqual(derivation(" Birthday "), ("birthday", "en"))
        self.assertEqual(derivation("性别"), ("sex", "zh"))
        self.assertEqual(derivation("SEX"), ("sex", "en"))
        for step in ("last4", "年月日", "gender", "出生日期", "age"):
            self.assertIsNone(derivation(step))


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.vault = os.path.join(self.dir, "store", "vault.json")
        store = self.store()
        for name, type_, value, level in ITEMS:
            store.write(name, value, type_)
            if level:
                store.raise_level(name, level)
        self.outputs = []

    def tearDown(self):
        for out in self.outputs:
            for v in VALUES:
                self.assertNotIn(v, out)
            self.assertIsNone(SEX_WORD.search(out))
        self.tmp.cleanup()

    def store(self):
        return VaultStore(self.vault, PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10))

    def path(self, name, text=None):
        p = os.path.join(self.dir, name)
        if text is not None:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf8") as f:
                f.write(text)
        return p

    def read(self, name):
        with open(self.path(name), encoding="utf8") as f:
            return f.read()

    def tool(self, *args, confirm="yes"):
        e = {k: v for k, v in os.environ.items() if not k.startswith("PRIVFILL_")}
        e.update(HOME=self.path("home"), PRIVFILL_VAULT=self.vault, PRIVFILL_LANG="en",
                 PRIVFILL_PASSPHRASE_TEST=PASSPHRASE, PRIVFILL_KEYRING_TEST="none", QT_QPA_PLATFORM="offscreen")
        if confirm is not None:
            e["PRIVFILL_CONFIRM_TEST"] = confirm
        p = subprocess.run([sys.executable, TOOL, "--json", *args], env=e, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60, cwd=self.dir)
        self.outputs.append(p.stdout + p.stderr)
        return p.returncode, json.loads(p.stdout)


class TestFill(Case):
    def test_birthday_and_sex_from_the_id_number(self):
        self.path("a.txt", "{{id number|生日}}/{{id number|生日|年月日}}/{{id number|birthday|YYYY/MM/DD}}/"
                           "{{id number|性别}}/{{id number|sex}}/{{ id number | SEX | first1 }}/{{id number|生日|}}")
        rc, out = self.tool("fill", "a.txt")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read("a.txt"), "1949-12-31/1949年12月31日/1949/12/31/女/female/f/1949-12-31")
        self.assertEqual(out["files"][0]["used"],
                         {"id number|生日": 3, "id number|birthday": 1, "id number|性别": 1, "id number|sex": 1,
                          "id number|SEX": 1})

    def test_the_report_names_the_source(self):
        self.path("a.txt", "{{name}} {{id number|性别}} {{id number}}")
        rc, out = self.tool("fill", "a.txt")
        self.assertEqual(rc, 0, out)
        self.assertIn("filled name x1, 性别 x1 (derived from id number), id number x1.", out["message"])

    def test_render_names_an_output_by_a_derived_value(self):
        self.path("m.md", "{{id number|sex}}\n")
        rc, out = self.tool("render", "m.md", "out-{{id number|birthday|YYYYMMDD}}.md")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read("out-19491231.md"), "female\n")
        self.assertIn("sex x1 (derived from id number)", out["message"])

    def test_pack_reports_derived_uses(self):
        self.path("m.md", "x\n")
        rc, out = self.tool("pack", "{{id number|生日|YYYY}}.zip", "m.md")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(self.path("1949.zip")))
        self.assertIn("生日 x1 (derived from id number)", out["message"])

    def test_only_on_an_id_card_item(self):
        for text in ("{{birthday|生日}}", "{{name|性别}}", "{{passport|sex}}"):
            self.path("b.txt", text)
            rc, out = self.tool("fill", "b.txt")
            self.assertEqual(rc, 2, (text, out))
            self.assertEqual(self.read("b.txt"), text)
            self.assertIn("applies only to an id_card item", out["message"])

    def test_not_a_real_date(self):
        for text in ("{{odd id|生日}}", "{{odd id|性别}}", "{{odd id|birthday|年月日}}"):
            self.path("c.txt", text)
            rc, out = self.tool("fill", "c.txt")
            self.assertEqual(rc, 2, (text, out))
            self.assertEqual(self.read("c.txt"), text)
            self.assertIn("does not hold a real date of birth", out["message"])
        rc, out = self.tool("render", "c.txt", "{{odd id|生日}}.txt")
        self.assertEqual(rc, 2, out)

    def test_a_derivation_comes_first(self):
        self.path("d.txt", "{{id number|last6|生日}}")
        rc, out = self.tool("fill", "d.txt")
        self.assertEqual(rc, 2, out)
        self.assertIn("must come right after the item name", out["message"])

    def test_formats_after_a_sex_word_that_do_not_apply(self):
        self.path("e.txt", "{{id number|性别|年月日}}")
        rc, out = self.tool("fill", "e.txt")
        self.assertEqual(rc, 2, out)


class TestSensitivity(Case):
    def test_a_derived_value_asks_like_its_source(self):
        self.path("m.md", "{{id number|性别}}\n")
        rc, out = self.tool("render", "m.md", "out.md", confirm="no")
        self.assertEqual(rc, 7, out)
        self.assertEqual(out["declined"], ["id number"])
        self.assertFalse(os.path.exists(self.path("out.md")))

    def test_both_high_items_are_found_after_a_derivation(self):
        for text in ("{{id number|性别}} {{passport}}", "{{id number|生日|年月日}}\n{{passport|last4}}",
                     "{{passport}} {{id number|sex}}"):
            self.path("m.md", text)
            rc, out = self.tool("fill", "m.md", confirm="no")
            self.assertEqual(rc, 7, (text, out))
            self.assertEqual(out["declined"], ["id number", "passport"], text)
            self.assertEqual(self.read("m.md"), text)

    def test_a_derivation_in_an_output_path_asks(self):
        self.path("m.md", "{{name}}\n")
        rc, out = self.tool("render", "m.md", "{{id number|生日}}.md", confirm="no")
        self.assertEqual(rc, 7, out)
        self.assertEqual(out["declined"], ["id number"])

    def test_the_pre_check_reads_no_value(self):
        store = self.store()
        self.path("m.md", "{{id number|性别}} {{passport}} {{odd id|sex}} {{name|性别}}")
        locked = VaultStore(self.vault, PassphraseUnlock(lambda kind: self.fail("the pre-check unlocked the vault")))
        self.assertEqual(items_used(locked, files=[self.path("m.md")]), {"id number", "passport", "odd id", "name"})
        self.assertEqual(store.read("name"), "Jane Roe")  # the vault is intact


if __name__ == "__main__":
    unittest.main()
