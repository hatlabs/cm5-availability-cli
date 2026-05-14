"""Tests for the distributor base helpers."""

from __future__ import annotations

import pytest

from cm5_availability_cli.core.distributors.base import (
    derive_status,
    make_error_result,
    make_not_found_result,
)


@pytest.mark.parametrize(
    "stock,threshold,expected",
    [
        (None, 5, "not_found"),
        (0, 5, "out_of_stock"),
        (1, 5, "low_stock"),
        (5, 5, "low_stock"),       # threshold is inclusive
        (6, 5, "in_stock"),
        (701, 5, "in_stock"),
        (1, 0, "in_stock"),         # threshold=0 means low_stock never assigned
        (100, 0, "in_stock"),
        (-1, 5, "out_of_stock"),    # defensive: negative stock treated as out_of_stock
    ],
)
def test_derive_status_table(stock, threshold, expected):
    assert derive_status(stock, threshold) == expected


def test_make_error_result_has_status_and_truncates_long_message():
    long_msg = "x" * 1000
    r = make_error_result("test-dist", long_msg)
    assert r.status == "error"
    assert r.distributor == "test-dist"
    assert r.error is not None
    assert len(r.error) <= 500
    assert r.fetched_at is not None
    # All structured fields are None on error.
    assert r.stock_qty is None
    assert r.price_native is None
    assert r.currency is None


def test_make_not_found_result_status():
    r = make_not_found_result("test-dist")
    assert r.status == "not_found"
    assert r.error is None
    assert r.fetched_at is not None
