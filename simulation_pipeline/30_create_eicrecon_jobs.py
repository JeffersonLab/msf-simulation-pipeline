#!/usr/bin/env python3
"""
30_create_eicrecon_jobs.py

Generate eicrecon jobs. Reads the 'eicrecon' dataset cards
(`generate_datasets eicrecon -c <config>`) and runs eicrecon on each dd4hep
*.edm4hep.root, producing *.edm4eic.root.

The config block name is the optional first argument (default `eicrecon`), so
one config can reconstruct several inputs, each with its own memory and
flags (the signal alone, 200 ns frames, 2 us frames):

    python simulation_pipeline/30_create_eicrecon_jobs.py eicrecon_tfb2us -c cfg
"""

import os
import sys
import textwrap

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from simulation_pipeline.job_creator import detector_config, log_guard_kwargs, JobCreator, exension_replacer
from simulation_pipeline.datasets import run_card_pipeline, card_geometry, card_job_name

STAGE = "eicrecon"       # config block; replaced by the optional first CLI argument


def create_container_script_template():
    return textwrap.dedent("""\
    #!/bin/bash
    set -e

    mkdir -p $(dirname {output_file})

    echo ">"
    echo "= EICRECON ==================================================================="
    echo "==========================================================================="
    echo "  Running eicrecon on:"
    echo "    {input_file}"
    echo "  Resulting files:"
    echo "    {output_file}.*"

    if [ -f "/opt/detector/epic-main/bin/thisepic.sh" ]; then
        source /opt/detector/epic-main/bin/thisepic.sh
    fi
    cd $(dirname {output_file})/..
    /usr/bin/time -v eicrecon -Pdd4hep:xml_files=$DETECTOR_PATH/{detector_config}_{beam_config}.xml  -Ppodio:output_file={output_file}  {eicrecon_flags}  {input_file} 2>&1

    echo ""
    echo "=========================================================================="
    echo "Job completed!"
    echo "Output: {output_file}"
    echo "=========================================================================="
    """)


def build(config, card, config_path):
    output_dir = card.get("output") or str(config[STAGE].output)
    # extra -P arguments from the config ('eicrecon.flags' list), e.g. the B0
    # truth-seeding recovery parameters for the Lambda -> p pi- analysis.
    # Substituted into the template here because JobCreator formats it with
    # per-file params only.
    flags = " ".join(str(f) for f in config[STAGE].get("flags", []))
    runner = JobCreator(
        input_files=list(card["files"]),
        output_file_name_func=exension_replacer('.edm4hep.root', '.edm4eic.root'),
        output_dir=output_dir,
        bind_dirs=config.bind_dirs,
        events=config.event_count,
        container=config[STAGE].get("container", config['container']),
        beam_config=card_geometry(card),
        job_name=card_job_name(card),
        # memory: datasets.<slug>.slurm_mem_per_cpu, else the stage block, else
        # the campaign default (2 us frames with ~70k MCParticles need far more
        # than events do; measured OOM at 10 GB on some 9x275 frames)
        slurm_mem_per_cpu=str(((config.get("datasets") or {}).get(card["slug"]) or {}).get(
            "slurm_mem_per_cpu", config[STAGE].get("slurm_mem_per_cpu",
                                                     config.get("slurm_mem_per_cpu", "2G")))),
        slurm_array_throttle=int(config.get("slurm_array_throttle", 0)),
        farm_out_dir=config.get("farm_out_dir"),
        **log_guard_kwargs(config),
    )
    runner.config['detector_config'] = detector_config(config)
    runner.container_script_template = (
        create_container_script_template().replace("{eicrecon_flags}", flags))
    runner.run()
    return runner


if __name__ == "__main__":
    # Optional first argument = config block name (eicrecon_tfb200ns, ...);
    # the remaining arguments are the standard -c/--datasets of every stage.
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        STAGE = sys.argv.pop(1)
    run_card_pipeline(STAGE, build,
                      description="Generate eicrecon jobs for the config block named by "
                                  "the first argument (default eicrecon).")
