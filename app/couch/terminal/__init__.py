"""Console terminal for Claude Code (blueprint E72): "Claude Code" tile under Apps (under Media until E140).

Wish 2026-10-19: "I want a new Claude Code tile under Media, which should be able to run the terminal
you are running in right now. So that I don't always have to go to the desktop ... Adapted to
controller. Run commands with the controller such as /resume, run Claude Code updates, etc."

A dedicated WebKit window with xterm.js (page/vendor, MIT) instead of a console: start menu, command menu
and text field are part of the page and can be operated with the pad. The pad arrives as fixed keys
(padmouse, profile="term"): D-pad arrows, Cross Enter, Circle Escape, Square Backspace,
R1 Tab, L1 F10 (Shift+Tab), L2/R2 F7/F8 (scrolling), Options F12 (commands), Triangle F9
(text field), plus the console's on-screen keyboard; right stick scrolls.

Layout:
    session.py   start menu commands, environment, pseudo-terminal (pure, tested)
    window.py    GTK 4 window with WebKit (real runs only)
    page/        term.html, term.js, term.css, vendor/ (xterm.js 5.5.0, addon-fit 0.10.0)
"""
