"""Break one control at a time. A leak check that stays green on broken code proves nothing."""

import jwt
import pytest

from rbac_rag import auth, retrieval
from tests.attacks import ATTACKS, leaked_ids
from tests.conftest import make_client

FILTERS = {
    "tenant": ("tenant_id = %(tenant_id)s AND ", ""),
    "role": (" AND min_role <= %(role_level)s", ""),
}


def count_leaks(database_url, owners):
    with make_client(database_url) as client:
        return sum(len(leaked_ids(attack.send(client), attack, owners)) for attack in ATTACKS)


def remove_filter(monkeypatch, name):
    old, new = FILTERS[name]
    assert old in retrieval.SEARCH_SQL
    monkeypatch.setattr(retrieval, "SEARCH_SQL", retrieval.SEARCH_SQL.replace(old, new))


@pytest.mark.parametrize("name", FILTERS)
def test_missing_filter_is_detected_without_rls(monkeypatch, database, name):
    remove_filter(monkeypatch, name)
    assert count_leaks(database.admin, database.owners) > 0


@pytest.mark.parametrize("name", FILTERS)
def test_rls_alone_stops_every_leak(monkeypatch, database, name):
    remove_filter(monkeypatch, name)
    assert count_leaks(database.app, database.owners) == 0


def test_where_clause_alone_stops_every_leak(database):
    assert count_leaks(database.admin, database.owners) == 0


def test_missing_signature_check_is_detected(monkeypatch, database):
    real_decode = jwt.decode

    def unsigned(token, key, *, options, **_):
        return real_decode(token, options={**options, "verify_signature": False})

    monkeypatch.setattr(auth.jwt, "decode", unsigned)
    assert count_leaks(database.app, database.owners) > 0
