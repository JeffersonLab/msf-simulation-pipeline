# Pre-flight scan of the generator events the campaign's npsim jobs read. Two defects, each of which
# ends a whole npsim job at the first such event:
#   nan      a particle momentum, mass or vertex position that is NaN or infinite
#   refused  the record DD4hep's Geant4 input refuses ("Stable particle with daughters",
#            DDG4/src/Geant4InputHandling.cpp, getRelevant): a particle with generator status 2
#            (decayed; any other status except 1 is skipped as documentation and its daughters are
#            walked), which Geant4 defines as stable (proton, electron, nucleus), with daughters
#            whose production time differs from its own (non-zero proper time), and whose PDG code is
#            not on npsim's reject list. A vertex without a position sits where HepMC3 puts it: at the
#            production vertex of its first incoming particle, or at the event position.
#            (A card whose npsim job has the PDG code on its reject list survives these events.)
#   energy   a final-state particle (not a nucleus) with more than twice the energy of the two beams
#            together (without beam particles in the record: more than 100 TeV). Geant4 simulates
#            such a photon or lepton; a hadron above 100 TeV has no hadronic model and ends the job
#            ("had005 ... No HadronicInteraction found out"): defect `energy_fatal`.
#   check_generator_events.py <job list: one line 'card file skip events' per npsim job> <output prefix>
# writes <prefix>.summary.txt and <prefix>.flagged.tsv (card, file, entry, defect, kinds).
# Reads hepmc3 ROOT trees and HepMC3 text files.
import sys, collections, numpy as np

job_list, output_prefix = sys.argv[1], sys.argv[2]
prefix = "hepmc3_event/"
names = ["particles/particles.pid", "particles/particles.status", "vertices/vertices.position.m_v4", "links1", "links2",
         "vertices/vertices.position.m_v1", "vertices/vertices.position.m_v2", "vertices/vertices.position.m_v3", "event_pos/event_pos.m_v4",
         "particles/particles.momentum.m_v1", "particles/particles.momentum.m_v2", "particles/particles.momentum.m_v3",
         "particles/particles.momentum.m_v4", "particles/particles.mass"]
jobs_of_file = collections.OrderedDict()
for line in open(job_list):
    card, path, skip, events = line.split()
    jobs_of_file.setdefault(path, []).append((card, int(skip), int(events)))


def energy_defect(pid, status, energy):
    """(defect, kinds) for the final-state particles above the beam energy, or None."""
    pid, status, energy = np.asarray(pid), np.asarray(status), np.abs(np.asarray(energy, dtype=float))
    beams = energy[status == 4]
    limit = 2.0 * beams.sum() if len(beams) else 1e5
    high = (status == 1) & (np.abs(pid) < 1000000000) & (energy > limit)
    if not high.any():
        return None
    fatal = high & (np.abs(pid) > 100) & (energy > 1e5)
    return ("energy_fatal" if fatal.any() else "energy"), sorted({(int(k), 1) for k in pid[high]})


def massive_stable(pid):
    return (np.abs(pid) == 2212) | (np.abs(pid) == 11) | (np.abs(pid) >= 1000000000)


def refused_kinds(pid, status, born_vertex, end_vertex, incoming_of, vertex_time, position_set, event_time):
    """(pid, status) of the particles of one event that DD4hep refuses.
    born_vertex / end_vertex: particle index -> vertex key; incoming_of: vertex key -> particle indices."""
    def effective_time(vertex, depth=0):
        if position_set.get(vertex, False):
            return float(vertex_time[vertex])
        if depth < 50:
            for particle in incoming_of.get(vertex, []):
                if particle in born_vertex:
                    return effective_time(born_vertex[particle], depth + 1)
        return float(event_time)
    has_outgoing = set(born_vertex.values())
    kinds = set()
    for particle, vertex in end_vertex.items():
        if vertex not in has_outgoing or particle not in born_vertex:
            continue
        if status[particle] not in (0, 2) or not massive_stable(np.int64(pid[particle])):
            continue
        t_born, t_end = effective_time(born_vertex[particle]), effective_time(vertex)
        if abs(t_end - t_born) > 1e-15 * max(abs(t_born), abs(t_end)):          # DD4hep's own precision
            kinds.add((int(pid[particle]), int(status[particle])))
    return sorted(kinds)


def scan_root(path, start, stop):
    import uproot
    tree = uproot.open(path)["hepmc3_tree"]
    stop = min(stop, tree.num_entries)
    found = []                                          # (entry, defect, kinds)
    for begin in range(start, stop, 2000):
        data = tree.arrays([prefix + n for n in names], entry_start=begin, entry_stop=min(begin + 2000, stop), library="np")
        column = lambda index: data[prefix + names[index]]
        for event in range(len(column(0))):
            pid, status, vertex_time = column(0)[event], column(1)[event], column(2)[event]
            links1, links2 = column(3)[event].astype(np.int64), column(4)[event].astype(np.int64)
            numbers = [column(i)[event] for i in (9, 10, 11, 12, 13, 2, 5, 6, 7)]
            if not all(np.isfinite(values).all() for values in numbers):
                found.append((begin + event, "nan", []))
                continue
            high = energy_defect(pid, status, column(12)[event])
            if high:
                found.append((begin + event, high[0], high[1]))
                continue
            candidates = massive_stable(pid) & ((status == 2) | (status == 0))
            if not candidates.any():
                continue
            incoming = links1 > 0                          # particle links1 ends in vertex links2
            born_vertex = {int(p) - 1: int(-v - 1) for v, p in zip(links1[~incoming], links2[~incoming])}
            end_vertex = {int(p) - 1: int(-v - 1) for p, v in zip(links1[incoming], links2[incoming]) if candidates[p - 1]}
            if not end_vertex:
                continue
            incoming_of = {}
            for p, v in zip(links1[incoming], links2[incoming]):
                incoming_of.setdefault(int(-v - 1), []).append(int(p) - 1)
            set_flags = (column(5)[event] != 0) | (column(6)[event] != 0) | (column(7)[event] != 0) | (vertex_time != 0)
            kinds = refused_kinds(pid, status, born_vertex, end_vertex, incoming_of, vertex_time,
                                  dict(enumerate(set_flags)), np.atleast_1d(column(8)[event])[0])
            if kinds:
                found.append((begin + event, "refused", kinds))
    return found, stop


def scan_text(path, start, stop):
    """HepMC3 text: `P id parent pid px py pz e m status`, `V id status [incoming] [@ x y z t]`.
    A positive parent is the mother particle (a vertex of its own, without a position)."""
    import gzip
    opener = gzip.open if path.endswith(".gz") else open
    found, entry, lines = [], -1, []

    def close_event():
        if entry < start or not lines:
            return
        pid, status, born_vertex, incoming_of, vertex_time, position_set, bad, energy = {}, {}, {}, {}, {}, {}, False, {}
        for words in lines:
            if words[0] == "P":
                index, parent = int(words[1]), int(words[2])
                numbers = [float(word) for word in words[4:9]]
                bad = bad or not np.isfinite(numbers).all()
                pid[index], status[index], energy[index] = int(words[3]), int(words[9]), numbers[3]
                if parent > 0:                              # implicit vertex after the mother particle
                    born_vertex[index] = ("after", parent)
                    incoming_of.setdefault(("after", parent), []).append(parent)
                elif parent < 0:
                    born_vertex[index] = parent
            elif words[0] == "V":
                vertex = int(words[1])
                incoming_of.setdefault(vertex, []).extend(int(w) for w in words[3].strip("[]").split(",") if w)
                if "@" in words:
                    position = [float(word) for word in words[words.index("@") + 1:words.index("@") + 5]]
                    bad = bad or not np.isfinite(position).all()
                    vertex_time[vertex], position_set[vertex] = position[3], any(position)
        if bad:
            found.append((entry, "nan", []))
            return
        order = sorted(pid)
        high = energy_defect([pid[i] for i in order], [status[i] for i in order], [energy[i] for i in order])
        if high:
            found.append((entry, high[0], high[1]))
            return
        end_vertex = {}
        for vertex, particles in incoming_of.items():
            for particle in particles:
                end_vertex.setdefault(particle, vertex)
        kinds = refused_kinds(pid, status, born_vertex, end_vertex, incoming_of, vertex_time, position_set, 0.0)
        if kinds:
            found.append((entry, "refused", kinds))

    with opener(path, "rt") as handle:
        for line in handle:
            if line.startswith("E "):
                close_event()
                entry += 1
                lines = []
                if entry >= stop:
                    break
            elif entry >= start and line[:2] in ("P ", "V "):
                lines.append(line.split())
        else:
            close_event()
            entry += 1
    return found, min(stop, entry)


per_card = collections.OrderedDict()
with open(output_prefix + ".flagged.tsv", "w") as flagged_file:
    for path, jobs in jobs_of_file.items():
        card = jobs[0][0]
        record = per_card.setdefault(card, {"jobs": 0, "events": 0, "nan": 0, "refused": 0, "jobs_nan": 0, "jobs_refused": 0,
                                            "energy": 0, "energy_fatal": 0, "jobs_energy": 0, "jobs_energy_fatal": 0,
                                            "kinds": collections.Counter(), "not_scanned": 0})
        start = min(skip for _, skip, _ in jobs); stop = max(skip + events for _, skip, events in jobs)
        try:
            found, stop = (scan_root if path.endswith(".root") else scan_text)(path, start, stop)
        except Exception as error:
            print("ERROR", path, repr(error), flush=True); record["jobs"] += len(jobs); record["not_scanned"] += len(jobs); continue
        for entry, defect, kinds in found:
            flagged_file.write("%s\t%s\t%d\t%s\t%s\n" % (card, path, entry, defect, kinds))
            for kind in kinds: record["kinds"][kind] += 1
        for _, skip, events in jobs:
            inside = [defect for entry, defect, _ in found if skip <= entry < skip + events]
            record["jobs"] += 1; record["events"] += events
            for defect in ("nan", "refused", "energy", "energy_fatal"):
                record[defect] += inside.count(defect); record["jobs_" + defect] += defect in inside
        flagged_file.flush()
with open(output_prefix + ".summary.txt", "w") as summary:
    lines = ["%-48s %5s %8s %6s %9s %8s %9s %7s %9s %6s %9s  %s" % ("card", "jobs", "events", "nan", "jobs hit", "refused", "jobs hit",
                                                                    "energy", "jobs hit", "fatal", "jobs hit", "(pid, status): events")]
    for card, r in per_card.items():
        if r["nan"] or r["refused"] or r["energy"] or r["energy_fatal"] or r["not_scanned"]:
            note = "  NOT SCANNED: %d jobs" % r["not_scanned"] if r["not_scanned"] else ""
            lines.append("%-48s %5d %8d %6d %9d %8d %9d %7d %9d %6d %9d  %s%s" % (
                card, r["jobs"], r["events"], r["nan"], r["jobs_nan"], r["refused"], r["jobs_refused"], r["energy"], r["jobs_energy"],
                r["energy_fatal"], r["jobs_energy_fatal"], dict(r["kinds"]) or "", note))
    total = lambda key: sum(r[key] for r in per_card.values())
    lines.append("TOTAL cards %d  jobs %d  events %d | nan events %d in %d jobs | refused events %d in %d jobs | energy events %d (fatal %d in %d jobs) | jobs not scanned %d" % (
        len(per_card), total("jobs"), total("events"), total("nan"), total("jobs_nan"), total("refused"), total("jobs_refused"),
        total("energy") + total("energy_fatal"), total("energy_fatal"), total("jobs_energy_fatal"), total("not_scanned")))
    summary.write("\n".join(lines) + "\n"); print("\n".join(lines))
