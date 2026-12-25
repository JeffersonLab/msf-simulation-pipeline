#!/usr/bin/env python3
"""
03_sullivan_split_hepmc.py

Split a ROOT file of the EIC_mesonsf_generator v2.0.0 (schema_version 3, channels k/lambda and pi/n)
into HepMC3 ASCII files of N events, with the cross-section weight of every event.

The particle record is the generator's own HepMC3 record: beam electron and proton (status 4),
scattered electron and recoil baryon (status 1), and the inclusive hadronic system X (PDG 0,
status 3, documentation only: detector simulation does not transport it).

Weight. The generator writes weight 0 in its default mode (`kinematics_only`). This script fills it
with the prescription of the generator README ("Weight each event by its cross section"):

    w_i = (r-1)/(T-1) * V/r * D_i * J_i      [nb]

    r, T, V   Run.accepted, Run.attempted, Run.phase_volume (of the whole generator run)
    D_i       xsec_tagged_dis * k_int (k/lambda)  or  xsec_taggedLN_dis * pi_int (pi/n)
    J_i       Meta.sampling_jacobian

The sum of w_i over the whole run is Run.integrated_xsection_sullivan. A subsample of n events needs
the factor r/n (100,000 of 10M events: x100).

Event attributes: the fields of `invts` as `dis_<name>` (what eic2ai's mc_dis reads), and
`gen_event_id`, `gen_trial_id`, `gen_xl`, `gen_xm` (meson x: xk or xpi), `gen_ym`, `gen_flux`.

File k (1-based) holds entries (k-1)*N ... k*N-1, so any range of files can be made independently:

    python 03_sullivan_split_hepmc.py INPUT.root -o DIR/k_lambda_9x100_1000evt \
        --events-per-file 1000 --first-file 1 --files 100

Files are written under a temporary name and renamed when complete. A JSON summary with the number
of events and the sum of weights of the range goes to --summary.

Needs: uproot, numpy, awkward.
"""
import argparse
import json
import os

import numpy as np
import uproot

CHANNELS = {
    "k/lambda": {"kernel": "xsec_tagged_dis", "flux": "k_int", "baryon": "lambda", "pdg": 3122,
                 "xm": "xk", "ym": "yk"},
    "pi/n": {"kernel": "xsec_taggedLN_dis", "flux": "pi_int", "baryon": "n", "pdg": 2112,
             "xm": "xpi", "ym": "ypi"},
}
ELECTRON_MASS = 0.000510999


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input")
    parser.add_argument("-o", "--output-prefix", required=True, help="files are <prefix>_<NNNNN>.hepmc")
    parser.add_argument("--events-per-file", type=int, default=1000)
    parser.add_argument("--first-file", type=int, default=1, help="1-based index of the first file to write")
    parser.add_argument("--files", type=int, default=100, help="number of files to write")
    parser.add_argument("--summary", help="JSON file for the event count and the sum of weights")
    return parser.parse_args()


def four_vector(process, name):
    return [process[f"{name[0]}_{c}_{name[1]}"] for c in ("momx", "momy", "momz", "energy")]


def main():
    args = parse_args()
    root = uproot.open(args.input)
    run = {key: value[0] for key, value in root["Run"].arrays(library="np").items()}
    if run["schema_version"] != 3 or run["normalization"] != "fixed_accepted_v1":
        raise SystemExit("not a schema 3 / fixed_accepted_v1 file")
    if run["mode"] != "kinematics_only" or run["weight_valid"]:
        raise SystemExit("this file has generator weights; the kinematics_only formula does not apply")
    channel = CHANNELS[str(run["channel"])]

    start = (args.first_file - 1) * args.events_per_file
    stop = min(start + args.files * args.events_per_file, int(run["accepted"]))
    if start >= stop:
        raise SystemExit(f"no entries in [{start}, {stop})")
    entries = {"entry_start": start, "entry_stop": stop}

    vectors = {"beam_e": ("e", "incident"), "beam_p": ("p", "incident"), "e": ("e", "lab"),
               "baryon": (channel["baryon"], "lab"), "x": ("X", "lab")}
    branches = [f"{a}_{c}_{b}" for a, b in vectors.values() for c in ("momx", "momy", "momz", "energy")]
    branches += [channel["kernel"], channel["flux"], channel["xm"], channel["ym"], "xL", "Q2",
                 "event_id", "trial_id", "pdf_valid"]
    process = root["Process"].arrays(branches, library="np", **entries)
    meta = root["Meta"].arrays(["event_id", "sampling_jacobian"], library="np", **entries)
    events = root["Evnts"].arrays(["invts", "event_id"], **entries)
    invts = {f"dis_{name.lower()}": np.asarray(events["invts"][name]) for name in events["invts"].fields}

    # the three trees must describe the same event in the same entry
    expected = np.arange(start, stop) + 1
    for ids in (process["event_id"], meta["event_id"], np.asarray(events["event_id"])):
        assert np.array_equal(ids, expected), "event_id is not entry + 1"
    assert np.allclose(process["Q2"], invts["dis_q2"], rtol=1e-6), "Q2 of Process and invts differ"

    r, t = float(run["accepted"]), float(run["attempted"])
    weights = ((r - 1) / (t - 1) * float(run["phase_volume"]) / r * process[channel["kernel"]]
               * process[channel["flux"]] * meta["sampling_jacobian"] * process["pdf_valid"])
    assert np.isfinite(weights).all() and (weights >= 0).all(), "bad weights"

    def mass(vector):
        px, py, pz, e = vector
        return np.sqrt(np.maximum(e * e - px * px - py * py - pz * pz, 0.0))

    four = {name: four_vector(process, key) for name, key in vectors.items()}
    # masses: fixed for the beams and e'; from the four-vectors for the baryon and X
    particles = [
        ("P 1 0 11", four["beam_e"], np.full(len(weights), ELECTRON_MASS), 4),
        ("P 2 0 2212", four["beam_p"], mass(four["beam_p"]), 4),
        ("P 3 -1 11", four["e"], np.full(len(weights), ELECTRON_MASS), 1),
        (f"P 4 -1 {channel['pdg']}", four["baryon"], mass(four["baryon"]), 1),
        ("P 5 -1 0", four["x"], mass(four["x"]), 3),
    ]
    attributes = dict(sorted({
        **invts, "gen_event_id": process["event_id"], "gen_trial_id": process["trial_id"],
        "gen_xl": process["xL"], "gen_xm": process[channel["xm"]], "gen_ym": process[channel["ym"]],
        "gen_flux": process[channel["flux"]],
    }.items()))

    # one %-template per event, filled from a list of plain Python columns
    template = "E {n} 1 5\nU GEV MM\nW %.17g\n"
    columns = [weights.tolist()]
    for name, values in attributes.items():
        template += f"A 0 {name} %{'d' if values.dtype.kind in 'iu' else '.10g'}\n"
        columns.append(values.tolist())
    for index, (head, vector, masses, status) in enumerate(particles):
        if index == 2:
            template += "V -1 0 [1,2]\n"
        template += f"{head} %.12g %.12g %.12g %.12g %.9g {status}\n"
        columns += [component.tolist() for component in vector] + [masses.tolist()]
    template = template.replace("E {n} 1 5", "E %d 1 5")

    os.makedirs(os.path.dirname(os.path.abspath(args.output_prefix)), exist_ok=True)
    rows = list(zip(*columns))
    for offset in range(0, len(rows), args.events_per_file):
        number = args.first_file + offset // args.events_per_file
        path = f"{args.output_prefix}_{number:05d}.hepmc"
        with open(path + ".tmp", "w") as out:
            out.write("HepMC::Version 3.02.02\nHepMC::Asciiv3-START_EVENT_LISTING\n")
            out.writelines(template % (i, *row) for i, row in enumerate(rows[offset:offset + args.events_per_file]))
            out.write("HepMC::Asciiv3-END_EVENT_LISTING\n")
        os.replace(path + ".tmp", path)

    summary = {"input": args.input, "channel": str(run["channel"]), "first_file": args.first_file,
               "events": len(rows), "sum_weight_nb": float(weights.sum()), "max_weight_nb": float(weights.max()),
               "run_xsection_nb": float(run["integrated_xsection_sullivan"]), "run_events": int(run["accepted"])}
    print(json.dumps(summary))
    if args.summary:
        os.makedirs(os.path.dirname(os.path.abspath(args.summary)), exist_ok=True)
        with open(args.summary + ".tmp", "w") as out:
            json.dump(summary, out)
        os.replace(args.summary + ".tmp", args.summary)


if __name__ == "__main__":
    main()
