## temporary script for testing; need integration ##

import os
import sys
import logging
import argparse
import subprocess
import json
import pickle

from pathlib import Path

from spa import utils

### usage examples ###
# 1) all settings in one config yaml file
# python main.py -c config/all_settings_prews.yaml --verbose --debug
#  
# 2) settings split into multiple yaml files
# python main.py -c config/user_input_empiar10673_gpcr.yaml config/environment_settings_prews.yaml config/analyses_settings.yaml --verbose --debug
#
# 3) user input direct from CLI + every other settings in one config yaml file
# python main.py -c config/all_settings_prews.yaml -m "/home/tmoriya/shared_for_all/data/jair/EMPIAR10673_GPCR/PostProcess/job115/postprocess.mrc" -k "/home/tmoriya/shared_for_all/data/jair/autoparam/CS-Schemes/configs/common/config_em_settings_empiar10673_gpcr.yml" -n  "/home/tmoriya/shared_for_all/data/jair/autoparam/CS-Schemes/configs/common/config_sample_settings_empiar10673_gpcr.yml" --verbose --debug
#
# 4) user input direct from CLI + other settings split into multiple yaml files
# python main.py  config/environment_settings_prews.yaml  config/analyses_settings.yaml -m "/home/tmoriya/shared_for_all/data/jair/EMPIAR10673_GPCR/PostProcess/job115/postprocess.mrc" -k "/home/tmoriya/shared_for_all/data/jair/autoparam/CS-Schemes/configs/common/config_em_settings_empiar10673_gpcr.yml" -n  "/home/tmoriya/shared_for_all/data/jair/autoparam/CS-Schemes/configs/common/config_sample_settings_empiar10673_gpcr.yml" --verbose --debug
###

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

## input YAML processing ##
def load_settings(filepath_list):
    settings = {}
    for filepath in filepath_list:
        settings = settings | utils.serialization.load_yaml(filepath)

    return settings

def process_system_settings(settings):
    # check for missing env and script files
    env_notfound  = [(name, path)         for name, path in settings["env"].items()     if not Path(path).is_file()]
    tool_notfound = [(name, path["path"]) for name, path in settings["toolbox"].items() if not Path(path["path"]).is_file()]

    # write to log
    for (name,path) in env_notfound+tool_notfound:
        logger.warning(f"File not found!\t{name.upper()}:\t{path}")
    
    # link scripts to their executable
    for tool in settings["toolbox"]:
        exec_placeholder = settings["toolbox"][tool].get("env")
        if exec_placeholder: # if there is env, replace name by its filepath
            exec_path = settings["env"][exec_placeholder]
            settings["toolbox"][tool]["env"] = exec_path

    return settings["toolbox"]

def process_workflow_settings(settings):
    # from input file: workflow.{name, command,  command arg list}
    # then we add workflow.{invocation, output_dir, input, output}
    settings = {entry["name"]: {"command"       : entry["command"],
                                "args"          : entry["args"],
                                "requires"      : entry.get("requires", None), # list of paths that must be set to run the step
                                "foreach"       : entry.get("foreach", None),  # run this command once per item
                                "invocation"    : None, # derived from command and args
                                "output_dir"    : None, # basedir + name
                                "status"        : None, # "done" or "skipped"
                                "input"         : None, # if analyses: the input layer of their record
                                "output"        : None, # if analyses: the output layer of their record; if external commands: stdout as is
                                }
                                                for entry in settings}
    return {"workflow": settings}

def process_user_inputs(settings):
    user        = {"user"           : settings.get("user",            {})}
    em_settings = {"em_settings"    : settings.get("em_settings",     {})}
    sp_settings = {"sample_settings": settings.get("sample_settings", {})}

    # load files if specified 
    # for repeated variables, the priority is for manual user inputs over the ones in the file
    if "em_settings_filepath" in user.keys():
        em_settings["em_settings"] = utils.load_yaml(settings["em_settings_filepath"])["Settings"] | em_settings["em_settings"]

    if "sample_settings_filepath" in user.keys():
        sp_settings["sample_settings"] = utils.load_yaml(settings["sample_settings_filepath"])["Settings"] | sp_settings["sample_settings"]
    
    return {"input": user|em_settings|sp_settings}

## preprocessing ##
def get_nested_value(path, data_dict):
    try:
        keys = path.split(".")
        # descend
        next_ = data_dict
        for k in keys:
            next_ = next_[k]
        return next_

    except (KeyError, TypeError):
        return None

def substitute_subprocess_placeholders(args, context): 
    # this is now a preprocessing on the entry["args"] before resolving values
    if isinstance(args, str):
        for pattern, value in context.items():
            args = args.replace(pattern, value)
        return args
    if isinstance(args, dict):
        return {key: substitute_subprocess_placeholders(value, context) for key, value in args.items()}
    if isinstance(args, list):
        return [substitute_subprocess_placeholders(value, context) for value in args]
    return args

def resolve_value(value, data_dict):
    result = value # default for other datatype (eg numbers)

    # input comes from an analysis
    if isinstance(value, dict):
        result = get_nested_value(value["from"], data_dict)

        # result not available, use default
        if result is None:
            result = value.get("default", None)
            logger.warning(f"VALUE NOT FOUND: {value['from']}!")
            logger.warning(f"+ DEFAULTING TO {result}.")

            # the obtained default value is still None
            if result is None: 
                logger.warning(f"+ THIS MAY CAUSE SOME COMMANDS TO FAIL!")

    return result

def resolve_subprocess_arguments(args, workflow_data):
    result = []
    for arg in args:
        # each arg is 1) flag:str or 2) {flag,value}:dict or 3) {value}:dict
        ## 1) str : return the flag as is
        ## 2) dict: return flag, resolved value
        ## 3) dict: return resolved value
        if isinstance(arg, dict):
            key, value = next(iter(arg.items()))
            # flag and value
            if key.startswith("-"):
                resolved = resolve_value(value, workflow_data)
                # value    = [key, str(resolved)]
                value = [key, *map(str, resolved)] if isinstance(resolved, list) else [key, str(resolved)] # handle lists as input
            # value only (dict)
            else:
                resolved = resolve_value(arg, workflow_data)
                value    = [str(resolved)]
        # default value
        else:
            value = [str(arg)]
        
        result.extend(value)
    return result

def make_command(env, cmd_path, args):
    cmd = [env, cmd_path] if env else [cmd_path]
    cmd.extend(args)
    return cmd

## pipeline ##
def run_subprocess(name, invocation, output_directory=None):
    try: 
        result = subprocess.run(invocation, capture_output=True, text=True, encoding="utf-8")
        # note: important attributes from subprocess: stdout, stderr, returncode
        
        if output_directory:
            with open(os.path.join(output_directory, "out.txt"), "w") as f:
                f.write(result.stdout)

            with open(os.path.join(output_directory, "run.log"), "w") as f:
                f.write(result.stderr)
                f.write(f"\nexit code: {result.returncode}\n")
    
        # ensure it run successfully
        result.check_returncode()
    except subprocess.CalledProcessError:
        logger.error(f"Pipeline Crashed while running {name.upper()} with return code {result.returncode}!!")
        logger.error(f"+ Last line of its log: {(result.stderr.strip().splitlines() or ['(empty)'])[-1]}")
        logger.error(f"+ Full log: {os.path.join(output_directory, 'run.log') if output_directory else '(not saved)'}")
        raise

    try: # parse output and return result
        result = json.loads(result.stdout)
    except (AttributeError, TypeError, json.JSONDecodeError):
        # not json, return result as is
        result = result.stdout
    return result

def save_state(workflow_data, basedir, debug=False):
    # save state data for debugging
    if debug:
        with open(os.path.join(basedir, "pipeline_data.pkl"), "wb") as file:
            pickle.dump(workflow_data, file)

    # save state data (future: this will be used to stop/continue the workflow)
    _ = utils.output.print_and_save(workflow_data, 
                                    print_as=None,
                                    filepath=os.path.join(basedir, "pipeline_data") if basedir else None)

def run_command(name, args, tool, workflow_data, basedir, key="", item=None):
    run_i = {"invocation": "",
               "output_dir": None,
            #    "input"     : None # if a record
               "output"    : None}
    
    ## 1.1 output directory path
    run_i["output_dir"] = os.path.join(basedir, name, key)
    Path(run_i["output_dir"]).mkdir(parents=True, exist_ok=True)
    logger.info("+ Output Directory  : " + run_i["output_dir"])

    ## 1.2 prepare context
    ctx_dir  = {"$OUTDIR": run_i["output_dir"], "$BASEDIR":basedir}
    ctx_loop = ({"$INDEX": key, "$ITEM": str(item)} if key else {})
    ctx = ctx_dir | ctx_loop

    # 2. Subprocess
    ## 2.1 resolve args
    tool_args        = tool.get("args", []) # default tool args defined in the system.yaml
    substituted_args = substitute_subprocess_placeholders(args=args, context=ctx)
    resolved_args    = resolve_subprocess_arguments(args=substituted_args, workflow_data=workflow_data)

    ## 2.2 prepare invocation
    run_i["invocation"] = make_command(env      = tool.get("env"), 
                                       cmd_path = tool["path"], 
                                       args     = tool_args+resolved_args)
    logger.info("+ Invocation Command: " + " ".join(run_i["invocation"]))

    ## 2.3 run
    logger.info(f"Running...")
    output = run_subprocess(name, run_i["invocation"], run_i["output_dir"])

    ## 2.4 organize information 
    if isinstance(output, dict) and output.keys() == {"input", "output"}:
        run_i["input"]  = output["input"]
        run_i["output"] = output["output"]
    else:
        run_i["output"] = output
    
    return run_i

def run(workflow_data, toolbox_settings, basedir, debug=False):
    # For each entry in the workflow
    for name, entry in workflow_data["workflow"].items():
        # 1. Prepare environment
        logger.info(f"{name.upper()}")

        ## 1.0 skip a step when a required value is missing
        requires = entry["requires"] or []
        requires = [requires] if isinstance(requires, str) else requires
        missing  = [path for path in requires if get_nested_value(path, workflow_data) is None]
        if missing:
            entry["status"] = "skipped"
            logger.warning(f"+ Step skipped. Missing: {', '.join(missing)}")
            logger.warning("-"*40)
            save_state(workflow_data, basedir, debug)
            continue

        # 1.1 create directory; 2. resolve args and run
        tool   = toolbox_settings[entry["command"]]

        if entry["foreach"]:
            items = get_nested_value(entry["foreach"], workflow_data)
            if not isinstance(items, list) or not items:
                raise ValueError(f"{entry['foreach']}: foreach needs a non-empty list")
            entry["items"] = {}
            for index, item in enumerate(items, start=1):
                key = f"{index:03d}"
                logger.info(f"+ Item {key}: {item}")
                result = run_command(name, entry["args"], tool, workflow_data, basedir, key, item)
                entry["items"][key] = {"item": item} | result
                logger.info(f"+ Output: {result['output']}")
                save_state(workflow_data, basedir, debug) 
        else:
            result = run_command(name, entry["args"], tool, workflow_data, basedir, key="", item=None)
            entry.update(result)
            logger.info(f"+ Output: {entry['output']}")

        entry["status"] = "done"
        logger.info("Done!")
        logger.info("-"*40)        
        save_state(workflow_data, basedir, debug)

    return workflow_data

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run a workflow. Each run is saved to <output-dir>/tomato, with a suffix if it already exists.")
    parser.add_argument("-c", "--config_filepath_list", nargs='+', required=True, help="Path to one or more configuration files (yaml).")
    # alternatively receive user inputs from CLI
    parser.add_argument("-m",  "--reference_map",   type=str, help="Path to the reference map (mrc).")
    parser.add_argument("-k",  "--em_settings",     type=str, help="Path to the CS-Schemes EM Settings files (yaml).")
    parser.add_argument("-n",  "--sample_settings", type=str, help="Path to the CS-Schemes Sample Settings files (yaml).")
    parser.set_defaults(save=True) # always writes files
    args = utils.cli.init_cli(__myname__, parser) # check the docstring for complete behavior; args.output_path is the resolved run directory
    basedir = args.output_path

    if args.debug:
        logger.info("DEBUG MODE ON: ")
        logger.info("+ saves and updates pipeline_data.pkl during execution.")
        logger.info("+ shows error stack in case of an exception.")
        logger.info("-"*40)

    # Input files handling
    settings = load_settings(args.config_filepath_list)

    # CLI handling
    if "input" not in settings.keys():
        settings["input"] = {"user": {}}
    if args.reference_map:
        settings["input"]["user"]["reference_map_filepath"]   = args.reference_map
    if args.em_settings:
        settings["input"]["user"]["em_settings_filepath"]     = args.em_settings
    if args.sample_settings:
        settings["input"]["user"]["sample_settings_filepath"] = args.sample_settings
    
    missing_settings = [ft for ft in ["input", "workflow", "system"] if ft not in settings.keys()] # todo: possibly could check subsections
    if missing_settings:
        logger.error("Check your inputs. The following settings are missing: "+" ".join(missing_settings))
        raise Exception("Missing input settings. Expected 'input', 'workflow', and 'system' sections") 

    # logger.info("-"*40)
    # for i, f in enumerate(args.config_filepath_list):
    #     logger.info(f"Config file #{i+1}: {f}")
    # logger.info("-"*40)
    # logger.info("Reference MAP:              " + settings["input"]["user"].get("reference_map_filepath",   "None"))
    # logger.info("CS-Schemes EM Settings:     " + settings["input"]["user"].get("em_settings_filepath",     "None"))
    # logger.info("CS-Schemes Sample Settings: " + settings["input"]["user"].get("sample_settings_filepath", "None"))
    # logger.info("-"*40)

    exit_code = 0
    try:
        # prepare and run all analyses
        workflow_result = run(workflow_data    = process_user_inputs(settings["input"]) | process_workflow_settings(settings["workflow"]),
                              toolbox_settings = process_system_settings(settings["system"]),
                              basedir          = basedir,
                              debug            = args.debug)

        # evaluate the cs-schemes parameters
        # workflow_result = css_run(settings.get("css", {}), 
        #                           workflow_data = workflow_result, 
        #                           basedir       = basedir,
        #                           debug         = args.debug)
    except Exception as error:
        # if DEBUG: capture the error stack
        logger.error(f"PIPELINE CRASHED!! {type(error).__name__}: {error}", exc_info=args.debug)
        exit_code = 1

    logger.info(f"Exiting...")
    logger.info("-"*40)
    sys.exit(exit_code)



    