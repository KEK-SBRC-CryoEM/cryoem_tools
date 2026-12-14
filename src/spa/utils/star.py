import os
import shlex
import logging
from pathlib import Path

import pandas as pd

__myname__ = Path(__file__).stem
logger = logging.getLogger(__myname__)

# reference: https://relion.readthedocs.io/en/release-3.1/Reference/Conventions.html#star-format

def add_quotes(value) -> str:
    """Add quotes for empty values or values separated by space."""
    text = str(value)
    return f'"{text}"' if not text or any(character.isspace() for character in text) else text

def read_table(filepath:str, table:str) -> pd.DataFrame:
    """
    Read one table of a STAR file (RELION) as a DataFrame.

    Parameters
    ----------
    filepath : str
        Path to the STAR file
    table : str
        Table name

    Returns
    -------
    pandas.DataFrame

    """
    block = "data_" + table.removeprefix("data_")
    labels, rows, pairs = [], [], {}
    found = in_loop = False

    with open(filepath) as file:
        for number, line in enumerate(file, start=1):
            words = shlex.split(line) if '"' in line else line.split() # RELION quotes empty values and values with spaces
            if not found:
                found = words == [block]                               # skip to data_<table>
            elif not words or words[0].startswith("#"):
                continue                                               # blank lines and comments ("# version 50001")
            elif len(words) == 1 and words[0].startswith("data_"):
                break                                                  # the next table starts
            elif words[0] == "loop_":
                in_loop = True
            elif words[0].startswith("_") and in_loop:
                labels.append(words[0][1:])                            # eg: "_rlnPipeLineEdgeToNode #2" -> "rlnPipeLineEdgeToNode"
            elif words[0].startswith("_"):
                pairs[words[0][1:]] = words[1]                         # eg: "_rlnPipeLineJobCounter 2"
            elif len(words) == len(labels):
                rows.append(words)
            else:                                                      # incomplete file
                raise ValueError(f"{filepath}, line {number}: {len(words)} values for {len(labels)} labels")

    if not found:
        logger.warning(f"{filepath}: no table {block}")
        return pd.DataFrame()
    if pairs:                                                          # one row for a table without loop_
        return pd.DataFrame([pairs])
    return pd.DataFrame(rows, columns=labels)

def write_tables(filepath:str, tables:dict[str, pd.DataFrame]) -> None:
    """
    Write tables to a STAR file (RELION).
    This file is first written to <filepath>.tmp to prevent RELION from reading an incomplete file.

    Parameters
    ----------
    filepath : str
        Path to the STAR file
    tables : dict[str, pandas.DataFrame]
        Table key:name -> value:table

    """
    lines = []
    for table, data in tables.items():
        lines += ["", "data_" + table.removeprefix("data_"), "", "loop_"]
        lines += [f"_{label} #{i}" for i, label in enumerate(data.columns, start=1)]
        lines += ["\t".join(add_quotes(value) for value in row) for row in data.itertuples(index=False)]
        lines.append("")
    Path(f"{filepath}.tmp").write_text("\n".join(lines) + "\n")
    os.replace(f"{filepath}.tmp", filepath)

def filter_rows(input_filepath:str, output_filepath:str, table:str, label:str, drop:set[str]) -> tuple[int, int]:
    """
    Copy a STAR file (RELION) while filtering rows from the 'table' that have the 'label' with a value in 'drop'. 
    This procedure is done one line at a time to prevent large memory usage.
    The file is made available only when the filtering is finished.

    Parameters
    ----------
    input_filepath : str
        Path to the STAR file
    output_filepath : str
        Path to the copy
    table : str
        Table name
    label : str
        Label of the values to match (column name)
    drop : set[str]
        Set of values to remove

    Returns
    -------
    tuple[int, int]
        Total number of rows in the original file, and number of rows in the copied file

    """
    table_name = "data_" + table.removeprefix("data_")
    n_rows_total = n_rows_kept = 0
    labels, column, in_table = [], None, False
    with open(input_filepath) as file, open(f"{output_filepath}.tmp", "w") as copy:
        for line in file:
            words = shlex.split(line) if '"' in line else line.split() # prevent split within quotes
            if len(words) == 1 and words[0].startswith("data_"):       # check if this line is the start of a table
                in_table = words[0] == table_name                      # and flag if it is the table of interest
            elif in_table and words and words[0].startswith("_"):      # check if this line is a column name
                labels.append(words[0][1:])                            # append to the column list
                column = labels.index(label) if label in labels else None
            elif in_table and column is not None and words and not words[0].startswith("#"): # if we are in the table of interest, have read the columns, and it is not a comment
                n_rows_total += 1
                if words[column] in drop: # ignore line in the drop list
                    continue
                n_rows_kept += 1
            copy.write(line) # copy line not in the drop list

    os.replace(f"{output_filepath}.tmp", output_filepath) # make the file available only at the end
    return n_rows_total, n_rows_kept


