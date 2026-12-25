#!/bin/bash
# Campaign meson-structure-2027-01, more signal events: Geant4 and EICrecon in one job, no background.
#
#   sbatch --array=101-1000 --job-name=ext_k_lambda_9x130 \
#          --export=ALL,CHANNEL=k_lambda,ENERGY=9x130 scripts/msf_2027_01_extend_signal.sh
#
# Array index = number of the 1000-event afterburner file (files 1-100 are the campaign's own 100,000 events).
# Above 10000 (MaxArraySize) add FILE_OFFSET. Each file gives two 500-event files, named as in the campaign:
#   signal-ext/dd4hep/<channel>/<energy>/msf_<channel>_<energy>_1000evt_<file>.c000<k>.edm4hep.root
#   signal-ext/reco/<channel>/<energy>/...edm4eic.root
# Same images, geometry and options as the campaign (configs/config-msf-27-01.yaml), plus a fixed Geant4 seed
# per output file. An output has its final name only when complete; a rerun skips the finished ones.
#
# The 10M step (K-Lambda, source files 1001-10000) simulates selected events, one region of the phase space after
# another: REGION=1 measured region with x_L > 0.7, 2 with 0.5 < x_L < 0.7, 3 the rest. Definition, group sizes and
# file numbers: meson-structure analysis/structure-functions/strata.hxx. The array index is then the group:
#   sbatch --array=1-750 --job-name=sel1_k_lambda_9x130 \
#          --export=ALL,CHANNEL=k_lambda,ENERGY=9x130,REGION=1 scripts/msf_2027_01_extend_signal.sh
# Groups: region 1 5x41 900, 9x100 and 9x130 750, 9x275 600; region 2 1500, 1125, 1125, 1000; region 3 9000 each.
# Output in signal-10m, file number 20000 * REGION + group, about 1000 events: part 0 has 500, part 1 the others.
#
# KEEP_GEANT4=0 deletes the Geant4 file after its reconstruction. EVENTS and OUT are for tests.
#
#SBATCH --account=eic
#SBATCH --partition=production
#SBATCH --time=03:30:00
#SBATCH --cpus-per-task=1
#SBATCH --mem-per-cpu=5G
#SBATCH --output=/farm_out/romanov/msf-2027-01/signal_ext/%x_%A_%a.log
set -euo pipefail

BASE=/work/eic3/users/romanov/meson-structure-2027-01
SIM_IMAGE=/work/eic3/users/romanov/eicdev-eic-full-2026-12.sif
RECO_IMAGE=/work/eic3/users/romanov/eicdev-eic-full-2027-01.sif
REGION=${REGION:-0}
if [ "$REGION" = 0 ]; then OUT=${OUT:-$BASE/signal-ext}; else OUT=${OUT:-$BASE/signal-10m}; fi
EVENTS=${EVENTS:-500}
KEEP_GEANT4=${KEEP_GEANT4:-1}
: "${CHANNEL:?}" "${ENERGY:?}"

group=$((SLURM_ARRAY_TASK_ID + ${FILE_OFFSET:-0}))
file=$((REGION * 20000 + group))
stem=$(printf 'msf_%s_%s_1000evt_%05d' "$CHANNEL" "$ENERGY" "$file")
input=$BASE/afterburner/$CHANNEL/$ENERGY/$stem.hepmc3.tree.root
sim_dir=$OUT/dd4hep/$CHANNEL/$ENERGY
reco_dir=$OUT/reco/$CHANNEL/$ENERGY
compact='$DETECTOR_PATH'/epic_craterlake_no_zdc_lyso_$ENERGY.xml
mkdir -p "$sim_dir" "$reco_dir"
[ "$REGION" != 0 ] || [ -s "$input" ] || { echo "no input $input" >&2; exit 2; }

# Temporary files on the output file system, so that the final mv is a rename.
work=$(mktemp -d "$reco_dir/.tmp.$stem.XXXXXX")
trap 'rm -rf "$work"' EXIT
trap 'exit 143' TERM INT HUP
# Magnetic field maps and calibrations of the campaign: no download from 3,600 jobs.
ln -s "$BASE"/reco/"$CHANNEL"/{calibrations,fieldmaps} "$work"/ 2>/dev/null || true

# run <name> <image> <command>: the log goes to a file; its beginning and end go to the Slurm log.
run() {
  local name=$1 image=$2 rc=0 t0=$SECONDS
  (cd "$work" && singularity exec -B "$BASE" "$image" bash -c \
    "set -e; if [ -f /opt/detector/epic-main/bin/thisepic.sh ]; then source /opt/detector/epic-main/bin/thisepic.sh; fi; exec $3") > "$work/$name.log" 2>&1 || rc=$?
  # /farm_out has a quota of about 15 GB for all jobs: a step that succeeded leaves 5 kB, a failed one 200 kB.
  # A log that cannot be written must not stop the job.
  { echo "=== $name exit $rc, $((SECONDS - t0)) s"
    local first=2000 last=3000; [ $rc = 0 ] || { first=50000; last=150000; }
    if [ "$(stat -c %s "$work/$name.log")" -le $((first + last)) ]; then cat "$work/$name.log"
    else head -c $first "$work/$name.log"; echo; echo "[log cut]"; grep -a "Final report" "$work/$name.log"; tail -c $last "$work/$name.log"; fi
  } 2>/dev/null || true
  return $rc
}

echo "$(date) $(hostname) $stem" || true
if [ "$REGION" != 0 ]; then
  [ "$CHANNEL" = k_lambda ] || { echo "regions exist for k_lambda only" >&2; exit 2; }
  source_dir=$BASE/afterburner/$CHANNEL/$ENERGY
  input=$OUT/afterburner/$CHANNEL/$ENERGY/$stem.hepmc3.tree.root
  if [ ! -s "$input" ]; then
    mkdir -p "$(dirname "$input")"
    run select "$RECO_IMAGE" "$BASE/sf-analysis/bin/select_events $ENERGY $REGION $group $source_dir $work/$stem.hepmc3.tree.root"
    sed -n 's/^SELECTED \([0-9]*\) of .*/\1/p' "$work/select.log" > "$input.events"
    mv "$work/$stem.hepmc3.tree.root" "$input"
  fi
  selected=$(cat "$input.events")
  [ "$selected" -gt 500 ] || { echo "only $selected events in $input" >&2; exit 2; }
fi
channel_number=1; [ "$CHANNEL" = pi_n ] && channel_number=2
for part in 0 1; do
  name=$stem.c000$part
  events=$EVENTS
  [ "$REGION" != 0 ] && [ "$part" = 1 ] && [ "$EVENTS" = 500 ] && events=$((selected - 500))   # not -1: npsim then adds an empty event
  sim=$sim_dir/$name.edm4hep.root
  reco=$reco_dir/$name.edm4eic.root
  [ -s "$reco" ] && { echo "exists: $reco" || true; continue; }
  if [ ! -s "$sim" ]; then
    # unique per channel, energy, file and part; below 2^31
    seed=$(( (channel_number * 1000 + $(cut -dx -f2 <<< "$ENERGY")) * 100000 + file * 2 + part ))
    run npsim "$SIM_IMAGE" "npsim --part.userParticleHandler=Geant4TVUserParticleHandler --compactFile=$compact \
      --runType run --hepmc3.useHepMC3 true --inputFiles $input --skipNEvents $((part * 500)) \
      --outputFile $work/$name.edm4hep.root --printLevel WARNING --numberOfEvents $events --random.seed $seed"
    mv "$work/$name.edm4hep.root" "$sim"
  fi
  run eicrecon "$RECO_IMAGE" "eicrecon -Pdd4hep:xml_files=$compact -Ppodio:output_file=$work/$name.edm4eic.root \
    -Pjana:timeout=0 $sim"
  grep -q "Final report: $events events processed" "$work/eicrecon.log" || { echo "$reco: not $events events" >&2; exit 4; }
  mv "$work/$name.edm4eic.root" "$reco"
  [ "$KEEP_GEANT4" = 1 ] || rm -f "$sim"
done
echo "$(date) finished $stem" || true
