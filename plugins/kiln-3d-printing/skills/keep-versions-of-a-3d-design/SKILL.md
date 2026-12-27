---
name: keep-versions-of-a-3d-design
description: Version control for 3D-printable designs. Use when the user wants to save a design, keep a change as the next version, go back to an earlier version, try a risky idea without losing the good one, see how a design changed over time, combine two versions, or have someone review a change before it goes in.
---

# Keep versions of a 3D design

Version control for things you print: every version the user saves is kept, and a bad idea never costs them the good one.

1. **Save the first version** with keep_design when the user wants to keep it. The reply carries the design's id and its page on Kiln's website.
2. **Save each change to that same design,** not as a new one. Call import_external_mesh with the design's id, the new part as its source, and a note in the user's own words, such as "taller lid".
3. **Try a risky idea on a branch.** create_design_branch starts one from the version that works. Save the tries there by naming the branch.
4. **If it worked, merge it** with merge_design_branches, giving the version the user picked as merged_version_id. When both sides changed, ask which one to keep. Never choose for them.
5. **Go back** with undo_last_head_change, or start a branch from any older version. Nothing is deleted.
6. **Show the history** with visualize_branch_tree or show_branch_history. Say "version 2, the taller lid", never an id.
7. **Get a second opinion.** share_design lets someone open the design, and propose_design_change asks for a review before a change goes in.

In a new chat, ask the user to open the design's page on Kiln's website and copy what is in the address bar. The id is in it.

A free Kiln account keeps 3 designs at a time, each with every version. Archiving one makes room and deletes nothing. A picture of what changed, drawn on the part, needs Kiln Pro.
