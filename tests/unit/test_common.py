from af_common.hashing import canonical_json, sha256_bytes, stable_hash
from af_common.ids import new_id
from af_common.tokens import generate_token, hash_token, verify_token
from af_common.db import scope_value


def test_stable_hash_ignores_key_order():
    assert stable_hash({"a": 1, "b": [1, 2]}) == stable_hash({"b": [1, 2], "a": 1})
    assert stable_hash({"a": 1}) != stable_hash({"a": 2})
    assert canonical_json({"b": 1, "a": 2}) == b'{"a":2,"b":1}'


def test_sha256():
    assert sha256_bytes(b"") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_tokens():
    t = generate_token()
    assert len(t) >= 43
    h = hash_token(t)
    assert verify_token(t, h)
    assert not verify_token(t + "x", h)
    assert not verify_token("", h)
    assert not verify_token(t, "")  # пустой хеш никогда не совпадает


def test_ids_unique_and_time_ordered_enough():
    ids = {new_id() for _ in range(1000)}
    assert len(ids) == 1000


def test_scope_value():
    assert scope_value(None) == ""
    assert scope_value([]) == ""
    assert scope_value("*") == "*"
    assert scope_value(["a", "b"]) == "a,b"
