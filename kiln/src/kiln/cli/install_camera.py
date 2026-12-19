"""``kiln install-camera``: add Kiln's camera add-on from a terminal.

Runs the same install an agent runs, with the yes already given by typing
the command.  It says what happened in the words every other door uses, and
when the install cannot finish it prints the installer's own line and last
output, so the person has the exact thing that failed.
"""

from __future__ import annotations

import sys

import click

from kiln.cli.output import format_response


@click.command("install-camera")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def install_camera(json_mode: bool) -> None:
    """Add the free add-on Kiln needs to show some printers' cameras.

    Some cameras send video rather than pictures, and Kiln needs one extra
    program to show them.  This adds it to Kiln's own folder.  It is safe
    while a print runs, and nothing needs restarting afterwards.
    """
    from kiln import camera_addon

    parts = _parts_for_saved_printers()
    present = {camera_addon.STILLS: camera_addon.health()["installed"], camera_addon.RECEIVER: camera_addon.receiver_ready()}
    if not json_mode and not all(present[part] for part in parts):
        click.echo(f"  {camera_addon.WORDS['adding']}")
    result = camera_addon.install(confirm=True, parts=parts)
    ok = bool(result.get("ok"))
    if not ok and _only_the_receiver_has_no_build(result):
        # Saved by printer type, the receiver may not be needed: the stills part is in
        if not json_mode:
            click.echo(click.style(f"  {camera_addon.WORDS['added']}", fg="green"))
            click.echo(click.style(f"  {result.get('message', '')}", fg="yellow"))
        else:
            click.echo(format_response("success", data=result, error=None, json_mode=True))
        return

    if json_mode:
        status = str(result.get("status", "failed"))
        error = None if ok else {
            "code": f"CAMERA_ADDON_{status.upper()}",
            "message": str(result.get("message", "")),
        }
        click.echo(format_response("success" if ok else "error", data=result, error=error, json_mode=True))
    elif result.get("status") == "failed":
        click.echo(click.style("  Kiln couldn't add the camera add-on here.", fg="yellow"))
        if result.get("installer"):
            click.echo(f"  $ {result['installer']}")
        for line in str(result.get("detail", "")).splitlines():
            click.echo(f"    {line[:200]}")
    else:
        click.echo(click.style(f"  {result.get('message', '')}", fg="green" if ok else "yellow"))

    if not ok:
        sys.exit(1)


def _only_the_receiver_has_no_build(result: dict) -> bool:
    """Whether the stills part is in and only the receiver part has no build for this computer."""
    from kiln import camera_addon

    return (
        result.get("status") == "no_build"
        and result.get("part") == camera_addon.RECEIVER
        and bool(camera_addon.health()["installed"])
    )


def _parts_for_saved_printers() -> tuple[str, ...]:
    """The add-on parts the printers saved on this computer may need; the stills part when none are saved."""
    from kiln import camera_addon

    try:
        from kiln.cli.config import list_printers

        types = [entry.get("type", "") for entry in list_printers()]
    except Exception:  # noqa: BLE001 -- an unreadable config still gets the stills part
        types = []
    return camera_addon.parts_for_printer_types(types)


def register_install_camera_cli(cli_group: click.Group) -> None:
    """Attach ``kiln install-camera`` to the CLI group."""
    cli_group.add_command(install_camera)
