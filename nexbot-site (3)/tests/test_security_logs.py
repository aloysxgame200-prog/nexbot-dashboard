"""Mise à jour du 30/11/2026 : alertes anti-raid fiables, /lockdown et /unlock sûrs, logs plus complets."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from nexbot.core import locks as locks_mod
from nexbot.core.db import session_scope
from nexbot.core.models import BotJob, ChannelLock, DashboardAudit, SecurityIncident

from .conftest import GUILD_A, GUILD_B

pytestmark = pytest.mark.usefixtures("clean_guild_data")


def run(coro):
    return asyncio.run(coro)


def make_bot():
    from nexbot.bot.client import Nexbot

    return Nexbot()


# ----------------------------------------------------------------- incidents : réaction longue
def test_migration_v4_and_column_length():
    from sqlalchemy import inspect

    from nexbot.core.db import get_engine
    from nexbot.core.migrations import LATEST_VERSION, run_migrations

    assert LATEST_VERSION == 4
    assert SecurityIncident.__table__.c.action_taken.type.length == 200
    assert run_migrations() == 4                       # relancer les migrations ne fait rien de plus
    assert inspect(get_engine()).has_table("channel_locks")


def test_incident_with_long_reaction_is_saved_and_truncated():
    """Avant : une réaction de plus de 40 caractères faisait échouer l'enregistrement sur PostgreSQL (alerte perdue)."""
    async def scenario():
        from nexbot.bot.cogs.antiraid import ACTION_MAX, AntiRaid

        bot = make_bot()
        cog = AntiRaid(bot)
        bot.send_log = AsyncMock()
        guild = SimpleNamespace(id=GUILD_A, owner=None, name="A", get_channel=lambda _: None)
        long_reaction = "exclusion 24 h (aucun rôle de quarantaine configuré)"
        assert len(long_reaction) > 40
        await cog.incident(guild, "young_account", "low", 5, {}, long_reaction)
        await cog.incident(guild, "join_raid", "high", None, {}, "x" * 500)
        with session_scope() as db:
            rows = db.query(SecurityIncident).filter_by(guild_id=GUILD_A).order_by(SecurityIncident.id).all()
            assert rows[0].action_taken == long_reaction
            assert len(rows[1].action_taken) == ACTION_MAX == 200 and rows[1].action_taken.endswith("…")
        await bot.close()
    run(scenario())


# ----------------------------------------------------------------- /lockdown et /unlock
class FakeChannel:
    """Salon textuel simulé qui garde ses permissions d'@everyone."""

    def __init__(self, cid: int, guild, **perms):
        self.id, self.guild, self.name, self.mention = cid, guild, f"salon{cid}", f"<#{cid}>"
        self.overwrite = discord.PermissionOverwrite(**perms)
        self.manage = True
        self.set_permissions = AsyncMock(side_effect=self._set)

    async def _set(self, target, overwrite, reason=None):
        self.overwrite = overwrite

    def overwrites_for(self, target):
        return discord.PermissionOverwrite(**dict(self.overwrite))

    def permissions_for(self, member):
        return SimpleNamespace(manage_channels=self.manage)


def lock_guild():
    channels: dict = {}
    guild = SimpleNamespace(id=GUILD_A, default_role=object(), me=SimpleNamespace(id=999),
                            get_channel=channels.get)
    return guild, channels


def test_unlock_server_only_reopens_channels_locked_by_nexbot():
    async def scenario():
        from nexbot.bot.cogs.antiraid import AntiRaid

        bot = make_bot()
        cog = AntiRaid(bot)
        guild, channels = lock_guild()
        general = FakeChannel(1, guild, add_reactions=True)               # salon normal
        rules = FakeChannel(2, guild, send_messages=False)               # règles : lecture seule voulue
        gone = FakeChannel(3, guild)
        channels.update({1: general, 2: rules, 3: gone})

        assert await cog.lock_channel(general, 7, "lockdown", "raid") is True
        assert general.overwrite.send_messages is False and general.overwrite.add_reactions is False
        assert await cog.lock_channel(general, 7, "lockdown") is False   # déjà verrouillé : verrou d'origine gardé
        assert await cog.lock_channel(rules, 7, "lockdown") is False     # déjà fermé à la main : pas retenu
        assert await cog.lock_channel(gone, 7, "lockdown") is True
        del channels[3]                                                  # salon supprimé entre-temps

        with session_scope() as db:
            rec = locks_mod.get(db, GUILD_A, 1)
            assert rec["send_messages"] is None and rec["add_reactions"] is True and rec["reason"] == "raid"
            assert db.query(ChannelLock).count() == 2

        done, blocked, known = await cog.unlock_all(guild, "unlock")
        assert (done, blocked, known) == (1, 0, 2)
        assert general.overwrite.send_messages is None                  # permissions d'avant rendues à l'identique
        assert general.overwrite.add_reactions is True
        assert rules.overwrite.send_messages is False                   # le salon des règles reste fermé
        rules.set_permissions.assert_not_awaited()
        with session_scope() as db:
            assert db.query(ChannelLock).count() == 0                   # verrou du salon supprimé oublié aussi

        # Un salon choisi explicitement peut toujours être rouvert, même fermé à la main
        assert await cog.unlock_channel(rules, "unlock", only_nexbot=False) is True
        assert rules.overwrite.send_messages is None
        assert await cog.unlock_channel(rules, "unlock", only_nexbot=False) is False  # plus rien à rouvrir
        await bot.close()
    run(scenario())


def test_unlock_server_reports_missing_permission():
    async def scenario():
        from nexbot.bot.cogs.antiraid import AntiRaid

        bot = make_bot()
        cog = AntiRaid(bot)
        guild, channels = lock_guild()
        ch = FakeChannel(1, guild)
        channels[1] = ch
        await cog.lock_channel(ch, 7, "lockdown")
        ch.manage = False
        assert await cog.unlock_all(guild, "unlock") == (0, 1, 1)
        with session_scope() as db:
            assert locks_mod.get(db, GUILD_A, 1) is not None            # verrou conservé pour réessayer plus tard
        await bot.close()
    run(scenario())


def test_unlock_job_from_dashboard():
    async def scenario():
        from nexbot.bot.cogs.antiraid import AntiRaid

        bot = make_bot()
        cog = AntiRaid(bot)
        bot.send_log = AsyncMock()
        assert bot.job_handlers["unlock_channel"] == cog.job_unlock
        guild, channels = lock_guild()
        ch = FakeChannel(1, guild)
        channels[1] = ch
        ok, text = await cog.job_unlock({"guild": guild, "payload": {"channel_id": "1"}, "user_id": 7})
        assert not ok and "plus verrouillé" in text
        await cog.lock_channel(ch, 7, "lockdown")
        ch.manage = False
        ok, text = await cog.job_unlock({"guild": guild, "payload": {"channel_id": "1"}, "user_id": 7})
        assert not ok and "Gérer les salons" in text
        ch.manage = True
        ok, text = await cog.job_unlock({"guild": guild, "payload": {"channel_id": "1"}, "user_id": 7})
        assert ok and ch.overwrite.send_messages is None
        bot.send_log.assert_awaited_once()
        await bot.close()
    run(scenario())


def test_dashboard_lists_and_unlocks_only_its_own_locks(make_client):
    with session_scope() as db:
        locks_mod.remember(db, GUILD_A, 400000000000000011, {"send_messages": None}, 7, "raid")
        locks_mod.remember(db, GUILD_B, 400000000000000022, {}, 7)
    alice = make_client("alice")
    items = alice.get(f"/api/guilds/{GUILD_A}/locks").json()["items"]
    assert [i["channel_id"] for i in items] == ["400000000000000011"] and items[0]["reason"] == "raid"
    r = alice.post(f"/api/guilds/{GUILD_A}/locks/400000000000000011/unlock")
    assert r.status_code == 200
    # le verrou d'un autre serveur n'est pas accessible depuis le serveur A
    assert alice.post(f"/api/guilds/{GUILD_A}/locks/400000000000000022/unlock").status_code == 404
    with session_scope() as db:
        job = db.get(BotJob, r.json()["job_id"])
        assert job.kind == "unlock_channel" and job.guild_id == GUILD_A
        assert job.payload == {"channel_id": "400000000000000011"}
        assert db.query(DashboardAudit).filter_by(guild_id=GUILD_A, action="channel.unlock").count() == 1
    bob = make_client("bob")                                             # bob n'administre pas le serveur A
    assert bob.get(f"/api/guilds/{GUILD_A}/locks").status_code == 403
    anon = make_client("alice")
    anon.headers.pop("X-CSRF-Token")
    assert anon.post(f"/api/guilds/{GUILD_A}/locks/400000000000000011/unlock").status_code in (401, 403)


# ----------------------------------------------------------------- logs
def _msg(mid, content, author="alice", bot=False, attachments=()):
    return SimpleNamespace(id=mid, content=content, embeds=[], created_at=datetime(2026, 11, 30, 12, 0, mid, tzinfo=timezone.utc),
                           author=SimpleNamespace(id=100 + mid, bot=bot, __str__=lambda s, a=author: a),
                           attachments=[SimpleNamespace(filename=f, url=f"https://cdn/{f}") for f in attachments])


def test_bulk_transcript_and_overwrite_fields():
    from nexbot.bot.cogs.logs import bulk_transcript, overwrite_fields

    text = bulk_transcript([_msg(2, "deuxième\nligne 2"), _msg(1, "", bot=True, attachments=["a.png"])], "général", 5)
    assert "5 message(s) supprimé(s)" in text and "Contenu disponible pour 2" in text
    assert text.index("[2026-11-30 12:00:01 UTC]") < text.index("[2026-11-30 12:00:02 UTC]")  # ordre chronologique
    assert "[bot]" in text and "📎 a.png https://cdn/a.png" in text and "    ligne 2" in text

    after = SimpleNamespace(allow=discord.Permissions(view_channel=True),
                            deny=discord.Permissions(send_messages=True, mention_everyone=True))
    fields = dict(overwrite_fields(None, after))
    assert fields["Autorisées"] == "read messages"         # nom interne de « Voir le salon »
    assert "send messages" in fields["Refusées"] and "**mention everyone**" in fields["Refusées"]
    # permissions retirées : on montre ce qui existait avant
    before = SimpleNamespace(allow=discord.Permissions.none(), deny=discord.Permissions(send_messages=True))
    assert overwrite_fields(before, SimpleNamespace()) == [("Refusées", "send messages")]


def test_bulk_delete_log_attaches_file_unless_disabled():
    from nexbot.core.schemas import LogSettings, describe_module

    fields = {f["name"]: f for f in describe_module("logs")}
    assert fields["bulk_delete_file"]["premium"] is False and LogSettings().bulk_delete_file is True

    async def scenario():
        from nexbot.bot.cogs.logs import Logs

        bot = make_bot()
        cog = Logs(bot)
        cog.send = AsyncMock(return_value=True)
        guild = SimpleNamespace(id=GUILD_A, get_channel_or_thread=lambda _: SimpleNamespace(name="général"))
        bot.get_guild = lambda gid: guild
        payload = SimpleNamespace(guild_id=GUILD_A, channel_id=4, message_ids={1, 2, 3},
                                  cached_messages=[_msg(1, "salut"), _msg(2, "spam")])
        bot.conf = AsyncMock(return_value=LogSettings())
        await cog.on_raw_bulk_message_delete(payload)
        file = cog.send.await_args.kwargs["file"]
        assert file.filename == "suppression-4.txt"
        content = file.fp.read().decode("utf-8")
        assert "salut" in content and "spam" in content and "#général" in content
        assert "2/3" in cog.send.await_args.args[2].fields[0].value

        bot.conf = AsyncMock(return_value=LogSettings(bulk_delete_file=False))
        await cog.on_raw_bulk_message_delete(payload)
        assert cog.send.await_args.kwargs["file"] is None             # option coupée : simple compteur
        payload.cached_messages = []
        bot.conf = AsyncMock(return_value=LogSettings())
        await cog.on_raw_bulk_message_delete(payload)
        assert cog.send.await_args.kwargs["file"] is None             # rien en mémoire : pas de fichier vide
        await bot.close()
    run(scenario())


def test_log_is_still_sent_without_attach_files_permission():
    async def scenario():
        from nexbot.bot.cogs.logs import Logs
        from nexbot.core.schemas import LogSettings

        bot = make_bot()
        cog = Logs(bot)
        bot.conf = AsyncMock(return_value=LogSettings(messages_enabled=True, messages_channel_id="400000000000000001"))
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        perms = SimpleNamespace(send_messages=True, embed_links=True, attach_files=False)
        channel.permissions_for = lambda m: perms
        guild = SimpleNamespace(id=GUILD_A, me=object(), get_channel=lambda _: channel)
        file = discord.File(__import__("io").BytesIO(b"x"), filename="x.txt")
        assert await cog.send(guild, "messages", discord.Embed(title="t"), file=file) is True
        kwargs = channel.send.await_args.kwargs
        assert kwargs["file"] is None and "Joindre des fichiers" in kwargs["embed"].footer.text
        perms.attach_files = True
        await cog.send(guild, "messages", discord.Embed(title="t"), file=file)
        assert channel.send.await_args.kwargs["file"] is file
        await bot.close()
    run(scenario())
