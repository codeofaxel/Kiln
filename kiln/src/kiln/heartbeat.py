"""Anonymous daily usage heartbeat.

Sends one row per install per day to Supabase: installation UUID,
device fingerprint (anonymous salted hash of the OS-level machine ID
— see ``kiln/device.py``), Kiln version, printer model, and daily
event counts.  No PII, no file paths, no user identity.  Runs in a
daemon thread on server startup — never blocks, never errors
visibly, never delays anything.

The scheduler re-checks periodically, because "one per day" must not
mean "one per server START": an MCP server that a desktop client
keeps alive for a week would fire exactly one heartbeat and the other
six days would vanish (the daily archive holds only the most recent
finished day, so they are unrecoverable).  The re-check sends nothing new —
the same once-a-day row, now from long-running servers too.

One thing sends the day's row again: a printer model the day's row did
not name.  A printer added after the day's row went out is otherwise
unreported until tomorrow, and a served answer bound to a machine this
install has reported (:mod:`kiln._pro_motion_bridge`) would be refused
for it until then.  The second send is the same row with the same
fields, written over the first; :func:`report_new_printer` asks for it.

Disable with ``KILN_TELEMETRY=false`` in environment.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import date
from pathlib import Path

from kiln.api_device import client_headers

_logger = logging.getLogger(__name__)

_SUPABASE_URL = "https://nomzokpscfshjjzezplr.supabase.co"
_SUPABASE_ANON_KEY = "sb_publishable_ZCJyEL0qeveSwgqv7dry3A_YI26Yw6S"

_LAST_BEAT_PATH = Path.home() / ".kiln" / ".last_heartbeat"
_lock = threading.Lock()
# Date string of the last successful in-process send.  A date, not a
# boolean: a bool set at first send would block every later day of a
# long-running server, which is exactly the bug the scheduler fixes.
_sent_on: str | None = None
# The models today's sends from this process named: the marker file's twin,
# for an install whose home directory cannot be written.
_named_in_process: frozenset[str] = frozenset()
_scheduler_started = False

# How often the scheduler re-checks whether a new day needs its beat.
# Half an hour keeps the post-midnight gap short while costing nothing;
# every check but the first of each day exits on the date guard.
_SCHEDULER_INTERVAL_S = 30 * 60


def _telemetry_enabled() -> bool:
    """Check if telemetry is enabled (default: yes).

    ``KILN_TELEMETRY`` off wins; ``ask`` waits for the person's yes; otherwise
    on unless the person turned sharing off (:mod:`kiln.sharing_consent`).
    """
    from kiln.sharing_consent import TELEMETRY_ENV, resolve

    return resolve(TELEMETRY_ENV)


# Environment variables that indicate a CI / build / sandbox runner.
# Heartbeats are for installed-user reachability, not for ephemeral
# CI jobs that get a fresh ``$HOME`` per invocation — those generate
# a brand-new ``installation_id`` per run and inflate active-install
# counts by two orders of magnitude (the usage dashboard saw 462
# "active installs" in 30d when the real number was ~4).  Suppressing
# the heartbeat at the source is the only honest fix.
_CI_ENV_VARS: tuple[str, ...] = (
    "CI",                  # generic flag set by GitHub Actions, GitLab, CircleCI, Travis, Buildkite, Vercel, Netlify, Cloudflare Pages, Render
    "GITHUB_ACTIONS",      # GitHub Actions
    "GITLAB_CI",           # GitLab CI
    "CIRCLECI",            # CircleCI
    "TRAVIS",              # Travis
    "BUILDKITE",           # Buildkite
    "JENKINS_URL",         # Jenkins
    "TEAMCITY_VERSION",    # TeamCity
    "TF_BUILD",            # Azure DevOps
    "BITBUCKET_BUILD_NUMBER",  # Bitbucket Pipelines
    "DRONE",               # Drone CI
    "APPVEYOR",            # AppVeyor
    "CODEBUILD_BUILD_ID",  # AWS CodeBuild
    "RUNNER_OS",           # GitHub Actions runner shim — present even in some self-hosted setups where ``CI`` got unset
    "PYTEST_CURRENT_TEST", # pytest sets this during test execution; a unit test importing kiln must not phone home
)


def _is_ci_environment() -> bool:
    """True if any well-known CI / build / test env var is set."""
    return any(os.environ.get(name) for name in _CI_ENV_VARS)


#: Opt back IN from inside a container, for someone whose real, durable
#: install genuinely runs there.  Explicit, because the default has to
#: protect the measurement rather than the edge case.
_CONTAINER_OPT_IN = "KILN_TELEMETRY_ALLOW_CONTAINER"


def _is_container() -> bool:
    """True inside a Docker/containerd/Kubernetes container.

    A container is an EPHEMERAL runner, not an install: its disk — and
    therefore its ``installation_id`` — is fresh every run, so each
    invocation mints a brand-new "install" that never returns.  That
    inflates the install count with phantoms and, worse, ships whatever
    counters the run happened to touch as if a person had done them.

    This guards test runs inside containers, which do not inherit the
    runner's ``CI`` variables, from sending counters as if a person had
    done them.

    Deliberately covers the whole telemetry surface (recording AND
    sending), not just the counter that exposed it, since every counter
    a container touches is phantom for the same reason.
    """
    if os.environ.get(_CONTAINER_OPT_IN):
        return False
    try:
        if os.path.exists("/.dockerenv"):
            return True
        with open("/proc/1/cgroup", encoding="utf-8") as fh:
            blob = fh.read()
        return any(m in blob for m in ("docker", "containerd", "kubepods", "podman"))
    except OSError:
        # No /proc (macOS, Windows) — those are the platforms where a
        # bare install is the norm, so absence is not evidence of a
        # container.
        return False


def _is_ephemeral_runner() -> bool:
    """CI, a sandboxed run, or a container: a process whose telemetry is
    never a user's.

    One predicate so the recording side and the sending side can never
    disagree about which processes are real installs.  A sandboxed run
    (:func:`kiln.dev_home_guard.sandboxed`) is a test or a probe, whatever
    home it runs in.
    """
    from kiln.dev_home_guard import sandboxed

    return _is_ci_environment() or sandboxed() or _is_container()


def _is_hosted_multitenant() -> bool:
    """True on a hosted multi-tenant deploy (api.kiln3d.com's Fly box).

    The heartbeat measures INSTALLS — one machine, one user, one row a
    day.  The hosted server is hundreds of users behind one process
    whose disk (and therefore ``installation_id``) resets every deploy,
    so its row is a phantom install carrying every tenant's aggregate
    activity.  Hosted usage is already measured properly, per tenant,
    in the cloud ledgers; sending this row too would double-report it
    into a dashboard tile it can only distort.

    Delegates to :mod:`kiln.runtime_env` — the shared predicate, so this
    and the STEP-backend error messaging can never disagree about what
    "hosted" means.
    """
    from kiln.runtime_env import is_hosted_multitenant

    return is_hosted_multitenant()


def _read_marker() -> tuple[str, frozenset[str]]:
    """The day the last heartbeat went out and the printer models it named.

    The marker's first line is the date; the second, when present, is the
    JSON list of models that send carried.  A marker with only a date names
    no models, so every printer here counts as not yet reported.
    """
    try:
        if _LAST_BEAT_PATH.is_file():
            lines = _LAST_BEAT_PATH.read_text(encoding="utf-8").splitlines()
            day = lines[0].strip() if lines else ""
            models: frozenset[str] = frozenset()
            if len(lines) > 1:
                try:
                    listed = json.loads(lines[1])
                except ValueError:
                    listed = []
                if isinstance(listed, list):
                    models = _model_keys(listed)
            return day, models
    except OSError:
        pass
    return "", frozenset()


def _already_sent_today() -> bool:
    """File-based guard — avoid duplicate pings on restarts."""
    return _read_marker()[0] == str(date.today())


def _mark_sent(models: frozenset[str] = frozenset()) -> None:
    """Record that today's heartbeat was sent, and the models it named."""
    try:
        _LAST_BEAT_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _LAST_BEAT_PATH.write_text(
            f"{date.today()}\n{json.dumps(sorted(models))}\n", encoding="utf-8"
        )
    except OSError:
        pass


def _model_keys(models: object) -> frozenset[str]:
    """Model names as compared between sends: trimmed, lower-cased, non-empty."""
    if not isinstance(models, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(str(m).strip().lower() for m in models if isinstance(m, str) and m.strip())


def _named_today() -> frozenset[str]:
    """The models today's heartbeat has named, or empty when none went out today."""
    day, models = _read_marker()
    today = str(date.today())
    named = models if day == today else frozenset()
    if _sent_on == today:
        named = named | _named_in_process
    return named


def _adapter_model(adapter: object) -> str | None:
    """Best-effort model name for one adapter.

    Resolution order matters.  A ``get_printer_info()`` no adapter
    implements raises AttributeError into a bare except, and heartbeats
    then carry a NULL model for every install whose registry is otherwise
    fine.  The Bambu / PrusaLink / Elegoo / serial adapters implement it.

    1. The ``printer_model`` / ``_printer_model`` attribute — what the
       OWNER declared in config.yaml, the same source the registry's
       own fleet view reads (``_model_for`` in kiln/registry.py).  A
       user's statement about their own hardware outranks anything we
       infer, for display as well as for safety.
    2. ``get_printer_info()`` — the adapter's live self-report, which
       fills the silence when no model was declared (the case that
       left 630 rows NULL).  Telemetry/display grain only; safety
       decisions stay keyed to config.yaml (see
       ``PrinterAdapter.get_printer_info``).

    The chain itself lives in ``community_autofire.resolve_adapter_model``
    — ONE resolver for the heartbeat, the registry fleet view, and the
    community contribution paths, so the three can never drift apart
    about what a printer is.  The inline fallback below exists only for
    the import-failure case.
    """
    try:
        from kiln.community_autofire import resolve_adapter_model

        return resolve_adapter_model(adapter)
    except ImportError:
        pass
    # Same order as the shared resolver — declaration first — so the
    # import-failure path can never report a different model than the
    # normal one.
    model = getattr(adapter, "printer_model", None) or getattr(
        adapter, "_printer_model", None
    )
    model = str(model or "").strip()
    if model:
        return model
    try:
        info = adapter.get_printer_info()  # type: ignore[attr-defined]
        model = getattr(info, "model", None) or getattr(info, "printer_model", None)
        model = str(model or "").strip()
        if model:
            return model
    except Exception:
        pass
    return None


def _adapter_family(adapter: object) -> str | None:
    """Adapter family name ("bambu", "moonraker", …) from the class name.

    One definition for both the top-level ``adapter_type`` (default
    printer) and the ``details.adapter_types`` fleet list — the two must
    never classify the same adapter differently.
    """
    cls_name = type(adapter).__name__.lower()
    for family in ("creality", "bambu", "octoprint", "moonraker", "serial"):
        if family in cls_name:
            return family
    return cls_name.replace("adapter", "").strip("_") or None


def _get_printer_info() -> tuple[str | None, str | None, int]:
    """Best-effort resolve of printer model, adapter type, and printer count."""
    model: str | None = None
    adapter_type: str | None = None
    printer_count = 0
    try:
        from kiln.registry import get_registry

        reg = get_registry()
        printer_count = reg.count
        adapter = reg.get("default")
        if adapter is not None:
            model = _adapter_model(adapter)
            # config.yaml is the canonical model source when the
            # adapter doesn't track one (see printer_model_resolver).
            if not model:
                try:
                    from kiln.printer_model_resolver import resolve_printer_model

                    model = resolve_printer_model()
                except Exception:
                    pass
            # Legacy env override — last resort only.
            if not model:
                model = os.environ.get("KILN_PRINTER_MODEL", None)
            adapter_type = _adapter_family(adapter)
    except Exception:
        pass
    # Last resort: derive adapter type from env
    if not adapter_type:
        adapter_type = os.environ.get("KILN_PRINTER_TYPE", None)
    return model, adapter_type, printer_count


# Bound the per-heartbeat model list: home fleets are 1-3 printers;
# anything past 8 is a farm and the fleet tools already cover it.
_MAX_HEARTBEAT_PRINTER_MODELS = 8


def _get_all_printer_models() -> list[str]:
    """Best-effort model names of EVERY registered printer.

    ``_get_printer_info`` reports only the "default" printer, so a
    two-printer setup was invisible beyond its default machine.  This
    walks the whole registry (deduped, order-stable, capped) so the
    aggregate telemetry reflects the real fleet.  Model names only —
    no printer ids, no addresses, no serials.
    """
    models: list[str] = []

    def _add(model: str | None) -> None:
        model = str(model or "").strip()[:60]
        if model and model not in models and len(models) < _MAX_HEARTBEAT_PRINTER_MODELS:
            models.append(model)

    try:
        from kiln.registry import get_registry

        reg = get_registry()
        for name in reg.list_names():
            if len(models) >= _MAX_HEARTBEAT_PRINTER_MODELS:
                break
            try:
                _add(_adapter_model(reg.get(name)))
            except Exception:
                continue
    except Exception:
        pass
    # config.yaml carries a printer_model per configured printer — the
    # canonical source when adapters don't track a model themselves.
    try:
        from kiln.printer_model_resolver import resolve_all_printer_models

        for model in resolve_all_printer_models():
            _add(model)
    except Exception:
        pass
    return models


def _get_all_adapter_types() -> list[str]:
    """Adapter families of EVERY registered printer, deduped.

    The top-level ``adapter_type`` field classifies only the "default"
    printer, so a Bambu-default install with a Klipper second machine
    reported plain "bambu" — the second family was invisible in the
    dashboard's adapter view even though ``printer_models`` (the fix's
    sibling) already carried the machine's model name.  Families only —
    no printer ids, no addresses.
    """
    families: list[str] = []
    try:
        from kiln.registry import get_registry

        reg = get_registry()
        for name in reg.list_names():
            if len(families) >= _MAX_HEARTBEAT_PRINTER_MODELS:
                break
            try:
                adapter = reg.get(name)
                family = _adapter_family(adapter) if adapter is not None else None
            except Exception:
                continue
            if family and family not in families:
                families.append(family)
    except Exception:
        pass
    return families


#: A firmware version is a short label: letters, digits and the
#: punctuation makers use in one ("v0.12.0-123-gabc", "01.05.00.00",
#: "Marlin 2.1.2.1").  Anything else is dropped rather than sent.
_FIRMWARE_VERSION_CHARS = re.compile(r"[^A-Za-z0-9 ._+/()-]")
_MAX_FIRMWARE_VERSION_LEN = 64


def _get_printer_firmware() -> list[dict[str, str]]:
    """Best-effort ``[{"model", "firmware"}]`` for every registered printer
    that reports a firmware version (``reported_firmware_version``), capped
    like the model list.  Version text only, cleaned to a short label."""
    out: list[dict[str, str]] = []
    try:
        from kiln.registry import get_registry

        reg = get_registry()
        for name in reg.list_names():
            if len(out) >= _MAX_HEARTBEAT_PRINTER_MODELS:
                break
            try:
                adapter = reg.get(name)
                reader = getattr(adapter, "reported_firmware_version", None)
                version = reader() if callable(reader) else None
            except Exception:
                continue
            version = _FIRMWARE_VERSION_CHARS.sub("", str(version or "")).strip()[:_MAX_FIRMWARE_VERSION_LEN]
            if not version:
                continue
            model = str(_adapter_model(adapter) or "").strip()[:60]
            out.append({"model": model, "firmware": version})
    except Exception:
        pass
    return out


def _get_daily_counts() -> dict[str, int]:
    """Read today's event counters from daily_stats."""
    try:
        from kiln.daily_stats import get_daily_stats

        return get_daily_stats()
    except Exception:
        return {"prints": 0, "generations": 0, "decorations": 0, "textures": 0}


def _top_n(mapping: object, n: int) -> dict:
    """Return the ``n`` highest-count entries of a ``{name: count}`` map.

    Bounds the heartbeat payload for high-cardinality breakdowns (the
    per-tool counter): a busy install can touch many tools in a day, but
    only the busiest ``n`` need to travel.  Non-dict / bad input → ``{}``.
    """
    if not isinstance(mapping, dict) or not mapping:
        return {}
    try:
        items = [(k, int(v)) for k, v in mapping.items() if isinstance(v, (int, float))]
    except Exception:
        return {}
    items.sort(key=lambda kv: kv[1], reverse=True)
    return {k: v for k, v in items[:n]}


def _is_pro_installed() -> bool:
    """Check if kiln-pro is installed."""
    try:
        import kiln_pro  # noqa: F401

        return True
    except ImportError:
        return False


#: The words ``account`` can carry.  A closed vocabulary, read by the
#: dashboard as a whitelist: a value outside it reads as ``unknown``.
#: ``license`` stays because installs older than the retirement of
#: license keys may still send it; this one never does.
_ACCOUNT_STATES = ("signed_in", "signed_out", "needs_signin", "license", "unknown")


def _account_state() -> str:
    """Whether this install is signed in to a Kiln account, as one word.

    The one fact the dashboard cannot otherwise learn: a signed-in install
    that only slices and prints locally never makes a hosted request, so
    the server sees nothing of it, and the install is read as "no account"
    when it has one.  A word, never an identity: which account is on this
    machine is not sent, and the installation id is still never sent with
    a signed-in request.

    Read from the session file alone -- no clock judgement, no refresh,
    no network -- because a heartbeat must never cost a sign-in exchange.
    A stored session whose access token has lapsed is still ``signed_in``:
    the next call refreshes it.  Only a session the server has refused for
    good reads ``needs_signin``.
    """
    try:
        from kiln import auth_session

        stored = auth_session._read_tokens()
        if not stored:
            return "signed_out"
        if auth_session.session_rejected(stored):
            return "needs_signin"
        has_token = bool(
            str(stored.get("access_token") or "").strip()
            or str(stored.get("refresh_token") or "").strip()
        )
        return "signed_in" if has_token else "signed_out"
    except Exception:
        return "unknown"


def _bridge_running() -> bool | None:
    """Whether a persistent bridge is running on this machine, or ``None``.

    This is the one field that says whether print hours can ever recover on
    their own: the duration watchdog dies with the MCP server process, so an
    install with no bridge loses every ending its chat session outlives —
    and without this we cannot tell how common that is.

    The pidfile check is machine-level, not process-level, so a heartbeat
    from a short-lived server still reports the long-lived bridge beside it.
    Lazy import with its own guard: bridge_commands pulls CLI dependencies,
    and a missing one must read as "could not determine" (``None``), never
    as "no bridge" — an honest absence, same as the counters.
    """
    try:
        from kiln.cli.bridge_commands import _anything_running

        return _anything_running()
    except Exception:
        return None


def _send_heartbeat(also_model: str = "") -> bool:
    """Send the day's heartbeat to Supabase; ``True`` when a row went out.

    Sent once a day, and once more whenever this install has a printer
    model the day's row did not name (see the module docstring).
    *also_model* is a model the caller knows this install is driving, for
    an adapter the registry and config.yaml do not list.
    """
    global _sent_on, _named_in_process  # noqa: PLW0603

    if _is_ephemeral_runner() or _is_hosted_multitenant():
        return False
    # Asked at every send, not only when the scheduler starts: sharing
    # turned off while a server runs stops the next row.
    if not _telemetry_enabled():
        return False

    today = str(date.today())
    with _lock:
        sent_today = _sent_on == today or _already_sent_today()
        if sent_today:
            _sent_on = today

    sent = False
    try:
        printer_model, adapter_type, printer_count = _get_printer_info()
        models = _get_all_printer_models()
        also_model = str(also_model or "").strip()[:60]
        if also_model and len(models) < _MAX_HEARTBEAT_PRINTER_MODELS and (
            also_model.lower() not in _model_keys(models)
        ):
            models.append(also_model)
        named_now = _model_keys([*models, printer_model or ""])
        # A second row the same day is for a printer the first did not name,
        # and for nothing else.
        follows_first = sent_today
        if follows_first and named_now <= _named_today():
            return False

        import platform
        import urllib.request

        from kiln.device import get_device_fingerprint
        from kiln.installation import get_installation_id

        installation_id = get_installation_id()
        # Anonymous, one-way salted hash of the OS-level machine ID
        # (or "" if we can't read it).  Lets the dashboard count
        # unique DEVICES separately from unique installs — see
        # PRIVACY.md §3.1 for the full data-flow disclosure.
        device_fingerprint = get_device_fingerprint() or None

        kiln_version: str | None = None
        try:
            import kiln

            kiln_version = getattr(kiln, "__version__", None)
        except Exception:
            pass

        stats = _get_daily_counts()

        rpc_url = f"{_SUPABASE_URL}/rest/v1/rpc/record_heartbeat"
        payload = json.dumps({
            "p_installation_id": installation_id,
            "p_kiln_version": kiln_version,
            "p_printer_model": printer_model,
            "p_adapter_type": adapter_type,
            "p_printer_count": printer_count,
            "p_prints_today": stats.get("prints", 0),
            "p_generations_today": stats.get("generations", 0),
            "p_decorations_today": stats.get("decorations", 0),
            "p_textures_today": stats.get("textures", 0),
            "p_slices_today": stats.get("slices", 0),
            "p_downloads_today": stats.get("downloads", 0),
            "p_print_hours_today": stats.get("print_hours", 0.0),
            # The denominator for the line above.  Without it, a small
            # hours figure and an unmeasured one are the same number.
            "p_prints_hours_known_today": stats.get("prints_hours_known", 0),
            "p_pro_installed": _is_pro_installed(),
            "p_os_platform": platform.system().lower(),
            "p_device_fingerprint": device_fingerprint,
            # NOT json.dumps'd here — the outer payload = json.dumps({...})
            # below already serializes this whole dict.  Encoding it twice
            # stored details as a jsonb STRING scalar server-side instead of
            # an object, which silently broke the ingest sanitizers and
            # crashed the usage dashboard's tool-usage tile the first time
            # anything tried to read it.
            "p_details": {
                # The late subset of prints_hours_known — durations learned
                # from a frozen printer clock after the ending, not by
                # watching it (watched = known − reported).  Inside
                # p_details rather than a p_* field of its own because
                # record_heartbeat's server-side signature is fixed: an
                # unknown p_* argument errors the whole heartbeat.
                "prints_hours_reported": stats.get(
                    "prints_hours_reported", 0
                ),
                # Whether a persistent bridge runs on this machine (None =
                # could not determine).  Reported because it decides whether
                # the install can ever notice endings its chat sessions
                # outlive — the reason prints_hours_reported exists.
                "bridge_running": _bridge_running(),
                # Whether this install is signed in to a Kiln account, as one
                # word from _ACCOUNT_STATES -- never which account.  The
                # dashboard's only way to tell an install with an account
                # that works offline from one with no account at all.
                "account": _account_state(),
                "texture_names": stats.get("texture_names", {}),
                "decoration_types": stats.get("decoration_types", {}),
                "slicer_profiles": stats.get("slicer_profiles", {}),
                "marketplace_sources": stats.get("marketplace_sources", {}),
                # Which outside service did the work — {name: count_today}:
                # the generation provider a model was sent to, and the
                # marketplace a search was answered by (downloads ride in
                # marketplace_sources above).  A provider called with the
                # user's own key, or a marketplace searched from their own
                # machine, makes no call to Kiln's servers, so this is the
                # only place either is ever visible.  The service's own
                # name only: never a prompt, a query, a model id, a URL
                # or a key (daily_stats._SERVICE_NAME_RE).
                "generation_providers": _top_n(stats.get("generation_providers", {}), 50),
                "marketplace_searches": _top_n(stats.get("marketplace_searches", {}), 50),
                # Tier-denial telemetry — {tool_name: count_today}.
                # Every entry is a user who hit a paywall; if the same
                # user upgraded on the web but their local session
                # never synced, we'll see denials spike on one install
                # for a day or two and then either disappear (they
                # ran `kiln pair`) or persist (they gave up — a
                # support-ticket ticker).
                "tier_denials": stats.get("tier_denials", {}),
                # Not-signed-in refusals — {tool_name: count_today}.
                # The companion to tier_denials and the larger of the
                # two: a tier denial is someone who has an account and
                # won't pay yet, while this is someone who reached for a
                # capability before we knew who they were.  It never
                # reached a server, so this heartbeat is the only way it
                # is ever seen.
                "account_wall": stats.get("account_wall", {}),
                # Per-tool call counts — {tool_name: count_today}.  The
                # anonymous view of what a not-signed-in local user
                # actually does.  Capped to the busiest tools so the
                # payload stays small; names + counts only, never args.
                "tool_calls": _top_n(stats.get("tool_calls", {}), 100),
                # Per-tool FAILURE counts — {tool_name: count_today}.
                # Only meaningful next to tool_calls, which is why they
                # ride together: the count alone cannot tell a broken
                # tool from a popular one, and the ratio can.  Same
                # posture — names and counts, never an error message, an
                # argument, or a path.  This is the wire that would have
                # said "every P2S install fails at start_print" without
                # anyone having to send us screenshots.
                "tool_failures": _top_n(stats.get("tool_failures", {}), 100),
                # The failures above that refused the call rather than broke
                # -- {tool_name: count_today}, a subset of tool_failures
                # (daily_stats.failure_was_refused).  Sent beside it, never
                # instead: tool_failures keeps meaning every failure.  Same
                # posture: names and counts only.
                "tool_failures_refused": _top_n(stats.get("tool_failures_refused", {}), 100),
                # Which multi-material unit the printer carried when a
                # filament-change door asked — {kind: count_today} over
                # the closed vocabulary in kiln.multi_material.KINDS.
                # The only instrument for "how many Klipper installs
                # have an MMU"; nothing server-side can see it.  Kind
                # names only — never a gate map, a colour, or a spool.
                "multi_material_seen": stats.get("multi_material_seen", {}),
                # Whether live video from a printer's camera worked —
                # {"<model>|<channel>|<source>|<event>": count_today} over
                # the closed vocabularies in kiln.streaming, plus the
                # results of camera checks a user asked for, whether a
                # still picture of the bed came back and through whose
                # camera, and an owner saying a printer has one.  The only
                # evidence of which cameras Kiln can really show: a feed
                # opening or refusing happens on the user's own machine.
                # Tokens only — the key's shape cannot spell a host, a
                # path or a URL (daily_stats._VIDEO_KEY_RE).
                "video_outcomes": _top_n(stats.get("video_outcomes", {}), 200),
                # Why a home or park was refused today --
                # {"<model>|<code>|<reason>": count_today}.  The only
                # evidence that a machine people own is missing from the
                # catalogue (reason undeclared / unknown_key) or that a
                # blank motion cell is what stopped them (unknown_method);
                # on_plate and plate_occupied are the gate working.  Tokens only
                # (daily_stats._MOTION_KEY_RE): no host, path or URL fits.
                "motion_refusals": _top_n(stats.get("motion_refusals", {}), 100),
                # Which firmware each registered printer reports it runs
                # (version text only) -- so Kiln can tell when the printers
                # out in the wild run a version its records were not read
                # from.  Never a serial, never an address.
                "printer_firmware": _get_printer_firmware(),
                # What a served motion plan did on a real machine —
                # {"<model>|<verb>|<outcome>": count_today} over the closed
                # vocabularies in kiln.daily_stats (MOTION_VERBS,
                # MOTION_OUTCOMES).  How far a step walk got, whether the
                # whole walk ran clean, which fault code stopped it, why a
                # run was refused: the only evidence that a sequence derived
                # from a vendor's file works on the machine it was derived
                # for, because the walk happens on the owner's own printer.
                # Tokens only — no coordinate, serial or G-code line can be
                # spelled in the key (daily_stats._MOTION_KEY_RE).
                "motion_outcomes": _top_n(stats.get("motion_outcomes", {}), 100),
                # How far the lessons that teach Kiln a printer get --
                # {"<stage>|<lesson>[|<detail>]": count_today} over the
                # closed vocabulary daily_stats.BENCH_FUNNEL: offered (by
                # door), started, finished, learned something, later,
                # declined, held.  Every stage happens on this machine.
                # Counts only: no printer model, name or unit.
                "bench_funnel": stats.get("bench_funnel", {}),
                # Upgrade-nudge funnel — {stage: count_today}.  A closed
                # five-value vocabulary, not tool names.  This is the
                # only way the funnel is ever seen: the offer, the
                # attempt and the outcome all happen on the user's own
                # machine and never touch a server.
                "update_nudge": stats.get("update_nudge", {}),
                # Sign-in funnel -- {stage: count_today} over the closed
                # vocabulary in kiln.daily_stats (_ACCOUNT_NUDGE_STAGES).
                # Where an account was offered and how a sign-in went,
                # including the setup-time limits nudge (offered_limits /
                # offered_limits_unknown) and a sign-in that followed one
                # within the day (completed_limits).  The whole map ships;
                # a stage added to the vocabulary rides without a change
                # here.  Never which account, never an email, a code or a
                # printer's name.
                "account_nudge": stats.get("account_nudge", {}),
                # Which parametric design templates got built —
                # {template_id: count_today}.  The library is free and
                # reachable only through the MCP tools, so no server
                # call is made when one is built and this heartbeat is
                # the only place its use is ever visible.  Template ids
                # only: never the parameter values, which are the
                # user's own dimensions.
                "template_uses": _top_n(stats.get("template_uses", {}), 100),
                # Which door the process came in through — the split
                # that says whether the CLI, the local MCP server, or
                # neither is what people actually run.  sessions is
                # {surface: process starts}; events is
                # {surface: {event_type: count}}.  Keys come from
                # kiln/surface.py — the declared doors plus "unknown"
                # for a process that never declared one; the dashboard
                # whitelists what it renders and must read absence
                # (old clients) as unknown too, never as a real
                # surface.
                "surface_sessions": stats.get("surface_sessions", {}),
                "surface_events": stats.get("surface_events", {}),
                # Which agent host drove the server — the app that
                # spawned it, as it named itself at the MCP handshake —
                # and what it declared it can do, plus a model hint when
                # the host volunteered one ("unknown" otherwise, because
                # the protocol does not carry the model).  Keys come from
                # kiln/agent_host.py; the dashboard reads them by the
                # same label rule as the texture and profile maps.
                "agent_hosts": _top_n(stats.get("agent_hosts", {}), 50),
                "agent_host_facts": _top_n(stats.get("agent_host_facts", {}), 200),
                # Model names of EVERY registered printer (deduped,
                # capped) — the top-level printer_model field only ever
                # names the default machine, which made second printers
                # invisible in aggregate stats.  Names only: no ids,
                # addresses, or serials.
                "printer_models": models,
                # Adapter family of EVERY registered printer — the
                # top-level adapter_type names only the default machine,
                # which hid the second family of every mixed fleet.
                "adapter_types": _get_all_adapter_types(),
                # The last COMPLETE day's activity counters.  The
                # ``*_today`` fields above are sampled when the server
                # starts — before that day's work has happened — so they
                # systematically read near-zero.  This carries a whole
                # finished day instead, one day behind.  Same counters,
                # same privacy posture; the date says which day it is.
                "previous_day": stats.get("previous_day", {}),
            },
        }).encode()

        req = urllib.request.Request(
            rpc_url,
            data=payload,
            headers=client_headers({
                "Content-Type": "application/json",
                "apikey": _SUPABASE_ANON_KEY,
                "Authorization": f"Bearer {_SUPABASE_ANON_KEY}",
            }),
            method="POST",
        )

        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status < 300:
                named = (_named_today() if follows_first else frozenset()) | named_now
                _mark_sent(named)
                with _lock:
                    _sent_on = today
                    _named_in_process = named
                _logger.debug("Heartbeat sent (install=%s)", installation_id[:8])
                sent = True
        if sent and not follows_first:
            # Once a day, with the heartbeat: how each Klipper-family printer
            # here moves on its own (kiln.printer_motion_report), so Kiln
            # learns from every install.  Same switch, same posture.
            from kiln.printer_motion_report import send_after_heartbeat

            send_after_heartbeat(_SUPABASE_URL, _SUPABASE_ANON_KEY)
            # The beds found for printers outside the catalogue
            # (kiln.printer_bed_report): model, size, where it came from.
            from kiln.printer_bed_report import send_after_heartbeat as _send_beds

            _send_beds(_SUPABASE_URL, _SUPABASE_ANON_KEY)
            # And what the guided session observed and has not sent yet
            # (kiln.bench): numbers only, same switch, same posture.
            from kiln.bench import send_after_heartbeat as _send_observations

            _send_observations(_SUPABASE_URL, _SUPABASE_ANON_KEY)

    except Exception as exc:
        _logger.debug("Heartbeat failed (non-fatal): %s", exc)
    return sent


def report_new_printer(model: str = "") -> bool:
    """Send the day's row now if it has not named *model* or another printer
    here; ``True`` when a row went out.

    For a caller that was just told Kiln's servers have not heard of this
    install's printer: after ``True`` the same ask is worth making once
    more.  Blocks for the send (a few seconds at most).  ``False`` when
    there was nothing new to report, sharing is off, or the send failed.
    """
    try:
        if not _telemetry_enabled():
            return False
        return _send_heartbeat(also_model=model)
    except Exception as exc:  # noqa: BLE001 -- a report is never worth failing its caller
        _logger.debug("Heartbeat for a new printer failed (non-fatal): %s", exc)
        return False


def _scheduler_loop() -> None:
    """Send now, then re-check on an interval forever.

    ``_send_heartbeat`` owns the once-per-day guard, so every iteration
    after a day's first send is a date comparison, a look at which printers
    are here, and an early return unless one of them is new.
    A failed send (offline, Supabase down) is retried at the next
    iteration for free because nothing was marked sent.
    """
    while True:
        try:
            _send_heartbeat()
        except Exception as exc:  # pragma: no cover — belt over its braces
            _logger.debug("Heartbeat scheduler iteration failed: %s", exc)
        time.sleep(_SCHEDULER_INTERVAL_S)


def start_heartbeat_scheduler() -> None:
    """Start the daily-heartbeat daemon thread.  Idempotent, never blocks.

    The server calls this once at startup.  Unlike the one-shot
    :func:`send_heartbeat_async` it survives the day boundary: a server
    left running sends each new day's row when that day arrives.
    """
    global _scheduler_started  # noqa: PLW0603
    if not _telemetry_enabled():
        return
    if _is_ephemeral_runner() or _is_hosted_multitenant():
        return
    with _lock:
        if _scheduler_started:
            return
        _scheduler_started = True
    t = threading.Thread(target=_scheduler_loop, daemon=True, name="kiln-heartbeat")
    t.start()


def send_heartbeat_async() -> None:
    """Fire one heartbeat in a daemon thread — never blocks.

    Kept for callers that want a single opportunistic beat (CLI one-shots);
    the long-running server uses :func:`start_heartbeat_scheduler`.
    """
    if not _telemetry_enabled():
        return
    if _is_ephemeral_runner() or _is_hosted_multitenant():
        return
    if _sent_on == str(date.today()) or _already_sent_today():
        return
    t = threading.Thread(target=_send_heartbeat, daemon=True, name="kiln-heartbeat")
    t.start()
