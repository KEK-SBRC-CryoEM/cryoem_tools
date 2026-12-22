import os
import sys
import logging
import argparse
import traceback
import subprocess
from pathlib import Path

import pandas as pd

from spa import utils

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

# output files based on the initialmodel and class3d jobs
DETAILS_STAR_FILE       = "class3d_stack_filter_details.star"
STOP_DETAILS_STAR_FILE  = "class3d_stack_filter_stop_details.star"
PARTICLES_STAR_FILE     = "particles.star"                         # output file: filtered particle stack
PARTICLES_INITIALMODEL_STAR_FILE = "particles_initialmodel.star"   # output file: filtered InitialModel particle stack

# for the scheme
SUGGEST_NEXT_CYCLE_FILE = "suggest_next_cycle"                     # output file: request another filtering cycle

# protein likeness
PROTEIN_LIKENESS_FOLDER = "protein_likeness/"                      # output folder: DeepMASC's files (only if used)
DEEPMASC_PYTHON = "/lustre1/emsystem/apps/pyenv/versions/anaconda3-5.3.1/envs/deepmasc/bin/python"
DEEPMASC_MAIN   = "/lustre1/emsystem/apps/DeepMASC_2026/DeepMASC/main.py" 

MYFILES = (PARTICLES_STAR_FILE, PARTICLES_INITIALMODEL_STAR_FILE, SUGGEST_NEXT_CYCLE_FILE, DETAILS_STAR_FILE, STOP_DETAILS_STAR_FILE, PROTEIN_LIKENESS_FOLDER, "RELION_OUTPUT_NODES.star")

# Follow this separation of concerns when adding new rules:
# run()
#   load       fetch what RELION has already computed: data.star, model.star    always
#   generate   compute what does not exist yet: eg protein likeness             only if a chosen rule reads it
#   rules      tables in, mask out                                              only for the chosen ones
#   write      stacks, details                                                  always

##### Filter rules #####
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

def select_particles_low_protein_likeness(particles_current_df:pd.DataFrame, classes_df:pd.DataFrame, min_score:float) -> pd.Series:
    """Select all particles of the classes where its protein likeness (0 to 1) is lower than min_score."""
    return particles_current_df["rlnClassNumber"].isin(classes_df.index[classes_df["protein_likeness"] < min_score])

# metrics that have to be generated, by the rule that reads them
GENERATED_METRICS = {select_particles_low_protein_likeness: "protein_likeness"}

##### Stop rules #####
def stop_reached_nyquist(postprocess_current:pd.Series, postprocess_previous:pd.Series|None) -> bool:
    """Stop when the final resolution reached Nyquist."""
    return postprocess_current["final_resolution"] <= postprocess_current["nyquist"]

def stop_no_improvement(postprocess_current:pd.Series, postprocess_previous:pd.Series|None, tolerance:float=0) -> bool:
    """Stop when the resolution (Å) did not improve compared to the previous iteration within a tolerance."""
    return postprocess_previous is not None and postprocess_current["final_resolution"] >= postprocess_previous["final_resolution"] - tolerance

##### STAR file #####
def make_particle_class_information(particles_current_df:pd.DataFrame, model_classes_df:pd.DataFrame) -> pd.DataFrame:
    """Make a DataFrame with resolution and number of particles per class, one class per row."""
    numbers = pd.Index(range(1, len(model_classes_df) + 1), name="class")
    return pd.DataFrame({"resolution" : model_classes_df["rlnEstimatedResolution"].astype(float).to_numpy(), # lower is better (Å)
                         "n_particles": particles_current_df["rlnClassNumber"].value_counts().reindex(numbers, fill_value=0).to_numpy()}, index=numbers)

def read_postprocess_information(postprocess_job:str) -> pd.Series:
    """Read the final resolution and Nyquist of a PostProcess job in Å."""
    general_df = utils.star.read_table(postprocess_job + "postprocess.star", "general")
    fsc_df     = utils.star.read_table(postprocess_job + "postprocess.star", "fsc")
    return pd.Series({"final_resolution": float(general_df["rlnFinalResolution"].iloc[0]),
                      "nyquist"         : fsc_df["rlnAngstromResolution"].astype(float).min()})

def get_particle_stacks(class3d_job:str) -> dict[str, str]:
    class3d_stack    = utils.relion.get_job_option(class3d_job, "fn_img")
    initialmodel_job = utils.relion.get_job_folder(utils.relion.get_job_option(class3d_job, "fn_ref"))
    utils.relion.assert_job_type(initialmodel_job, "relion.initialmodel")

    if utils.relion.get_job_type(initialmodel_job) != "relion.initialmodel":
        raise ValueError(f"{class3d_job}job.star: fn_ref is not from an InitialModel job ({initialmodel_job})")
    initialmodel_stack = utils.relion.get_job_option(initialmodel_job, "fn_img")

    particle_stacks = {PARTICLES_STAR_FILE: class3d_stack}

    # check it is the same stack
    if initialmodel_stack != class3d_stack:
        particle_stacks[PARTICLES_INITIALMODEL_STAR_FILE] = initialmodel_stack

    # check if the files actually exist
    for stack in particle_stacks.values():
        if not os.path.isfile(stack):
            raise ValueError(f"{stack}: no such file")

    return particle_stacks

##### Main #####
def check_stop(postprocess_job:str, previous_postprocess_job:str|None, this_job:str) -> bool:
    logger.info("CHECK STOP RULES")
    # todo: rules given by cli argument
    STOP_RULES = [(stop_reached_nyquist, {}),
                  (stop_no_improvement , {"tolerance": 0.0})
                 ]

    # 1. guards and validation
    for job in [postprocess_job, previous_postprocess_job]:
        if job and utils.relion.get_job_type(job) != "relion.postprocess":
            raise ValueError(f"{job}job.star is not a PostProcess job.star (_rlnJobTypeLabel relion.postprocess)")

    # 2. read the final resolution and Nyquist of both PostProcess jobs
    postprocess_current  = read_postprocess_information(postprocess_job)
    postprocess_previous = read_postprocess_information(previous_postprocess_job) if previous_postprocess_job else None
    previous_text = f"{postprocess_previous['final_resolution']:g} Å" if postprocess_previous is not None else "none"
    logger.info(f"+ Final resolution {postprocess_current['final_resolution']:g} Å vs previous {previous_text}, with Nyquist at {postprocess_current['nyquist']:g} Å")

    # 3. apply every stop rule: stop if any rule is true
    stop, records = False, []
    for step, (rule, options) in enumerate(STOP_RULES, start=1):
        options_text = " ".join(f"{name}={value}" for name, value in options.items()) or "none"
        logger.info(f"+ Checking stop rule {rule.__name__} with options: {options_text}")
        rule_stop = bool(rule(postprocess_current, postprocess_previous, **options))
        logger.info(f"+ + Stop? {'Yes' if rule_stop else 'No'}")
        records.append({"step": step, "rule": rule.__name__, "options": options_text, "stop": int(rule_stop)})
        stop = stop or rule_stop

    # 4. output file
    table_stop_general = pd.DataFrame([{"postprocess_job"          : postprocess_job,
                                        "previous_postprocess_job" : previous_postprocess_job or "none",
                                        "final_resolution"         : postprocess_current["final_resolution"],
                                        "previous_final_resolution": postprocess_previous["final_resolution"] if postprocess_previous is not None else "none",
                                        "nyquist"                  : postprocess_current["nyquist"],
                                        "rules"                    : ",".join(rule.__name__ for rule, _ in STOP_RULES) or "none",
                                        "stop"                     : int(stop)}])
    table_stop_rules = pd.DataFrame(records, columns=["step", "rule", "options", "stop"])
    utils.star.write_tables(this_job + STOP_DETAILS_STAR_FILE, {"stop_general": table_stop_general,
                                                                "stop_rules"  : table_stop_rules})
    return stop

def keep_stack(class3d_job:str, this_job:str) -> str:
    logger.info("Skipping stack filtering...")
    particle_stacks = get_particle_stacks(class3d_job)
    for output_file, stack in particle_stacks.items():
        n_particles_total, _ = utils.star.filter_rows(input_filepath=stack, output_filepath=this_job+output_file,
                                                      table="particles", label="rlnImageName", drop=set())
        # logger.info(f"+ {n_particles_total} particles copied from {stack} to {this_job + output_file}")
    utils.relion.write_output_nodes(this_job, {this_job + output_file: "ParticleGroupMetadata.star.relion" for output_file in particle_stacks})
    logger.info("Done!")
    return "SUCCESS"

##### Generated metrics #####
def generate_protein_likeness(maps:pd.Series, output_directory:str, gpu:str) -> pd.Series:
    """
    Use DeepMASC to score a list of maps based on protein likeness. 0 to 1 (more likely).
    """
    # 1. run DeepMASC once for all the maps
    environment = os.environ | {"PYTHONNOUSERSITE": "1"}
    environment.pop("PYTHONPATH", None)
    command = [DEEPMASC_PYTHON, DEEPMASC_MAIN, "-f", *maps, "-g", gpu, "-o", output_directory, "--resolution_threshold", "999"] # 999: score the maps of any resolution
    logger.info("$ " + " ".join(command))
    logger.info(f"+ Running DeepMASC")
    logger.info(f"+ Log: {output_directory}deepmasc.log")
    os.makedirs(output_directory)
    with open(output_directory + "deepmasc.log", "w") as log:
        subprocess.run(command, check=True, env=environment, stdout=log, stderr=subprocess.STDOUT)

    logger.info(f"+ Reading files...")
    # 2. read the scores: the first value in <map name>_CCC_FSC05.txt
    score_files = output_directory + maps.map(lambda path: Path(path).stem) + "_CCC_FSC05.txt"
    scores      = score_files.map(lambda path: float(Path(path).read_text().split()[0]))
    for path in maps[scores.isna()]:
        logger.warning(f"+ No protein found in {path}, setting its protein likeness to 0")

    # 3. delete the probability maps (4 per map, large)
    for path in Path(output_directory).glob("*_chain_*_prob.mrc"):
        path.unlink()

    logger.info(f"+ Done!")

    return scores.fillna(0)

def run(class3d_job:str, this_job:str, gpu:str) -> str:
    logger.info("FILTERING STACK")
    # todo: rules given by cli argument
    FILTER_RULES = [
            # (select_particles_worst_resolution, {}),
            # (select_particles_smallest_class  , {}),
            # (select_particles_low_resolution  , {"max_resolution": 15}), 
            # (select_particles_low_fraction    , {"min_percent": 3}),
            (select_particles_low_protein_likeness, {"min_score": 0}), # needs GPU;
            ]

    # 1. get particle stacks (class3d and initial model)
    particle_stacks = get_particle_stacks(class3d_job)

    # 2. load data.star and model.star from the last class3d iteration
    nr_iter              = int(utils.relion.get_job_option(class3d_job, "nr_iter"))
    particles_current_df = utils.star.read_table(f"{class3d_job}run_it{nr_iter:03d}_data.star", "particles")
    model_classes_df     = utils.star.read_table(f"{class3d_job}run_it{nr_iter:03d}_model.star", "model_classes")

    particles_current_df["rlnClassNumber"] = particles_current_df["rlnClassNumber"].astype(int)

    table_stack_filter_classes = make_particle_class_information(particles_current_df, model_classes_df)
    logger.info(f"+ Reading iteration {nr_iter} of {class3d_job}:\n" + table_stack_filter_classes.to_string())

    # 3. generate metrics that chosen rule require
    needed_metrics = {GENERATED_METRICS.get(rule) for rule, _ in FILTER_RULES}
    if needed_metrics:
        logger.info(f"Additional metrics: {needed_metrics}")
    if "protein_likeness" in needed_metrics:
        maps = model_classes_df["rlnReferenceImage"].set_axis(table_stack_filter_classes.index) # row k is class k
        maps = maps[table_stack_filter_classes["n_particles"] > 0]                              # ignore empty classes
        table_stack_filter_classes["protein_likeness"] = generate_protein_likeness(maps, this_job + PROTEIN_LIKENESS_FOLDER, gpu)
        logger.info("Protein likeness per class:\n" + table_stack_filter_classes["protein_likeness"].to_string())

    # 4. apply rules
    classes_df   = table_stack_filter_classes[table_stack_filter_classes["n_particles"] > 0] # ignore empty classes
    selected_any = pd.Series(False, index=particles_current_df.index)
    records      = []
    for step, (rule, options) in enumerate(FILTER_RULES, start=1):
        options_text = " ".join(f"{name}={value}" for name, value in options.items()) or "none"
        logger.info(f"+ Applying rule {rule.__name__} with options: {options_text}")

        # apply the rule
        selected = rule(particles_current_df, classes_df, **options)

        # summarize per class
        selected_per_class = particles_current_df.loc[selected, "rlnClassNumber"].value_counts().sort_index()

        # information for the star file
        records.append({"step"               : step,
                        "rule"               : rule.__name__,
                        "options"            : options_text,
                        "classes"            : ",".join(map(str, selected_per_class.index)) or "none",
                        "n_particles_to_drop": int(selected.sum())})

        for class_number, n_particles in selected_per_class.items():
            logger.info(f"+ + {n_particles} particles selected of class {class_number}.")
        if selected_per_class.empty:
            logger.info(f"+ + 0 particles selected.")

        selected_any |= selected

    # drop the particles any rule selected
    logger.info(f"+ Dropping selected particles...")
    dropped_per_class = particles_current_df.loc[selected_any, "rlnClassNumber"].value_counts().sort_index()
    for class_number, n_particles in dropped_per_class.items():
        logger.info(f"+ + {n_particles} particles of class {class_number}")

    particles_kept_df  = particles_current_df[~selected_any]
    particles_to_drop  = set(particles_current_df.loc[selected_any, "rlnImageName"])
    suggest_next_cycle = len(particles_to_drop) > 0 and len(particles_kept_df) > 0

    # 5. filter and write the star file
    stack_records = []
    for output_file, stack in particle_stacks.items():
        n_particles_total, n_particles_kept = utils.star.filter_rows(input_filepath=stack, output_filepath=this_job+output_file,
                                                                     table="particles", label="rlnImageName", drop=particles_to_drop)
        n_particles_dropped = n_particles_total - n_particles_kept

        if n_particles_total == 0:
            raise ValueError(f"{stack}: no particles (data_particles with rlnImageName)")
        if n_particles_kept == 0:
            logger.warning(f"+ Every particle of {stack} was dropped")
        if output_file == PARTICLES_STAR_FILE and n_particles_dropped < len(particles_to_drop): # warning only for class3d input stack
            logger.warning(f"+ Of the {len(particles_to_drop)} particles to drop, {len(particles_to_drop) - n_particles_dropped} are not in {stack}")

        stack_records.append({"stack"              : stack,
                              "output"             : this_job + output_file,
                              "n_particles_total"  : n_particles_total,
                              "n_particles_dropped": n_particles_dropped,
                              "n_particles_kept"   : n_particles_kept})
        logger.info(f"{this_job + output_file}: {n_particles_total} particles in total, {n_particles_dropped} dropped, {n_particles_kept} kept")


    # 6. output files
    table_stack_filter_general = pd.DataFrame([{"class3d_job"       : class3d_job,
                                                "iteration"         : nr_iter,
                                                "rules"             : ",".join(rule.__name__ for rule, _ in FILTER_RULES) or "none",
                                                "suggest_next_cycle": int(suggest_next_cycle)}])
    table_stack_filter_stacks = pd.DataFrame(stack_records, columns=["stack", "output", "n_particles_total", "n_particles_dropped", "n_particles_kept"])
    table_stack_filter_rules = pd.DataFrame(records, columns=["step", "rule", "options", "classes", "n_particles_to_drop"])
    utils.star.write_tables(this_job + DETAILS_STAR_FILE, {"stack_filter_general": table_stack_filter_general,
                                                           "stack_filter_stacks" : table_stack_filter_stacks,
                                                           "stack_filter_classes": table_stack_filter_classes.reset_index(),
                                                           "stack_filter_rules"  : table_stack_filter_rules})

    # new particles star file
    utils.relion.write_output_nodes(this_job, {this_job + output_file: "ParticleGroupMetadata.star.relion" for output_file in particle_stacks})

    # suggest next cycle
    if suggest_next_cycle:
        Path(this_job + SUGGEST_NEXT_CYCLE_FILE).touch()

    logger.info(f"+ Suggest another filtering cycle? {'Yes' if suggest_next_cycle else 'No'}")
    logger.info(f"Done!")

    return "SUCCESS"

if __name__ == "__main__":
    ### 1. CLI setup ###
    parser = argparse.ArgumentParser(description=("Filter a particle stack after a Class3D job.\n"), formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--o", "--output-dir", type=str, required=True, help="The External job's folder: RELION passes External/jobNNN/")
    parser.add_argument("--class3d_job",       type=str, required=True, help="The Class3D job folder, e.g. Class3D/jobNNN/")
    parser.add_argument("--postprocess_job",          type=str, required=True, help="Current PostProcess job folder, e.g. PostProcess/jobNNN/")
    parser.add_argument("--previous_postprocess_job", type=str, nargs="?", const="", default="", help="Previous PostProcess job folder.") 
    parser.add_argument("--gpu",                      type=str, nargs="?", const="0", default="0", help="GPU ids. Only for metrics that require GPU. (default: %(default)s)")

    try:
        args, _ = parser.parse_known_args() # RELION also passes --j; unknown options are ignored
    except SystemExit as error:
        error_parser = argparse.ArgumentParser(add_help=False)
        error_parser.add_argument("--o", "--output-dir")
        o = error_parser.parse_known_args()[0].o
        if error.code and o: # --help exits with 0
            utils.relion.write_exit_file(utils.relion.get_job_folder(o), "FAILURE")
        raise

    utils.log.configure_logging(verbose=True, relion=True)

    ### 2. MAIN ###
    this_job = utils.relion.get_job_folder(args.o)

    if utils.relion.check_continue_mode(this_job, MYFILES):
        logger.error("This job already ran. If it failed or if the particle stack needs further filtering, run it as a new job instead. Exiting...")
        utils.relion.write_exit_file(this_job, "FAILURE")
        sys.exit(1)

    try:
        class3d_job              = utils.relion.assert_job_type(utils.relion.get_job_folder(args.class3d_job), "relion.class3d")
        postprocess_job          = utils.relion.assert_job_type(utils.relion.get_job_folder(args.postprocess_job), "relion.postprocess")
        previous_postprocess_job = utils.relion.assert_job_type(utils.relion.get_job_folder(args.previous_postprocess_job), "relion.postprocess") if args.previous_postprocess_job else None
        if check_stop(postprocess_job, previous_postprocess_job, this_job):
            status = keep_stack(class3d_job, this_job)
        else:
            status = run(class3d_job, this_job, args.gpu)
    except Exception:
        traceback.print_exc()
        status = "FAILURE"
    utils.relion.write_exit_file(this_job, status)
    sys.exit(0 if status == "SUCCESS" else 1)

