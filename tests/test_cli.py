from trailmice.cli import main


def test_demo_and_list(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRAILMICE_VAR_DIR", str(tmp_path))
    monkeypatch.delenv("TRAILMICE_DB_PATH", raising=False)
    assert main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "PENDING_REVIEW" in out and "submit_draft" in out
    assert main(["list"]) == 0
    assert "PROPOSAL" in capsys.readouterr().out


def test_ingest_then_run_once_queue_empty_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRAILMICE_VAR_DIR", str(tmp_path))
    monkeypatch.delenv("TRAILMICE_DB_PATH", raising=False)
    assert main(["ingest", "--sample", "bakery"]) == 0
    assert "Queued" in capsys.readouterr().out
    assert main(["ingest", "--sample", "bakery"]) == 0  # no external_ref: a second, separate inquiry
    assert len([ln for ln in _list(capsys) if "RECEIVED" in ln]) == 2


def _list(capsys):
    main(["list"])
    return capsys.readouterr().out.splitlines()
