import os
import sys
import types
import logging
import argparse
import traceback
from pathlib import Path

import pandas as pd

from spa import utils

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

DETAILS_STAR_FILE       = "class3d_stack_filter_details.star"
PARTICLES_STAR_FILE     = "particles.star"       # output file: filtered particle stack
SUGGEST_NEXT_CYCLE_FILE = "suggest_next_cycle"   # output file: request another filtering cycle

def keep_all(context:types.SimpleNamespace) -> tuple[set[str], bool, dict]:
    """
    Placeholder.

    Parameters
    ----------
    context : types.SimpleNamespace
        stack       : the particle stack to filter: "Select/jobNNN/particles.star"
        class3d_job : the Class3D job folder      : "Class3D/jobNNN/"
        this_job    : this External job's folder  : "External/jobNNN/"

    Returns
    -------
    particles_to_drop : set[str]
        The rlnImageName of every particle to drop
    suggest_next_cycle : bool
        Whether the rule suggests another cycle
    data : dict
        Information to be recorded in the details star file: {"dropped_class": 3}
    """
    particles_to_drop  = set()
    suggest_next_cycle = True
    data               = {}
    return particles_to_drop, suggest_next_cycle, data

def run(in_parts:str, class3d_job:str, this_job:str) -> str:
    # 1. guards and validation
    if os.path.exists(this_job + SUGGEST_NEXT_CYCLE_FILE): # an ealier run request for another cycle
        os.remove(this_job + SUGGEST_NEXT_CYCLE_FILE)
    if utils.relion.get_job_type(class3d_job) != "relion.class3d":
        raise ValueError(f"{class3d_job}job.star is not a Class3D job.star (_rlnJobTypeLabel relion.class3d)")
    if not os.path.isfile(in_parts):
        raise ValueError(f"--in_parts {in_parts}: no such file")

    # 2. apply the rule to decide which particles to drop
    rule = keep_all # the only rule for now
    context = types.SimpleNamespace(stack=in_parts, class3d_job=class3d_job, this_job=this_job)
    logger.info(f"Filtering {in_parts} with {rule.__name__}")
    particles_to_drop, suggest_next_cycle, data = rule(context)

    # 3. filter and write the star file
    n_particles_total, n_particles_kept = utils.star.filter_rows(in_parts, this_job + PARTICLES_STAR_FILE, "particles", "rlnImageName", particles_to_drop)
    n_particles_dropped = n_particles_total - n_particles_kept
    if n_particles_total == 0:
        raise ValueError(f"{in_parts}: no particles (data_particles with rlnImageName)")
    if n_particles_kept == 0:
        raise ValueError(f"{rule.__name__} dropped every particle of {in_parts}")
    if n_particles_dropped < len(particles_to_drop):
        logger.warning(f"Of the {len(particles_to_drop)} particles to drop, {len(particles_to_drop) - n_particles_dropped} are not in {in_parts}")

    # 4. output files
    # details star file: information and metrics from the rule
    table_stack_filter_general = pd.DataFrame([{"class3d_job"        : class3d_job,
                                                 "in_parts"           : in_parts,
                                                 "rule"               : rule.__name__,
                                                 "n_particles_total"  : n_particles_total,
                                                 "n_particles_dropped": n_particles_dropped,
                                                 "n_particles_kept"   : n_particles_kept,
                                                 "suggest_next_cycle" : int(suggest_next_cycle),
                                                 **data}])
    utils.star.write_tables(this_job + DETAILS_STAR_FILE, {"stack_filter_general": table_stack_filter_general})

    # particles star file: filtered stack
    utils.relion.write_output_nodes(this_job, {this_job + PARTICLES_STAR_FILE: "ParticleGroupMetadata.star.relion"})

    # suggest next cycle
    if suggest_next_cycle:
        Path(this_job + SUGGEST_NEXT_CYCLE_FILE).touch()

    logger.info(f"Done! {n_particles_total} particles in total, {n_particles_dropped} dropped, {n_particles_kept} kept; "
                f"{'next cycle suggested' if suggest_next_cycle else 'no next cycle suggested'}")
    return "SUCCESS"

if __name__ == "__main__":
    ### 1. CLI setup ###
    parser = argparse.ArgumentParser(description=("Filter a particle stack after a Class3D job.\n"), formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--o", "--output-dir", type=str, required=True, help="The External job's folder: RELION passes External/jobNNN/")
    parser.add_argument("--in_parts",          type=str, required=True, help="The particle stack to clean, e.g. the one the Class3D job used")
    parser.add_argument("--class3d_job",       type=str, required=True, help="The Class3D job folder, e.g. Class3D/job050/")

    try:
        args, _ = parser.parse_known_args() # RELION also passes --j; unknown options are ignored
    except SystemExit as error:
        error_parser = argparse.ArgumentParser(add_help=False)
        error_parser.add_argument("--o", "--output-dir")
        o = error_parser.parse_known_args()[0].o
        if error.code and o: # --help exits with 0
            utils.relion.write_exit_file(utils.relion.get_job_folder(o), "FAILURE")
        raise

    utils.log.configure_logging(verbose=True, stream=sys.stdout)

    ### 2. MAIN ###
    this_job    = utils.relion.get_job_folder(args.o)
    try:
        class3d_job = utils.relion.get_job_folder(args.class3d_job)
        status = run(args.in_parts, class3d_job, this_job)
    except Exception:
        traceback.print_exc()
        status = "FAILURE"
    utils.relion.write_exit_file(this_job, status)
    sys.exit(0 if status == "SUCCESS" else 1)


