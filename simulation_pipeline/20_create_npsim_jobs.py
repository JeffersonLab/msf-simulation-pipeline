#!/usr/bin/env python3
"""
20_create_npsim_jobs.py

Generate npsim (dd4hep) jobs. Reads the 'npsim' dataset cards
(`generate_datasets npsim -c <config>`) and runs npsim on each afterburned
*.hepmc3.tree.root.

The particle handler is `npsim.particle_handler` in the config (default
Geant4TVUserParticleHandler, the handler of every campaign so far). One campaign
keeps one handler for all its Geant4 runs; set a new handler only when a new
campaign starts.

  Geant4TVUserParticleHandler (DD4hep): keeps secondaries created in the ePIC
    tracking_volume (central tracker region plus a 36 m x 15 cm extrusion along
    the ion beamline).
  Geant4TVEicParticleHandler (npsim default, eic/npsim PRs 69, 73, 82): the same
    filter, then drops secondaries below 100 MeV that end at z > 335 cm or
    z < -175 cm without a tracker hit, and keeps low-energy particles that made
    a hit (optical photons on RICH and DIRC sensors). KeepCaloHitParticles
    (default false) would also keep calorimeter-shower particles (ZDC).
"""

import os
import sys
import textwrap

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from simulation_pipeline.job_creator import (detector_config, log_guard_kwargs, npsim_print_level, JobCreator, exension_replacer, chunk_token,
                                             parse_chunk_token, chunk_basename_func,
                                             chunk_output_func)
from simulation_pipeline.datasets import run_card_pipeline, card_options, card_geometry, card_job_name

STAGE = "npsim"


def create_container_script_template(reject_pdgs_extra=()):
    template = base_container_script_template()
    if reject_pdgs_extra:
        # DD4hep's own reject list is read from the image, so the option only adds to it.
        extra = ", ".join(str(int(pdg)) for pdg in reject_pdgs_extra)
        setup = textwrap.dedent(f"""\
            # Generator particles npsim does not hand to Geant4: DD4hep's list plus {extra}.
            # An intermediate particle on the list is skipped and its daughters are simulated.
            reject_pdgs=$(python3 -c "from DDSim.Helper.Physics import Physics; print(' '.join(str(p) for p in sorted(Physics().rejectPDGs | set([{extra}]))))")
            """)
        template = template.replace("/usr/bin/time -v npsim ", setup + "/usr/bin/time -v npsim ")
        template = template.replace(" --printLevel ", ' --physics.rejectPDGs "$reject_pdgs" --printLevel ')
    return template


def base_container_script_template():
    return textwrap.dedent("""\
    #!/bin/bash
    set -e

    echo ">"
    echo "= NPSIM ==================================================================="
    echo "==========================================================================="
    echo "  Running npsim on:"
    echo "    {input_file}"
    echo "  Resulting files:"
    echo "    {output_file}.*"

    mkdir -p $(dirname {output_file})
    cd $(dirname {output_file})/..

    if [ -f "/opt/detector/epic-main/bin/thisepic.sh" ]; then
        source /opt/detector/epic-main/bin/thisepic.sh
    fi
    /usr/bin/time -v npsim --part.userParticleHandler="{particle_handler}" --compactFile=$DETECTOR_PATH/{detector_config}_{beam_config}.xml --runType run --hepmc3.useHepMC3 true --inputFiles {input_file} --skipNEvents {skip_events} --outputFile {output_file} --printLevel {npsim_print_level} --numberOfEvents {events} 2>&1

    echo ""
    echo "=========================================================================="
    echo "Job completed!"
    echo "Output: {output_file}"
    echo "=========================================================================="
    """)


INPUT_EXTENSIONS = (".afterburner.hepmc", ".hepmc3.tree.root", ".hepmc3", ".hepmc")


def build(config, card, config_path):
    """One job per input file, or `jobs_per_file` chunks of `event_count`
    events each (`--skipNEvents` advances through the file; output
    `<stem>.c<NNNN>.edm4hep.root`). `datasets.<slug>.jobs_per_file` overrides
    `npsim.jobs_per_file`.

    A sample card (`samples.py`) carries its own numbers in `options`:
    `event_count` (events per job) and `jobs_in_file` (jobs for each input
    file, in the order of `files`), counted from the entries of each file.
    Two more for a generator that needs them: `reject_pdgs_extra` (PDG codes
    added to npsim's `--physics.rejectPDGs`) and `slurm_mem_per_cpu`.
    """
    stage_cfg = config[STAGE]
    options = card_options(card)
    events = int(options.get("event_count", config.event_count))
    ds = (config.get("datasets") or {}).get(card["slug"], {}) or {}
    jobs_per_file = int(ds.get("jobs_per_file", stage_cfg.get("jobs_per_file", 1)))
    files = list(card["files"])
    if options.get("jobs_in_file"):
        jobs_in_file = [int(n) for n in options["jobs_in_file"]]
        if len(jobs_in_file) != len(files):
            raise SystemExit(f"card {card_job_name(card)}: options.jobs_in_file has "
                             f"{len(jobs_in_file)} entries for {len(files)} files")
        inputs = [chunk_token(f, j) for f, n in zip(files, jobs_in_file) for j in range(n)]
        print(f"  {len(files)} input file(s), {len(inputs)} jobs of {events} events")
    else:
        inputs = [chunk_token(f, j) for f in files for j in range(jobs_per_file)] \
            if jobs_per_file > 1 else files
        print(f"  {len(files)} input file(s) x {jobs_per_file} job(s) = {len(inputs)} jobs of {events} events")

    def update_params(params):
        path, chunk = parse_chunk_token(params["input_file"])
        return {**params, "input_file": path, "skip_events": (chunk or 0) * events}

    output_dir = card.get("output") or str(stage_cfg.output)
    runner = JobCreator(
        input_files=inputs,
        output_file_name_func=chunk_output_func(INPUT_EXTENSIONS, '.edm4hep.root'),
        output_dir=output_dir,
        bind_dirs=config.bind_dirs,
        events=events,
        container=config['container'],
        beam_config=card_geometry(card),
        job_name=card_job_name(card),
        slurm_mem_per_cpu=str(options.get("slurm_mem_per_cpu",
                                          stage_cfg.get("slurm_mem_per_cpu", config.get("slurm_mem_per_cpu", "2G")))),
        slurm_array_throttle=int(config.get("slurm_array_throttle", 0)),
        farm_out_dir=config.get("farm_out_dir"),
        **log_guard_kwargs(config),
    )
    runner.config['npsim_print_level'] = npsim_print_level(config, STAGE)
    runner.config['detector_config'] = detector_config(config)
    runner.config['particle_handler'] = str(stage_cfg.get("particle_handler", "Geant4TVUserParticleHandler"))
    runner.basename_func = chunk_basename_func(INPUT_EXTENSIONS)
    runner.container_script_template = create_container_script_template(options.get("reject_pdgs_extra") or ())
    runner.container_script_params_updater = update_params
    runner.run()
    return runner


if __name__ == "__main__":
    run_card_pipeline(STAGE, build, description="Generate npsim jobs.")
