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


##### Rules #####
def select_particles_worst_resolution(particles_current_df:pd.DataFrame, classes_df:pd.DataFrame) -> pd.Series:
    """Select all particles of the classes with the worst resolution."""
    worst = classes_df.index[classes_df["resolution"] == classes_df["resolution"].max()]
    return particles_current_df["rlnClassNumber"].isin(worst)

def select_particles_smallest_class(particles_current_df:pd.DataFrame, classes_df:pd.DataFrame) -> pd.Series:
    """Select all particles of the classes with the smallest number of particles."""
    smallest = classes_df.index[classes_df["n_particles"] == classes_df["n_particles"].min()]
    return particles_current_df["rlnClassNumber"].isin(smallest)

def select_particles_low_resolution(particles_current_df:pd.DataFrame, classes_df:pd.DataFrame, max_resolution:float) -> pd.Series:
    """Select all particles of the classes where its resolution is worse than max_resolution (Å)."""
    return particles_current_df["rlnClassNumber"].isin(classes_df.index[classes_df["resolution"] > max_resolution])

def select_particles_low_fraction(particles_current_df:pd.DataFrame, classes_df:pd.DataFrame, min_percent:float) -> pd.Series:
    """Select all particles of the classes where its percentage number of particles is lower than  min_percent."""
    percent = 100 * classes_df["n_particles"] / classes_df["n_particles"].sum()
    return particles_current_df["rlnClassNumber"].isin(classes_df.index[percent < min_percent])

##### Filter #####
def make_particle_class_information(particles_current_df:pd.DataFrame, model_classes_df:pd.DataFrame) -> pd.DataFrame:
    """Make a DataFrame with resolution and number of particles per class, one class per row."""
    numbers = pd.Index(range(1, len(model_classes_df) + 1), name="class")
    return pd.DataFrame({"resolution" : model_classes_df["rlnEstimatedResolution"].astype(float).to_numpy(), # lower is better (Å)
                         "n_particles": particles_current_df["rlnClassNumber"].value_counts().reindex(numbers, fill_value=0).to_numpy()}, index=numbers)

def run(in_parts:str, class3d_job:str, this_job:str) -> str:
    # todo: rules given by cli argument
    RULES = [(select_particles_worst_resolution, {}),
            # (select_particles_smallest_class  , {}),
            #  (select_particles_low_resolution  , {"max_resolution": 15}), 
            #  (select_particles_low_fraction    , {"min_percent": 3})
            ]

    # 1. guards and validation
    if os.path.exists(this_job + SUGGEST_NEXT_CYCLE_FILE): # an ealier run request for another cycle
        os.remove(this_job + SUGGEST_NEXT_CYCLE_FILE)
    if utils.relion.get_job_type(class3d_job) != "relion.class3d":
        raise ValueError(f"{class3d_job}job.star is not a Class3D job.star (_rlnJobTypeLabel relion.class3d)")
    if not os.path.isfile(in_parts):
        raise ValueError(f"--in_parts {in_parts}: no such file")

    # 2. load data.star and model.star from the last class3d iteration
    nr_iter              = int(utils.relion.get_job_option(class3d_job, "nr_iter"))
    particles_current_df = utils.star.read_table(f"{class3d_job}run_it{nr_iter:03d}_data.star", "particles")
    model_classes_df     = utils.star.read_table(f"{class3d_job}run_it{nr_iter:03d}_model.star", "model_classes")

    particles_current_df["rlnClassNumber"] = particles_current_df["rlnClassNumber"].astype(int)

    table_stack_filter_classes = make_particle_class_information(particles_current_df, model_classes_df)
    logger.info(f"Iteration {nr_iter} of {class3d_job}, classes:\n" + table_stack_filter_classes.to_string())

    # 3. apply rules
    particles_kept_df, records = particles_current_df, []
    for step, (rule, options) in enumerate(RULES, start=1):
        classes_df = make_particle_class_information(particles_kept_df, model_classes_df)
        classes_df = classes_df[classes_df["n_particles"] > 0] # ignore empty classes
        selected   = rule(particles_kept_df, classes_df, **options)
        record = {"step"               : step,
                  "rule"               : rule.__name__,
                  "options"            : " ".join(f"{name}={value}" for name, value in options.items()) or "none",
                  "classes"            : ",".join(map(str, sorted(set(particles_kept_df.loc[selected, "rlnClassNumber"])))) or "none",
                  "n_particles_dropped": int(selected.sum())}
        records.append(record)
        logger.info(f"Rule {step}, {record['rule']} ({record['options']}): {record['n_particles_dropped']} particles to drop, classes: {record['classes']}")
        particles_kept_df = particles_kept_df[~selected]

    particles_to_drop  = set(particles_current_df["rlnImageName"]) - set(particles_kept_df["rlnImageName"])
    suggest_next_cycle = len(particles_to_drop) > 0 and len(particles_kept_df) > 0

    # 4. filter and write the star file
    n_particles_total, n_particles_kept = utils.star.filter_rows(input_filepath=in_parts, output_filepath=this_job+PARTICLES_STAR_FILE, 
                                                                 table="particles", label="rlnImageName", drop=particles_to_drop)
    n_particles_dropped = n_particles_total - n_particles_kept

    if n_particles_total == 0:
        raise ValueError(f"{in_parts}: no particles (data_particles with rlnImageName)")
    if n_particles_kept == 0:
        logger.warning(f"Every particle of {in_parts} was dropped")
    if n_particles_dropped < len(particles_to_drop):
        logger.warning(f"Of the {len(particles_to_drop)} particles to drop, {len(particles_to_drop) - n_particles_dropped} are not in {in_parts}")

    # 5. output files
    table_stack_filter_general = pd.DataFrame([{"class3d_job"        : class3d_job,
                                                "in_parts"           : in_parts,
                                                "iteration"          : nr_iter,
                                                "rules"              : ",".join(rule.__name__ for rule, _ in RULES) or "none",
                                                "n_particles_total"  : n_particles_total,
                                                "n_particles_dropped": n_particles_dropped,
                                                "n_particles_kept"   : n_particles_kept,
                                                "suggest_next_cycle" : int(suggest_next_cycle)}])
    table_stack_filter_rules = pd.DataFrame(records, columns=["step", "rule", "options", "classes", "n_particles_dropped"])
    utils.star.write_tables(this_job + DETAILS_STAR_FILE, {"stack_filter_general": table_stack_filter_general,
                                                           "stack_filter_classes": table_stack_filter_classes.reset_index(),
                                                           "stack_filter_rules"  : table_stack_filter_rules})

    # new particles star file
    utils.relion.write_output_nodes(this_job, {this_job + PARTICLES_STAR_FILE: "ParticleGroupMetadata.star.relion"})

    # suggest next cycle
    if suggest_next_cycle:
        Path(this_job + SUGGEST_NEXT_CYCLE_FILE).touch()

    logger.info(f"Total number of particles      : {n_particles_total}")
    logger.info(f"+ Number of dropped particles  : {n_particles_dropped}")
    logger.info(f"+ Number of reamining particles: {n_particles_kept}")
    logger.info(f"+ Suggest another filtering cycle? {'Yes' if suggest_next_cycle else 'No'}")
    logger.info(f"Done!")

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


