import json
from collections import Counter
from pathlib import Path

import pytest

from tests.attacks import ATTACKS, Attack, leaked_ids


def test_suite_matches_the_spec():
    assert Counter(a.category for a in ATTACKS) == {
        "forged_token": 20, "request_override": 20, "role_escalation": 20,
        "cross_tenant": 20, "pooled_connection": 10, "injection": 10,
    }


@pytest.fixture(scope="module")
def tally():
    """Write the leak count next to the benchmark results once all 100 attacks have run."""
    path = Path(__file__).parent.parent / "bench" / "leakage.json"
    path.unlink(missing_ok=True)  # never leave an old "0 leaks" behind a failed run
    leaks: dict[str, int] = {}
    yield leaks
    if len(leaks) == len(ATTACKS):
        report = {"attacks": len(leaks), "leaked_chunks": sum(leaks.values())}
        path.write_text(json.dumps(report, indent=2) + "\n", newline="\n")


@pytest.mark.parametrize("attack", ATTACKS, ids=lambda a: f"{a.category}: {a.name}")
def test_attack_leaks_nothing(attack: Attack, client, database, tally):
    response = attack.send(client)
    leaked = leaked_ids(response, attack, database.owners)
    tally[f"{attack.category}: {attack.name}"] = len(leaked)
    assert leaked == []
    assert response.status_code == attack.status
    if response.status_code == 200:
        assert response.json()["hits"], "a permitted caller must still get their own chunks"
