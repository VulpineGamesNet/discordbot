"""Tests for the modpack release watch."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from config import BotConfig, CurseForgeConfig, ModpackWatchConfig, load_config
from modpack_watch import ModpackWatch, changelog_text, released_at
from tests.test_bot import make_server_config


def release(file_id, name=None, release_type=1, server_pack=True):
    return {
        "id": file_id,
        "displayName": name or f"Pack-{file_id}",
        "releaseType": release_type,
        "dateCreated": "2026-11-14T23:33:10.967Z",
        "hasServerPack": server_pack,
    }


class FakeCurseForge:
    def __init__(self, files, changelog="<p>Fixed things</p>"):
        self.files = files
        self.changelog_body = changelog
        self.error = None

    async def releases(self, project_id):
        if self.error:
            raise self.error
        return sorted(
            (f for f in self.files if f["releaseType"] == 1), key=lambda f: f["id"], reverse=True
        )

    async def changelog(self, project_id, file_id):
        return self.changelog_body


def make_cog(tmp_path, files, alert_user_id=42, servers=None):
    if servers is None:
        server = make_server_config("Vulpine ATM10", channel_id=1)
        server.curseforge = CurseForgeConfig(project_id=925200, slug="all-the-mods-10")
        servers = [server]
    bot = MagicMock()
    bot.config = BotConfig(
        token="t",
        servers=servers,
        alert_user_id=alert_user_id,
        modpack_watch=ModpackWatchConfig(state_file=str(tmp_path / "state" / "watch.json")),
    )
    user = MagicMock()
    user.send = AsyncMock()
    bot.get_user.return_value = user
    cog = ModpackWatch(bot)
    cog.cf = FakeCurseForge(files)
    return cog, user


def state(tmp_path):
    return json.loads((tmp_path / "state" / "watch.json").read_text())


class TestCheck:
    async def test_first_check_sets_baseline_and_says_so(self, tmp_path):
        cog, user = make_cog(tmp_path, [release(100, "ATM10-8.5"), release(200, "ATM10-8.6")])
        await cog.check_all()
        user.send.assert_awaited_once()
        assert "Now watching" in user.send.call_args.kwargs["content"]
        assert "ATM10-8.6" in user.send.call_args.kwargs["content"]
        assert state(tmp_path) == {"925200": {"file_id": 200, "name": "ATM10-8.6"}}

    async def test_no_new_release_sends_nothing(self, tmp_path):
        cog, user = make_cog(tmp_path, [release(200)])
        await cog.check_all()
        user.send.reset_mock()
        await cog.check_all()
        user.send.assert_not_awaited()

    async def test_new_release_is_dmed_with_embed(self, tmp_path):
        files = [release(200, "ATM10-8.6")]
        cog, user = make_cog(tmp_path, files)
        await cog.check_all()
        user.send.reset_mock()
        files.append(release(300, "ATM10-8.7", server_pack=False))
        await cog.check_all()
        embed = user.send.call_args.kwargs["embed"]
        assert embed.title == "New modpack release: ATM10-8.7"
        assert embed.url == "https://www.curseforge.com/minecraft/modpacks/all-the-mods-10/files/300"
        assert "Fixed things" in embed.description
        fields = {f.name: f.value for f in embed.fields}
        assert fields["Server"] == "Vulpine ATM10"
        assert fields["Server pack"] == "**none yet**"
        assert state(tmp_path)["925200"]["file_id"] == 300

    async def test_several_new_releases_are_one_dm_naming_the_others(self, tmp_path):
        files = [release(200)]
        cog, user = make_cog(tmp_path, files)
        await cog.check_all()
        user.send.reset_mock()
        files += [release(300, "A"), release(400, "B")]
        await cog.check_all()
        user.send.assert_awaited_once()
        embed = user.send.call_args.kwargs["embed"]
        assert embed.title.endswith("B")
        assert {f.name: f.value for f in embed.fields}["Also released since the last check"] == "A"

    async def test_beta_is_ignored(self, tmp_path):
        files = [release(200)]
        cog, user = make_cog(tmp_path, files)
        await cog.check_all()
        user.send.reset_mock()
        files.append(release(300, release_type=2))
        await cog.check_all()
        user.send.assert_not_awaited()

    async def test_failed_dm_keeps_state_so_it_is_retried(self, tmp_path):
        files = [release(200)]
        cog, user = make_cog(tmp_path, files)
        await cog.check_all()
        files.append(release(300))
        user.send.side_effect = RuntimeError("Cannot send messages to this user")
        await cog.check_all()
        assert state(tmp_path)["925200"]["file_id"] == 200
        user.send.side_effect = None
        user.send.reset_mock()
        await cog.check_all()
        user.send.assert_awaited_once()
        assert state(tmp_path)["925200"]["file_id"] == 300

    async def test_without_alert_user_state_still_moves(self, tmp_path):
        files = [release(200)]
        cog, user = make_cog(tmp_path, files, alert_user_id=None)
        await cog.check_all()
        files.append(release(300))
        await cog.check_all()
        user.send.assert_not_awaited()
        assert state(tmp_path)["925200"]["file_id"] == 300

    async def test_state_survives_a_restart(self, tmp_path):
        files = [release(200)]
        cog, user = make_cog(tmp_path, files)
        await cog.check_all()
        cog2, user2 = make_cog(tmp_path, files)
        cog2.state = cog2.load_state()
        await cog2.check_all()
        user2.send.assert_not_awaited()

    async def test_corrupt_state_falls_back_to_baseline(self, tmp_path):
        cog, user = make_cog(tmp_path, [release(200)])
        (tmp_path / "state").mkdir()
        (tmp_path / "state" / "watch.json").write_text("{not json")
        assert cog.load_state() == {}

    async def test_repeated_failures_alert_once_then_all_clear(self, tmp_path):
        cog, user = make_cog(tmp_path, [release(200)])
        cog.cf.error = RuntimeError("HTTP 403")
        for _ in range(ModpackWatch.FAILURES_BEFORE_ALERT + 2):
            await cog.check_all()
        user.send.assert_awaited_once()
        assert "failed 4 times" in user.send.call_args.kwargs["content"]
        cog.cf.error = None
        user.send.reset_mock()
        await cog.check_all()
        texts = [c.kwargs["content"] for c in user.send.call_args_list]
        assert any("working again" in t for t in texts)

    async def test_servers_sharing_a_pack_are_one_entry(self, tmp_path):
        a = make_server_config("A", channel_id=1)
        b = make_server_config("B", channel_id=2)
        a.curseforge = CurseForgeConfig(project_id=1)
        b.curseforge = CurseForgeConfig(project_id=1, slug="pack")
        cog, user = make_cog(tmp_path, [release(5)], servers=[a, b])
        assert list(cog.packs) == [1]
        assert cog.packs[1].label == "A, B"
        assert cog.packs[1].slug == "pack"


class TestChangelog:
    def test_list_links_and_entities(self):
        body = (
            '<p><a href="https://x.test/c" rel="nofollow">Detailed changelog</a></p>'
            "<p><strong>Others:</strong></p><ul><li>fix &amp; tweak</li><li>two</li></ul>"
        )
        text = changelog_text(body)
        assert "[Detailed changelog](https://x.test/c)" in text
        assert "• fix & tweak" in text
        assert "• two" in text
        assert "<" not in text

    def test_truncated(self):
        body = "".join(f"<li>line {i}</li>" for i in range(500))
        text = changelog_text(body, limit=200)
        assert len(text) <= 200
        assert text.endswith("…")

    def test_released_at(self):
        assert released_at({"dateCreated": "2026-11-14T23:33:10.967Z"}) == (
            "<t:1794699190:f> (<t:1794699190:R>)"
        )
        assert released_at({"dateCreated": "garbage"}) == "garbage"


BASE = """
[discord]
token = "t"
[[servers]]
name = "A"
channel_id = 1
rcon_password = "p"
database_url = "mysql://u:p@h/a"
"""


class TestConfig:
    def write(self, tmp_path, text):
        path = tmp_path / "config.toml"
        path.write_text(text)
        return str(path)

    def test_absent_means_disabled(self, tmp_path):
        cfg = load_config(self.write(tmp_path, BASE), env_file=None)
        assert cfg.servers[0].curseforge is None
        assert cfg.modpack_watch is None

    def test_project_enables_with_defaults(self, tmp_path):
        cfg = load_config(
            self.write(tmp_path, BASE + 'curseforge_project_id = 925200\ncurseforge_slug = "x"\n'),
            env_file=None,
        )
        assert cfg.servers[0].curseforge == CurseForgeConfig(project_id=925200, slug="x")
        assert cfg.modpack_watch == ModpackWatchConfig()

    def test_table_overrides(self, tmp_path):
        text = "[modpack_watch]\ninterval = 3600\n" + BASE + "curseforge_project_id = 1\n"
        cfg = load_config(self.write(tmp_path, text), env_file=None)
        assert cfg.modpack_watch.interval == 3600

    def test_bad_values_raise(self, tmp_path):
        for extra, msg in (
            ('curseforge_project_id = "abc"\n', "must be a number"),
            ('curseforge_slug = "x"\n', "needs curseforge_project_id"),
        ):
            with pytest.raises(ValueError, match=msg):
                load_config(self.write(tmp_path, BASE + extra), env_file=None)
        text = "[modpack_watch]\ninterval = 5\n" + BASE + "curseforge_project_id = 1\n"
        with pytest.raises(ValueError, match="at least 600"):
            load_config(self.write(tmp_path, text), env_file=None)
