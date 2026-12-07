"""Mise à jour du 07/12/2026 : bannissements temporaires fiables, /clear sans rafale de logs, invitations du serveur."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from nexbot.core.db import session_scope
from nexbot.core.models import Sanction, utcnow

from .conftest import GUILD_A

pytestmark = pytest.mark.usefixtures("clean_guild_data")


def run(coro):
    return asyncio.run(coro)


def make_bot():
    from nexbot.bot.client import Nexbot

    return Nexbot()


def ban_setup(bot):
    from nexbot.bot.cogs.moderation import Moderation

    cog = Moderation(bot)
    bot.send_log = AsyncMock()
    avatar = SimpleNamespace(url="https://cdn/a.png")
    me = SimpleNamespace(id=999, top_role=10, mention="<@999>", name="Nexbot", display_avatar=avatar,
                         guild_permissions=SimpleNamespace(administrator=False, ban_members=True))
    target = SimpleNamespace(id=561, top_role=1, mention="<@561>", name="rex", display_name="Rex", bot=False,
                             display_avatar=avatar, created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                             send=AsyncMock())
    guild = SimpleNamespace(id=GUILD_A, owner_id=1, me=me, name="Serveur A", icon=None, member_count=3,
                            get_member=lambda uid: None, ban=AsyncMock(), unban=AsyncMock())
    mod = SimpleNamespace(id=777, mention="<@777>", name="mod", display_avatar=avatar)
    return cog, guild, target, mod


def active(case_id):
    with session_scope() as db:
        return db.get(Sanction, case_id).active


# ----------------------------------------------------------------- bannissements temporaires
def test_permanent_ban_replaces_a_running_tempban_and_is_never_lifted():
    """Avant : un /ban définitif donné pendant un ban temporaire était levé à la fin de l'ancien ban temporaire."""
    async def scenario():
        bot = make_bot()
        cog, guild, target, mod = ban_setup(bot)
        temp_id, _ = await cog.sanction(guild, target, mod, "tempban", "1er écart", timedelta(days=7))
        assert await cog.active_case_ids(GUILD_A, target.id, "tempban") == [temp_id]
        ban_id, _ = await cog.sanction(guild, target, mod, "ban", "récidive")
        assert active(temp_id) is False and active(ban_id) is True
        assert await cog.active_case_ids(GUILD_A, target.id, "tempban") == []

        # même si la date de l'ancien ban temporaire est dépassée, plus aucun débannissement automatique
        with session_scope() as db:
            db.get(Sanction, temp_id).expires_at = utcnow() - timedelta(minutes=1)
        bot.get_guild = lambda gid: guild
        await cog.expire_sanctions()
        guild.unban.assert_not_awaited()
        await bot.close()
    run(scenario())


def test_new_tempban_replaces_the_previous_one():
    async def scenario():
        bot = make_bot()
        cog, guild, target, mod = ban_setup(bot)
        first, _ = await cog.sanction(guild, target, mod, "tempban", "a", timedelta(days=1))
        second, _ = await cog.sanction(guild, target, mod, "tempban", "b", timedelta(days=30))
        assert active(first) is False and active(second) is True       # c'est la nouvelle durée qui compte
        await bot.close()
    run(scenario())


def test_failed_ban_keeps_the_running_tempban():
    async def scenario():
        from nexbot.bot.cogs.moderation import ModerationError

        bot = make_bot()
        cog, guild, target, mod = ban_setup(bot)
        temp_id, _ = await cog.sanction(guild, target, mod, "tempban", "a", timedelta(days=1))
        guild.ban = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "non"))
        with pytest.raises(ModerationError):
            await cog.sanction(guild, target, mod, "ban", "b")
        assert active(temp_id) is True                                  # rien n'a changé
        await bot.close()
    run(scenario())


def test_unban_from_discord_menu_closes_the_tempban():
    """Débannir depuis le menu de Discord termine le ban temporaire : un futur ban ne sera plus levé par erreur."""
    async def scenario():
        bot = make_bot()
        cog, guild, target, mod = ban_setup(bot)
        temp_id, _ = await cog.sanction(guild, target, mod, "tempban", "a", timedelta(days=3))
        await cog.on_member_unban(guild, target)
        assert active(temp_id) is False
        await bot.close()
    run(scenario())


def test_ban_command_mentions_the_replaced_tempban():
    async def scenario():
        from nexbot.bot import utils
        from nexbot.bot.cogs.moderation import Moderation

        bot = make_bot()
        cog, guild, target, mod = ban_setup(bot)
        temp_id, _ = await cog.sanction(guild, target, mod, "tempban", "a", timedelta(days=3))
        cog._guard = AsyncMock(return_value=True)
        cog._check_target = AsyncMock(return_value=True)
        cog._done = AsyncMock()
        inter = SimpleNamespace(guild=guild, guild_id=GUILD_A, user=mod,
                                response=SimpleNamespace(defer=AsyncMock()))
        original = utils.reply
        utils.reply = AsyncMock()
        try:
            await Moderation.ban.callback(cog, inter, target, "définitif")
        finally:
            utils.reply = original
        extra = cog._done.await_args.args[5]
        assert f"n°{temp_id}" in extra and "plus levé automatiquement" in extra
        await bot.close()
    run(scenario())


# ----------------------------------------------------------------- /clear
def fake_msg(author_id, age_days=0.0, pinned=False, content="salut", bot=False):
    return SimpleNamespace(author=SimpleNamespace(id=author_id, bot=bot), pinned=pinned, content=content,
                           created_at=discord.utils.utcnow() - timedelta(days=age_days))


def test_clear_skips_old_and_pinned_messages_and_counts_them():
    """Avant : les messages de plus de 14 jours étaient effacés un par un (lent) avec un log chacun, alors que
    la réponse disait qu'ils étaient ignorés."""
    from nexbot.bot.cogs.moderation import clear_filter, clear_summary

    check = clear_filter()
    msgs = [fake_msg(1), fake_msg(1, age_days=20), fake_msg(2, pinned=True), fake_msg(2, age_days=13.9)]
    assert [check(m) for m in msgs] == [True, False, False, True]
    assert check.skipped_old == 1 and check.skipped_pinned == 1
    text = clear_summary(2, check.skipped_old, check.skipped_pinned)
    assert "2 message(s) supprimé(s)" in text and "1 message(s) de plus de 14 jours" in text and "épinglé" in text
    assert clear_summary(5, 0, 0) == "5 message(s) supprimé(s)."

    only = clear_filter(member_id=1, contains="SAL")
    assert [only(m) for m in msgs] == [True, False, False, False]
    assert only.skipped_old == 1 and only.skipped_pinned == 0      # on ne compte que les messages visés
    bots = clear_filter(bots=True)
    assert bots(fake_msg(3, bot=True)) and not bots(fake_msg(3))


def test_clear_command_passes_the_filter_to_purge():
    async def scenario():
        from nexbot.bot import utils
        from nexbot.bot.cogs.moderation import Moderation

        bot = make_bot()
        cog = Moderation(bot)
        cog._guard = AsyncMock(return_value=True)
        bot.send_log = AsyncMock()
        msgs = [fake_msg(1), fake_msg(1, age_days=30), fake_msg(1, age_days=40)]

        async def purge(limit, check, reason):
            return [m for m in msgs if check(m)]
        channel = MagicMock(spec=discord.TextChannel)
        channel.mention = "<#1>"
        channel.purge = purge
        channel.permissions_for = lambda m: SimpleNamespace(manage_messages=True)
        replies = []
        original = utils.reply

        async def fake_reply(interaction, embed, ephemeral=True):
            replies.append(embed.description)
        utils.reply = fake_reply
        try:
            inter = SimpleNamespace(channel=channel, guild=SimpleNamespace(id=GUILD_A, me=SimpleNamespace(id=9)),
                                    user=SimpleNamespace(mention="<@7>"), response=SimpleNamespace(defer=AsyncMock()))
            await Moderation.clear.callback(cog, inter, 10)
        finally:
            utils.reply = original
        assert "1 message(s) supprimé(s)" in replies[-1] and "2 message(s) de plus de 14 jours" in replies[-1]
        await bot.close()
    run(scenario())


# ----------------------------------------------------------------- invitations vers ce serveur
def mod_conf(**kw):
    from nexbot.core.schemas import ModerationSettings

    return ModerationSettings(**kw)


def test_invite_detection_and_own_codes():
    from nexbot.bot.automod_logic import check_content, find_invites, invites_blocked

    assert find_invites("viens discord.gg/AbC12 ou https://discord.com/invite/xyz et dsc.gg/truc") == \
        ["AbC12", "xyz", None]                      # dsc.gg : redirection tierce, invérifiable
    own = frozenset({"AbC12"})
    assert not invites_blocked("rejoins discord.gg/AbC12", own)
    assert invites_blocked("discord.gg/AbC12 et discord.gg/autre", own)  # une seule invitation étrangère suffit
    assert invites_blocked("discord.gg/abc12", own)                        # les codes respectent la casse
    assert invites_blocked("dsc.gg/AbC12", own)
    c = mod_conf()
    assert check_content("discord.gg/AbC12", c, 0, own) is None
    assert check_content("discord.gg/AbC12", c, 0).rule == "invite"      # sans vérification : bloquée


def test_own_invite_option_is_free_and_on_by_default():
    from nexbot.core.schemas import describe_module

    assert mod_conf().allow_own_invites is True
    field = next(f for f in describe_module("moderation") if f["name"] == "allow_own_invites")
    assert field["premium"] is False and field["ui"] == "toggle"


def test_own_invite_codes_are_checked_with_discord_and_cached():
    async def scenario():
        from nexbot.bot.cogs.automod import AutoMod

        bot = make_bot()
        bot.is_ready = lambda: True
        invites = {"chezNous": GUILD_A, "ailleurs": 123456789012345678}

        async def fetch_invite(code, with_counts=True):
            if code not in invites:
                raise discord.NotFound(MagicMock(status=404), "Unknown Invite")
            return SimpleNamespace(guild=SimpleNamespace(id=invites[code]))
        bot.fetch_invite = AsyncMock(side_effect=fetch_invite)
        cog = AutoMod(bot)
        guild = SimpleNamespace(id=GUILD_A, vanity_url_code="MonServeur")
        conf = mod_conf()
        text = "discord.gg/chezNous discord.gg/ailleurs discord.gg/perime discord.gg/monserveur"
        assert await cog.own_invite_codes(guild, text, conf) == {"chezNous", "monserveur"}
        assert bot.fetch_invite.await_count == 3                 # l'URL personnalisée n'a pas besoin de Discord
        await cog.own_invite_codes(guild, text, conf)
        assert bot.fetch_invite.await_count == 3                 # réponses gardées en mémoire (même « inexistante »)

        assert await cog.own_invite_codes(guild, text, mod_conf(allow_own_invites=False)) == frozenset()
        assert await cog.own_invite_codes(guild, text, mod_conf(filter_invites=False)) == frozenset()
        many = " ".join(f"discord.gg/c{i}" for i in range(6))
        assert await cog.own_invite_codes(guild, many, conf) == frozenset()   # trop d'invitations : pas de vérif
        assert bot.fetch_invite.await_count == 3

        bot.fetch_invite = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "panne"))
        assert await cog.own_invite_codes(guild, "discord.gg/nouveau", conf) == frozenset()  # panne : bloquée
        assert "nouveau" not in cog._invite_cache                 # et on réessaiera la prochaine fois
        await bot.close()
    run(scenario())


def test_own_server_invite_is_not_punished_but_others_are():
    async def scenario():
        from nexbot.bot.cogs.automod import AutoMod

        bot = make_bot()
        bot.is_ready = lambda: True
        bot.fetch_invite = AsyncMock(return_value=SimpleNamespace(guild=SimpleNamespace(id=GUILD_A)))
        cog = AutoMod(bot)
        cog._exempt = lambda message, conf: False
        cog._punish = AsyncMock()
        guild = SimpleNamespace(id=GUILD_A, vanity_url_code=None)

        def msg(content):
            return SimpleNamespace(author=SimpleNamespace(id=555, bot=False), guild=guild, webhook_id=None,
                                   content=content, raw_mentions=[], raw_role_mentions=[], mention_everyone=False)
        await cog.on_message(msg("invitez vos amis : discord.gg/chezNous"))
        cog._punish.assert_not_awaited()
        bot.fetch_invite = AsyncMock(return_value=SimpleNamespace(guild=SimpleNamespace(id=42)))
        await cog.on_message(msg("venez ici discord.gg/autreServeur"))
        cog._punish.assert_awaited_once()
        assert cog._punish.await_args.args[3] == "invite"
        await bot.close()
    run(scenario())


def test_suggestions_accept_own_server_invites_too():
    async def scenario():
        from nexbot.bot.cogs.automod import AutoMod
        from nexbot.bot.cogs.community import Community

        bot = make_bot()
        automod = AutoMod(bot)
        automod.own_invite_codes = AsyncMock(return_value=frozenset({"chezNous"}))
        bot.get_cog = lambda name: automod if name == "AutoMod" else None
        cog = Community(bot)
        member = SimpleNamespace(id=5, roles=[], guild=SimpleNamespace(id=GUILD_A, owner_id=1),
                                 guild_permissions=SimpleNamespace(administrator=False, manage_messages=False))
        assert await cog.filter_verdict(member, "pub : discord.gg/chezNous") is None
        automod.own_invite_codes = AsyncMock(return_value=frozenset())
        assert (await cog.filter_verdict(member, "pub : discord.gg/chezNous")).rule == "invite"
        await bot.close()
    run(scenario())


# ----------------------------------------------------------------- /serverinfo
def test_verification_level_is_shown_in_french():
    from nexbot.bot.cogs.general import verification_label

    assert verification_label(discord.VerificationLevel.high).startswith("Élevée")
    assert verification_label(discord.VerificationLevel.none) == "Aucune"
    assert verification_label("inconnu_futur") == "inconnu futur"
