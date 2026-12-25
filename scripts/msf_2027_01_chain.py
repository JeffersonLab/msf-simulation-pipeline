#!/usr/bin/env python3
"""Drive campaign meson-structure-2027-01 on ifarm: every stage of every dataset, in dependency order.

Runs ON an ifarm login node (nohup). State is kept in <base>/chain/chain_2027_01.state.json, so a
restart resumes. Every --poll seconds, for each unit (one Slurm array = one stage of one dataset):

  * not submitted and every dependency done -> write its card, render its jobs
    (through a private cards directory, so job dirs of running arrays are not
    rewritten), submit the whole array;
  * submitted -> failed tasks are resubmitted once, when the array is idle;
  * done when every task COMPLETED and every expected output file exists.

Outside this driver: scripts/msf_2027_01_split_afterburn.sh (a dataset starts when its first 100
afterburner files exist) and the EICrecon image (EICrecon starts when chain/image_reco.ok exists).
Order: signal Geant4, EICrecon and CSV; 200 ns frames; and only when all of that is done, the 2 us frames.

Guards: when FAST_FAIL_TASKS tasks of an array failed and none completed, every
array of the chain that is still active is put on hold (scontrol hold) and the
chain stops. Before each sbatch the log and output directories are probed with a
1 MB write. A failed task is resubmitted once (with twice the memory after
OUT_OF_MEMORY); a unit that fails twice is left for a person. After a person has
dealt with a stop: remove "stopped" from the state file, set "guard_off": true on
the affected units, `scontrol release` the held arrays, start the chain again. Simulation and reconstruction arrays have no %N; CSV arrays %16.

  python3 chain_2027_01.py [--poll 600] [--once] [--dry-run]
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import time

BASE = "/work/eic3/users/romanov/meson-structure-2027-01"
PIPE = f"{BASE}/code/simulation-pipeline"
CFG = f"{PIPE}/configs/config-msf-27-01.yaml"
HERE = f"{BASE}/chain"
STATE_FILE = os.path.join(HERE, "chain_2027_01.state.json")
LOG_FILE = os.path.join(HERE, "chain_2027_01.log")
ENV = dict(os.environ,
           PATH=os.path.expanduser("~/.local/bin") + ":" + os.environ.get("PATH", ""),
           UV_CACHE_DIR="/work/eic3/users/romanov/.uv-cache",
           UV_PROJECT_ENVIRONMENT="/work/eic3/users/romanov/.uv-tmp/simpipe-venv",
           TMPDIR="/work/eic3/users/romanov/.uv-tmp")
UVRUN = "uv run --no-project --with omegaconf --with pyyaml python"
GEN = f"{UVRUN} -m simulation_pipeline.generate_datasets"

CHANNELS = ["k_lambda", "pi_n"]
SIGNAL_ENERGIES = ["5x41", "9x100", "10x100", "9x130", "9x275", "18x275"]
FRAME_ENERGIES = SIGNAL_ENERGIES[1:]
CSV_THROTTLE = 16
FAST_FAIL_TASKS = 10
ACTIVE_STATES = ("RUNNING", "PENDING", "REQUEUED", "SUSPENDED", "COMPLETING", "RESIZING")

# Slurm time limit per stage, at least 4x the longest wall time of the smoke jobs
# and of campaign 2026-11 (the rendered default of 24 h blocks backfill).
TIME_LIMIT = {"npsim": "06:00:00", "tfb_200ns": "03:00:00", "tfb_2us": "06:00:00", "eicrecon": "06:00:00",
              "csv": "03:00:00"}


def build_units():
    """Every array of the campaign, keyed by name, in submission order."""
    units = {}

    def add(key, kind, output_dir, output_glob, deps, card_cmd=None, card=None, render=None, throttle=0):
        units[key] = dict(key=key, kind=kind, output_dir=output_dir, output_glob=output_glob, deps=deps,
                          card_cmd=card_cmd, card=card, render=render, throttle=throttle)

    def add_reco_csv(channel, energy, flavour, input_key):
        """EICrecon and CSV of one dataset; flavour "" (signal), "tfb200ns" or "tfb2us"."""
        suffix = f"-{flavour}" if flavour else ""
        slug = f"{channel}_{flavour}" if flavour else channel
        reco_key = f"reco_{slug}_{energy}"
        add(reco_key, "eicrecon", f"{BASE}/reco{suffix}/{channel}/{energy}", "*.edm4eic.root",
            [input_key, "image_reco"],
            card_cmd=f"{GEN} eicrecon -c {CFG} --energy {energy} --slug {slug} "
                     f"--input-dir {BASE}/dd4hep{suffix}/{channel}/{energy} "
                     f"--output-dir {BASE}/reco{suffix}/{channel}/{energy}",
            card=f"{BASE}/datasets/eicrecon/{slug}_{energy}.yaml",
            render="simulation_pipeline/30_create_eicrecon_jobs.py")
        stage = f"csv_{flavour or 'signal'}_{channel}"
        csv_dir = f"csv{suffix}" if flavour else "csv-reco"
        add(f"{stage}_{energy}", "csv", f"{BASE}/{csv_dir}/{channel}/{energy}", "*.event_index.csv.zip", [reco_key],
            card_cmd=f"{GEN} {stage} -c {CFG} --energy {energy}",
            card=f"{BASE}/datasets/{stage}/{stage}_{energy}.yaml",
            render=f"simulation_pipeline/40_csv_convert.py {stage}", throttle=CSV_THROTTLE)

    def add_frames(channel, energy, flavour, stage, deps):
        slug = f"{channel}_{flavour}"
        add(f"{slug}_{energy}", stage, f"{BASE}/dd4hep-{flavour}/{channel}/{energy}", "*.edm4hep.root", deps,
            card_cmd=f"{GEN} {stage} -c {CFG} --energy {energy} --slug {slug} "
                     f"--input-dir {BASE}/dd4hep/{channel}/{energy} --output-dir {BASE}/dd4hep-{flavour}/{channel}/{energy}",
            card=f"{BASE}/datasets/{stage}/{slug}_{energy}.yaml",
            render=f"simulation_pipeline/13_create_timeframe_builder_jobs.py {stage}")
        add_reco_csv(channel, energy, flavour, f"{slug}_{energy}")

    for channel in CHANNELS:
        for energy in SIGNAL_ENERGIES:
            add(f"npsim_{channel}_{energy}", "npsim", f"{BASE}/dd4hep/{channel}/{energy}", "*.edm4hep.root",
                [f"afterburner_{channel}_{energy}"],
                card_cmd=f"{GEN} npsim -c {CFG} --energy {energy} --slug {channel} --max-files 100 "
                         f"--input-dir {BASE}/afterburner/{channel}/{energy}",
                card=f"{BASE}/datasets/npsim/{channel}_{energy}.yaml",
                render="simulation_pipeline/20_create_npsim_jobs.py")
            add_reco_csv(channel, energy, "", f"npsim_{channel}_{energy}")
    for channel in CHANNELS:
        for energy in FRAME_ENERGIES:
            add_frames(channel, energy, "tfb200ns", "tfb_200ns", [f"npsim_{channel}_{energy}"])
    # The 2 us frames wait for everything above, as in 2026-12.
    everything_before = list(units)
    for channel in CHANNELS:
        for energy in FRAME_ENERGIES:
            add_frames(channel, energy, "tfb2us", "tfb_2us", everything_before)
    return units


def external_done(key):
    """Inputs made outside this driver: the split + afterburner array, and the EICrecon image."""
    if key == "image_reco":
        # the marker is written by hand after the image passed its acceptance test
        return os.path.isfile(f"{BASE}/chain/image_reco.ok")
    if key.startswith("afterburner_"):
        for channel in CHANNELS:
            if key.startswith(f"afterburner_{channel}_"):
                energy = key[len(f"afterburner_{channel}_"):]
                return len(glob.glob(f"{BASE}/afterburner/{channel}/{energy}/*_00[01][0-9][0-9].hepmc3.tree.root")) >= 100 \
                    and all(os.path.isfile(f"{BASE}/afterburner/{channel}/{energy}/msf_{channel}_{energy}_1000evt_{i:05d}"
                                           ".hepmc3.tree.root") for i in range(1, 101))
    return False


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def sh(cmd, check=True):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=ENV, cwd=PIPE)
    if check and r.returncode != 0:
        raise RuntimeError(f"command failed ({r.returncode}): {cmd}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
    return r.stdout


def task_states(job_id):
    """{task index: state} of an array (pending index ranges expanded)."""
    out = sh(f"sacct -j {job_id} -X -n -P -o JobID,State", check=False)
    states = {}
    for line in out.splitlines():
        if "|" not in line:
            continue
        job, state = line.split("|")[:2]
        state = state.split()[0] if state.split() else "UNKNOWN"
        bracket = re.match(r"\d+_\[(.*)\]", job)
        if bracket:
            for part in bracket.group(1).split(","):
                part = part.split("%")[0]
                low, _, high = part.partition("-")
                for index in range(int(low), int(high or low) + 1):
                    states[index] = state
        elif "_" in job:
            states[int(job.split("_")[1])] = state
    return states


def merged_states(job_ids):
    """Task states over an array and its resubmissions; a COMPLETED task stays COMPLETED."""
    merged = {}
    for job_id in job_ids:
        for index, state in task_states(job_id).items():
            if merged.get(index) != "COMPLETED":
                merged[index] = state
    return merged


def count_tasks(unit):
    with open(f"{unit['output_dir']}/jobs/container_scripts.list") as f:
        return sum(1 for line in f if line.strip())


def prepare(unit):
    """Write the unit's card and render its jobs; return the number of tasks."""
    if unit["card_cmd"]:
        sh(unit["card_cmd"])
        with tempfile.TemporaryDirectory(dir="/work/eic3/users/romanov/.uv-tmp") as private_cards:
            sh(f"cp {unit['card']} {private_cards}/")
            sh(f"{UVRUN} {unit['render']} -c {CFG} --datasets {private_cards}")
    return count_tasks(unit)


def space_ok(directory):
    probe = os.path.join(directory, f".space_probe_chain_{os.getpid()}")
    try:
        os.makedirs(directory, exist_ok=True)
        with open(probe, "wb") as f:
            f.write(b"\0" * (1 << 20))
        os.remove(probe)
        return True
    except OSError:
        return False


def requested_memory_gb(script):
    match = re.search(r"^#SBATCH --mem-per-cpu=(\d+)G", open(script).read(), re.M)
    return int(match.group(1)) if match else None


def submit(unit, n_tasks, indices=None, double_memory=False):
    for directory in (f"/farm_out/romanov{unit['output_dir']}", unit["output_dir"]):
        if not space_ok(directory):
            raise RuntimeError(f"cannot write 1 MB to {directory} (disk or quota full); nothing submitted")
    array = f"0-{n_tasks - 1}" if indices is None else ",".join(map(str, indices))
    if unit["throttle"]:
        array += f"%{unit['throttle']}"
    script = f"{unit['output_dir']}/jobs/array.slurm.sh"
    memory = ""
    if double_memory and requested_memory_gb(script):
        memory = f"--mem-per-cpu={2 * requested_memory_gb(script)}G "
    out = sh(f"sbatch --parsable --time={TIME_LIMIT[unit['kind']]} --job-name={unit['key']} {memory}"
             f"--array={array} --export=ALL,OFFSET=0 {script}")
    job_id = out.strip().split(";")[0]
    log(f"SUBMIT {unit['key']} --array={array} {memory}: {job_id}")
    return job_id


# Tasks each array must have; a card written over an incomplete input directory renders fewer.
EXPECTED_TASKS = {"npsim": 200, "tfb_200ns": 200, "tfb_2us": 200, "eicrecon": 200, "csv": 200}
# Tasks a person accepted as missing (their output is moved aside); downstream arrays expect fewer tasks.
ACCEPTED_MISSING = {}
EXPECTED_OVERRIDE = {}


def start_unit(unit, state):
    key = unit["key"]
    n_tasks = prepare(unit)
    expected = EXPECTED_OVERRIDE.get(key, EXPECTED_TASKS.get(unit["kind"]))
    if n_tasks <= 0 or (expected and n_tasks != expected):
        state["units"][key] = {"ids": [], "n_tasks": n_tasks, "resubmitted": [], "done": False, "needs_human": True}
        log(f"NEEDS A PERSON {key}: rendered {n_tasks} tasks, expected {expected}; nothing submitted")
        return
    state["units"][key] = {"ids": [submit(unit, n_tasks)], "n_tasks": n_tasks, "resubmitted": [], "done": False,
                           "needs_human": False}


def step(units, state, dry_run):
    if state.get("stopped"):
        log(f"STOPPED: {state['stopped']}")
        return False
    for key, unit in units.items():
        entry = state["units"].get(key)
        if entry is None:
            if not all(state["units"].get(dep, {}).get("done") or external_done(dep) for dep in unit["deps"]):
                continue
            if dry_run:
                log(f"DRY RUN: would prepare and submit {key}")
                continue
            try:
                start_unit(unit, state)
            except Exception as error:   # the other arrays go on; this one is tried again next poll
                log(f"ERROR starting {key}: {error}")
            save_state(state)
            continue
        if entry["done"] or entry["needs_human"]:
            continue
        states = merged_states(entry["ids"])
        active = [i for i, s in states.items() if s in ACTIVE_STATES]
        completed = [i for i, s in states.items() if s == "COMPLETED"]
        accepted = ACCEPTED_MISSING.get(key, [])
        failed = sorted(i for i, s in states.items()
                        if s != "COMPLETED" and s not in ACTIVE_STATES and i not in accepted)
        if len(failed) >= FAST_FAIL_TASKS and not completed and not entry.get("guard_off"):
            for other in state["units"].values():
                if not other["done"]:
                    for job_id in other["ids"]:
                        sh(f"scontrol hold {job_id}", check=False)
            state["stopped"] = f"{key}: {len(failed)} tasks failed and none completed; every unfinished array held"
            log(f"STOP {state['stopped']}")
            save_state(state)
            return False
        if active:
            continue
        retry = [i for i in failed if i not in entry["resubmitted"]]
        if retry:
            out_of_memory = any(states[i] == "OUT_OF_MEMORY" for i in retry)
            entry["ids"].append(submit(unit, entry["n_tasks"], retry, double_memory=out_of_memory))
            entry["resubmitted"] += retry
        elif failed:
            entry["needs_human"] = True
            log(f"NEEDS A PERSON {key}: tasks failed twice: {failed}")
        elif len(completed) >= entry["n_tasks"] - len(accepted):
            n_out = len(glob.glob(f"{unit['output_dir']}/{unit['output_glob']}"))
            if n_out >= entry["n_tasks"] - len(accepted):
                entry["done"] = True
                log(f"DONE {key}: {entry['n_tasks']} tasks, {n_out} output files")
            else:
                entry["needs_human"] = True
                log(f"NEEDS A PERSON {key}: every task completed but {n_out}/{entry['n_tasks']} output files")
        save_state(state)
    n_done = sum(1 for e in state["units"].values() if e["done"])
    n_stuck = sum(1 for e in state["units"].values() if e["needs_human"])
    log(f"status: {n_done}/{len(units)} arrays done, {len(state['units']) - n_done - n_stuck} submitted, {n_stuck} need a person")
    return n_done == len(units)


def load_state():
    if os.path.isfile(STATE_FILE):
        return json.load(open(STATE_FILE))
    return {"units": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    json.dump(state, open(tmp, "w"), indent=1)
    os.replace(tmp, STATE_FILE)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--poll", type=int, default=120)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="list what would be submitted now; submit nothing")
    args = parser.parse_args()
    units = build_units()
    state = load_state()
    log(f"chain start: {len(units)} arrays (once={args.once}, dry_run={args.dry_run})")
    deadline = time.time() + 14 * 24 * 3600
    while True:
        try:
            if step(units, state, args.dry_run):
                log("CHAIN DONE: every array is done")
                return 0
            if state.get("stopped"):
                return 1
        except Exception as error:   # one bad poll must not end the chain
            log(f"ERROR {error}")
        if args.once or args.dry_run or time.time() > deadline:
            return 0
        time.sleep(args.poll)


if __name__ == "__main__":
    sys.exit(main())
