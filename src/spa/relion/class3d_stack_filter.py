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

##### Available rules #####
# for --filter_rules and --stop_rules (rule name, function, parameters)
# eg: --filter_rules: worst_resolution and low_resolution:10, low_protein_likeness:0.7
# eg: --stop_rules: reached_nyquist, no_improvement
FILTER_RULES = {"worst_resolution"    : (select_particles_worst_resolution    , None),
                "smallest_class"      : (select_particles_smallest_class      , None),
                "low_resolution"      : (select_particles_low_resolution      , "max_resolution"),
                "low_fraction"        : (select_particles_low_fraction        , "min_percent"),
                "low_protein_likeness": (select_particles_low_protein_likeness, "min_score")}
STOP_RULES   = {"reached_nyquist"     : (stop_reached_nyquist                 , None),
                "no_improvement"      : (stop_no_improvement                  , "tolerance")}

def describe_rules(available_rules:dict) -> str:
    return ", ".join(name if option is None else f"{name}=<{option}>" for name, (_, option) in available_rules.items())

def parse_rule(text:str, available_rules:dict) -> tuple:
    """Parse an input rule ("rule name" or  "rule name=threhsold")"""
    name, _, number    = (part.strip() for part in text.partition("="))
    rule, option       = available_rules.get(name, (None, None))
    missing_threshold  = option is not None and number == ""
    extra_threshold    = option is None and number != ""
    if rule is None or missing_threshold or extra_threshold:
        raise ValueError(f"'{text.strip()}' is not a valid rule, choose from: {describe_rules(available_rules)}")
    return rule, {option: float(number)} if option else {}

def parse_rules(text:str, available_rules:dict) -> list[tuple]:
    """
    Parse the input rules into a list of (step, rule, options). 
    Example: worst_resolution and low_resolution=10, low_fraction=5
        Step 1: worst_resolution and low_resolution=10
        Step 2: low_fraction=5
    """
    steps = [[parse_rule(rule, available_rules) for rule in step.split(" and ")] for step in text.split(",")]
    return [(number, rule, options) for number, step in enumerate(steps, start=1) for rule, options in step]

##### Main #####
def check_stop(postprocess_job:str, previous_postprocess_job:str|None, this_job:str, stop_rules:list[tuple]) -> bool:
    logger.info("CHECK STOP RULES")

    # 1. read the final resolution and Nyquist of both PostProcess jobs
    postprocess_current  = read_postprocess_information(postprocess_job)
    postprocess_previous = read_postprocess_information(previous_postprocess_job) if previous_postprocess_job else None
    previous_text = f"{postprocess_previous['final_resolution']:g} Å" if postprocess_previous is not None else "none"
    logger.info(f"+ Final resolution {postprocess_current['final_resolution']:g} Å vs previous {previous_text}, with Nyquist at {postprocess_current['nyquist']:g} Å")

    # 2. apply every stop rule: stop if any rule is true
    stop_steps, records = {}, []
    for step, rule, options in stop_rules:
        options_text = " ".join(f"{name}={value}" for name, value in options.items()) or "none"
        logger.info(f"+ Checking stop rule {rule.__name__} with options: {options_text}")

        rule_stop = bool(rule(postprocess_current, postprocess_previous, **options))
        logger.info(f"+ + Stop? {'Yes' if rule_stop else 'No'}")
        
        records.append({"step": step, "rule": rule.__name__, "options": options_text, "stop": int(rule_stop)})
        stop_steps[step] = stop_steps.get(step, True) and rule_stop # in a step, all rules need to be true to stop
    stop = any(stop_steps.values()) # if any step is step=True, then stop

    # 3. output file
    table_stop_general = pd.DataFrame([{"postprocess_job"          : postprocess_job,
                                        "previous_postprocess_job" : previous_postprocess_job or "none",
                                        "final_resolution"         : postprocess_current["final_resolution"],
                                        "previous_final_resolution": postprocess_previous["final_resolution"] if postprocess_previous is not None else "none",
                                        "nyquist"                  : postprocess_current["nyquist"],
                                        "rules"                    : ", ".join(table_stop_rules.groupby("step")["rule"].agg(" and ".join)),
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

def run(class3d_job:str, this_job:str, filter_rules:list[tuple], gpu:str) -> str:
    logger.info("FILTERING STACK")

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
    needed_metrics = {GENERATED_METRICS[rule] for _, rule, _ in filter_rules if rule in GENERATED_METRICS}
    if needed_metrics:
        logger.info(f"Additional metrics: {needed_metrics}")
    if "protein_likeness" in needed_metrics:
        maps = model_classes_df["rlnReferenceImage"].set_axis(table_stack_filter_classes.index) # row k is class k
        maps = maps[table_stack_filter_classes["n_particles"] > 0]                              # ignore empty classes
        table_stack_filter_classes["protein_likeness"] = generate_protein_likeness(maps, this_job + PROTEIN_LIKENESS_FOLDER, gpu)
        logger.info("Protein likeness per class:\n" + table_stack_filter_classes["protein_likeness"].to_string())

    # 4. apply rules
    classes_df     = table_stack_filter_classes[table_stack_filter_classes["n_particles"] > 0] # ignore empty classes
    selected_steps = {}
    records        = []
    for step, rule, options in filter_rules: # iterate over rules; combine (AND) result of rules sharing the same step 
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

        selected_steps[step] = selected_steps.get(step, True) & selected # AND on rules from the same step
    selected_any = pd.DataFrame(selected_steps, index=particles_current_df.index).any(axis=1)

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
    table_stack_filter_rules = pd.DataFrame(records, columns=["step", "rule", "options", "classes", "n_particles_to_drop"])
    table_stack_filter_general = pd.DataFrame([{"class3d_job"       : class3d_job,
                                                "iteration"         : nr_iter,
                                                "rules"             : ", ".join(table_stack_filter_rules.groupby("step")["rule"].agg(" and ".join)) or "none",
                                                "suggest_next_cycle": int(suggest_next_cycle)}])
    table_stack_filter_stacks = pd.DataFrame(stack_records, columns=["stack", "output", "n_particles_total", "n_particles_dropped", "n_particles_kept"])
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
    parser.add_argument("--o", "--output-dir",        type=str, required=True, help="The External job's folder: RELION passes External/jobNNN/")
    parser.add_argument("--class3d_job",              type=str, required=True, help="The Class3D job folder, e.g. Class3D/jobNNN/")
    parser.add_argument("--postprocess_job",          type=str, required=True, help="Current PostProcess job folder, e.g. PostProcess/jobNNN/")
    parser.add_argument("--previous_postprocess_job", type=str, nargs="?", const="", default="", help="Previous PostProcess job folder.") 
    parser.add_argument("--filter_rules",             type=str, nargs="*", required=True, help=f"Filter rules, e.g. 'worst_resolution and low_resolution=10, low_fraction=5' (a comma means logical OR), or none. Available: {describe_rules(FILTER_RULES)}")
    parser.add_argument("--stop_rules",               type=str, nargs="*", required=True, help=f"Stop rules, e.g. 'reached_nyquist, no_improvement=0' (a comma means logical OR). Available: {describe_rules(STOP_RULES)}")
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

        filter_text  = " ".join(args.filter_rules)
        filter_rules = [] if filter_text == "none" else parse_rules(filter_text, FILTER_RULES)
        stop_rules   = parse_rules(" ".join(args.stop_rules), STOP_RULES)

        if check_stop(postprocess_job, previous_postprocess_job, this_job, stop_rules):
            status = keep_stack(class3d_job, this_job)
        else:
            status = run(class3d_job, this_job, filter_rules, args.gpu)
    except Exception:
        traceback.print_exc()
        status = "FAILURE"
    utils.relion.write_exit_file(this_job, status)
    sys.exit(0 if status == "SUCCESS" else 1)

