"""更新检查兜底：多镜像取最高版本 + jsdelivr 版本列表/标签回退"""
from gui import updater
from gui.updater import MirrorResult, VersionInfo


def _mirror(name, base):
    return MirrorResult(name, base, "", 1.0, True)


def _vi(version):
    return VersionInfo(version=version)


class TestExtractRepo:
    def test_jsdelivr(self):
        assert updater._extract_repo(
            "https://cdn.jsdelivr.net/gh/foo/bar@main") == "foo/bar"

    def test_ghfast_embedded_github(self):
        assert updater._extract_repo(
            "https://ghfast.top/https://raw.githubusercontent.com/foo/bar/main"
        ) == "foo/bar"

    def test_github(self):
        assert updater._extract_repo(
            "https://raw.githubusercontent.com/foo/bar/main") == "foo/bar"

    def test_unknown(self):
        assert updater._extract_repo("https://example.com/x") == ""


class TestFetchVersionFallback:
    def _mirrors(self):
        return [
            _mirror("jsdelivr", "https://cdn.jsdelivr.net/gh/foo/bar@main"),
            _mirror("ghfast", "https://ghfast.top/https://raw.githubusercontent.com/foo/bar/main"),
            _mirror("github", "https://raw.githubusercontent.com/foo/bar/main"),
        ]

    def test_picks_highest_version_across_mirrors(self, monkeypatch):
        versions = {"jsdelivr": "2.8.31", "ghfast": "2.8.32", "github": "2.8.31"}

        def fake_fetch(mirror, version_file, timeout=12.0):
            return (_vi(versions[mirror.name]), mirror)

        monkeypatch.setattr(updater, "_fetch_mirror_version", fake_fetch)
        monkeypatch.setattr(updater, "read_current_version", lambda: "2.8.31")
        called = []
        monkeypatch.setattr(updater, "_jsdelivr_latest_version",
                            lambda repo, timeout=12.0: called.append(repo) or "")
        info, mirror = updater.fetch_version_info(self._mirrors(), "version.json")
        assert info.version == "2.8.32"
        assert mirror.name == "ghfast"
        assert called == []  # 已有更新版本，不需要兜底

    def test_stale_mirrors_use_jsdelivr_latest_tag(self, monkeypatch):
        def fake_fetch(mirror, version_file, timeout=12.0):
            return (_vi("2.8.31"), mirror)

        tagged = (_vi("2.8.32"),
                  _mirror("jsdelivr-tag",
                          "https://cdn.jsdelivr.net/gh/foo/bar@2.8.32"))
        monkeypatch.setattr(updater, "_fetch_mirror_version", fake_fetch)
        monkeypatch.setattr(updater, "read_current_version", lambda: "2.8.31")
        monkeypatch.setattr(updater, "_jsdelivr_latest_version",
                            lambda repo, timeout=12.0: "2.8.32")
        seen = {}

        def fake_tagged(repo, version, version_file, timeout=15.0):
            seen["args"] = (repo, version)
            return tagged

        monkeypatch.setattr(updater, "_fetch_jsdelivr_tagged", fake_tagged)
        info, mirror = updater.fetch_version_info(self._mirrors(), "version.json")
        assert info.version == "2.8.32"
        assert mirror.name == "jsdelivr-tag"
        assert seen["args"] == ("foo/bar", "2.8.32")

    def test_all_mirrors_failed_still_uses_fallback(self, monkeypatch):
        monkeypatch.setattr(updater, "_fetch_mirror_version",
                            lambda *a, **k: None)
        monkeypatch.setattr(updater, "read_current_version", lambda: "2.8.31")
        monkeypatch.setattr(updater, "_jsdelivr_latest_version",
                            lambda repo, timeout=12.0: "2.8.32")
        tagged = (_vi("2.8.32"),
                  _mirror("jsdelivr-tag",
                          "https://cdn.jsdelivr.net/gh/foo/bar@2.8.32"))
        monkeypatch.setattr(updater, "_fetch_jsdelivr_tagged",
                            lambda *a, **k: tagged)
        info, mirror = updater.fetch_version_info(self._mirrors(), "version.json")
        assert info.version == "2.8.32"
        assert mirror.name == "jsdelivr-tag"

    def test_no_update_when_only_current_version(self, monkeypatch):
        monkeypatch.setattr(
            updater, "_fetch_mirror_version",
            lambda mirror, version_file, timeout=12.0: (_vi("2.8.31"), mirror))
        monkeypatch.setattr(updater, "read_current_version", lambda: "2.8.31")
        monkeypatch.setattr(updater, "_jsdelivr_latest_version",
                            lambda repo, timeout=12.0: "2.8.31")
        called = []
        monkeypatch.setattr(updater, "_fetch_jsdelivr_tagged",
                            lambda *a, **k: called.append(1))
        info, _ = updater.fetch_version_info(self._mirrors(), "version.json")
        assert info.version == "2.8.31"
        assert called == []
