"""Salons verrouillés par /lockdown (partagé par le bot et le Dashboard).

Nexbot retient, pour chaque salon qu'il verrouille, les permissions d'@everyone
d'avant le verrouillage. /unlock les rend à l'identique, et « tout le serveur »
ne rouvre que les salons verrouillés par Nexbot : un salon d'annonces ou de
règles en lecture seule reste en lecture seule.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ChannelLock

LOCKED_PERMS = ("send_messages", "send_messages_in_threads", "add_reactions")


def remember(session: Session, guild_id: int, channel_id: int, previous: dict, locked_by: int,
             reason: str = "") -> bool:
    """Enregistre un verrouillage. Ne remplace jamais un verrou existant (on garderait sinon l'état « verrouillé »)."""
    if session.scalar(select(ChannelLock).where(ChannelLock.channel_id == channel_id)) is not None:
        return False
    session.add(ChannelLock(guild_id=guild_id, channel_id=channel_id, locked_by=locked_by, reason=reason[:500],
                            **{p: previous.get(p) for p in LOCKED_PERMS}))
    session.flush()
    return True


def get(session: Session, guild_id: int, channel_id: int) -> dict | None:
    lock = session.scalar(select(ChannelLock).where(ChannelLock.guild_id == guild_id,
                                                    ChannelLock.channel_id == channel_id))
    return None if lock is None else _as_dict(lock)


def forget(session: Session, guild_id: int, channel_id: int) -> dict | None:
    """Supprime le verrou et renvoie les permissions à restaurer (None si Nexbot n'avait pas verrouillé ce salon)."""
    lock = session.scalar(select(ChannelLock).where(ChannelLock.guild_id == guild_id,
                                                    ChannelLock.channel_id == channel_id))
    if lock is None:
        return None
    data = _as_dict(lock)
    session.delete(lock)
    return data


def list_for_guild(session: Session, guild_id: int) -> list[dict]:
    rows = session.scalars(select(ChannelLock).where(ChannelLock.guild_id == guild_id)
                           .order_by(ChannelLock.id)).all()
    return [_as_dict(r) for r in rows]


def _as_dict(lock: ChannelLock) -> dict:
    return {"channel_id": lock.channel_id, "locked_by": lock.locked_by, "reason": lock.reason or "",
            "created_at": lock.created_at, **{p: getattr(lock, p) for p in LOCKED_PERMS}}
