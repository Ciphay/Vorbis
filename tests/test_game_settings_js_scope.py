"""game-settings.js: the helpers that the page's fetch uses must be defined at the top level of the module (one that slipped into the body of
buildRows made the page fail with "Can't find variable")."""
import os
import re
import unittest

PATH = os.path.join(os.path.dirname(__file__), "..", "app", "web", "js", "screens", "game-settings.js")


class ScopeTest(unittest.TestCase):
    def setUp(self):
        self.text = open(PATH, encoding="utf-8").read()

    def test_the_manage_cache_helpers_are_top_level(self):
        for name in ("readManage", "saveManage"):
            self.assertRegex(self.text, r"(?m)^function %s\(" % name, "%s must start at column 0" % name)
            self.assertEqual(len(re.findall(r"function %s\(" % name, self.text)), 1)
        self.assertRegex(self.text, r"(?m)^const MANAGE_KEY = ")

    def test_the_helpers_are_defined_before_the_function_that_ends_just_above_them(self):
        """They sit between two top-level functions, not inside one: the line before them is a closing brace at column 0."""
        lines = self.text.splitlines()
        start = next(i for i, l in enumerate(lines) if l.startswith("const MANAGE_KEY"))
        previous = next(l for l in reversed(lines[:start]) if l.strip() and not l.lstrip().startswith("//"))
        self.assertEqual(previous, "}", "the helpers are inside another function")


if __name__ == "__main__":
    unittest.main()
