"""Store of Vorbis OS (blueprint E68): find, buy and install games without
seeing the Steam client.

    steam.py              Catalog, search and details from the Steam shop (read-only, cache)
    steam_account.py      What you own and what is on the wishlist: via the sign-in in the
                          Vorbis OS browser (its cookies), never through a password of our own
    steam_info.py         Details of Steam games for the game page
    steam_install.py      Library folders and manifests of installed Steam games
    aurelia_downloads.py  Installs, updates, verifies, moves and removes games through Aurelia
    aurelia_trophies.py   Achievements through Aurelia
    wishlist.py           Wishlist and deals of the Steam account

Purchases happen on the store page in the Vorbis OS browser. Everything here blocks (network,
disk) and belongs in worker threads (wiring_store.py).
"""
