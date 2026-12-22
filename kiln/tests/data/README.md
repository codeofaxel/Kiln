# Test data: the maker's own slicer output, kept so the checks run without it

Byte-for-byte copies. Nothing here is shipped to a printer.

- `bambu_a1_end_template_20231229.gcode` — Bambu's A1 end-G-code *template*
  stamped `;===== date: 20231229`: the version Kiln's hardware-proven
  `kiln/src/kiln/data/bambu_a1_end_gcode.gcode` was sliced with. Expanding it
  at `max_layer_z=65` reproduces the proven file's middle exactly, which is how
  the end-template expander is checked.
- `bambu_h2c_end_bambustudio_z20.gcode` — the end block the maker's own slicer
  wrote for the H2C on a 20 mm cube. Kiln's expansion of the H2C end template
  must reproduce it line for line.
- `binary_gcode/cube_20mm.bgcode` — PrusaSlicer 2.9.4's binary G-code for a
  20 mm cube, with its default settings. The binary G-code reader must give
  back every line of G-code the same slicer wrote as plain text for the same
  cube.

BambuStudio, OrcaSlicer and PrusaSlicer are AGPL-3.0, as is Kiln.

- `material_safety_floor_snapshot.json` — every material's fume, burn and dust
  warning and food-contact word as the public materials file states them, so a
  change to the file that drops or rewords one fails
  (`tests/test_ventilation_safety_floor.py`).

- `bambu_tool_rack_idle_report.json` — one idle status report of a Bambu
  printer with a tool rack and its own AMS, trimmed to the sections the
  adapter's readers use, with made-up identifiers and address
  (`tests/test_bambu_report_readings.py`).

- `bambu_tool_rack_loaded_report.json`, `bambu_tool_rack_printing_report.json`
  — the same kind of printer with filament loaded in slot 1 and no tool on the
  head, and printing from that slot; trimmed the same way, with made-up
  identifiers and address (`tests/test_bambu_one_color_start_by_slot.py`).
