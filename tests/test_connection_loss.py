"""A dropped connection mid-check is a tool error, not verdict=fails."""
from types import SimpleNamespace

import psycopg
import pytest

from lockcast.pgconn import is_connection_loss
from lockcast.runner import StmtRun, _record_stmt_error


@pytest.mark.parametrize("msg,state,want", [
    ("consuming input failed: server closed the connection unexpectedly", "08006", True),
    ("server closed the connection unexpectedly", None, True),
    ("terminating connection due to administrator command", "57P01", True),
    ("connection is closed", None, True),
    ("duplicate key value violates unique constraint", "23505", False),
    ("relation \"orders\" does not exist", "42P01", False),
    ("canceling statement due to statement timeout", "57014", False),
])
def test_is_connection_loss(msg, state, want):
    assert is_connection_loss(msg, state) is want
    err = psycopg.OperationalError(msg)
    # sqlstate may be set only on real server errors
    if state:
        try:
            err.sqlstate = state
        except Exception:
            pass
        assert is_connection_loss(err, state) is want
    if not want:
        assert is_connection_loss(err, state) is False or state is None


def test_record_stmt_error_reraises_connection_loss():
    r = StmtRun(index=0)
    err = psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly")
    with pytest.raises(psycopg.OperationalError):
        _record_stmt_error(r, err)
    assert r.error is None


def test_record_stmt_error_keeps_sql_failures():
    r = StmtRun(index=0)
    err = psycopg.errors.UndefinedTable("relation \"x\" does not exist")
    _record_stmt_error(r, err)
    assert r.error
    assert "does not exist" in r.error
