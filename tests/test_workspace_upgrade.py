from hmut import __version__
from hmut.workspace import init_workspace


def test_upgrade_refreshes_guide_and_keeps_user_files(tmp_path):
    init_workspace(tmp_path, mode="transactions")
    (tmp_path / "CLAUDE.md").write_text("eski talimat", encoding="utf-8")
    (tmp_path / "connector.yaml").write_text("benim ayarım", encoding="utf-8")
    (tmp_path / "queries/transactions.sql").write_text("benim sorgum", encoding="utf-8")
    (tmp_path / "queries/balances_check.sql").unlink()

    init_workspace(tmp_path, mode="transactions", upgrade=True, force=True)

    guide = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert __version__ in guide and "{{version}}" not in guide
    assert "## 2a. Çalışan entegrasyonu yükseltme" in guide
    assert guide == (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert (tmp_path / "connector.yaml").read_text(encoding="utf-8") == "benim ayarım"
    assert (tmp_path / "queries/transactions.sql").read_text(encoding="utf-8") == "benim sorgum"
    assert (tmp_path / "queries/balances_check.sql").exists()
