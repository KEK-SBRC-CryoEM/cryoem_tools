import os
import glob
import json
import shutil
import logging
import argparse
import subprocess
from pathlib import Path

from spa import utils

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

INVALID = "<INVALID>"

def schemer_call(schemer:str, *args:str) -> None:
    result = subprocess.run([schemer, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    logger.info(result.stdout.strip())
    result.check_returncode()

def unlock(scheme:str) -> None:
    """Remove the lock that relion_schemer --copy leaves on the scheme it copied."""
    lock = Path(f".relion_lock_scheme_{scheme}")
    if lock.exists():
        shutil.rmtree(lock)

def run(plans:list[dict], schemer:str="relion_schemer") -> tuple[dict, dict]:
    # 1. checks
    invalid = [f"{plan['scheme']}: {name}" for plan in plans for name, value in plan["settings"].items() if value == INVALID]
    if invalid:
        raise ValueError(f"not computed by css_parameters: {', '.join(invalid)}")
    for template in sorted({plan["copy_of"] for plan in plans}):
        jobs = utils.star.read_table(Path("Schemes", template, "scheme.star"), "scheme_jobs")
        if not jobs.empty and (jobs.iloc[:, 3] == "1").any():                        # 4th column: the job has started
            raise RuntimeError(f"{template} has already run: its copies would inherit that state")
        if Path(f".relion_lock_scheme_{template}").exists():
            raise RuntimeError(f"{template} is locked: another relion_schemer may be using it (.relion_lock_scheme_{template})")
    schemes = [plan["scheme"] for plan in plans]
    if len(set(schemes)) < len(schemes):
        raise ValueError(f"two plans for the same copy: {', '.join(schemes)}")
    existing = [scheme for scheme in schemes if Path("Schemes", scheme).exists()]
    if existing:
        raise FileExistsError(f"already in Schemes/: {', '.join(existing)}; remove them first")

    # 2. copy then sets its value
    made = []
    try:
        for plan in plans:
            made.append(plan)
            schemer_call(schemer, "--scheme", plan["copy_of"], "--copy", f"Schemes/{plan['scheme']}/")
            unlock(plan["copy_of"])                                                   # --copy leaves it behind: the next copy would fail
            for name, value in plan["settings"].items():
                schemer_call(schemer, "--scheme", plan["scheme"], "--set_var", name, "--value", str(value), "--original_value", str(value))
    except Exception:
        for plan in made:
            shutil.rmtree(Path("Schemes", plan["scheme"]), ignore_errors=True)
            unlock(plan["scheme"])
            unlock(plan["copy_of"])
        raise

    values = {"copies": {plan["scheme"]: {"copy_of": plan["copy_of"], "settings": plan["settings"]} for plan in plans}}
    data   = {}
    return values, data

if __name__ == "__main__":
    ### 1. CLI setup ###
    parser = argparse.ArgumentParser(
        description=(),
        formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--plans",   type=str, required=True, nargs="+", help="css_parameters records (JSON), or patterns that match them, e.g. \"tomato/css/*/css_parameters/css_parameters.json\"")
    parser.add_argument("--schemer", type=str, default="relion_schemer", help="relion_schemer to run (default: the one on PATH)")

    args = utils.cli.init_cli(__myname__, parser) # check the docstring for complete behavior; args.output_path is the resolved run directory

    ### 2. I/O DEFINITION ###
    inputs  = {"plans"  : sorted(path for pattern in args.plans for path in glob.glob(pattern)), # in order: _vol001, _vol002, ...
               "schemer": args.schemer,
    }
    outputs = {"copies": ..., # per copy: copy_of, and the settings set
    }

    ### 3. PREPROCESSING ###
    if not inputs["plans"]:
        raise FileNotFoundError(f"no plan matches {' '.join(args.plans)}")
    plans = []
    for path in inputs["plans"]:
        with open(path) as file:
            settings = json.load(file)["output"]
        if "copy_of" not in settings:
            raise ValueError(f"{path}: not the plan of a copy (css_parameters without --copy_of)")
        plans.append({"scheme": settings.pop("scheme"), "copy_of": settings.pop("copy_of"), "settings": settings})

    ### 4. MAIN ###
    logger.info(f"Setting up {len(plans)} copies in Schemes/...")
    values, _ = run(plans, inputs["schemer"])
    outputs.update(values)

    ### 5. POSTPROCESSING ###
    # save I/O
    utils.output.print_and_save({"input":inputs, "output":outputs},
                                print_as="json" if args.json else "yaml",
                                filepath=os.path.join(args.output_path, __myname__) if args.output_path else None)
    logger.info("Exiting...")
    logger.info("-"*40)
