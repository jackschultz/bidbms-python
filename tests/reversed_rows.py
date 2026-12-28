"""Tables read last row first, so a test that forgets order_by() fails.

SQLite has the same as PRAGMA reverse_unordered_selects."""

import unittest
from unittest import mock

from bidbms import executor


class ReversedScan(executor.Scan):
    def open(self) -> None:
        super().open()
        assert self._rows is not None
        try:
            rows = list(self._rows)
        except BaseException:
            self.close()
            raise
        self._rows = iter(rows[::-1])


def reverse_rows() -> None:
    """Read every table backwards until this module's tests are done."""
    unittest.enterModuleContext(mock.patch.object(executor, "Scan", ReversedScan))
