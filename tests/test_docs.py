"""The documents say what bidbms does: every example in them runs."""

import contextlib
import doctest
import re
import tempfile
import unittest
from pathlib import Path

import bidbms
from bidbms import fn
from bidbms.conditions import OPERATORS
from tests.reversed_rows import reverse_rows

setUpModule = reverse_rows

ROOT = Path(__file__).parent.parent
API = ROOT / "docs" / "api.md"


class SameButTimes(doctest.OutputChecker):
    def check_output(self, want: str, got: str, flags: int) -> bool:
        want, got = (re.sub(r"time=[\d.]+", "time=", text) for text in (want, got))
        return super().check_output(want, got, flags)


class TestDocs(unittest.TestCase):
    def test_every_example_prints_what_the_page_shows(self) -> None:
        said: list[str] = []
        flags = doctest.NORMALIZE_WHITESPACE | doctest.REPORT_NDIFF
        runner = doctest.DocTestRunner(SameButTimes(), optionflags=flags)
        names: dict[str, object] = {}
        with tempfile.TemporaryDirectory() as folder, contextlib.chdir(folder):
            # engine.md carries on from api.md
            for page in (ROOT / "README.md", API, ROOT / "docs" / "engine.md"):
                text = page.read_text()
                for block in re.finditer(r"^```python\n(.*?)^```", text, re.M | re.S):
                    line = text[: block.start(1)].count("\n")
                    test = doctest.DocTestParser().get_doctest(
                        block[1], names, page.name, page.name, line
                    )
                    runner.run(test, out=said.append, clear_globs=False)
                    names = test.globs
        self.assertGreater(runner.tries, 0)
        self.assertEqual(runner.failures, 0, "".join(said))

    def test_the_api_page_names_everything_public(self) -> None:
        page = API.read_text()
        calls = {
            f"{name}("
            for owner in (bidbms.BIDBMS, bidbms.Query, bidbms.Sequence)
            for name in vars(owner)
            if not name.startswith("_")
        }
        words = {f"`{name}`" for name in (*OPERATORS, *bidbms.TYPES)}
        words |= {f"fn.{name}(" for name in fn.__all__}
        missing = {each for each in calls | words if each not in page}
        self.assertEqual(missing, set())


if __name__ == "__main__":
    unittest.main()
