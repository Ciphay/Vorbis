"""The console's browser (blueprint E59): a dedicated WebKit window for the TV instead of Chrome in
desktop mode.

Controlled like the rest of the console through padmouse (route "mouse"): left stick pointer, cross/R2
click, right stick scroll, L1/R1 back/forward (mouse buttons 8/9), triangle on-screen keyboard,
circle Escape. A large bar on top: back, forward, reload, home page, address/search, zoom.

Downloads (E60): the browser hands http(s) downloads to the home as a job, and the home
downloads them itself (couch/fetcher.py, state in <state>/downloads.json). What WebKit has to download itself (blob:,
data:, POST) the browser tracks in <state>/browser-downloads.json (E99); the home shows both in the
Control Center under "Downloads" (wiring_install._downloads, sys.state.downloads).

Layout:
        address.py     address bar input -> address (pure)
        adblock.py     ad blocker rules for WebKit, detection of ad addresses (pure, E61)
        bookmarks.py   bookmarks of the Google account from Chrome's profile -> page (pure, read only, E89)
        popups.py      which windows of a page are shown (pure, E89)
        prefs.py       options (favorites, home page, search, ad blocker, zoom), home page (pure, E61)
        downloads.py   file names, jobs for the home, list of own downloads (pure, no GTK)
        window.py      GTK-4 window with WebKit (real runs only)
"""
