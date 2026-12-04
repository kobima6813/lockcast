
"""A SQL_ASCII database returns catalog strings as bytes; profile must still redact and save."""
from lockcast.profile import _as_text, _decode_tree, _is_sensitive, _redact


def test_decode_tree_and_sensitive_accept_bytes_names():
    assert _as_text(b"email") == "email"
    assert _as_text("email") == "email"
    tree = _decode_tree({"public.users": {"name": b"users", "columns": [{"name": b"email", "x": 1}]}})
    assert tree["public.users"]["name"] == "users"
    assert tree["public.users"]["columns"][0]["name"] == "email"
    col = {"name": b"email", "category": "S", "typname": b"text", "typtype": "b",
           "stats": {"n_distinct": 100, "avg_width": 12, "mcv": [b"a@b.c"], "hist": None}}
    assert _is_sensitive(col, 1000) is True   # name matches the PII pattern
    col = _decode_tree(col)
    _redact(col, 1000, "auto")
    assert col["stats"]["redacted"] is True
    # the whole profile (settings, enums, benchmarks) is decoded before JSON save
    raw = {"enums": {b"color": [b"red"]}, "settings": {b"server_encoding": b"SQL_ASCII"}}
    out = _decode_tree(raw)
    import json
    json.dumps(out)
    assert out["enums"]["color"] == ["red"]


def test_table_key_is_not_the_repr_of_bytes():
    from lockcast.profile import _as_text
    assert f"{b'public'}.{b'orders'}" == "b'public'.b'orders'"
    assert f"{_as_text(b'public')}.{_as_text(b'orders')}" == "public.orders"
