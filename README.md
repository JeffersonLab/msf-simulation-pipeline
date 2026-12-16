# simulation-pipeline

Shared EIC full-sim simulation pipeline, consumed as a submodule by
`meson-structure` and `ai-epic-background`. It replaces the duplicated
`full-sim-pipeline/` that lived in each project.

## The card contract

Everything from the **afterburner input** onward is driven by *dataset cards* —
small YAML files with a `files:` array. A stage never globs a directory itself;
it reads cards. Cards are produced two ways, but stages don't care which:

- **local** (meson-structure): glob a directory on the farm;
- **rucio** (official campaigns): discover datasets already on the grid.

```
01/02 gen->hepmc (dir/file, not cards)
   │
   ▼   generate_datasets afterburner -c cfg   ->  datasets/afterburner/*.yaml
   ▼   python 10_create_afterburner_jobs.py -c cfg
   ▼   generate_datasets npsim -c cfg         ->  datasets/npsim/*.yaml
   ▼   python 20_create_npsim_jobs.py -c cfg
   ▼   ... eicrecon ... csv ...
```

Official campaigns skip the local chain — their RECO is already on rucio:

```
generate_datasets csv_eicrecon --rucio -c configs/config-off-26-06.yaml
python simulation_pipeline/40_csv_convert.py csv_eicrecon -c configs/config-off-26-06.yaml
```

## Dry-render / inspect (no farm, no real files)

A stage reads a card's `files:` list and renders job scripts from it — it never
stats the inputs. So you can verify job emission with a **synthetic** card and
just read the emitted bash. Mint a card from a fake file list:

```
generate_datasets csv_eicrecon -c cfg.yaml --energy 9x130 \
    --files /any/path/msf_9x130_0001.edm4eic.root /any/path/msf_9x130_0002.edm4eic.root
python simulation_pipeline/40_csv_convert.py csv_eicrecon -c cfg.yaml
# then inspect:
cat <output>/csv-reco/9x130/jobs/*.container.sh     # per-file container script
cat <output>/csv-reco/9x130/jobs/array.slurm.sh     # SLURM job-array wrapper
bash -n <output>/csv-reco/9x130/jobs/*.sh           # syntax check
```

Or hand-write a card YAML directly (see the schema in `datasets.py`) and drop it
in `<datasets_dir>/<stage>/` — the `files:` entries can be `root://` PFNs or any
paths; nothing needs to exist.

## Layout

Everything lives flat in one package directory — open a stage script and the
engine/card code is right next to it:

```
simulation_pipeline/
  NN_*.py                     stage job generators (run as scripts)
  40_csv_convert.py           ONE csv script for all csv stages (see below)
  generate_datasets.py        universal card producer (local glob / --rucio / --files)
  datasets.py                 card schema, config loader, run_card_pipeline
  job_creator.py              the job-generation engine (SLURM arrays + local)
  rucio.py                    rucio discovery (official campaigns)
csv_convert/                  ROOT converter macros, edm4hep_* / edm4eic_*
background_cocktails/         per-energy background cocktail JSONs (stages 11/22)
configs/                      one self-contained YAML per campaign
scripts/                      collect_files_status.py (log progress),
                              collect_job_stats.py (sacct status + resources),
                              eg_*.sh helpers
```

## Farm etiquette (baked in, per JLab admin requirements)

- **SLURM stdout/stderr never goes to /work** — it overloads the work file
  server. Logs go under `farm_out_dir` (default `/farm_out/$USER`), mirroring
  the output path: `/farm_out/romanov/work/eic3/.../csv-reco/9x130/`. Job
  scripts and data outputs stay on /work as before.
- **Memory requests default to 2G/CPU** — the farm is provisioned for 2GB per
  CPU; requesting more makes SLURM bill extra CPUs (mem=5G → 2 CPUs) and idles
  the farm. Override per campaign with `slurm_mem_per_cpu` if a stage truly
  needs more.
- **/farm_out and home have small per-user quotas.** On 2026-11-07 npsim on
  whole 2 µs frames printed 3.5 MB of INFO lines per frame (one per primary
  vertex). 64 concurrent tasks filled /farm_out in about an hour; every later
  log write failed and 309 queued tasks died within a minute each. Guards now
  built in:
  - npsim stages run with `--printLevel WARNING` (`npsim_print_level`, per
    stage or global).
  - Each file's stdout and stderr are capped at `slurm_log_max_mb` (default
    10 MB): the start is kept, then the last 200 lines, then a
    `##### LOG BYTES: N produced` line. Use that line from a smoke test to
    size a campaign's logs.
  - Each array task first writes 1 MB to its log and output directories. If
    that fails, it puts its own array on hold (`scontrol hold`) and exits 75,
    so the queue is not drained by instant failures. Free space, then
    `scontrol release <array id>`.
  - `submit_jobs.sh` makes the same write test (and warns about a full home)
    and refuses to submit when tasks × files × 2 streams × cap exceeds
    `farm_out_budget_gb` (default 20). Override with `FORCE_LOG_BUDGET=1`.

## Submitting: which script submits what

A generator run produces two levels of submit scripts, named so they can't be
confused:

```
<stage_output>/submit_all_slurm_jobs.sh        <- ALL datasets (every energy)
<stage_output>/<dataset>/jobs/submit_jobs.sh   <- that one dataset only
<stage_output>/run_all_local.sh                <- ALL datasets, locally
<stage_output>/<dataset>/jobs/run_local.sh     <- that one dataset, locally
```

The all-datasets path is the last thing printed at the end of a generator run.
Each `submit_jobs.sh` echoes the dataset name, job count and its log directory
before submitting, so a partial submission is obvious in the terminal.

To check afterwards what was actually submitted:

```bash
squeue -u $USER -h -o '%j' | sort | uniq -c
```

## Configs — one campaign, one file

Each campaign config is **fully self-contained**: open it and you see the whole
picture — where inputs were, where every stage wrote, which macros ran. No
inheritance, no base files. Each stage is a top-level block:

```yaml
afterburner:
  input:   "${base_dir}/eg-hepmc/${energy}-priority"
  pattern: "*.hepmc"
  output:  "${base_dir}/afterburner/${energy}-priority"
npsim:
  input:   "${afterburner.output}"          # stages chain by interpolation
  pattern: "*.hepmc3.tree.root"
  output:  "${base_dir}/dd4hep/${energy}"
```

## Stages

| script | stage key (config block) | reads |
|---|---|---|
| `01/02_root_hepmc_*_convert.py` | — (pre-card) | generator ROOT |
| `10_create_afterburner_jobs.py` | `afterburner` | `*.hepmc` |
| `11_create_background_jobs.py` | `bg_merger` | `*.hepmc3.tree.root` / `*.hepmc` (signal), cocktail JSON |
| `13_create_timeframe_builder_jobs.py [block]` | `tfb_frames` or the block named first (`tfb_200ns`, `tfb_2us`, `bkg_2us`, ...) | `*.edm4hep.root` signal (optional) + stage-23 pools |
| `20_create_npsim_jobs.py` | `npsim` | `*.hepmc3.tree.root` / `*.hepmc` |
| `21_create_npsim_saveall_jobs.py` | `npsim_saveall` | `*.hepmc3.tree.root` |
| `22_create_npsim_background_jobs.py` | `npsim_background` | `*.bg.hepmc3.tree.root` |
| `23_create_npsim_bgsource_jobs.py` | `npsim_bgsource` | cocktail JSON (no cards) |
| `30_create_eicrecon_jobs.py [block]` | `eicrecon` or the block named first (`eicrecon_tfb200ns`, ...) | `*.edm4hep.root` |
| `40_csv_convert.py <stage>` | any `csv_*` block | `*.edm4hep.root` / `*.edm4eic.root` |
| `50/51_create_*_analysis_jobs.py` | — (directory-based) | csv |

### Several datasets per energy, and jobs per file

A card's `slug` is bound into the config next to `energy`, so a stage output
can be `${base_dir}/<stage>/${energy}/${slug}` and one campaign can run
several datasets per beam energy (background-only frames, CC DIS at two Q2
thresholds, K-Lambda). Cards for such datasets are made with
`generate_datasets <stage> --energy E --slug S --input-dir DIR [--output-dir DIR]
[--max-files N]`, or `--empty` for a dataset without input files (background-only
timeframes). `configs/config-sro-26-10.yaml` with
`scripts/sro_2026_10_make_cards.sh` is the worked example.

Stages 11, 13 and 20 can fan one input file out into `jobs_per_file` jobs of
`event_count` events each (`--signalSkip` / `skip` / `--skipNEvents`), output
`<stem>.c<NNNN>...`; `datasets.<slug>.jobs_per_file` in the config overrides the
stage default per dataset. Stage 11 also advances every background source by a
per-job `skip` (from `background_pool_events`) so jobs do not replay the same
stretch of the cocktail files.

### Many processes: the sample table

A campaign with many physics processes lists them once, in a `samples:` table
of its config; `python -m simulation_pipeline.samples` writes the cards for
every stage from it. One card is one (slug, system, energy, cut):

```yaml
samples:
  - slug: dis_nc_py8          # the process and its generator
    system: ep                # collision system
    energy: 9x130             # beam energy of the generator sample (selects the geometry)
    cuts:                     # generator cut -> directory under evgen_dir
      q2_1to10:   "DIS/pythia8.316-1.0/NC/noRad/ep/9x130/q2_1to10"
      q2_10to100: "DIS/pythia8.316-1.0/NC/noRad/ep/9x130/q2_10to100"
```

The card binds `${slug}`, `${system}`, `${energy}`, `${cut}`, `${pool_energy}`
and `${geometry}` into the config, so every stage writes to
`<stage dir>/${slug}/${system}_${energy}/${cut}`. `pool_energy` is the beam
energy of the background pools mixed into the sample (a 10x130 sample on 9x130
pools); `geometry` is the suffix of the detector compact file (default the
energy; `9x100_Au197` for a gold beam). `events` per (slug, system, energy) are
divided evenly over its cuts.

```bash
python -m simulation_pipeline.samples list      -c cfg   # cards, jobs, events
python -m simulation_pipeline.samples inventory -c cfg   # on the farm: count events of the input files
python -m simulation_pipeline.samples cards npsim -c cfg # then tfb_*, eicrecon*, csv_* as each input appears
```

The inventory gives each card the files it needs and the jobs per file, so no
job reads past the end of a file; a file without an event tree is reported and
not used. `configs/config-sro-26-12.yaml` with
`scripts/sro_2026_12_make_cards.sh` is the worked example.

A sample key named after a stage block holds options for that stage's cards of
the sample. npsim reads two:

```yaml
  - slug: dis_beagle
    system: eAu
    energy: 9x100
    geometry: 9x100_Au197
    npsim: {slurm_mem_per_cpu: "8G", reject_pdgs_extra: [2212]}
```

`reject_pdgs_extra` adds PDG codes to npsim's `--physics.rejectPDGs` (DD4hep's
own list is read from the image). An intermediate particle on the list is not
handed to Geant4 and its daughters are; final-state particles are not affected.

Generator files can hold events that end a Geant4 job at the first one, and the
job then writes no usable file. Two kinds were found in the official files:

| defect | seen in | handling |
|---|---|---|
| NaN momenta | SLIGHT text files (exclusive rho 2.3-2.6 %, omega up to 1.9 % of events) | `python -m simulation_pipeline.samples clean-hepmc SRC DST` writes a plain-text copy without those events (the `unpack` step) |
| "Stable particle with daughters": an intermediate proton whose daughters start at another time | BeAGLE eAu DIS, 0.11 % of events | `npsim: {reject_pdgs_extra: [2212]}` on the sample |

`scripts/check_generator_events.py <job list> <prefix>` scans the exact event
range of every npsim job (ROOT trees and HepMC3 text) for both and writes a
summary per card; the job list has one line `card file skip events` per job.

### Two mixing paths

- **before Geant4** (`-merger`): `bg_merger` (SignalBackgroundMerger, 2 us
  slices) -> `npsim_background` -> `eicrecon`. Every frame is simulated whole;
  replayed generator events get fresh Geant4 seeds.
- **after Geant4** (`-tfb`): `npsim_bgsource` simulates each cocktail source
  on its own into per-source pools; `npsim` simulates the signal
  background-free; `tfb_frames` (TimeframeBuilder, EDM4hep mode) mixes them at
  the cocktail rates with `generator_status_offset` per source and
  `SubEventHeaders` provenance. Cheap per frame, but a pool shorter than the
  production (SynRad: ~31 frame-equivalents at 10x gold) is re-pasted hit for
  hit; `replicas` in `npsim_bgsource.sources` buys distinct copies.
  One config can hold several frame flavours: stage 13 takes the block name as
  its first argument, and each block sets `frame_ns` (200, 2000, ...),
  `signal_time_ns` (pin the signal at that time; needs a TimeframeBuilder with
  the per-source `fixed_time_offset` option, pointed at by `tfb_binary`; `null`
  = random crossing) and `background_only_jobs` (cards made with `--empty`).
  `configs/config-msf-26-11.yaml` with `scripts/msf_2026_11_make_cards.sh` is
  the worked example.

There is **one** CSV script. Which converters run is entirely the config's
`macros:` list — `40_csv_convert.py csv_dd4hep` runs the `edm4hep_*` macros the
config names, `40_csv_convert.py csv_eicrecon` the `edm4eic_*` ones. Output CSVs
are named `<input-stem>.<role>.csv` (e.g. `msf_9x130_0001.reco_particles.csv`).

> Wiring `meson-structure` / `ai-epic-background` to consume this submodule is a
> separate, later step; this repo is the shared pipeline itself.
