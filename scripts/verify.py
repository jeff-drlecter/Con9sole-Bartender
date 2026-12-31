"""Run a scoped Discord regression suite or the complete offline Python gate."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SUITES = {
    "members": ("test_message_apps", "test_player_like_ui", "test_club_hub", "test_staff_boundaries", "test_role_authorization", "test_private_notification_center",
                "test_assistant_intro", "test_welcome_intro", "test_server_entry_review", "test_quick_bar_menu",
                "test_welcome_verification", "test_staff_welcome_service", "test_staff_welcome_ui", "test_card_navigation",
                "test_member_menu_search", "test_game_ids", "test_game_id_reunion", "test_welcome_game_id", "test_participation"),
    "assembly": ("test_plan_assembly_state", "test_plan_assembly_delivery", "test_plan_assembly_ui",
                 "test_unified_squad_flow", "test_plan_response_deadline"),
    "plans": ("test_plan_rescue", "test_squad_interest_card", "test_club_live", "test_club_events", "test_plan_services", "test_plan_delivery", "test_plan_draft_replay", "test_squad_plans", "test_squad_interest",
              "test_squad_integration", "test_unified_squad_flow", "test_plan_card_navigation",
              "test_squad_cards_navigation", "test_squad_participants", "test_squad_reunion", "test_squad_thanks", "test_tonight_matching",
              "test_plan_browse_shortcuts", "test_plan_inspiration"),
    "growth": ("test_recognition", "test_work_likes", "test_forum_hearts", "test_club_growth", "test_community_levels", "test_club_weekly_recap", "test_member_keepsake", "test_community_play_times", "test_level_retired_rank", "test_level_membership", "test_level_audit", "test_title_roles",
               "test_daily_checkin", "test_club_coin_dice", "test_club_games_ui",
               "test_club_blackjack", "test_club_blackjack_ui", "test_club_table_lesson", "test_club_spectators",
               "test_admin_coin_store", "test_admin_coin_ui", "test_club_duel_store", "test_club_duel_ui"),
    "locale": ("test_language_preferences", "test_stage3_wording"),
    "health": ("test_bot_health", "test_current_round_integration", "test_resource_health", "test_delivery_health", "test_sqlite_lifecycle",
               "test_notification_resolution", "test_squad_notify_confirm"),
    "runtime": ("test_backup_headroom", "test_ci_validation", "test_release_checks", "test_verify_release", "test_round_readiness", "test_quiet_instant_release", "test_scheduled_release", "test_emergency_voice_release", "test_runtime_backup", "test_audit_readable", "test_audit_recovery_privacy",
                "test_member_role_log", "test_role_audit_reason"),
}


def module_index():
    return {p.stem: tuple(k for k, suite in SUITES.items() if p.stem in suite)
            for p in sorted((ROOT / "tests").glob("test*.py"))}


def select_tests(paths, index):
    """Return a development shortlist. Shared or unmapped changes require full discovery."""
    chosen = set()
    for path in map(Path, paths):
        if path.suffix != ".py" or path.parent not in map(Path, ("tests", "features", "cogs")):
            return ()
        name = path.stem if path.parent == Path("tests") else "test_" + path.stem
        if name not in index:
            return ()
        chosen.add(name)
        for group in index[name]:
            chosen.update(SUITES[group])
    return tuple(sorted(chosen))


def changed_paths():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT)

    base = git("merge-base", "HEAD", "origin/main").decode().strip()
    fields = git("diff", "--name-status", "--no-renames", "-z", base, "--").split(b"\0")[:-1]
    if len(fields) % 2 or any(status not in (b"A", b"M") for status in fields[::2]):
        return []  # Deleted, renamed, unmerged or otherwise ambiguous.
    other = git("ls-files", "--others", "--exclude-standard", "-z")
    return [os.fsdecode(p) for p in fields[1::2] + other.split(b"\0") if p]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("all", "map", "changed", "static", "draft-replay", *SUITES), nargs="?", default="all")
    parser.add_argument("--jobs", type=int, choices=(1, 2), default=1)
    parser.add_argument("--artifacts-dir", type=Path,
                        help="Parent for a new draft-replay evidence folder (default: system temp).")
    args = parser.parse_args()
    if args.suite == "map":
        for module, groups in module_index().items():
            print(module, ",".join(groups) or "all")
        return
    if args.suite == "changed":
        try:
            modules = select_tests(changed_paths(), module_index())
        except (OSError, subprocess.CalledProcessError):
            modules = ()
        if modules:
            print("Development subset only:", *modules, flush=True)
        else:
            print("Shared, unknown or empty change set: running all", flush=True)
            args.suite = "all"
    if args.jobs == 2 and args.suite != "all":
        parser.error("--jobs 2 requires all")
    if args.artifacts_dir and args.suite != "draft-replay":
        parser.error("--artifacts-dir is only used with draft-replay")
    if sys.version_info[:2] not in ((3, 11), (3, 13)):
        parser.exit(1, "Use Python 3.11 or 3.13 with requirements.txt installed.\n")

    with tempfile.TemporaryDirectory(prefix="con9sole-check-") as data_dir:
        # Start clean: children must not inherit bot tokens, database paths or feature overrides.
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "LD_LIBRARY_PATH", "LANG")
               if k in os.environ}
        env.update(DRINK_DATA_DIR=data_dir, PYTHONPATH=str(ROOT / "tests"), PYTHONNOUSERSITE="1")

        def run(*arguments, check=True):
            return subprocess.run([sys.executable, *arguments], check=check, cwd=ROOT, env=env)

        if args.suite in ("all", "static"):
            # Limit compilation to project files, including newly staged Python modules.
            files = subprocess.check_output(["git", "ls-files", "-z", "--", "*.py"], cwd=ROOT)
            paths = [os.fsdecode(path) for path in files.split(b"\0") if path]
            if not paths:
                parser.exit(1, "No tracked Python sources found.\n")
            run("-W", "error::SyntaxWarning", "-m", "compileall", "-f", "-q", *paths)
            run("scripts/validate_codex_agents.py")
            for name, modules in SUITES.items():
                for module in modules:
                    if not (ROOT / "tests" / (module + ".py")).is_file():
                        parser.exit(1, f"{name}: missing tests/{module}.py\n")
        if args.suite == "draft-replay":
            from draft_replay_report import render_report

            if args.artifacts_dir:
                args.artifacts_dir.mkdir(parents=True, exist_ok=True)
            evidence = Path(tempfile.mkdtemp(prefix="draft-replay-", dir=args.artifacts_dir)).resolve()
            print(f"Draft replay evidence: {evidence}", flush=True)
            trace = evidence / "trace.json"
            env["CON9SOLE_REPLAY_TRACE"] = str(trace)
            result = run("-m", "test_plan_draft_replay", check=False)
            if result.returncode == 0 or trace.is_file():
                render_report(evidence)
            if result.returncode:
                raise SystemExit(result.returncode)
        elif args.suite == "all":
            if args.jobs == 2:
                from parallel_checks import run_parallel
                run_parallel(ROOT, env)
            else:
                run("-m", "unittest", "discover", "-s", "tests", "-v")
        elif args.suite == "changed":
            run("-m", "unittest", "-v", *modules)
        elif args.suite != "static":
            run("-m", "unittest", "-v", *SUITES[args.suite])


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
