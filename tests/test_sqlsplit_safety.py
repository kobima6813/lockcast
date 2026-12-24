"""The checker must account for every executable token, including broken SQL."""
import pytest

from lockcast import notwin
from lockcast.sqlsplit import declared_tx_mode, split_statements


@pytest.mark.parametrize("sql", [
    "SELEC 1;", "SELEC 1", ";; raw_garbage ;", "DROP TABL orders;",
    "SELECT 1;\nSELEC 1;", "SELEC 1;\nDROP TABLE orders;",
    "SELECT 1;/* unclosed", "SELECT 'open", "SELECT 1;\x00DROP TABLE orders;",
])
def test_unparseable_sql_fails_even_alongside_other_statements(sql):
    for raw in (True, False):
        assert any(st.parse_error for st in split_statements(sql, raw=raw))
    assert notwin.check({"tables": {}}, [("m.sql", sql)]).verdict == "fails"


def test_syntax_error_does_not_hide_later_data_loss():
    sql = """-- a ; comment
    SELECT 'élève;';
    /* נושא /* nested ; */ */
    SELEC 1;
    DROP TABLE "הזמנות;";"""
    before, error, after = split_statements(sql)
    assert (before.index, before.line, before.sql) == (1, 2, "SELECT 'élève;'")
    assert (error.index, error.line, error.sql) == (2, 4, "SELEC 1") and error.parse_error
    assert (after.index, after.line, after.sql, after.kind) == (3, 5, 'DROP TABLE "הזמנות;"', "DropStmt")


@pytest.mark.parametrize("sql", ["", " ; ; ", "-- DROP TABLE orders;\n", "/* /* nested ; */ DELETE */ ;"])
def test_truly_empty_input_has_no_statement(sql):
    assert split_statements(sql) == split_statements(sql, raw=True) == []


def test_source_boundaries_do_not_change_unquoted_identifiers():
    sql = "SELECT '🚞;';\r\n-- first\rDROP TABLE orders\u00a0;\nSELECT 2"
    first, drop, last = split_statements(sql, raw=True)
    assert first.sql == "SELECT '🚞;'"
    assert (drop.line, drop.sql) == (3, "DROP TABLE orders\u00a0")
    assert last.sql == "SELECT 2" and last.line == 4


def test_sql_standard_function_body_keeps_nested_semicolons():
    body = "CREATE FUNCTION f() RETURNS int LANGUAGE SQL BEGIN ATOMIC DELETE FROM orders; SELECT 1; END"
    fn, after = split_statements(f"{body};\nTRUNCATE orders;", raw=True)
    assert (fn.kind, fn.sql) == ("CreateFunctionStmt", body)
    assert (after.kind, after.line) == ("TruncateStmt", 2)


def test_raw_sql_includes_both_preamble_and_down_section():
    sql = "SELEC 0;\n-- +goose Up\nSELECT 1;\n-- +goose Down\nDELETE FROM t;"
    assert [st.kind for st in split_statements(sql)] == ["Unknown", "SelectStmt"]
    assert [st.kind for st in split_statements(sql, raw=True)] == ["Unknown", "SelectStmt", "DeleteStmt"]


def test_runner_directives_inside_bodies_are_not_interpreted():
    body = r"""DO $block$
-- +goose Up
-- lockcast: no-transaction
\echo hello
-- +goose Down
$block$"""
    sql = f"{body};\nDELETE FROM t;"
    do, delete = split_statements(sql)
    assert do.sql == body and delete.kind == "DeleteStmt"
    assert declared_tx_mode(sql) is None


@pytest.mark.parametrize("meta", [r"\i other.sql", r"\gexec", r"\! rm", r"\echo hello \\ DELETE FROM t;"])
def test_unknown_psql_commands_cannot_disappear(meta):
    assert split_statements(meta)[0].parse_error


@pytest.mark.parametrize("key", ["az123", "2k6pQ"])
def test_pg_dump_guards_are_only_stripped_in_file_mode(key):
    sql = f"  \\restrict {key}\nSELECT 1;\n\\unrestrict {key}\n"
    assert [(s.line, s.sql) for s in split_statements(sql)] == [(2, "SELECT 1")]
    assert split_statements(sql, raw=True)[0].parse_error
