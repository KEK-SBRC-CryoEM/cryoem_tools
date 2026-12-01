import os
import logging
import argparse
from dataclasses import dataclass, asdict, fields
from pathlib import Path

import numpy as np

from spa import utils
from spa import box
from spa.extraction import parameters as extraction
import postprocessing_rules as rules

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

INVALID = "<INVALID>" 
EXIT_FILE = "RELION_JOB_EXIT_SUCCESS" 

class NotAvailable(Exception):
    """A value a parameter needs is not available."""

@dataclass
class CSSParameters:
    """
    CS-Schemes parameters.
    """
    # from the workflow steps
    lbin_pixel_size_A_per_px    : float | None = None # find_binning_factor, rank1
    lbin_binning_factor         : float | None = None # find_binning_factor, rank1
    lbin_compatible_boxes_px    : list  | None = None # find_binning_factor, rank1: binned boxes compatible with the binning factor
    lbin_deloc_box_px           : int   | None = None # size_matters, at the binned pixel size
    particle_diameter_px        : float | None = None # size_estimation; 0 or None when unknown
    lbin_reference_path         : str   | None = None # reference map at the binned pixel size
    lbin_mask_path              : str   | None = None # its mask
    # from the user inputs
    particle_pixel_size_A_per_px: float | None = None
    micrograph_lower_bound_x    : int   = 0
    micrograph_lower_bound_y    : int   = 0
    micrograph_upper_bound_x    : int   | None = None # micrograph size
    micrograph_upper_bound_y    : int   | None = None
    padding_pixels              : float = 0
    padding_angstrom            : float = 0
    padding_percentage          : float = 0

    def need(self, name):
        value = getattr(self, name)
        if value is None:
            raise NotAvailable(f"{name} is not available")
        return value

    ### used by several parameters ###
    @property
    def lbin_boxes(self):
        compatible = np.asarray(self.need("lbin_compatible_boxes_px"))
        boxes      = extraction.compute_boxes(self.need("lbin_deloc_box_px"), self.need("lbin_binning_factor"), compatible)
        if boxes["rescaled_box"] is None:
            raise NotAvailable(f"no compatible box holds {self.lbin_deloc_box_px} px (largest: {compatible.max()} px)")
        return boxes # extract_box: on the micrographs; rescaled_box: after binning

    @property
    def particle_pmd_A(self):
        if not self.need("particle_diameter_px"):
            raise NotAvailable("particle_diameter_px is 0 (unknown)")
        return rules.padding(self.particle_diameter_px, self.need("particle_pixel_size_A_per_px"),
                             padding_pixels     = self.padding_pixels,
                             padding_angstrom   = self.padding_angstrom,
                             padding_percentage = self.padding_percentage)

    ##### Common #####
    @property
    def SS_comm_class2d_pmd(self):
        return self.particle_pmd_A

    @property
    def SS_comm_optimal_pmd(self):
        return self.particle_pmd_A

    @property
    def SS_comm_lbin_angpix(self):
        return self.need("lbin_pixel_size_A_per_px")

    @property
    def SS_comm_lbin_ref3d_path(self):
        return self.need("lbin_reference_path")
 
    @property
    def SS_comm_lbin_ref3d_name(self):
        return Path(self.need("lbin_reference_path")).name
 
    @property
    def SS_comm_lbin_mask3d_path(self):
        return self.need("lbin_mask_path")
 
    @property
    def SS_comm_lbin_mask3d_name(self):
        return Path(self.need("lbin_mask_path")).name

    ##### 030_GTF_Create_Stack #####
    @property
    def GTF_lbin_extract_mics_box(self):
        return self.lbin_boxes["extract_box"]

    @property
    def GTF_lbin_extract_mics_0o95box(self):
        return box.adjust_box(self.lbin_boxes["extract_box"], scaling=0.95, make_even=True)

    @property
    def GTF_lbin_extract_parts_box(self):
        return self.lbin_boxes["rescaled_box"]

    @property
    def GTF_lbin_extract_parts_x_min(self):
        return extraction.compute_coordinates_min(self.lbin_boxes["extract_box"], self.micrograph_lower_bound_x)

    @property
    def GTF_lbin_extract_parts_x_max(self):
        return extraction.compute_coordinates_max(self.lbin_boxes["extract_box"], self.need("micrograph_upper_bound_x"))

    @property
    def GTF_lbin_extract_parts_y_min(self):
        return extraction.compute_coordinates_min(self.lbin_boxes["extract_box"], self.micrograph_lower_bound_y)

    @property
    def GTF_lbin_extract_parts_y_max(self):
        return extraction.compute_coordinates_max(self.lbin_boxes["extract_box"], self.need("micrograph_upper_bound_y"))

    ##### 050_GTF_AbInitReconst3D #####
    @property
    def GTF_lbin_abinit3d_pmd(self):
        return self.particle_pmd_A

    ##### 060_CSS_Clean_Stack_3D #####
    @property
    def CSS_lbin_center3d_wait_prev_proc(self):
        return 1 if self.wait_folder else 0

    @property
    def CSS_lbin_center3d_prev_proc_exited(self):
        return str(Path(self.wait_folder, EXIT_FILE))

# the parameters each workflow writes, in the order of the CS-Schemes template
WORKFLOWS = {
    "size_matters": ("SS_comm_class2d_pmd",
                     "SS_comm_optimal_pmd",
                     "SS_comm_lbin_angpix",
                     "GTF_lbin_extract_mics_box",
                     "GTF_lbin_extract_mics_0o95box",
                     "GTF_lbin_extract_parts_box",
                     "GTF_lbin_extract_parts_x_min",
                     "GTF_lbin_extract_parts_x_max",
                     "GTF_lbin_extract_parts_y_min",
                     "GTF_lbin_extract_parts_y_max",
                     "GTF_lbin_abinit3d_pmd"),
    "setup_heterogeneous_refinement": ("SS_comm_lbin_ref3d_path",
                                       "SS_comm_lbin_ref3d_name",
                                       "SS_comm_lbin_mask3d_path",
                                       "SS_comm_lbin_mask3d_name"),
}

def run(parameters, names, copy_of=None, copy_index=None, after_job=None):
    # compute each parameter; if it cannot be computed, write "INVALID" and warning in the logs
    values = {}
    for name in names:
        try:
            values[name] = getattr(parameters, name)
        except NotAvailable as reason:
            logger.warning(f"{name}: not computed, {reason}")
            values[name] = INVALID

    # when generating parameters on the fly (copiying from a pre-filled template)
    data = {}
    if copy_of:
        previous = f"Schemes/{copy_of}_vol{int(copy_index) - 1:0{len(copy_index)}d}" if int(copy_index) > 1 else after_job
        data = {"CSS_lbin_center3d_wait_prev_proc"  : 1,
                "CSS_lbin_center3d_prev_proc_exited": str(Path(previous, EXIT_FILE)),
                "scheme"                            : f"{copy_of}_vol{copy_index}",
                "copy_of"                           : copy_of}
    return values, data

if __name__ == "__main__":
    ### 1. CLI setup ###
    parser = argparse.ArgumentParser(
        description=("CS-Schemes parameters of a workflow execution."),
        formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--workflow",                 type=str, required=True, choices=list(WORKFLOWS), help="Workflow whose parameters to write")
    # from the workflow steps
    parser.add_argument("--lbin_pixel_size",          type=float,          help="Binned pixel size [Å/px] (find_binning_factor, rank1)")
    parser.add_argument("--lbin_binning_factor",      type=float,          help="Binning factor (find_binning_factor, rank1)")
    parser.add_argument("--lbin_compatible_boxes",    type=int, nargs="+", help="Binned boxes compatible with the binning factor [px] (find_binning_factor, rank1)")
    parser.add_argument("--lbin_deloc_box",           type=int,            help="Box for the particle and its delocalized signal, at the binned pixel size [px] (size_matters)")
    parser.add_argument("--particle_diameter",        type=float,          help="Particle diameter [px], 0 if unknown (size_estimation)")
    parser.add_argument("--particle_pixel_size",      type=float,          help="Pixel size of the map the diameter was measured on [Å/px] (size_estimation)")
    parser.add_argument("--lbin_reference",           type=str,            help="Reference map at the binned pixel size")
    parser.add_argument("--lbin_mask",                type=str,            help="Mask of the reference map")
    # from the user inputs
    parser.add_argument("--micrograph_lower_bound_x", type=int,            help="Lowest x coordinate on the micrographs [px] (default: 0)")
    parser.add_argument("--micrograph_lower_bound_y", type=int,            help="Lowest y coordinate on the micrographs [px] (default: 0)")
    parser.add_argument("--micrograph_upper_bound_x", type=int,            help="Highest x coordinate on the micrographs [px]")
    parser.add_argument("--micrograph_upper_bound_y", type=int,            help="Highest y coordinate on the micrographs [px]")
    parser.add_argument("--padding_pixels",           type=float,          help="Padding of the particle diameter [px] (default: 0)")
    parser.add_argument("--padding_angstrom",         type=float,          help="Padding of the particle diameter [Å] (default: 0)")
    parser.add_argument("--padding_percentage",       type=float,          help="Padding of the particle diameter, as a fraction (default: 0)")
    # a copy of a pre-filled scheme
    parser.add_argument("--copy_of",                  type=str,            help="The pre-filled Scheme to copy from.")
    parser.add_argument("--copy_index",               type=str,            help="Index of this copy (for multiple copies).")
    parser.add_argument("--after_job",                type=str,            help="The scheme to wait for.")

    args = utils.cli.init_cli(__myname__, parser) # check the docstring for complete behavior; args.output_path is the resolved run directory

    ### 2. I/O DEFINITION ###
    inputs  = {"workflow": args.workflow,
               **{field.name: ... for field in fields(CSSParameters)}, # given, or the field's default
    }
    outputs = {name: ... for name in WORKFLOWS[args.workflow]} # a value or INVALID

    ### 3. PREPROCESSING ###
    given = {"lbin_pixel_size_A_per_px"    : args.lbin_pixel_size,
             "lbin_binning_factor"         : args.lbin_binning_factor,
             "lbin_compatible_boxes_px"    : args.lbin_compatible_boxes,
             "lbin_deloc_box_px"           : args.lbin_deloc_box,
             "particle_diameter_px"        : args.particle_diameter,
             "particle_pixel_size_A_per_px": args.particle_pixel_size,
             "micrograph_lower_bound_x"    : args.micrograph_lower_bound_x,
             "micrograph_lower_bound_y"    : args.micrograph_lower_bound_y,
             "micrograph_upper_bound_x"    : args.micrograph_upper_bound_x,
             "micrograph_upper_bound_y"    : args.micrograph_upper_bound_y,
             "padding_pixels"              : args.padding_pixels,
             "padding_angstrom"            : args.padding_angstrom,
             "padding_percentage"          : args.padding_percentage,
             "lbin_reference_path"         : args.lbin_reference,
             "lbin_mask_path"              : args.lbin_mask}
    parameters = CSSParameters(**{name: value for name, value in given.items() if value is not None}) # keep the default if not provided
    inputs.update(asdict(parameters))

    ### 4. MAIN ###
    logger.info(f"Computing the CS-Schemes parameters of {inputs['workflow']}...")
    values, data = run(parameters, WORKFLOWS[inputs["workflow"]], args.copy_of, args.copy_index, args.after_job)
    outputs.update(values)
    outputs.update(data)

    ### 5. POSTPROCESSING ###
    # save I/O
    utils.output.print_and_save({"input":inputs, "output":outputs},
                                print_as="json" if args.json else "yaml",
                                filepath=os.path.join(args.output_path, __myname__) if args.output_path else None)
    logger.info("Exiting...")
    logger.info("-"*40)
