#!/bin/bash
# Campaign meson-structure-2027-01, stages 03 + 10 for all 10M events of the generator v2.0.0 files.
#
#   sbatch --array=0-11      scripts/msf_2027_01_split_afterburn.sh    # first 100k events of the 12 datasets
#   sbatch --array=12-1199%16 scripts/msf_2027_01_split_afterburn.sh   # the rest
#
# 12 datasets (2 channels x 6 beam energies) x 100 chunks. A chunk = 100 files of 1000 events: split from
# ROOT with cross-section weights (simulation_pipeline/03_sullivan_split_hepmc.py), then abconv per file.
# Task index = chunk * 12 + dataset, so tasks 0-11 hold files 1-100 of every dataset.
# A rerun of a task skips afterburner files that exist (they are renamed into place when complete).
#
#SBATCH --account=eic
#SBATCH --partition=production
#SBATCH --job-name=msf2701_split_ab
#SBATCH --time=03:00:00
#SBATCH --cpus-per-task=1
#SBATCH --mem-per-cpu=2G
#SBATCH --output=/farm_out/romanov/msf-2027-01/split_ab/%A_%a.log
set -euo pipefail

BASE=/work/eic3/users/romanov/meson-structure-2027-01
CODE=$BASE/code/simulation-pipeline
PYTHON=/work/eic3/users/romanov/meson-structure-2026-12/analysis-venv/bin/python
CONTAINER=/work/eic3/users/romanov/eicdev-eic-full-2026-12.sif
GENERATOR=/w/eic-scshelf2104/users/singhav/EIC_mesonsf_generator/OUTPUTS
FILES=100

# channel : generator file stem : energy : beams in the file name : abconv preset (as in campaign 2026-12)
K=k_lambda:kaon_lambda_update_tag_v2/k_lambda
N=pi_n:pion_neutron_update_tag_v2/pion_neutron
DATASETS=()
for channel in $K $N; do
  DATASETS+=(
    $channel:5x41:5.0on41.0:ip6_hidiv_41x5
    $channel:9x100:9.0on100.0:ip6_hidiv_100x10
    $channel:10x100:10.0on100.0:ip6_hidiv_100x10
    $channel:9x130:9.0on130.0:ip6_ep_130x10
    $channel:9x275:9.0on275.0:ip6_hidiv_275x9
    $channel:18x275:18.0on275.0:ip6_hidiv_275x18)
done

task=$SLURM_ARRAY_TASK_ID
IFS=: read -r channel stem energy beams preset <<< "${DATASETS[$((task % 12))]}"
chunk=$((task / 12))
first=$((chunk * FILES + 1))
name=msf_${channel}_${energy}_1000evt
split_dir=$BASE/eg-hepmc/$channel/$energy
ab_dir=$BASE/afterburner/$channel/$energy
mkdir -p "$split_dir" "$ab_dir"
echo "$(date) $(hostname) task $task: $channel $energy files $first..$((first + FILES - 1)) preset $preset"

"$PYTHON" "$CODE/simulation_pipeline/03_sullivan_split_hepmc.py" \
  "$GENERATOR/${stem}_crossing_0.000-${beams}_x0.0001-1.0000_q2.0-500.0.root" \
  -o "$split_dir/$name" --events-per-file 1000 --first-file $first --files $FILES \
  --summary "$BASE/eg-hepmc/summary/${channel}_${energy}_$(printf %05d $first).json"

export split_dir ab_dir name preset first FILES
singularity exec -B "$BASE" "$CONTAINER" bash -euo pipefail -c '
  work=$(mktemp -d "$ab_dir/.tmp.XXXXXX"); trap "rm -rf $work" EXIT
  for i in $(seq $first $((first + FILES - 1))); do
    f=${name}_$(printf %05d $i)
    [ -s "$ab_dir/$f.hepmc3.tree.root" ] && continue
    # one seed per file, from its name (same rule as stage 10)
    seed=$(python3 -c "import hashlib,sys; print(int(hashlib.md5(sys.argv[1].encode()).hexdigest()[:8], 16) % (2**31 - 1) + 1)" "$f.hepmc")
    abconv --preset=$preset --plot-off --seed $seed "$split_dir/$f.hepmc" --output "$work/$f" > "$work/log" 2>&1 \
      && grep -q "Events processed: 1000 " "$work/log" || { cat "$work/log"; exit 1; }
    mv "$work/$f.hepmc3.tree.root" "$ab_dir/"
  done'
n=$(for i in $(seq $first $((first + FILES - 1))); do ls "$ab_dir/${name}_$(printf %05d "$i").hepmc3.tree.root"; done | wc -l)
echo "$(date) done: $n afterburner files"
[ "$n" -eq $FILES ]
