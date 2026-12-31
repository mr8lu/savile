import plistlib

from git import Repo

from savile.core import daemon


def test_build_and_install_plist(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    plist_file = tmp_path / "LaunchAgents" / "dev.savile.sync.plist"
    state_dir = tmp_path / ".savile"

    monkeypatch.setattr(daemon, "get_plist_path", lambda: plist_file)
    monkeypatch.setattr(daemon, "SAVILE_STATE_DIR", state_dir)
    monkeypatch.setattr(daemon, "DAEMON_STATUS_FILE", state_dir / "daemon-status.json")
    monkeypatch.setattr(daemon, "DAEMON_LOG_FILE", state_dir / "daemon.log")

    written = daemon.install_launch_agent(vault, interval_seconds=600, load=False)
    assert written == plist_file
    assert plist_file.is_file()

    with open(plist_file, "rb") as f:
        data = plistlib.load(f)
    assert data["Label"] == daemon.DAEMON_LABEL
    assert data["StartInterval"] == 600
    assert data["RunAtLoad"] is True
    assert "run-once" in data["ProgramArguments"]

    assert daemon.uninstall_launch_agent(unload=False) is True
    assert not plist_file.exists()


def test_run_daemon_cycle_commits_local_changes(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    repo = Repo.init(str(vault))
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "Test Bot")
        cw.set_value("user", "email", "bot@example.com")

    live_skills = tmp_path / "live_skills"
    (live_skills / "architect").mkdir(parents=True)
    (live_skills / "architect" / "SKILL.md").write_text(
        "---\nname: architect\n---\n# Architect\n", encoding="utf-8"
    )

    (vault / "harness.yaml").write_text(
        f"harnesses:\n  opencode:\n    skills: {live_skills}\n", encoding="utf-8"
    )
    repo.git.add(all=True)
    repo.index.commit("initial")

    state_dir = tmp_path / ".savile"
    monkeypatch.setattr(daemon, "SAVILE_STATE_DIR", state_dir)
    monkeypatch.setattr(daemon, "DAEMON_STATUS_FILE", state_dir / "daemon-status.json")

    res = daemon.run_daemon_cycle(vault, auto_capture=True, auto_push=True)
    assert res["status"] == "ok"
    assert res["git"]["committed"] is True
    assert (vault / "skills" / "architect" / "SKILL.md").is_file()
    assert (state_dir / "daemon-status.json").is_file()
