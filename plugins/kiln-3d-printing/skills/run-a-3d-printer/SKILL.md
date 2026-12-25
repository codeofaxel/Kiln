---
name: run-a-3d-printer
description: Print on the user's own 3D printer and look after the print. Use when the user asks to send or print a design on their 3D printer, start, watch, pause, resume or cancel a print, see the printer's camera, or know how long is left. Works with Bambu Lab, Creality, Prusa, QIDI, Sovol, Voron, Snapmaker, FlashForge, Artillery, AnkerMake, most Elegoo and some Anycubic printers, directly or through Klipper (Moonraker), OctoPrint or USB (Marlin), with Kiln on a computer next to the printer.
---

# Run a 3D printer

Kiln reaches the printer through the computer next to it.

1. **See if it is connected** with monitor_printer. If there is no computer or printer, say which one is missing and say that Kiln's website shows how to set it up. Stop there: no other tool can reach the printer.
2. **Print a design with print_design.** Say which design, which printer and which plastic, so the user can catch a mix-up.
3. **The user approves it.** Kiln asks them, and only they can answer. Tell them where to look, then wait. Never say a print has started until Kiln says so.
4. **Watch when they ask** with watch_printer. Pass on what it reports as it is: progress, time left, and anything wrong.
5. **Pause, resume and cancel** from the monitor. Canceling ends the print for good, so ask first unless they told you to.

If Kiln refuses to start, read the reason to the user in plain words and do what it says. Do not look for a way around it.

A file made somewhere else, such as an export from another design tool, is printed from the computer that has the file and Kiln. Tell the user to ask for it there.
