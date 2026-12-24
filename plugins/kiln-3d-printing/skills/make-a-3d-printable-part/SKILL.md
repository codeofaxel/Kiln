---
name: make-a-3d-printable-part
description: Design a real object to 3D print and check that it will print. Use when the user wants to make, replace or personalize a physical thing, such as a hanger, bracket, stand, box, lid, knob, adapter, coaster or keychain, wants a 3D model or an STL or 3MF file to print, or asks whether a part will print.
---

# Make a 3D-printable part

1. **Ask only for what is missing**, in one message: what it has to fit or hold, the sizes that matter, the plastic, and the printer. Never guess a size that has to fit something real.
2. **Start with `design_session`.** It keeps what the user asked for and every version made for it. Pass the goal it returns to the tools you use next.
3. **Show it with `show_on_stage`** before you go on, so the user can turn it over. Say what you made in a sentence, and what you were not sure about.
4. **Check it with `analyze_printability`.** Say plainly what it found and what you would change. If something was not checked, say so.
5. **Change it until the user is happy.** Keep every try on the same goal.
6. **Save it when they want to keep it,** and save every change after that as its next version: use the `keep-versions-of-a-3d-design` skill.
7. **Say what can come next**, once:
   - Print it on their own printer: use the `run-a-3d-printer` skill.
   - No printer: ask which country it goes to, then `fulfillment_quote` gives a real price to have it printed and mailed. Never guess a price. Orders are placed at kiln3d.com.

A part that carries weight, gets hot, touches food or skin, or keeps someone safe needs that said out loud: tell the user what Kiln checked and that they should test it before they rely on it.
