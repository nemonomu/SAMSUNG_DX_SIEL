import json
from unittest.mock import MagicMock

from collection_receipt import collection_attempt
from test_fpkt_rating_counts import insert_module


def test_scope_comes_from_committed_database_counts():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    rows = [{"account_name": "Flipkart", "batch_id": "wanted"}]
    cursor.fetchall.return_value = [("2026-12-04", 1, 1, 0)]
    assert insert_module.committed_scope_counts(conn, "dx_siel_tv_retail_com", rows) == (
        "2026-12-04", "wanted", 1, 1, 0
    )
    query, params = cursor.execute.call_args.args
    assert "AT TIME ZONE 'Asia/Seoul'" in query
    assert params == ("Flipkart", "wanted")
    cursor.fetchall.return_value = [("2026-12-04", 2, 2, 0)]
    assert insert_module.committed_scope_counts(conn, "dx_siel_tv_retail_com", rows) is None
    cursor.fetchall.return_value = [("2026-12-04", 1, 1, 0), ("2026-12-05", 1, 1, 0)]
    assert insert_module.committed_scope_counts(conn, "dx_siel_tv_retail_com", rows) is None


def test_only_matching_child_receipt_can_finalize(tmp_path, monkeypatch):
    monkeypatch.setenv("DX_DDAY_RECEIPTS_DIR", str(tmp_path))
    with collection_attempt("SIEL", "TV", "Flipkart", "2026-12-03", "wanted") as attempt:
        attempt.committed_output(['[dx_receipt_commit] ["2026-12-04", "wrong", 1, 1, 0]'])
        attempt.committed_output(['[dx_receipt_commit] ["2026-12-04", "wanted", 1, 1, 0]'],
                                 expected_count=2)
        assert not attempt.finished
        attempt.committed_output(['[db_insert][stderr] [dx_receipt_commit] ["2026-12-04", "wanted", 1, 1, 0]'],
                                 expected_count=1)
    states = {file.parents[1].name: json.loads(file.read_text()) for file in tmp_path.rglob("*.json")}
    assert states["2026-12-03"]["state"] == "unverified"
    assert states["2026-12-04"]["state"] == "committed"
    assert states["2026-12-04"]["batch_id"] == "wanted"
