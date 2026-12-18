import os
import re
import time
import logging
import subprocess
from pathlib import Path

import pandas as pd

from . import star

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

# RELION conventions
EXIT_PREFIX = "RELION_JOB_EXIT_"      # SUCCESS, FAILURE or ABORTED
ABORT_NOW   = "RELION_JOB_ABORT_NOW"  # user/GUI request abort
JOB_HEADER  = ("rlnJobTypeLabel", "rlnJobIsContinue", "rlnJobIsTomo") # job.star's data_job header (can't be edited with pipeliner)

##### Jobs and job.star #####
def get_job_folder(path:str) -> str:
    parts = Path(path).parts
    if Path(path).is_absolute() or len(parts) < 2:
        raise ValueError(f"Path should be relative to the project directory (<JobType>/jobNNN/)! Received {path}")
    return f"{parts[0]}/{parts[1]}/"

def get_job_type(job:str) -> str:
    """The job's type read from its job.star."""
    return star.read_table(job + "job.star", "job")["rlnJobTypeLabel"].iloc[0]

def get_job_status(job:str) -> str | None:
    """The job's status from its exit file: "SUCCESS", "ABORTED", "FAILURE", or None."""
    for status in ("SUCCESS", "ABORTED", "FAILURE"):
        if os.path.exists(job + EXIT_PREFIX + status):
            return status
    return None

def get_job_option(job:str, label:str) -> str:
    options = star.read_table(job + "job.star", "joboptions_values")
    return options.loc[options["rlnJobOptionVariable"] == label, "rlnJobOptionValue"].iloc[0]

def edit_job_header(job:str, label:str, value:str) -> None:
    """
    Edit the job.star header (table "data_job"), the available fields are: "rlnJobTypeLabel", "rlnJobIsContinue", "rlnJobIsTomo".
    Altough it is recommended to only edit the field "rlnJobIsContinue": 0->1.
    """
    logger.info(f"Editing {job}job.star.")

    label = label.removeprefix("_")
    
    if label not in JOB_HEADER:
        raise ValueError(f"{label} is not in job.star's data_job ({', '.join(JOB_HEADER)})")

    path = job + "job.star"
    text = Path(path).read_text()
    # match = (at line start)_label <spaces and tab> value (on the same line only)
    match = re.findall(rf"^_{label}[ \t]+(\S+)", text, flags=re.M)

    if not match:
        raise ValueError(f"{path}: no _{label} line")
    if len(match) > 1:
        logger.warning(f"+ {path} data_job: _{label} has {len(match)} entries: updating everything!")

    # replace matched text with value
    text = re.sub(rf"^(_{label}[ \t]+)\S+", lambda match: match.group(1) + value, text, flags=re.M)

    # write to a temporary file then move
    Path(path + ".tmp").write_text(text)
    os.replace(path + ".tmp", path)
    logger.info(f"+ {path} data_job: _{label} {', '.join(match)} -> {value}")

def assert_job_type(job:str, job_type:str) -> str:
    """Assert job.star's _rlnJobTypeLabel == job_type."""
    if get_job_type(job) != job_type:
        raise ValueError(f"{job}job.star: _rlnJobTypeLabel is {get_job_type(job)}, expected {job_type}")
    return job

##### Continue mode #####
def check_continue_mode(this_job:str, file_list:list[str]) -> bool:
    """Check if already there is any of the files this script genereates."""
    return any(os.path.exists(this_job + filename) for filename in file_list)

##### relion_pipeliner calls #####
def edit_job_option(pipeliner:str, job:str, label:str, value:str) -> None:
    """Edit the job.star file using relion_pipeliner --editJob <job> --editOption <option> --editValue <value>."""
    command = [pipeliner, "--editJob", job + "job.star", "--editOption", label, "--editValue", value]
    logger.info("$ " + " ".join(command))
    subprocess.run(command, check=True)

def continue_refine_job(pipeliner:str, job:str, fn_cont:str, options:dict[str, str], schedule:str, abort_from:str|None=None) -> str:
    """
    Run a refine job (Class2D, Class3D, Refine3D, InitialModel) in continue mode.
     Note: currently tested only with Class3D.
    It is equivalent to clicking Continue in the GUI, so the job must have run at least once.
    It does the following:
     1. set fn_cont and the options in the job.star, with relion_pipeliner --editJob
     2. set the job.star to continue mode (_rlnJobIsContinue 1)
     3. run the refine job with relion_pipeliner --RunJobs, and wait until it has finished
     4. during the refine job execution, listen and pass an abort signal of the External job (abort_from) on to the refine job
     5. append the pipeliner's log (pipeline_<schedule>.log) to the one in the refine job directory

    Return the exit status: "SUCCESS", "ABORTED" or "FAILURE".

    Why this function?
     A Scheme job node has a fixed mode. 
     A 'new' node creates a new job on every visit. 
     A 'continue' node creates its job once, continues that same job on every later visit, and can not continue a job made by another node.
     So a scheme loop can not create a new refine job and then continue it within each iteration. 
     This function is suppose to be used as follow:
        1. the scheme's 'new' node creates the refine job each iteration
        2. This function runs through an External Job node, continuing the refine job.
    """

    # 1. Update the job.star file: fn_cont, additional parameters
    for label, value in {"fn_cont": fn_cont, **options}.items():
        edit_job_option(pipeliner, job, label, value)
    edit_job_header(job, "rlnJobIsContinue", "1") # set job.star to continue mode

    # 2. run the pipeliner
    command = [pipeliner, "--RunJobs", job, "--schedule", schedule]
    logger.info("$ " + " ".join(command))
    process = subprocess.Popen(command)

    # listen for abort signal
    while process.poll() is None:
        # if the user sends abort to the External job, make the abort file in the refine job too
        # then recreated the file until the job has really aborted (the pipeliner removes the abort file when it starts the job)
        if abort_from and check_abort_job(abort_from) and not check_abort_job(job):
            logger.info(f"abort requested, passing it on to {job}")
            Path(job + ABORT_NOW).touch()
        time.sleep(5)

    # 3. handle pipeliner log file
    log = Path(f"pipeline_{schedule}.log") # pipeliner always log this file at the project's root directory
    if log.exists():
        with open(job + log.name, "a") as moved:
            moved.write(log.read_text()) # write/append content in the job directory (append when multiple continue rounds)
        log.unlink() # delete original file

    # 4. check for relion exit file
    status = get_job_status(job)
    if status is None:
        logger.info(f"relion_pipeliner ended (code {process.returncode}) without an exit file in {job}")
        return "FAILURE"
    return status

##### External jobs #####
def check_abort_job(job:str) -> bool:
    """Check if the file requesting to abort a job exist."""
    return os.path.exists(job + ABORT_NOW)

def write_exit_file(job:str, status:str) -> None:
    """Write the exit file RELION_JOB_EXIT_<status>. Available status: {"SUCCESS", "FAILURE" or "ABORTED"}."""
    Path(job + EXIT_PREFIX + status).touch()

def write_output_nodes(job:str, nodes:dict[str, str]) -> None:
    """
    Create RELION_OUTPUT_NODES.star with table called 'data_output_nodes' and columns '_rlnPipeLineNodeName' and '_rlnPipeLineNodeTypeLabel'.

    Reference: https://relion.readthedocs.io/en/latest/Reference/Using-RELION.html#functionality-of-the-executable-script
    """
    table = pd.DataFrame({"rlnPipeLineNodeName": list(nodes), "rlnPipeLineNodeTypeLabel": list(nodes.values())})
    star.write_tables(job + "RELION_OUTPUT_NODES.star", {"output_nodes": table})
