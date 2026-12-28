# Kiln for Hermes Agent

Design a part in a Hermes chat, turn it over in 3D, check it will print, slice
it, and run it on your own 3D printer. Works with Bambu Lab, Creality, Prusa,
Elegoo, Klipper/Moonraker, OctoPrint, Duet and USB-connected printers, and is
still useful with no printer at all.

## Install

```bash
hermes plugins install kiln
```

Then start a new Hermes chat and describe a part.

## What you need

- Hermes Agent 1.0.0 or newer.
- [uv](https://astral.sh/uv). The package starts Kiln with `uvx`, at the Kiln
  release it was reviewed with.
- To slice: PrusaSlicer, OrcaSlicer or Bambu Studio. Kiln says which is missing.
- To print: a printer this computer can reach on your network or by USB.
- To make parts from a description: OpenSCAD.

## What it does on your computer

- Talks to your printers on your local network or by USB.
- Runs your slicer and OpenSCAD as local programs.
- Keeps its settings in `~/.kiln`, including printer access codes and your Kiln
  sign-in if you sign in.
- Keeps your designs and their history on this computer. A design is copied to
  your Kiln account only when you say yes for that design, or after you turn
  on automatic saving yourself (Kiln Pro, off until you do).
- Sends requests that need Kiln's servers, and the parts behind 3D-view links,
  to api.kiln3d.com. A free Kiln account works; paid plans add depth to some
  answers.
- Searches model sites only when you ask it to.
- Shares nothing on its own until you say yes. Kiln asks you once whether
  to share anonymous print results and a daily usage report;
  run `uvx --from kiln3d kiln sharing on` in your terminal to turn it on
  (it asks you to confirm), or `off` to turn it off, any time.
- Never updates itself. Updates come from `hermes plugins update kiln`.

## What asks you first

**Hermes asks before every Kiln tool call.** This package marks its server
`untrusted` in `plugin.json`. Hermes shows you the tool and the values it was
handed (a temperature, a file, an order) and you answer Once, Session or
Always for that tool. Where nobody can answer, such as a cron job, the call is
refused. If you turn Hermes' approvals off (`/yolo` or `approvals.mode: off`),
Hermes stops asking; Kiln's own rules below still hold.

**Kiln's own rules** hold whatever Hermes is set to, and nothing in this
package changes them:

- **A print** starts only after Kiln has shown it and you have said yes to
  that print yourself: in the question Hermes shows you, with Approve in Kiln
  on your phone, or with a code Kiln shows on this computer's screen that you
  type into the chat. The AI cannot say yes for you, and a preview alone
  starts nothing. A program that can see this computer's screen could read
  that code; Approve on your phone has no such limit.
- **An order** with a print service is placed only after you say yes to it
  yourself on your Kiln page (Kiln gives the link), or with a code if you
  have turned that on yourself. Kiln's servers hold that
  rule, so it is the same from a tool and from a terminal. Nothing is made
  until you pay on the print service's own checkout.
- **Heat, movement and G-code** stay inside the limits Kiln holds for your
  printer.
- **Your designs** stay on this computer until you choose a copy in your
  Kiln account.

**The terminal is yours.** Commands this page or Kiln names are for you to
type. Hermes marks every command its agent runs, and for those Kiln runs only
commands that read, stop, pause or cancel. Anything else, such as heating,
moving, printing, uploading or opening a standing yes, is refused with a note
to ask in the chat, where Hermes asks you first. This holds for an agent that
leaves Hermes' mark in place; Hermes' own command approvals are what ask
about a terminal.

## When a print starts without a new question

Each of these is something you set up yourself. The AI cannot set up any of
them.

- **Yes, for a while.** When you approve a print you can answer "Yes, and for
  the next 2 hours without asking again" or "Yes, and for the rest of today
  without asking again", or give a length of your own up to 24 hours. Until
  then, prints on that printer start without another question. You can open
  the same window yourself with Kiln's `consent window` command in your own
  terminal. Tell Kiln to close it at any time and it closes at once.
- **Always allow, for one printer** (Kiln Pro). Turned on only by you, in your
  own terminal or on your Kiln account page. Kiln looks at the bed through the
  printer's camera before each of these prints and asks you when it cannot
  see that the bed is clear.
- **A job you queued.** A print approved when it joined the queue starts when
  its turn comes.
- **More of a print you approved.** Copies of the approved part on one plate,
  one object out of an approved plate, and picking up a print that stopped
  partway all run under the yes you already gave.
- **A folder you told Kiln to watch.** Kiln's `ingest watch --auto-queue`
  command, started by you in your own terminal, prints each file dropped in
  that folder.
- **Your Kiln account.** A yes you give on your Kiln account page, or a
  permission you grant there for a set time and set printers.
- **Three settings**, all off here:
  `KILN_AUTO_PRINT_MARKETPLACE`, `KILN_AUTO_PRINT_GENERATED` and
  `KILN_SKIP_PREVIEW_GATE`. They are environment variables. This package sets
  none of them, and Hermes does not pass your shell's variables to it.

## Good to know

- Kiln's 3D view is a link that opens the part in your browser to turn over.
  The link works by sending the part's file to Kiln's servers. It comes with a
  free Kiln sign-in; Hermes Desktop's own STL preview is not Kiln's view and
  can show blank. Signed out, Kiln gives a still picture made on this computer.
- If you also added a Kiln connector named "kiln" in Hermes, Hermes uses its
  command instead of this package's. It still asks before every call unless
  that entry says `trust: full`. Keep one or the other.
- A program with a terminal can reach a printer in ways that are not Kiln, such
  as the printer's own web page. Hermes' command approvals cover those.

More: [kiln3d.com/hermes](https://kiln3d.com/hermes). Kiln is not affiliated
with or endorsed by Nous Research.
