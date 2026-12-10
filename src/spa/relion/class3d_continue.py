import os
import sys
import logging
import argparse
import traceback
from pathlib import Path

import numpy as np
import pandas as pd

from spa import utils

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

DETAILS_STAR_FILE = "class3d_continue_details.star"

def calculate_offset_values(factor:float, n_cycles:int, range_default:float, step_default:float, factor_step:float) -> list[tuple[float, float]]:
    factors = np.maximum(1, np.round(factor / factor_step ** np.arange(n_cycles)))
    return [(range_default * factor_k, step_default * factor_k) for factor_k in factors.tolist()]

def prepare_continue_information(class3d_job:str, n_cycles:int, cycle_iterations:int, offsets:list[tuple[float, float]]) -> pd.DataFrame:
    first_iteration_entries = [1 + k * cycle_iterations   for k in range(n_cycles)]
    last_iteration_entries  = [(k + 1) * cycle_iterations for k in range(n_cycles)]
    output_file_entries     = [f"{class3d_job}run_it{last:03d}_optimiser.star" for last in last_iteration_entries]
    input_file_entries      = ["-"] + output_file_entries[:-1] # continue from last cycle output file; cycle 0: the class3d job's own run

    return pd.DataFrame({"cycle"          : range(n_cycles),
                         "first_iteration": first_iteration_entries,
                         "last_iteration" : last_iteration_entries,
                         "input_file"     : input_file_entries,                           # fn_cont: the previous output file
                         "offset_range"   : [offset_range for offset_range, _ in offsets],
                         "offset_step"    : [offset_step for _, offset_step in offsets],
                         "output_file"    : output_file_entries,                          # run_itNNN_optimiser.star of the last iteration
                         "status"         : "pending"})                                   # pending, running, done, failure, or aborted

def write_continue_information(filepath:str, table_continue_general:pd.DataFrame, table_continue_cycles:pd.DataFrame) -> None:
    """
    Write the details STAR file with two tables:
      data_continue_general: class3d_job, n_continues, cycle_iterations, current_cycle
      data_continue_cycles:  one row per cycle: cycle, first_iteration, last_iteration, input_file, offset_range, offset_step, output_file, status
    """
    utils.star.write_tables(filepath, {"continue_general": table_continue_general,
                                       "continue_cycles" : table_continue_cycles})

def run_cycle(pipeliner:str, this_job:str, class3d_job:str, row:pd.Series, schedule:str) -> str:
    options = {"nr_iter": str(row.last_iteration), "offset_range": f"{row.offset_range:g}", "offset_step": f"{row.offset_step:g}"}
    logger.info(f"Cycle {row.cycle}: continue from {row.input_file} to iteration {row.last_iteration}")

    status = utils.relion.continue_refine_job(pipeliner, class3d_job, row.input_file, options, schedule, abort_from=this_job) # wait until exit
    if status == "SUCCESS" and not os.path.exists(row.output_file):
        logger.info(f"Cycle {row.cycle} finished, but {row.output_file} does not exist")
        status = "FAILURE"
    return status

def run(class3d_job:str, this_job:str, pipeliner:str, n_continues:int, cycle_iterations:int, offset_factor:float|None, offset_range_default:float, offset_step_default:float, offset_factor_step:float) -> str:
    # 1. Guards and validation
    if utils.relion.get_job_type(class3d_job) != "relion.class3d":
        raise ValueError(f"{class3d_job}job.star is not a Class3D job.star (_rlnJobTypeLabel relion.class3d)")
    if n_continues < 0 or cycle_iterations < 1:
        raise ValueError(f"--n_continues must be ≥ 0 and --cycle_iterations ≥ 1, got {n_continues} and {cycle_iterations}")
    if offset_factor is not None and np.round(offset_factor) < 1:
        raise ValueError(f"--offset_factor must be ≥ 1, got {offset_factor:g}")
    if offset_range_default <= 0 or offset_step_default <= 0 or offset_factor_step <= 0:
        raise ValueError(f"--offset_range_default, --offset_step_default and --offset_factor_step must be > 0, "
                         f"got {offset_range_default:g}, {offset_step_default:g} and {offset_factor_step:g}")

    # 2. Prepare continue information: cycles, offset values, star file content
    n_cycles = n_continues + 1   # cycle 0: initial class3d run, cycle ≥ 1: continue
    if offset_factor is None:    # if None, read value from the job.star
        job_offsets = (float(utils.relion.get_job_option(class3d_job, "offset_range")), float(utils.relion.get_job_option(class3d_job, "offset_step")))
        offsets = [job_offsets] * n_cycles
    else:
        offsets = calculate_offset_values(offset_factor, n_cycles, offset_range_default, offset_step_default, offset_factor_step)

    table_continue_cycles = prepare_continue_information(class3d_job, n_cycles, cycle_iterations, offsets)

    table_continue_general = pd.DataFrame([{"class3d_job"     : class3d_job,
                                            "n_continues"     : n_continues,
                                            "cycle_iterations": cycle_iterations,
                                            "current_cycle"   : 0}])

    details_star_file = this_job + DETAILS_STAR_FILE
    write_continue_information(details_star_file, table_continue_general, table_continue_cycles)

    # 3. Check if class3d output file exists
    if not os.path.exists(table_continue_cycles.at[0, "output_file"]):
        raise ValueError(f"cycle 0 (the Class3D job's own run, to iteration {cycle_iterations}) has not finished: {table_continue_cycles.at[0, 'output_file']} does not exist")

    # mark cycles as done if their output file exists
    table_continue_cycles.loc[table_continue_cycles["output_file"].map(os.path.exists), "status"] = "done"

    # prepare to run cycles that are not marked as done
    not_done = table_continue_cycles.loc[table_continue_cycles["status"] != "done", "cycle"]
    table_continue_general.at[0, "current_cycle"] = not_done.min() if len(not_done) else n_continues
    write_continue_information(details_star_file, table_continue_general, table_continue_cycles)
    logger.info(f"Cycles, written to {details_star_file}:\n" + table_continue_cycles.to_string(index=False))

    # 4. for each cycle, run
    schedule = f"{__myname__}_" + os.path.basename(this_job.rstrip("/"))  # name for pipeline_<schedule>.log
    for index, row in table_continue_cycles.iloc[1:].iterrows():
        if row.status == "done":
            logger.info(f"Cycle {row.cycle} already done: {row.output_file} exists")
            continue

        if utils.relion.check_abort_job(this_job): # check own abort file because RELION clears the Class3D abort when a cycle starts
            logger.info(f"Abort requested, stopping before cycle {row.cycle}")
            return "ABORTED"

        table_continue_general.at[0, "current_cycle"] = row.cycle
        table_continue_cycles.at[index, "status"] = "running"
        write_continue_information(details_star_file, table_continue_general, table_continue_cycles)

        status = run_cycle(pipeliner, this_job, class3d_job, row, schedule)
        table_continue_cycles.at[index, "status"] = "done" if status == "SUCCESS" else status.lower()
        write_continue_information(details_star_file, table_continue_general, table_continue_cycles)

        if status != "SUCCESS":
            logger.info(f"Cycle {row.cycle} ended with {status}")
            return status

    logger.info(f"Done! {class3d_job} is at iteration {table_continue_cycles['last_iteration'].iloc[-1]} (the cycles' ends {table_continue_cycles['last_iteration'].tolist()})")

    return "SUCCESS"

if __name__ == "__main__":
    ### 1. CLI setup ###
    parser = argparse.ArgumentParser(description=(
            "Continue a finished Class3D job --n_continues times with --cycle_iterations iterations per cycle.\n"
            "This should provide a similar functionality to clicking on the GUI's Continue with the added compatibility of enabling Schemes\n"
            " to run it as one External job: relion_pipeliner runs each cycle, building its command from the Class3D job.star (MPI, GPUs, queue).\n"
            "Choose the --offset_factor to narrow the offset search cycle by cycle.\n"
            "It should run as a RELION External job from the project folder."
        ), formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--o", "--output-dir",    type=str,   required=True,                   help="This (External) job own directory, e.g.: External/jobNNN/")
    parser.add_argument("--class3d_job",          type=str,   required=True,                   help="The Class3D job  directory. e.g.: Class3D/jobNNN/")
    parser.add_argument("--n_continues",          type=int,   required=True,                   help="Number of times to run the Class3D in continue mode.")
    parser.add_argument("--cycle_iterations",     type=int,   required=True,                   help="Number of iteration per continue cycle.")
    parser.add_argument("--offset_factor",        type=str,   nargs="?", const="", default="", help="The factor to start from: the Class3D own offset search range divided by --offset_range_default, e.g. 4 for a range of 20 pix. Empty (default): use the value from Class3D/jobNNN/job.star") # RELION passes an empty value as a flag only --offset_factor
    parser.add_argument("--offset_range_default", type=float, default=5,                       help="Offset search range (pix) at factor 1, the narrowest search; a cycle searches this value times its factor (default: %(default)g)")
    parser.add_argument("--offset_step_default",  type=float, default=1,                       help="Offset search step (pix) at factor 1; it scales with the range, so every cycle tries the same number of offsets (default: %(default)g)")
    parser.add_argument("--offset_factor_step",   type=float, default=2,                       help="Each continue divides the factor by this value down to 1/. (default: %(default)g)")
    parser.add_argument("--pipeliner",            type=str,   default="relion_pipeliner",      help="The relion_pipeliner path to call (default: the one on the PATH)")



    # todo: move some cli stuff the re-usable modules
    try:
        args, _ = parser.parse_known_args() # RELION also passes --j, which is ignored
    except SystemExit as error:
        # argument error: still write the exit file in --o
        error_parser = argparse.ArgumentParser(add_help=False)
        error_parser.add_argument("--o", "--output-dir")
        o = error_parser.parse_known_args()[0].o
        if error.code and o: # --help exits with 0
            utils.relion.write_exit_file(utils.relion.get_job_folder(o), "FAILURE")
        raise

    utils.log.configure_logging(verbose=True, stream=sys.stdout)

    ### 2. MAIN ###
    this_job    = utils.relion.get_job_folder(args.o)
    class3d_job = utils.relion.get_job_folder(args.class3d_job)
    try:
        offset_factor = float(args.offset_factor) if args.offset_factor else None
        status = run(class3d_job, this_job, args.pipeliner, args.n_continues, args.cycle_iterations, offset_factor,
                     args.offset_range_default, args.offset_step_default, args.offset_factor_step)
    except Exception:
        traceback.print_exc()
        status = "FAILURE"
    utils.relion.write_exit_file(this_job, status)
    sys.exit(0 if status == "SUCCESS" else 1)

