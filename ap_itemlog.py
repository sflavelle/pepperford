"""Standalone entry point for the Archipelago item log.

The implementation now lives in :mod:`cmds.ap_scripts.itemlog_session`
(``ItemLogSession``, one instance per room). This module keeps the old way of
running it, so the bot's subprocess launch (``cmds/archipelago.py``) and any
command line usage still work unchanged:

    LOG_URL=https://archipelago.gg/log/<room_id> ... python ap_itemlog.py

It reads LOG_URL, SESSION_COOKIE, SPOILER_URL, WEBHOOK_URL, MSGHOOK_URL and
METAHOOK_URL from the environment (plus config.yaml for extra webhooks and the
database) and runs the session until stopped.

To run it *inside* the Discord bot instead, construct the class directly:

    session = ItemLogSession(log_url=..., sqlcon=..., serve_http=False)
    session.sink = session.outbox.put        # the bot drains session.outbox
    session.start()                          # returns immediately; threads do the work
    ...
    session.stop()
"""
from cmds.ap_scripts.itemlog_session import ItemLogSession, Outbound, main  # noqa: F401

if __name__ == "__main__":
    raise SystemExit(main())
