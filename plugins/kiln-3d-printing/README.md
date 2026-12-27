# Kiln for 3D printing

Ask Claude for a real object and get one. Kiln lets Claude design a part, open it as a 3D model you can turn over in the chat, check that it will print, and print it on your own 3D printer after you say yes.

**Version control for things you print.** Every version you save is kept. Go back to an earlier one, try the risky idea on a branch, merge it if it prints better, or have someone review a change before it goes in.

**No printer? No problem.** Kiln gets you a real price to have the part printed and mailed to you.

## What you can ask

- "Make me a headphone hanger that screws under my desk."
- "Will this bracket print? What should I change?"
- "Print it on my printer."
- "How's my print going?"
- "My printer shows an error. What does it mean, and how do I fix it?"
- "Save this as version 2 of my phone stand."
- "Try thicker walls on a branch, and keep the version that printed well."
- "Go back to the version before the taller lid."
- "I don't have a printer. What would it cost to have this printed and mailed to me?"

## What you need

- A free Kiln account. You make one when you connect Kiln. Some tools have a monthly allowance or need a paid Kiln plan.
- To use your own printer, Kiln running on the computer next to it. Kiln's website shows how to set it up. It works with Bambu Lab, Creality, Prusa, QIDI, Sovol, Voron, Snapmaker, FlashForge, Artillery, AnkerMake, most Elegoo and some Anycubic printers, directly or through Klipper (Moonraker), OctoPrint or USB (Marlin).
- No printer is needed to design, check or price a part.

## What it connects to

This plugin has one connector, Kiln's own server , and four skills that tell Claude how to use it. The plugin runs nothing on your computer.

- Designs you save go in your Kiln account, with every version. A free account keeps 3 designs at a time. You can share one or make it public, and take either back.
- A print goes to your printer through Kiln on your own computer. It starts only when you approve it, or under a standing permission you set up yourself and can turn off.
- Asking for a price sends the model file to a print service. Orders are placed at kiln3d.com, never by Claude.
- Privacy policy: https://www.kiln3d.com/privacy

## What these tools can change

They save designs and versions to your Kiln account, and archive one if you choose. They start, pause, resume and cancel prints on your own printer. They share a design (Kiln can send the invitation by email) or make it public, and undo either. They post change requests and reviews on shared designs, block another account, and report someone's content to Kiln. They send a model file to the print service for a price, and open Kiln's checkout or billing page. No tool deletes a design or your account, and no tool places or pays for an order.

Kiln is made by Hadron Labs Inc. and is open source. It is independent of Anthropic and of the printer makers named here. Questions: adam@kiln3d.com
