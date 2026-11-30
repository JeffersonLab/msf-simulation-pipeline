#!/usr/bin/env python3
"""
10_create_afterburner_jobs.py

Generate afterburner (abconv) jobs. Reads the 'afterburner' dataset cards
(produced by `generate_datasets afterburner -c <config>`) and runs abconv on each
input *.hepmc, applying the per-energy IP6 preset flag.
"""

import hashlib
import os
import sys
import textwrap

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from simulation_pipeline.job_creator import log_guard_kwargs, JobCreator, exension_replacer
from simulation_pipeline.datasets import run_card_pipeline

STAGE = "afterburner"
SEED_PER_FILE = False      # set from afterburner.seed_per_file in build()


def create_container_script_template():
    return textwrap.dedent("""\
    #!/bin/bash
    set -e

    mkdir -p $(dirname {output_file})

    echo ">"
    echo "=ABCONV===================================================================="
    echo "==========================================================================="
    echo "  Running afterburner on:"
    echo "    {input_file}"
    echo "  Resulting files:"
    echo "    {output_file}.*"
    /usr/bin/time -v abconv {afterburn_preset_flag} {afterburn_seed_flag} {input_file} --output {output_file} 2>&1

    echo ""
    echo "=========================================================================="
    echo "Job completed!"
    echo "Output: {output_file}"
    echo "=========================================================================="
    """)


def update_params(params):
    """Pick the abconv IP6 preset from the input filename's beam energy."""
    flag = ""
    if "10x130" in params['input_file']:
        flag = "--preset=ip6_ep_130x10"
    if "5x41" in params['input_file']:
        flag = "--preset=ip6_hidiv_41x5"
    if "9x100" in params['input_file']:
        flag = "--preset=ip6_hidiv_100x10"
    if "9x130" in params['input_file']:
        flag = "--preset=ip6_ep_130x10"
    if "9x275" in params['input_file']:
        flag = "--preset=ip6_hidiv_275x9"
    # abconv before the seed option (0.2.1 and older) seeds every run with 1:
    # event i of every file gets the same beams and vertex. With
    # `afterburner.seed_per_file: true` each file gets its own seed, derived
    # from the file name so a rerun reproduces the same events.
    seed_flag = ""
    if SEED_PER_FILE:
        name_hash = hashlib.md5(os.path.basename(params['input_file']).encode()).hexdigest()[:8]
        seed_flag = f"--seed {int(name_hash, 16) % (2**31 - 1) + 1}"
    return {**params, 'afterburn_preset_flag': flag, 'afterburn_seed_flag': seed_flag}


def build(config, card, config_path):
    global SEED_PER_FILE
    SEED_PER_FILE = bool(config[STAGE].get("seed_per_file", False))
    output_dir = card.get("output") or str(config[STAGE].output)
    runner = JobCreator(
        input_files=list(card["files"]),
        output_file_name_func=exension_replacer('.hepmc', ''),  # abconv adds extension itself
        output_dir=output_dir,
        bind_dirs=config.bind_dirs,
        events=config.event_count,
        container=config['container'],
        slurm_mem_per_cpu=str(config.get("slurm_mem_per_cpu", "2G")),
        farm_out_dir=config.get("farm_out_dir"),
        **log_guard_kwargs(config),
    )
    runner.container_script_params_updater = update_params
    runner.container_script_template = create_container_script_template()
    runner.run()
    return runner


if __name__ == "__main__":
    run_card_pipeline(STAGE, build, description="Generate afterburner jobs.")
