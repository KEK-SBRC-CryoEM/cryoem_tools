import os
import shutil
import logging
import argparse
import subprocess
from pathlib import Path

from spa import utils

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

def run(template:str, copy:str, schemer:str="relion_schemer") -> tuple[dict, dict]:
    copy_dir = Path("Schemes", copy)
    if copy_dir.exists():
        raise FileExistsError(f"{copy_dir} already exists: remove it, or choose another name")

    # 1. copy the template
    result = subprocess.run([schemer, "--scheme", template, "--copy", f"{copy_dir}/"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    logger.info(result.stdout.strip())
    result.check_returncode()

    # 2. remove lock
    lock = Path(f".relion_lock_scheme_{template}")
    if lock.exists():
        shutil.rmtree(lock)

    values = {"scheme"    : copy,
              "scheme_dir": f"{copy_dir}/"}
    data   = {}
    return values, data

if __name__ == "__main__":
    ### 1. CLI setup ###
    parser = argparse.ArgumentParser(
        description=(
            "Copy a CS-Schemes scheme with relion_schemer.\n"
            "Run it from the RELION project folder.\n"
            "Usage: \n"
            "\t python css_copy_scheme.py --template 060_CSS_Clean_Stack_3D --copy 060_CSS_Clean_Stack_3D_vol001"
        ),
        formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--template", type=str, required=True,             help="The scheme to copy, e.g. 060_CSS_Clean_Stack_3D")
    parser.add_argument("--copy",     type=str, required=True,             help="The name of the copy, e.g. 060_CSS_Clean_Stack_3D_vol001")
    parser.add_argument("--schemer",  type=str, default="relion_schemer",  help="relion_schemer")

    args = utils.cli.init_cli(__myname__, parser) # check the docstring for complete behavior; args.output_path is the resolved run directory

    ### 2. I/O DEFINITION ###
    inputs  = {"template": args.template,
               "copy"    : args.copy,
               "schemer" : args.schemer,
    }
    outputs = {"scheme"    : ..., # the copy's name
               "scheme_dir": ..., # Schemes/<copy>/
    }

    ### 3. MAIN ###
    logger.info(f"Copying Schemes/{inputs['template']}/ to Schemes/{inputs['copy']}/...")
    values, _ = run(inputs["template"], inputs["copy"], inputs["schemer"])
    outputs.update(values)

    ### 4. POSTPROCESSING ###
    # save I/O
    utils.output.print_and_save({"input":inputs, "output":outputs},
                                print_as="json" if args.json else "yaml",
                                filepath=os.path.join(args.output_path, __myname__) if args.output_path else None)
    logger.info("Exiting...")
    logger.info("-"*40)