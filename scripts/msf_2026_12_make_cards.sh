#!/bin/bash
# Write the dataset cards for configs/config-msf-26-12.yaml: one card per
# (stage, energy). Run on ifarm from the simulation-pipeline checkout, then
# render each stage's jobs with its NN_*.py script (see the bottom).
#
#   bash scripts/msf_2026_12_make_cards.sh [stage ...]
#
# Stages: afterburner npsim tfb_200ns tfb_2us eicrecon csv (default: all).
# Stage 23 (pools) is cocktail-driven and needs no cards. Cards glob the
# upstream stage's directory, so make them after that stage has produced its
# files (npsim after afterburner, frames after npsim and the pools, eicrecon
# after its input, csv after eicrecon).
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
CFG="$HERE/configs/config-msf-26-12.yaml"
GEN="uv run --no-project --with omegaconf --with pyyaml python -m simulation_pipeline.generate_datasets"
BASE=/work/eic3/users/romanov/meson-structure-2026-12

ENERGIES="5x41 9x100 9x130 9x275"          # signal
FRAME_ENERGIES="9x100 9x130 9x275"         # pools and frames (5x41 has no cocktail inputs)
GENERATOR_FILES=100                        # x 1000 events = 100,000 signal events per energy
STAGES=${*:-"afterburner npsim tfb_200ns tfb_2us eicrecon csv"}

cd "$HERE"
for stage in $STAGES; do
  echo "################ $stage"
  energies=$ENERGIES; [[ $stage == tfb_200ns || $stage == tfb_2us ]] && energies=$FRAME_ENERGIES
  for e in $energies; do
    case $stage in
      afterburner)
        $GEN afterburner -c "$CFG" --energy "$e" --max-files $GENERATOR_FILES ;;
      npsim)
        $GEN npsim -c "$CFG" --energy "$e" ;;
      tfb_200ns)
        $GEN tfb_200ns -c "$CFG" --energy "$e" --slug msf_tfb200ns --input-dir "$BASE/dd4hep/$e" ;;
      tfb_2us)
        $GEN tfb_2us -c "$CFG" --energy "$e" --slug msf_tfb2us --input-dir "$BASE/dd4hep/$e" ;;
      eicrecon)
        # one card per input dataset that exists; 5x41 has the signal only
        $GEN eicrecon -c "$CFG" --energy "$e" --slug msf_signal \
             --input-dir "$BASE/dd4hep/$e" --output-dir "$BASE/reco/$e"
        [[ $e == 5x41 ]] && continue
        [[ -d $BASE/dd4hep-tfb200ns/$e ]] && $GEN eicrecon -c "$CFG" --energy "$e" --slug msf_tfb200ns \
             --input-dir "$BASE/dd4hep-tfb200ns/$e" --output-dir "$BASE/reco-tfb200ns/$e"
        [[ -d $BASE/dd4hep-tfb2us/$e ]] && $GEN eicrecon -c "$CFG" --energy "$e" --slug msf_tfb2us \
             --input-dir "$BASE/dd4hep-tfb2us/$e" --output-dir "$BASE/reco-tfb2us/$e"
        true ;;
      csv)
        $GEN csv_signal -c "$CFG" --energy "$e"
        [[ $e == 5x41 ]] && continue
        [[ -d $BASE/reco-tfb200ns/$e ]] && $GEN csv_tfb200ns -c "$CFG" --energy "$e"
        [[ -d $BASE/reco-tfb2us/$e ]]   && $GEN csv_tfb2us   -c "$CFG" --energy "$e"
        true ;;
      *) echo "unknown stage $stage"; exit 1 ;;
    esac
  done
done

cat <<EOF

Cards written under $BASE/datasets/<stage>/. Render jobs with:
  python simulation_pipeline/10_create_afterburner_jobs.py       -c $CFG
  python simulation_pipeline/23_create_npsim_bgsource_jobs.py    -c $CFG            # no cards: cocktail-driven
  python simulation_pipeline/20_create_npsim_jobs.py             -c $CFG            # after the afterburner ran
  python simulation_pipeline/13_create_timeframe_builder_jobs.py tfb_200ns -c $CFG  # after stages 20 and 23 ran
  python simulation_pipeline/13_create_timeframe_builder_jobs.py tfb_2us  -c $CFG   # LAST, when everything else is ready
  python simulation_pipeline/30_create_eicrecon_jobs.py          -c $CFG            # after its input
  python simulation_pipeline/40_csv_convert.py csv_signal        -c $CFG            # after eicrecon
  python simulation_pipeline/40_csv_convert.py csv_tfb200ns      -c $CFG
  python simulation_pipeline/40_csv_convert.py csv_tfb2us        -c $CFG
EOF
