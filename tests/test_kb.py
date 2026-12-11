from trailmice.adapters.kb import tokenize


def test_plurals_fold_to_singular():
    assert tokenize("IT audits and backups for companies") == ["audit", "backup", "company"]
    assert tokenize("access business status") == ["access", "business", "status"]


def test_it_audits_finds_security_review(rt):
    assert rt.kb.search_services("IT audits")[0]["code"] == "SECURITY_AUDIT"
