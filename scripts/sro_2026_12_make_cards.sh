#!/bin/bash
# Write the dataset cards for configs/config-sro-26-12.yaml: one card per
# (slug, system, energy, cut) of the config's sample table, for each stage.
# Run on ifarm from the simulation-pipeline checkout, then render each
# stage's jobs with its NN_*.py script (printed at the end).
#
#   bash scripts/sro_2026_12_make_cards.sh [stage ...] [-- --only SLUG ...]
#
# Stages: unpack inventory npsim tfb_200ns tfb_2us eicrecon csv (default: all).
#   unpack     cleaned plain-text copies of the text files with NaN events
#              (SLIGHT exclusive rho and omega, deuteron DVCS) under
#              <base_dir>/evgen-unpacked: the image's Geant4 HepMC3
#              reader has no gzip support, and the events with NaN momenta
#              (2.3-2.6 %) are left out. Run `inventory` after it.
#   inventory  counts the events of the generator files each card needs
#              (datasets/sample_inventory.yaml); `npsim` cards are made from it.
# Every later stage globs the directory of the stage before it, so make its
# cards after that stage has produced its files. Cards of a stage whose input
# is not there yet are listed and not written.
#
# The 9 GeV background pools are those of campaign 2026-12. The 18x275 pools
# are built once, before the frame stages:
#   python simulation_pipeline/23_create_npsim_bgsource_jobs.py -c configs/config-sro-26-12.yaml
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
CFG="$HERE/configs/config-sro-26-12.yaml"
SAMPLES="uv run --no-project --with omegaconf --with pyyaml --with uproot python -m simulation_pipeline.samples"

STAGES=()
EXTRA=()
while [[ $# -gt 0 ]]; do
  if [[ $1 == -- ]]; then shift; EXTRA=("$@"); break; fi
  STAGES+=("$1"); shift
done
[[ ${#STAGES[@]} -eq 0 ]] && STAGES=(unpack inventory npsim tfb_200ns tfb_2us eicrecon csv)

EVGEN=/cache/eic/EPIC/EVGEN
UNPACKED=/work/eic3/users/romanov/sro-2026-12/evgen-unpacked      # = evgen_unpacked in the config

cd "$HERE"
for stage in "${STAGES[@]}"; do
  echo "################ $stage"
  case $stage in
    unpack)    for packed in "$EVGEN"/EXCLUSIVE/RHO_ABCONV/slight_10x100_Q2of0to1_rho2Pions_ab_hiAcc_*.hepmc.gz \
                             "$EVGEN"/EXCLUSIVE/OMEGA_ABCONV/slight_18x275_Q2of*_omegaNeutralDecay_ab_hiDiv_[0-9][0-9].hepmc.gz \
                             "$EVGEN"/EXCLUSIVE/DVCSD_ABCONV/10x100/DVCS-eD-ab-hiDiv-10x100.hepmc; do
                 plain="$UNPACKED/${packed#"$EVGEN"/}"; plain="${plain%.gz}"
                 mkdir -p "$(dirname "$plain")"
                 $SAMPLES clean-hepmc "$packed" "$plain"            # a complete file or none
               done
               ls "$UNPACKED"/EXCLUSIVE/*/ | wc -l ;;
    inventory) $SAMPLES inventory -c "$CFG" "${EXTRA[@]}" ;;
    npsim|tfb_200ns|tfb_2us)
               $SAMPLES cards "$stage" -c "$CFG" "${EXTRA[@]}" ;;
    eicrecon)  for block in eicrecon eicrecon_tfb200ns eicrecon_tfb2us; do
                 $SAMPLES cards "$block" -c "$CFG" "${EXTRA[@]}"
               done ;;
    csv)       for block in csv_signal csv_tfb200ns csv_tfb2us; do
                 $SAMPLES cards "$block" -c "$CFG" "${EXTRA[@]}"
               done ;;
    *) echo "unknown stage $stage"; exit 1 ;;
  esac
done

cat <<EOF

Cards are under <base_dir>/datasets/<block>/. Render jobs with:
  python simulation_pipeline/20_create_npsim_jobs.py                       -c $CFG
  python simulation_pipeline/13_create_timeframe_builder_jobs.py tfb_200ns -c $CFG   # after stage 20 ran
  python simulation_pipeline/13_create_timeframe_builder_jobs.py tfb_2us   -c $CFG
  python simulation_pipeline/30_create_eicrecon_jobs.py eicrecon           -c $CFG   # after its input
  python simulation_pipeline/30_create_eicrecon_jobs.py eicrecon_tfb200ns  -c $CFG
  python simulation_pipeline/30_create_eicrecon_jobs.py eicrecon_tfb2us    -c $CFG
  python simulation_pipeline/40_csv_convert.py csv_signal                  -c $CFG   # after eicrecon
  python simulation_pipeline/40_csv_convert.py csv_tfb200ns                -c $CFG
  python simulation_pipeline/40_csv_convert.py csv_tfb2us                  -c $CFG
EOF
