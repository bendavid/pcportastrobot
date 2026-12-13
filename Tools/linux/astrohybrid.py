#!/usr/bin/env python3
"""Linux setup and launch helper for the Astro Bot native port.

The stock mode converts the title with AnyPS5's own GPU stack.  Hybrid mode is
added by the Kyty bridge work; this file owns the game-folder validation,
SELF unwrapping, relinking and runtime layout so the GUI can stay thin.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / "Build"
ANYPS5 = ROOT / "Tools" / "AnyPS5"
RUN = BUILD / "Run"
RUN_HYBRID = BUILD / "RunHybrid"
ELF_INPUT = BUILD / "elf-input"
GAME = ROOT / "Game" / "PPSA21567-app"
TITLE_ID = "PPSA21567"
TESTED_VERSION = "01.019.000"


def log(message: str) -> None:
    print(message, flush=True)


def fail(message: str) -> "NoReturn":
    raise SystemExit(message)


def find_relinker() -> Path:
    for candidate in (BUILD / "anyps5-hybrid" / "core" / "relinker" / "relinker",
                      BUILD / "anyps5" / "core" / "relinker" / "relinker"):
        if candidate.is_file():
            return candidate
    fail(f"relinker not found under {BUILD}; run Tools/linux/build-anyps5.sh first")


def find_libs() -> Path:
    for libs in (BUILD / "anyps5-hybrid" / "core" / "libs" / "libs",
                 BUILD / "anyps5" / "core" / "libs" / "libs"):
        if libs.is_dir():
            return libs
    fail(f"system libraries not found under {BUILD}; run Tools/linux/build-anyps5.sh first")


def host_needs_to_intel() -> bool:
    """The relinker lowers AMD-only instructions (SSE4A, CLZERO) when asked."""
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    for line in text.splitlines():
        if line.startswith("flags"):
            flags = set(line.split(":", 1)[1].split())
            return not {"sse4a", "clzero"}.issubset(flags)
    return True


def read_param(game: Path) -> dict:
    param = game / "sce_sys" / "param.json"
    if not param.is_file():
        fail(f"{param} is missing: this is not a decrypted PPSA21567 dump")
    try:
        data = json.loads(param.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"cannot read {param}: {exc}")
    if data.get("titleId") != TITLE_ID:
        fail(f"{param}: titleId is {data.get('titleId')!r}, expected {TITLE_ID!r}")
    return data


def validate_game(game: Path) -> dict:
    game = game.expanduser().resolve()
    if not game.is_dir():
        fail(f"game folder not found: {game}")
    for required in ("eboot.bin", "sce_module", "sce_sys"):
        if not (game / required).exists():
            fail(f"{game} has no {required}; point --game at the extracted PPSA21567-app folder")
    param = read_param(game)
    log(f"== {TITLE_ID} {param.get('contentVersion', 'unknown version')} at {game}")
    return param


def unwrap(game: Path) -> None:
    unwrap_tool = ANYPS5 / "tools" / "unwrap_self.py"
    if not unwrap_tool.is_file():
        fail(f"missing {unwrap_tool}; run Tools/linux/prepare-anyps5.sh")
    ELF_INPUT.mkdir(parents=True, exist_ok=True)
    modules = ELF_INPUT / "sce_module"
    modules.mkdir(parents=True, exist_ok=True)

    log("== unwrapping eboot.bin")
    subprocess.run([sys.executable, "-I", str(unwrap_tool), str(game / "eboot.bin"),
                    str(ELF_INPUT / "eboot.elf")], check=True)

    originals = sorted((game / "sce_module").glob("*.prx"))
    for source in originals:
        if source.name.endswith(".guest.prx"):
            continue
        target = modules / source.name
        log(f"== unwrapping sce_module/{source.name}")
        subprocess.run([sys.executable, "-I", str(unwrap_tool), str(source), str(target)],
                       check=True)


def link_or_copy(source: Path, target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink(missing_ok=True)
    elif target.is_dir():
        shutil.rmtree(target)
    if source.is_dir():
        target.symlink_to(source, target_is_directory=True)
    else:
        target.symlink_to(source)


def make_app0(game: Path, run: Path) -> None:
    """Give the title an app0 that does not write converted modules into the dump."""
    game = game.resolve()
    app0 = run / "app0"
    # Never rebuild into the game source itself, even through a symlink.
    target_path = app0.resolve()
    if target_path == game or target_path in game.parents or game in target_path.parents:
        fail("The game source and generated app0 directory must not overlap.")
    if app0.is_symlink():
        app0.unlink()
    app0.mkdir(parents=True, exist_ok=True)

    entries = list(game.iterdir())
    names = {entry.name for entry in entries}
    # Entries from a previous source that no longer exist must not be read
    # from the old dump. Only remove stale symlinks owned by this layout.
    for old in app0.iterdir():
        if old.name not in names and old.is_symlink():
            old.unlink()

    for entry in entries:
        target = app0 / entry.name
        if entry.name == "sce_module":
            continue  # copied below so the relinker can write the guest modules here
        if entry.name == "sce_sys":
            if target.exists() or target.is_symlink():
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            shutil.copytree(entry, target)
            continue
        link_or_copy(entry, target)

    modules = app0 / "sce_module"
    if modules.exists() or modules.is_symlink():
        if modules.is_dir() and not modules.is_symlink():
            shutil.rmtree(modules)
        else:
            modules.unlink()
    shutil.copytree(game / "sce_module", modules)


def relink(game: Path, run: Path, hybrid: bool) -> None:
    relinker = find_relinker()
    libs = find_libs()
    run.mkdir(parents=True, exist_ok=True)
    make_app0(game, run)

    target = run / "AstroBot"
    command = [str(relinker), "--registry"]
    if host_needs_to_intel():
        log("== host lacks SSE4A/CLZERO; lowering AMD-only instructions (--to-intel)")
        command.append("--to-intel")
    command += [str(ELF_INPUT / "eboot.elf"), str(target)]
    log(f"== relinking to {target}")
    subprocess.run(command, check=True)

    out_libs = run / "libs"
    out_libs.mkdir(parents=True, exist_ok=True)
    for item in libs.iterdir():
        if item.is_file() and item.suffix in (".prx", ".so"):
            shutil.copy2(item, out_libs / item.name)

    for directory in ("_sd_mem", "_trophy"):
        (run / directory).mkdir(exist_ok=True)

    if not hybrid:
        log("== stock AnyPS5 runtime laid out; pass --hybrid after the Kyty bridge is built")


def cmd_check(args: argparse.Namespace) -> int:
    validate_game(Path(args.game))
    find_relinker()
    find_libs()
    log(f"== relinker: {find_relinker()}")
    log(f"== libs:     {find_libs()}")
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    game = Path(args.game).expanduser().resolve()
    param = validate_game(game)
    if args.hybrid:
        if not (RUN / "AstroBot").is_file():
            fail("Build/Run/AstroBot is missing; run 'setup' without --hybrid first")
        linked_eboot = RUN / "app0" / "eboot.bin"
        if not linked_eboot.is_file() or linked_eboot.resolve() != (game / "eboot.bin").resolve():
            fail("The base runtime belongs to a different or moved dump; run 'setup' without --hybrid for this game folder first.")
        subprocess.run([sys.executable, str(ROOT / "Tools" / "linux" / "make-run-hybrid.py")],
                       check=True)
        subprocess.run([sys.executable, str(ROOT / "Tools" / "linux" / "patch_game.py"),
                        "--run", str(RUN_HYBRID), "--game", str(game)], check=True)
    else:
        unwrap(game)
        relink(game, RUN, False)
    log(f"== done ({param.get('contentVersion', 'unknown')})")
    return 0


def configure_hybrid_cache(env: dict[str, str]) -> None:
    """Use the patched Kyty cache title fallback when running without its loader."""
    if env.get("ASTROHYBRID_SHADER_CACHE") == "0":
        # In the hybrid there is no Kyty title metadata. An empty fallback ID
        # disables the normal persisted driver cache rather than deleting files.
        env["ASTROHYBRID_CACHE_TITLE_ID"] = ""
        env["KYTY_PROGRAM_CACHE"] = "0"
        env["KYTY_SHADER_PRECOMPILE"] = "0"
        env["KYTY_PIPELINE_JOURNAL"] = "0"
        env["KYTY_PIPELINE_LIST"] = "0"
        env["KYTY_PIPELINE_LIST_PREPARE"] = "0"
    else:
        env.setdefault("ASTROHYBRID_CACHE_TITLE_ID", TITLE_ID)


def cmd_run(args: argparse.Namespace) -> int:
    run = RUN_HYBRID if args.hybrid else RUN
    binary = run / (args.exe or "AstroBot")
    if not binary.is_file():
        fail(f"{binary} is missing; run 'astrohybrid.py setup' first")
    if args.direct_audio:
        helper = ROOT / "Tools" / "linux" / "route-audio.py"
        if helper.is_file():
            command = [sys.executable, str(helper), "--quiet"]
            if args.audio_sink:
                command += ["--sink", args.audio_sink]
            try:
                subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            except OSError:
                pass
    env = os.environ.copy()
    if args.hybrid:
        env.setdefault("APS5_GPU_ENGINE", "kyty")
        env.setdefault("APS5_HOST_IMPORT_MIB", "11264")
        env.setdefault("KYTY_GPU_HOST_MODULE", "libs/libAstroHybridHost.prx")
        env.setdefault("KYTY_GPU_WIDTH", "1920")
        env.setdefault("KYTY_GPU_HEIGHT", "1080")
        # Give the Kyty command-processor thread a physical core of its own (Linux patch 0002):
        # ~+11% in Sky Garden, which is bound by that thread. KYTY_CPU_RESERVE=off (or --env) opts out.
        env.setdefault("KYTY_CPU_RESERVE", "cp")
        # int22 Astro Bot: proactively publish recurrent GPU-written pages.
        env.setdefault("KYTY_READBACK_EAGER_WRITES", "1")
        env.setdefault("KYTY_READBACK_EAGER_PAGES", "256")
        # Run Kyty's upload DMA on an async compute queue (Linux patch 0004): RADV exposes no
        # transfer-only queue, so it was off on AMD. ~+7% at 4K. KYTY_UPLOAD_DMA_COMPUTE=0 (or --env) opts out.
        env.setdefault("KYTY_UPLOAD_DMA_COMPUTE", "1")
        # The command processor takes the render lock around every draw: with the asymmetric lock
        # (Linux: membarrier, Kyty patch 0017) its side is a plain store. ~+1.4% in Sky Garden, Pro
        # mode, which is bound by that thread. KYTY_RENDER_LOCK_ASYMMETRIC=0 (or --env) opts out.
        env.setdefault("KYTY_RENDER_LOCK_ASYMMETRIC", "1")
        # 128 draws prepared ahead instead of 32: the slow preparations finish before the command
        # processor reaches them (its wait for them 1.18 -> 0.87 ms per frame, ~+1.3%).
        env.setdefault("KYTY_DRAW_PREP_WINDOW", "128")
        # Verified AstroHybrid / RADV zero-quality-loss fast paths.
        env.setdefault("KYTY_UFFD_WP", "1")
        env.setdefault("ASTROHYBRID_VIDEO_PACING", "1")
        env.setdefault("ASTROHYBRID_LOW_LATENCY", "slack")
        env.setdefault("ASTROHYBRID_OPT_1", "1")
        env.setdefault("ASTROHYBRID_COMMIT_EPOCH_FASTPATH", "1")
        env.setdefault("KYTY_HOST_FTZ_INPUTS", "1")
        env.setdefault("radv_disable_dcc_stores", "true")
        env.setdefault("RADV_PERFTEST", "gewave32")
        # The DualSense trigger-effect state AnyPS5's libScePad computes from the game's effect and
        # the trigger's travel (patch 0024). Astro Bot ignores trigger actions while the state reads 0
        # (the frog gloves' punch, for one), and the library answers 0 unless this is 1. The Windows
        # launchers set it (AppSettings.TriggerState, on by default); APS5_PAD_TRIGGER_STATE=0 opts out.
        env.setdefault("APS5_PAD_TRIGGER_STATE", "1")
        # Kyty's engine preset (Jetsku int21 u59-preset.json), which the Windows launcher puts into
        # every game's environment: without it Kyty runs on its code defaults (no CP recorder or
        # sequencer thread, no draw runs), about half the frame rate in Sky Garden (30 vs 60 FPS,
        # 2026-11-29). Variables already set (and --env) win; ASTROHYBRID_KYTY_PRESET=0 skips it.
        if env.get("ASTROHYBRID_KYTY_PRESET", "1") != "0":
            for preset in (run / "u59-preset.json",
                           ROOT / "Tools" / "KytyPS5-jetsku" / "tools" / "u59-preset.json"):
                if preset.is_file():
                    for name, value in json.loads(preset.read_text(encoding="utf-8")).items():
                        env.setdefault(name, value)
                    log(f"== Kyty preset: {preset}")
                    break
    for name, value in args.env:
        env[name] = value
    if args.hybrid:
        # Pro mode renders 1920x1080 and PSSR (FSR) upscales it to 3840x2160, as on the console: the
        # game's fixed-resolution level 0 (Kyty patch 0019). Left to its dynamic resolution the game
        # raises the render size with the GPU's headroom (2432x1368 to 3328x1872 in Sky Garden). Fixed:
        # 62 -> 67 rendered fps with frame generation at 3840x2160, 71.5 -> 73 without (FSR 4, uncapped).
        # ASTROHYBRID_RENDER_LEVEL=auto (or --env) restores the dynamic resolution; 1-4 pick 2432x1368,
        # 2432x1368, 3328x1872 or 3840x2160. Base mode keeps its dynamic resolution: its level 0 is
        # upscaled to 2432x1368 only.
        if env.get("ASTROHYBRID_PRO") == "1":
            env.setdefault("ASTROHYBRID_RENDER_LEVEL", "0")
        configure_hybrid_cache(env)
    log(f"== launching {binary}" + (" (hybrid)" if args.hybrid else ""))
    # Negative niceness (higher priority) needs privileges; without them the game
    # still runs, just at the normal level.
    increment = {"abovenormal": -5, "high": -10}.get(args.priority)
    if increment is not None:
        try:
            os.nice(increment)
        except OSError as error:
            log(f"== could not raise priority to {args.priority} ({error}); continuing at the current level")
    os.chdir(run)
    os.execve(binary, [str(binary), *args.extra], env)


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--game", default=str(GAME), help="extracted PPSA21567-app folder")
    parser.add_argument("--hybrid", action="store_true", help="use the Kyty bridge runtime")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="validate the dump and build outputs")
    add_common(p_check)
    p_check.set_defaults(func=cmd_check)

    p_setup = sub.add_parser("setup", help="unwrap and relink the title")
    add_common(p_setup)
    p_setup.set_defaults(func=cmd_setup)

    p_run = sub.add_parser("run", help="launch the converted title")
    add_common(p_run)
    p_run.add_argument("--env", nargs=2, action="append", default=[], metavar=("NAME", "VALUE"))
    p_run.add_argument("--direct-audio", action="store_true",
                       help="route the game's stream to the default sink, bypassing filter chains")
    p_run.add_argument("--audio-sink", default="", help="PipeWire sink name for --direct-audio")
    p_run.add_argument("--exe", default="AstroBot",
                       help="runtime variant to launch (AstroBot, AstroBot-NonRT, AstroBot-Ultrawide, ...)")
    p_run.add_argument("--priority", choices=("normal", "abovenormal", "high"), default="normal",
                       help="raise the game's scheduling priority (abovenormal/high may need privileges)")
    p_run.add_argument("extra", nargs=argparse.REMAINDER)
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
