"""samples.py — dataset cards for a campaign defined by a sample table.

A campaign with many physics processes lists them once, in the config:

    evgen_dir: "/cache/eic/EPIC/EVGEN"
    sample_defaults:
      events: 20000                       # per (slug, system, energy), divided evenly over its cuts
      pattern: "*.hepmc3.tree.root"
      pool_energy: {"10x130": "9x130"}    # background pools for a beam energy without its own
    samples:
      - slug: dis_nc_py8                  # the process: directory and dataset name
        system: ep                        # collision system, next to the energy in the layout
        energy: 9x130                     # beam energy of the generator sample (selects the geometry)
        cuts:                             # generator cut -> input directory (relative to evgen_dir)
          q2_1to10:   "DIS/pythia8.316-1.0/NC/noRad/ep/9x130/q2_1to10"
          q2_10to100: "DIS/pythia8.316-1.0/NC/noRad/ep/9x130/q2_10to100"

One *card* is one (slug, system, energy, cut). Its id is
`<slug>.<system>_<energy>.<cut>`, and every stage block places it with

    output: "${base_dir}/<stage dir>/${slug}/${system}_${energy}/${cut}"

Per sample, optional: `geometry` (suffix of the detector compact file, default
the energy; e.g. `9x100_Au197`), `pool_energy`, `events`, `events_per_job`
(default `event_count`), `pattern`. A cut value is a directory, or
`{dir: ..., pattern: ...}`, or null for a sample without signal
(background-only frames). A key named after a stage block holds options for
that stage's cards of the sample, e.g. for a generator whose records npsim
refuses and whose events need more memory:

    npsim: {reject_pdgs_extra: [2212], slurm_mem_per_cpu: "8G"}

Commands:

    python -m simulation_pipeline.samples list -c cfg
        the cards, their jobs and events (no file access)

    python -m simulation_pipeline.samples inventory -c cfg [--only SLUG ...]
        on the farm: glob every input directory and count the events of the
        files each card needs; writes <datasets_dir>/sample_inventory.yaml

    python -m simulation_pipeline.samples cards <stage> -c cfg [--only SLUG ...]
        cards for one stage block. The input stage (`samples_input_stage`,
        default npsim) takes its files and the jobs per file from the
        inventory; every later stage globs its own `<stage>.input`. Stages
        with a `pools` key (TimeframeBuilder) also get the card's pool offset
        and, for a sample without signal, an empty card.

    python -m simulation_pipeline.samples clean-hepmc SOURCE TARGET
        plain-text copy of a HepMC3 text file (gzip or not) without the events
        that hold a NaN or infinite number (Geant4 stops on the first one)

Jobs never read past the end of a file: a card uses `entries // events_per_job`
jobs of a file and takes further files until it has its jobs. A card whose
directory holds fewer events gets fewer jobs, and `list`/`cards` say so.
"""

import argparse
import gzip
import math
import os
import re
from glob import glob

import yaml
from omegaconf import OmegaConf

from .datasets import cards_dir, load_config, load_config_for_card, write_card

TOKEN = re.compile(r"^[A-Za-z0-9_+-]+$")
INVENTORY_NAME = "sample_inventory.yaml"


# ---------------------------------------------------------------------------
# The sample table
# ---------------------------------------------------------------------------

def card_id_of(slug, system, energy, cut):
    return f"{slug}.{system}_{energy}.{cut}"


def sample_cards(config, only=None):
    """Expand `samples` into one dict per card, in table order.

    Each dict: card_id, slug, system, energy, cut, pool_energy, geometry,
    events_per_job, jobs (planned), input_dir, pattern, pool_offset_jobs
    (in jobs of this card's events_per_job).
    """
    defaults = OmegaConf.to_container(config.get("sample_defaults") or {}, resolve=True)
    pool_map = dict(defaults.get("pool_energy") or {})
    evgen_dir = str(config.get("evgen_dir", ""))
    default_events = int(defaults.get("events", 20000))
    default_pattern = str(defaults.get("pattern", "*.hepmc3.tree.root"))
    event_count = int(config.get("event_count", 500))

    cards, seen, pool_frames = [], set(), {}
    for sample in OmegaConf.to_container(config.get("samples") or [], resolve=True):
        slug, system, energy = str(sample["slug"]), str(sample["system"]), str(sample["energy"])
        cuts = sample.get("cuts") or {}
        if not cuts:
            raise SystemExit(f"sample {slug} {system} {energy}: no cuts")
        pool_energy = str(sample.get("pool_energy") or pool_map.get(energy) or energy)
        events_per_job = int(sample.get("events_per_job", event_count))
        events = int(sample.get("events", default_events))
        jobs = math.ceil(events / len(cuts) / events_per_job)
        for cut, source in cuts.items():
            cut = str(cut)
            for token in (slug, system, cut):
                if not TOKEN.match(token):
                    raise SystemExit(f"sample {slug} {system} {energy}: '{token}' is not a "
                                     f"plain name (letters, digits, _ + -)")
            card_id = card_id_of(slug, system, energy, cut)
            if card_id in seen:
                raise SystemExit(f"sample table lists {card_id} twice")
            seen.add(card_id)
            if isinstance(source, dict):
                directory, pattern = source.get("dir"), source.get("pattern")
            else:
                directory, pattern = source, None
            if directory is not None and not os.path.isabs(str(directory)):
                directory = os.path.join(evgen_dir, str(directory))
            card = {
                "card_id": card_id, "slug": slug, "system": system, "energy": energy, "cut": cut,
                "pool_energy": pool_energy,
                "geometry": str(sample.get("geometry") or energy),
                "events_per_job": events_per_job,
                "jobs": jobs,
                "input_dir": directory,
                "pattern": str(pattern or sample.get("pattern") or default_pattern),
                # Each card starts on its own stretch of the pools of its pool
                # energy. Stage 13 counts the offset in jobs of the card's own
                # size, so the frames used so far are converted to that unit.
                "pool_offset_jobs": math.ceil(pool_frames.get(pool_energy, 0) / events_per_job),
                # options for one stage's cards: a sample key named after the stage block
                "stage_options": {key: dict(value) for key, value in sample.items()
                                  if isinstance(value, dict) and key != "cuts"},
            }
            pool_frames[pool_energy] = (card["pool_offset_jobs"] + jobs) * events_per_job
            cards.append(card)
    if only:
        cards = [c for c in cards if c["slug"] in only or c["card_id"] in only]
    return cards


def config_for_sample(config_path, card):
    return load_config_for_card(config_path, energy=card["energy"], slug=card["slug"], card=card)


# ---------------------------------------------------------------------------
# Inventory: which files, how many events
# ---------------------------------------------------------------------------

def count_events(path):
    """Events in a generator file: entries of `hepmc3_tree`, or `E` lines of HepMC text."""
    if path.endswith(".root"):
        import uproot
        with uproot.open(path) as handle:
            return int(handle["hepmc3_tree"].num_entries)
    opener = gzip.open if path.endswith(".gz") else open
    count = 0
    with opener(path, "rb") as handle:
        for line in handle:
            if line.startswith(b"E "):
                count += 1
    return count


def copy_hepmc_without_nan(source, target):
    """Plain-text copy of a HepMC3 text file without the events that hold a NaN
    or infinite momentum or vertex. Returns (events kept, events dropped).

    The copy appears under its name only when it is complete.
    """
    opener = gzip.open if source.endswith(".gz") else open
    kept = dropped = 0
    partial = target + ".partial"
    with opener(source, "rb") as reader, open(partial, "wb") as writer:
        event, event_is_bad = [], False

        def flush():
            nonlocal kept, dropped
            if not event:
                return
            if event_is_bad:
                dropped += 1
            else:
                kept += 1
                writer.writelines(event)

        for line in reader:
            starts_event = line.startswith(b"E ")
            if starts_event or line.startswith(b"HepMC::"):       # next event, or the header / footer
                flush()
                event, event_is_bad = [], False
                if not starts_event:
                    writer.write(line)
                    continue
            if not event and not starts_event:                    # header lines before the first event
                writer.write(line)
                continue
            event.append(line)
            if line[:2] in (b"P ", b"V "):
                lowered = line.lower()
                if b"nan" in lowered or b"inf" in lowered:
                    event_is_bad = True
        flush()
    os.replace(partial, target)
    return kept, dropped


def take_inventory(cards, max_probe=400):
    """For each card with signal: the files it needs and their event counts."""
    inventory = {}
    for card in cards:
        if card["input_dir"] is None:
            continue
        found = sorted(glob(os.path.join(card["input_dir"], card["pattern"])))
        needed, files = card["jobs"], []
        for path in found[:max_probe]:
            if needed <= 0:
                break
            try:
                entries = count_events(path)
            except Exception as error:                     # a file without an event tree: reported, not used
                print(f"  WARN: {card['card_id']}: cannot read {path}: {type(error).__name__}", flush=True)
                files.append({"path": path, "entries": 0, "jobs": 0, "unreadable": True})
                continue
            usable = min(entries // card["events_per_job"], needed)
            files.append({"path": path, "entries": entries, "jobs": usable})
            needed -= usable
        inventory[card["card_id"]] = {
            "dir": card["input_dir"], "pattern": card["pattern"],
            "files_found": len(found), "jobs_wanted": card["jobs"],
            "jobs_found": card["jobs"] - max(needed, 0), "files": files,
        }
        state = "ok" if needed <= 0 else f"SHORT by {needed} job(s)"
        print(f"  {card['card_id']:<60} {len(found):5d} files, "
              f"{card['jobs'] - max(needed, 0):3d}/{card['jobs']} jobs  {state}", flush=True)
    return inventory


def inventory_path(config, override=None):
    return os.path.abspath(override or os.path.join(str(config.datasets_dir), INVENTORY_NAME))


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------

def write_sample_card(out_dir, stage, card, files, output, options, dataset, pattern=None,
                      input_dir=None, metadata=None):
    path = os.path.join(out_dir, f"{card['card_id']}.yaml")
    write_card(
        path, dataset=dataset, slug=card["slug"], stage=stage, files=files,
        energy=card["energy"], pattern=pattern, input_dir=input_dir, output=output,
        card_id=card["card_id"], system=card["system"], cut=card["cut"],
        pool_energy=card["pool_energy"], geometry=card["geometry"], options=options,
        metadata={"source": "samples", **(metadata or {})},
    )
    return path


def make_cards(stage, config_path, inventory_file=None, only=None, clean=False):
    config = load_config(config_path)
    if stage not in config:
        raise SystemExit(f"Config has no '{stage}' block.")
    out_dir = cards_dir(config, stage)
    os.makedirs(out_dir, exist_ok=True)
    if clean:
        for old in glob(os.path.join(out_dir, "*.yaml")):
            os.remove(old)
    input_stage = str(config.get("samples_input_stage", "npsim"))
    mixes_pools = "pools" in config[stage]
    inventory = None
    if stage == input_stage:
        path = inventory_path(config, inventory_file)
        if not os.path.isfile(path):
            raise SystemExit(f"No inventory at {path}.\n"
                             f"Run:  python -m simulation_pipeline.samples inventory -c {config_path}")
        with open(path) as handle:
            inventory = yaml.safe_load(handle) or {}

    written, short, skipped = [], [], []
    for card in sample_cards(config, only):
        stage_cfg = config_for_sample(config_path, card)[stage]
        output = str(stage_cfg.output)
        options = {"event_count": card["events_per_job"]}
        if mixes_pools:
            options["pool_offset_jobs"] = card["pool_offset_jobs"]
        options.update(card["stage_options"].get(stage, {}))

        if stage == input_stage:
            if card["input_dir"] is None:
                continue                                   # a sample without signal
            record = inventory.get(card["card_id"])
            if record and (record.get("dir"), record.get("pattern")) != (card["input_dir"], card["pattern"]):
                raise SystemExit(
                    f"{card['card_id']}: the inventory was taken for\n    {record.get('dir')}/{record.get('pattern')}\n"
                    f"  and the sample table now says\n    {card['input_dir']}/{card['pattern']}\n"
                    f"Run:  python -m simulation_pipeline.samples inventory -c {config_path} --only {card['card_id']}")
            used = [f for f in (record or {}).get("files", []) if f["jobs"] > 0]
            if not used:
                skipped.append(card["card_id"])
                print(f"  WARN: {card['card_id']}: nothing in the inventory -- skipped")
                continue
            jobs = sum(f["jobs"] for f in used)
            if jobs < card["jobs"]:
                short.append((card["card_id"], jobs, card["jobs"]))
            options["jobs_in_file"] = [f["jobs"] for f in used]
            written.append(write_sample_card(
                out_dir, stage, card, [f["path"] for f in used], output, options,
                dataset=card["input_dir"], pattern=card["pattern"], input_dir=card["input_dir"],
                metadata={"entries": [f["entries"] for f in used],
                          "events": jobs * card["events_per_job"]}))
            continue

        if mixes_pools and card["input_dir"] is None:      # background-only frames
            options["background_only_jobs"] = card["jobs"]
            written.append(write_sample_card(out_dir, stage, card, [], output, options,
                                             dataset="(no input files)"))
            continue

        input_dir = os.path.abspath(str(stage_cfg.input))
        pattern = str(stage_cfg.pattern)
        files = sorted(glob(os.path.join(input_dir, pattern)))
        if not files:
            skipped.append(card["card_id"])
            continue
        written.append(write_sample_card(out_dir, stage, card, files, output, options,
                                         dataset=input_dir, pattern=pattern, input_dir=input_dir))

    print(f"\nWrote {len(written)} card(s) for stage '{stage}' to {out_dir}")
    if skipped:
        print(f"{len(skipped)} card(s) without input files, not written:")
        for card_id in skipped:
            print(f"    {card_id}")
    for card_id, jobs, wanted in short:
        print(f"  NOTE: {card_id}: {jobs} of {wanted} jobs (the input holds no more events)")
    return written


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def print_table(cards):
    print(f"{'card':<62} {'pools':>6} {'geometry':>12} {'jobs':>5} {'events':>7}")
    total, groups = 0, set()
    for card in cards:
        events = card["jobs"] * card["events_per_job"]
        total += events
        groups.add((card["slug"], card["system"], card["energy"]))
        print(f"{card['card_id']:<62} {card['pool_energy']:>6} {card['geometry']:>12} "
              f"{card['jobs']:>5} {events:>7}")
    print(f"\n{len(cards)} cards in {len(groups)} (slug, system, energy) groups, "
          f"{len({c['slug'] for c in cards})} slugs, {total:,} events planned")


def main():
    parser = argparse.ArgumentParser(description="Dataset cards from a campaign's sample table.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "inventory", "cards"):
        p = sub.add_parser(name)
        if name == "cards":
            p.add_argument("stage", help="stage block name, e.g. npsim, tfb_200ns, eicrecon, csv_signal")
            p.add_argument("--clean", action="store_true", help="remove the stage's old cards first")
        p.add_argument("-c", "--config", required=True, help="campaign config YAML")
        p.add_argument("--only", nargs="+", default=None, help="only these slugs or card ids")
        if name != "list":
            p.add_argument("--inventory", default=None,
                           help=f"inventory file (default <datasets_dir>/{INVENTORY_NAME})")
    p = sub.add_parser("clean-hepmc")
    p.add_argument("source", help="HepMC3 text file, plain or .gz")
    p.add_argument("target", help="plain-text copy without NaN events")
    args = parser.parse_args()

    if args.command == "clean-hepmc":
        kept, dropped = copy_hepmc_without_nan(args.source, args.target)
        print(f"{os.path.basename(args.target)}: {kept} events kept, {dropped} dropped (NaN)")
        return
    config = load_config(args.config)

    if args.command == "list":
        print_table(sample_cards(config, args.only))
    elif args.command == "inventory":
        path = inventory_path(config, args.inventory)
        inventory = {}
        if args.only and os.path.isfile(path):             # refresh part of an existing inventory
            with open(path) as handle:
                inventory = yaml.safe_load(handle) or {}
        inventory.update(take_inventory(sample_cards(config, args.only)))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            yaml.safe_dump(inventory, handle, sort_keys=False)
        print(f"\nInventory of {len(inventory)} card(s) -> {path}")
    else:
        make_cards(args.stage, args.config, args.inventory, args.only, args.clean)


if __name__ == "__main__":
    main()
