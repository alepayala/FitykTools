#!/usr/bin/env python3
"""Run a FitykTools batch fit from the command line, without the Fityk GUI.

Loads every spectrum of a folder into cfityk (Fityk's console program),
applies a starting model to the first one and runs FitykTools.lua, which
fits the whole series and writes the parameter report - exactly as it does
when executed from the GUI.

    python fityk_batch.py C:\\data\\raman
    python fityk_batch.py C:\\data\\raman --pattern "*.dat" --model peaks.fit

What the data folder must contain:
  - the spectra (default pattern: *.txt)
  - the starting model, by default 'model.fit', in one of two forms:
      * a Fityk session saved from the GUI (Session > Save Session) with
        the model built on the first spectrum - only the model is taken
        from it, the data is always read from the files; or
      * a plain Fityk script that builds the model on @0, e.g.
            @0: guess Linear
            @0: F += Lorentzian(height=~30000, center=~325, hwhm=~1.5)
  - optionally 'fityk_config.lua' (fitting region, report options, ...)
"""

import argparse
import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
SESSION_MARKER = "variables and functions"
LOG_NAME = "fityk_batch.log"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a FitykTools batch fit in cfityk, from the command line.")
    parser.add_argument("folder", help="Folder with the spectra (and model.fit / fityk_config.lua)")
    parser.add_argument("-p", "--pattern", action="append", default=None,
                        help='Spectra to load, e.g. "*.dat". Can be repeated. Default: *.txt')
    parser.add_argument("-x", "--exclude", action="append", default=[],
                        help="File name pattern to leave out. Can be repeated.")
    parser.add_argument("-m", "--model", default="model.fit",
                        help="Starting model: a saved Fityk session or a Fityk script (default: model.fit)")
    parser.add_argument("--cfityk", default=None, help="Path to the cfityk executable")
    parser.add_argument("--tools", default=str(SCRIPT_DIR / "FitykTools.lua"),
                        help="Path to FitykTools.lua (default: next to this script)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Show the complete cfityk output (it always goes to the log file)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the Fityk script that would be run, and stop")
    return parser.parse_args()


def find_cfityk(requested: Optional[str]) -> Path:
    candidates: List[Path] = []
    if requested:
        candidates.append(Path(requested).expanduser())
    else:
        found = shutil.which("cfityk")
        if found:
            candidates.append(Path(found))
        for var in ("ProgramFiles(x86)", "ProgramFiles", "ProgramW6432"):
            base = os.environ.get(var)
            if base:
                candidates.append(Path(base) / "Fityk" / "cfityk.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "cfityk was not found. Install Fityk or give its location with --cfityk "
        '(e.g. --cfityk "C:\\Program Files (x86)\\Fityk\\cfityk.exe").')


def natural_key(name: str) -> List[object]:
    """Sort key that orders 'T20K' before 'T100K' (numbers by value)."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def report_stem(folder: Path) -> str:
    """Stem of the configured report file, so earlier reports are not loaded as spectra."""
    config = folder / "fityk_config.lua"
    if config.is_file():
        try:
            text = config.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            text = ""
        match = re.search(r'^[ \t]*report_output_file\s*=\s*"([^"]+)"', text, re.MULTILINE)
        if match:
            return Path(match.group(1)).stem
    return "parameters_report"


def find_spectra(folder: Path, patterns: List[str], excludes: List[str], model: Path) -> List[Path]:
    stem = report_stem(folder).lower()
    files = []
    for entry in folder.iterdir():
        if not entry.is_file():
            continue
        name = entry.name
        if not any(fnmatch.fnmatch(name.lower(), pattern.lower()) for pattern in patterns):
            continue
        if any(fnmatch.fnmatch(name.lower(), pattern.lower()) for pattern in excludes):
            continue
        # Never load our own inputs/outputs as spectra.
        if entry.resolve() == model.resolve() or name == LOG_NAME or name.lower() == "fityk_config.lua":
            continue
        if name.lower().startswith(stem) or entry.suffix.lower() in {".xy", ".fit", ".lua", ".png", ".log"}:
            continue
        files.append(entry)
    return sorted(files, key=lambda path: natural_key(path.name))


def fityk_path(path: Path) -> str:
    text = str(path).replace("\\", "/")
    if "'" in text:
        raise ValueError(f"Fityk cannot read paths containing an apostrophe: {text}")
    return text


def model_commands(model: Path, n_datasets: int) -> List[str]:
    """Fityk commands that build the starting model.

    A session file saved by Fityk embeds the data points and all settings;
    only its custom function definitions, variables, functions and model
    assignments are used. Any other file is executed as it is.
    """
    text = model.read_text(encoding="utf-8-sig", errors="replace")
    if SESSION_MARKER not in text:
        return [f"exec '{fityk_path(model)}'"]

    commands: List[str] = []
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        header = re.match(r"#\s*-+\s*(.*?)\s*-+\s*$", line)
        if header:
            section = header.group(1).lower()
            continue
        if not line or line.startswith("#"):
            continue
        if "defines" in section and line.startswith("define "):
            commands.append(line)
        elif section == SESSION_MARKER:
            commands.append(line)
        elif section == "models":
            match = re.match(r"@(\d+)\s*:", line)
            if match and int(match.group(1)) < n_datasets:
                commands.append(line)
    if not any(re.match(r"@\d+\s*:\s*F\s*=", command) for command in commands):
        raise ValueError(f"No model was found in the session file '{model.name}'. "
                         "Build the model on the first spectrum before saving the session.")
    return commands


def build_script(spectra: List[Path], model: Path, tools: Path) -> str:
    lines = [f"@+ < '{fityk_path(path)}'" for path in spectra]
    lines += model_commands(model, len(spectra))
    lines.append(f"exec '{fityk_path(tools)}'")
    return "\n".join(lines) + "\n"


def run(cfityk: Path, script: str, folder: Path, tools: Path, verbose: bool) -> int:
    log_path = folder / LOG_NAME
    handle = tempfile.NamedTemporaryFile("w", suffix=".fit", delete=False, encoding="utf-8")
    try:
        handle.write(script)
        handle.close()
        # cfityk runs inside the data folder, so FitykTools finds the
        # fityk_config.lua there and relative output names land there too.
        process = subprocess.Popen(
            [str(cfityk), "-n", "-q", handle.name], cwd=str(folder),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        warnings = errors = 0
        in_tools = False
        assert process.stdout is not None
        with log_path.open("w", encoding="utf-8") as log:
            for raw in process.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                log.write(line + "\n")
                is_error = bool(re.match(r"(\[ERROR\]|Error|Syntax error|.*\bLua Error)", line))
                if line.startswith("[WARN]"):
                    warnings += 1
                if is_error:
                    errors += 1
                if not in_tools and tools.name in line and "exec" in line:
                    in_tools = True
                    continue
                if verbose or is_error or (in_tools and line.strip()):
                    print(line, flush=True)
        code = process.wait()
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass

    print()
    print(f"cfityk finished: {warnings} warning(s), {errors} error(s). Full output: {log_path}")
    if code != 0:
        print(f"cfityk exit code: {code}")
    return 1 if (errors or code != 0) else 0


def main() -> int:
    args = parse_args()
    folder = Path(args.folder).expanduser().resolve()
    if not folder.is_dir():
        raise FileNotFoundError(f"Folder not found: {folder}")

    tools = Path(args.tools).expanduser().resolve()
    if not tools.is_file():
        raise FileNotFoundError(f"FitykTools.lua not found: {tools}")

    model = Path(args.model).expanduser()
    if not model.is_absolute():
        model = folder / model
    if not model.is_file():
        raise FileNotFoundError(
            f"Starting model not found: {model}\n"
            "Create it once: in the Fityk GUI load the first spectrum, build the model and use\n"
            "Session > Save Session, saving it as 'model.fit' in the data folder\n"
            "(or write a Fityk script that builds the model on @0).")

    patterns = args.pattern or ["*.txt"]
    spectra = find_spectra(folder, patterns, args.exclude, model)
    if not spectra:
        raise FileNotFoundError(f"No spectra matching {', '.join(patterns)} in {folder}")

    script = build_script(spectra, model, tools)
    if args.dry_run:
        print(script, end="")
        return 0

    cfityk = find_cfityk(args.cfityk)
    print(f"Folder : {folder}")
    print(f"Spectra: {len(spectra)} file(s), {spectra[0].name} ... {spectra[-1].name}")
    print(f"Model  : {model.name}")
    if not (folder / "fityk_config.lua").is_file():
        print("Note   : no fityk_config.lua in the data folder; the one next to FitykTools.lua (or the defaults) is used.")
    print()
    return run(cfityk, script, folder, tools, args.verbose)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # consoles that cannot print every character
        except (AttributeError, ValueError):
            pass
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
