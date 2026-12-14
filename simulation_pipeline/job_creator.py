"""
job_creator.py

A reusable JobCreator class for generating and managing HPC workflow scripts.
Supports both SLURM submission and local sequential execution.

EXAMPLES:
--------

1. Minimal Working Example:
```python
from job_creator import JobCreator

# Define how output files are named
def output_name(input_file, output_dir):
    basename = os.path.basename(input_file).replace('.in', '.out')
    return os.path.join(output_dir, basename)

# Create runner with required parameters
runner = JobCreator(
    input_files=['file1.in', 'file2.in'],
    output_file_name_func=output_name,
    output_dir='/path/to/output',
    bind_dirs=['/data', '/home']
)

# Set the job template (what runs inside container)
runner.container_job_template = '''#!/bin/bash
echo "Processing {input_file}"
my_program --input {input_file} --output {output_file} --events {events}
echo "Done!"
'''

# Generate all scripts
runner.run()
```

2. Advanced Example with Custom Generation:
```python
from job_creator import JobCreator

def output_name(input_file, output_dir):
    return os.path.join(output_dir, os.path.basename(input_file) + '.processed')

# Initialize with full configuration
runner = JobCreator(
    input_files=glob.glob('*.hepmc'),
    output_file_name_func=output_name,
    output_dir='/scratch/results',
    bind_dirs=['/cvmfs', '/scratch'],
    events=10000,
    container='/cvmfs/singularity.opensciencegrid.org/my_image:latest',
    slurm_time='48:00:00',
    slurm_cpus_per_task=4,
    slurm_mem_per_cpu='2G',   # farm provisioning: 2GB per CPU
    slurm_account='physics',
    slurm_partition='gpu'
)

# Custom container script generation
def custom_generate(input_file):
    basename = os.path.splitext(os.path.basename(input_file))[0]
    
    # Add custom logic here
    special_params = calculate_params(input_file)
    
    content = f'''#!/bin/bash
set -e
echo "Custom processing for {basename}"
my_special_program --params {special_params} --input {input_file}
'''
    
    return {
        'basename': basename,
        'content': content
    }

# Replace default generator
runner.generate_container_script = custom_generate

# Set custom SLURM template if needed
runner.slurm_script_template = '''#!/bin/bash
#SBATCH --gres=gpu:1
#SBATCH --account={account}
...
'''

runner.run()
```
"""

import argparse
import os
import textwrap
import datetime
from pathlib import Path
from typing import List, Dict, Callable, Optional
from glob import glob
from omegaconf import OmegaConf
import yaml

class JobCreator:
    """Flexible job runner for HPC workflows with container support."""
    
    def __init__(self, 
                 input_files: List[str],
                 output_file_name_func: Callable[[str, str], str],
                 output_dir: str,
                 bind_dirs: List[str],
                 events: int = 5000,
                 beam_config: str = "",
                 job_name: str = "",              # SLURM job name and dataset label; default = beam_config
                 container: str = '/cvmfs/singularity.opensciencegrid.org/eicweb/eic_xl:nightly',
                 slurm_time: str = '24:00:00',
                 slurm_cpus_per_task: int = 1,
                 # The JLab farm is provisioned for 2GB of memory per CPU.
                 # Requesting more makes SLURM allocate extra CPUs just to cover
                 # the memory (mem=5G -> 2 CPUs billed) and idles the farm.
                 slurm_mem_per_cpu: str = '2G',
                 slurm_account: str = 'eic',
                 slurm_partition: str = 'production',
                 slurm_array_chunk: int = 10000,  # farm MaxArraySize = 10001
                 slurm_files_per_job: int = 1,    # files/array task; 1 = one job per file (CSV stages override)
                 slurm_array_throttle: int = 0,   # max SIMULTANEOUS array tasks (%N); 0 = no limit
                 slurm_tmp_disk: str = "",        # /scratch to request via --gres=disk:N (e.g. "100G"); "" = none.
                                                  # JLab enforces this since 2026-02-17: without the gres a job's
                                                  # per-job /scratch project quota is ~zero and staging fails ENOSPC.
                 farm_out_dir: str = None,        # SLURM stdout/stderr base; default /farm_out/$USER
                 log_max_mb: float = 10,          # per-file log cap (stdout and stderr each); 0 = no cap
                 farm_out_budget_gb: float = 20,  # submit refuses if worst-case logs exceed this; 0 = no check
                 ):
        """Initialize JobCreator with configuration."""
        
        # Initialize config dictionary first
        self.config = {
            'timestamp': datetime.datetime.now().isoformat(),
            'script_version': '1.0.0'
        }
        
        # Update config with parsed arguments.
        # Keep remote URLs (e.g. root:// XRootD PFNs) verbatim; only localize real paths.
        self.config['input_files'] = [f if '://' in f else os.path.abspath(f)
                                      for f in input_files]
        self.config['output_dir'] = os.path.abspath(output_dir)
        self.config['jobs_dir'] = os.path.join(self.config['output_dir'], 'jobs')
        # SLURM stdout/stderr must NOT be written to /work: farm jobs streaming
        # logs there overload the work file server (admin requirement). Logs go
        # under farm_out_dir instead, mirroring the output path so they are easy
        # to find:  /farm_out/<user>/work/eic3/.../csv-reco/9x130/
        if farm_out_dir is None:
            farm_out_dir = f"/farm_out/{os.environ.get('USER', 'unknown')}"
        self.config['logs_dir'] = os.path.join(
            os.path.abspath(farm_out_dir), self.config['output_dir'].lstrip('/'))
        # farm_out is auto-purged after a few days; every job gzip-copies its
        # own SLURM log/err here (next to jobs/) at exit, so post-mortems of
        # failed productions survive the purge. One small write at job end -
        # not the streaming-to-/work pattern the admins forbid.
        self.config['saved_logs_dir'] = os.path.join(self.config['output_dir'], 'logs')
        self.config['bind_dirs'] = [os.path.abspath(binddir) for binddir in bind_dirs]
        self.config['events'] = events
        self.config['container'] = container
        self.config['slurm_time'] = slurm_time
        self.config['slurm_cpus_per_task'] = slurm_cpus_per_task
        self.config['slurm_mem_per_cpu'] = slurm_mem_per_cpu  # Fixed name
        self.config['slurm_account'] = slurm_account
        self.config['slurm_partition'] = slurm_partition
        # Max tasks per sbatch --array call (stay under the cluster MaxArraySize)
        self.config['slurm_array_chunk'] = slurm_array_chunk
        # Number of input files each array task processes sequentially. Batching
        # files into one job amortizes SLURM's per-job overhead so jobs run for
        # minutes instead of seconds (farm admins flag <2 min jobs). Each file is
        # still a separate singularity+converter invocation, so one bad file only
        # warns and the rest of the chunk continues.
        self.config['slurm_files_per_job'] = max(1, int(slurm_files_per_job))
        # %N concurrency cap on array submissions. The farm cancels campaigns
        # whose concurrent tasks saturate the work file server; this caps how
        # many tasks run at once regardless of how many are queued.
        self.config['slurm_array_throttle'] = max(0, int(slurm_array_throttle))
        # Jobs that stage inputs to the node's local disk must land on nodes
        # that HAVE that much: farm /scratch sizes vary (8 GB nodes exist)
        # and a too-small node fails the job at its space guard.
        self.config['slurm_tmp_disk'] = str(slurm_tmp_disk or "")
        # /farm_out and home have small per-user quotas. On 2026-11-07 npsim on
        # whole 2 us frames printed 3.5 MB of INFO lines per frame (one per
        # primary vertex); 64 concurrent tasks filled the /farm_out quota in an
        # hour, every later log write failed and 309 queued tasks died within a
        # minute each. Three guards follow from that:
        #  - each file's stdout and stderr are capped at log_max_mb (first part
        #    kept, then the last 200 lines; the total bytes produced is printed),
        #  - each array task first writes 1 MB to the log and output dirs and,
        #    if that fails, holds its own array instead of failing fast,
        #  - submit_jobs.sh probes the same dirs and refuses to submit when the
        #    worst-case log volume exceeds farm_out_budget_gb.
        self.config['log_max_mb'] = float(log_max_mb or 0)
        self.config['farm_out_budget_gb'] = float(farm_out_budget_gb or 0)
        self.config['beam_config'] = beam_config
        # beam_config is the suffix of the detector compact file; job_name is
        # what SLURM and the submit scripts show. They differ for sample cards
        # (several datasets share one beam energy).
        self.config['job_name'] = job_name or beam_config

        # Store output filename function
        self.output_file_name_func = output_file_name_func
        
        # Templates - MUST be set by user
        self.container_script_template = None
        self.slurm_script_template = self.get_default_slurm_template()
        
        # Job generation function - can be replaced
        self.container_script_generate_func = self.default_container_script_generator

        self.container_script_params_updater: Callable = None

        # Optional hook: job/script basename for an input token. Stages that
        # fan one input file out into several jobs (chunk_token below) set it
        # so each chunk gets its own script, log and output name.
        self.basename_func: Callable = None
        
        # Initialize storage for generated scripts
        self.generated_scripts = {
            'container': [],
            'slurm': []
        }
        
        # Pretty print configuration
        self.print_config()


    # Shell functions shared by the per-file and the array SLURM templates.
    # Braces are doubled because the templates go through str.format().
    #
    # cap_log: pass the first LOG_MAX_BYTES of a stream, then keep reading (so
    # the program never sees a broken pipe) but print only the last 200 lines
    # at the end, plus the number of bytes the program produced.
    # space_ok: write and remove a 1 MB probe file; fails when the directory's
    # filesystem or quota is full (NFS quota errors show up at close).
    SHELL_GUARDS = textwrap.dedent("""\
        LOG_MAX_BYTES={log_max_bytes}
        cap_log() {{
            LC_ALL=C awk -v max="$LOG_MAX_BYTES" -v keep=200 '
                {{ n += length($0) + 1 }}
                max == 0 || n <= max {{ print; fflush(); next }}
                {{ dropped++; ring[dropped % keep] = $0 }}
                END {{
                    if (dropped > 0) {{
                        printf "##### LOG CAP: %d lines dropped after the first %d bytes; the last %d lines follow\\n", dropped, max, (dropped < keep ? dropped : keep)
                        first = (dropped > keep) ? dropped - keep + 1 : 1
                        for (i = first; i <= dropped; i++) print ring[i % keep]
                    }}
                    if (n > 0) printf "##### LOG BYTES: %d produced\\n", n
                }}'
        }}
        space_ok() {{
            local probe="$1/.space_probe_${{SLURM_JOB_ID:-$$}}"
            mkdir -p "$1" 2>/dev/null || return 1
            if dd if=/dev/zero of="$probe" bs=1M count=1 status=none 2>/dev/null; then
                rm -f "$probe"; return 0
            fi
            rm -f "$probe"; return 1
        }}
        """)

    def get_default_slurm_template(self) -> str:
        """Default SLURM submission script template."""
        return textwrap.dedent("""\
        #!/bin/bash
        #SBATCH --account={slurm_account}
        #SBATCH --partition={slurm_partition}
        #SBATCH --job-name={basename}
        #SBATCH --time={slurm_time}
        #SBATCH --cpus-per-task={slurm_cpus_per_task}
        #SBATCH --mem-per-cpu={slurm_mem_per_cpu}{tmp_disk_line}
        #SBATCH --output={log_file}
        #SBATCH --error={err_file}

        set -eo pipefail

        """) + self.SHELL_GUARDS + textwrap.dedent("""
        for d in "{logs_dir}" "{output_dir}"; do
            if ! space_ok "$d"; then
                echo "ABORT: cannot write 1 MB to $d (disk or quota full)" >&2
                exit 75
            fi
        done

        # farm_out logs are purged after a few days: gzip-copy them next to the
        # job scripts at exit so failures stay diagnosable. Runs on normal exit
        # and on TERM (walltime/scancel); only SIGKILL leaves no copy.
        save_logs() {{
            mkdir -p "{saved_logs_dir}"
            gzip -c "{log_file}" > "{saved_logs_dir}/{basename}.slurm.log.gz" 2>/dev/null || true
            gzip -c "{err_file}" > "{saved_logs_dir}/{basename}.slurm.err.gz" 2>/dev/null || true
        }}
        trap save_logs EXIT
        trap 'exit 143' TERM INT HUP

        echo "Starting job for {basename} at $(date)"
        echo "Running on: $(hostname)"

        singularity exec {bindings} {container} {container_script} 2> >(cap_log >&2) | cap_log

        echo "Job finished at $(date)"
        """)


    def job_basename(self, input_file: str) -> str:
        """Script/log/job name for one input (or chunk token)."""
        if self.basename_func:
            return self.basename_func(input_file)
        return os.path.splitext(os.path.basename(input_file))[0]

    def default_container_script_generator(self, input_file: str) -> Dict[str, str]:
        """Generate the container execution script content."""
        basename = self.job_basename(input_file)

        params = {
            'input_file': input_file,
            'output_file': self.output_file_name_func(input_file, self.config['output_dir']),
            'output_dir': self.config['output_dir'],
            'basename': basename,
            'events': self.config['events'],
            **self.config  # Include all config variables
        }

        # If user provided a params updater, apply it
        if self.container_script_params_updater:
            params = self.container_script_params_updater(params)
        
        content = self.container_script_template.format(**params)
        
        return {
            'basename': basename,
            'content': content
        }

    
    def create_directories(self):
        """Create necessary directories for job scripts and logs."""
        os.makedirs(self.config['output_dir'], exist_ok=True)
        os.makedirs(self.config['jobs_dir'], exist_ok=True)
        os.makedirs(self.config['logs_dir'], exist_ok=True)
        os.makedirs(self.config['saved_logs_dir'], exist_ok=True)


    def write_container_script(self, input_file: str) -> str:
        """Write container execution script for a single input file."""
        script_data = self.container_script_generate_func(input_file)
        basename = script_data['basename']
        
        script_path = os.path.join(self.config['jobs_dir'], f"{basename}.container.sh")
        with open(script_path, 'w') as f:
            f.write(script_data['content'])
        os.chmod(script_path, 0o755)
        
        self.generated_scripts['container'].append(script_path)
        return script_path

    def write_slurm_script(self, input_file: str, container_script: str) -> str:
        """Write SLURM submission script for a single input file."""
        basename = self.job_basename(input_file)

        bindings = ' '.join([f'-B {binddir}:{binddir}' for binddir in self.config['bind_dirs']])
        
        params = {
            'basename': basename,
            'slurm_account': self.config['slurm_account'],
            'slurm_partition': self.config['slurm_partition'],
            'slurm_time': self.config['slurm_time'],
            'slurm_cpus_per_task': self.config['slurm_cpus_per_task'],
            'slurm_mem_per_cpu': self.config['slurm_mem_per_cpu'],
            'tmp_disk_line': ("\n#SBATCH --gres=disk:" + self.config['slurm_tmp_disk'])
                             if self.config['slurm_tmp_disk'] else "",
            'log_file': os.path.join(self.config['logs_dir'], f"{basename}.slurm.log"),
            'err_file': os.path.join(self.config['logs_dir'], f"{basename}.slurm.err"),
            'saved_logs_dir': self.config['saved_logs_dir'],
            'logs_dir': self.config['logs_dir'],
            'output_dir': self.config['output_dir'],
            'log_max_bytes': int(self.config['log_max_mb'] * 1024 * 1024),
            'container': self.config['container'],
            'container_script': container_script,
            'bindings': bindings,  # Fixed: was 'bind_dir'
            'beam_config': self.config['beam_config']
        }
        
        script_content = self.slurm_script_template.format(**params)
        script_path = os.path.join(self.config['jobs_dir'], f"{basename}.slurm.sh")
        
        with open(script_path, 'w') as f:
            f.write(script_content)
        os.chmod(script_path, 0o755)
        
        self.generated_scripts['slurm'].append(script_path)
        return script_path
    
    def get_default_array_template(self) -> str:
        """SLURM job-array script: one array task = a chunk of FILES_PER_JOB files.

        Each task processes its slice of container_scripts.list sequentially,
        running one singularity+converter invocation per file. Batching many
        short files into one job keeps job runtimes above the farm's minimum
        (the scheduler penalizes floods of <2 min jobs) while preserving
        per-file isolation: a file that fails only logs a warning and the rest
        of the chunk continues.

        The global task index is SLURM_ARRAY_TASK_ID + OFFSET (OFFSET lets the
        task range be submitted in chunks that respect MaxArraySize). Task T
        owns list lines [T*FILES_PER_JOB + 1 .. (T+1)*FILES_PER_JOB].
        """
        return textwrap.dedent("""\
        #!/bin/bash
        #SBATCH --account={slurm_account}
        #SBATCH --partition={slurm_partition}
        #SBATCH --job-name={job_name}
        #SBATCH --time={slurm_time}
        #SBATCH --cpus-per-task={slurm_cpus_per_task}
        #SBATCH --mem-per-cpu={slurm_mem_per_cpu}{tmp_disk_line}
        #SBATCH --output={logs_dir}/array_%A_%a.slurm.log
        #SBATCH --error={logs_dir}/array_%A_%a.slurm.err

        # No `set -e`: one failing file must not abort the rest of the chunk.
        set -uo pipefail

        """) + self.SHELL_GUARDS + textwrap.dedent("""
        # A full /farm_out or output quota makes every task fail within seconds,
        # and the scheduler then burns through the whole queue (309 tasks on
        # 2026-11-07). Probe first; on failure hold the rest of this array so a
        # person can free space and `scontrol release` it.
        for d in "{logs_dir}" "{output_dir}"; do
            if ! space_ok "$d"; then
                scontrol hold "$SLURM_ARRAY_JOB_ID" 2>/dev/null || true
                echo "ABORT: cannot write 1 MB to $d (disk or quota full); array $SLURM_ARRAY_JOB_ID put on hold" >&2
                exit 75
            fi
        done

        # farm_out logs are purged after a few days: gzip-copy this task's
        # log/err next to the job scripts at exit (normal end, walltime TERM,
        # scancel; only SIGKILL leaves no copy).
        save_logs() {{
            mkdir -p "{saved_logs_dir}"
            gzip -c "{logs_dir}/array_${{SLURM_ARRAY_JOB_ID}}_${{SLURM_ARRAY_TASK_ID}}.slurm.log" \\
                > "{saved_logs_dir}/array_${{SLURM_ARRAY_JOB_ID}}_${{SLURM_ARRAY_TASK_ID}}.slurm.log.gz" 2>/dev/null || true
            gzip -c "{logs_dir}/array_${{SLURM_ARRAY_JOB_ID}}_${{SLURM_ARRAY_TASK_ID}}.slurm.err" \\
                > "{saved_logs_dir}/array_${{SLURM_ARRAY_JOB_ID}}_${{SLURM_ARRAY_TASK_ID}}.slurm.err.gz" 2>/dev/null || true
        }}
        trap save_logs EXIT
        trap 'exit 143' TERM INT HUP

        FILES_PER_JOB={files_per_job}
        TASK=$((SLURM_ARRAY_TASK_ID + ${{OFFSET:-0}}))
        START=$((TASK * FILES_PER_JOB))

        echo "############################################################"
        echo "# CHUNK START   task=$SLURM_ARRAY_TASK_ID offset=${{OFFSET:-0}} global=$TASK"
        echo "# list lines    $((START + 1))..$((START + FILES_PER_JOB))"
        echo "# host          $(hostname)"
        echo "# start         $(date)"
        echo "############################################################"

        n_ok=0
        n_fail=0
        failed=()
        chunk_t0=$SECONDS

        for i in $(seq 0 $((FILES_PER_JOB - 1))); do
            LINE=$((START + i + 1))
            CONTAINER_SCRIPT=$(sed -n "${{LINE}}p" "{list_file}")
            [ -z "$CONTAINER_SCRIPT" ] && continue

            echo ""
            echo ">>>>> START  line $LINE  $CONTAINER_SCRIPT  ($(date +%H:%M:%S))"
            file_t0=$SECONDS
            singularity exec {bindings} {container} "$CONTAINER_SCRIPT" 2> >(cap_log >&2) | cap_log
            rc=${{PIPESTATUS[0]}}
            if [ "$rc" -eq 0 ]; then
                n_ok=$((n_ok + 1))
                echo "<<<<< OK     line $LINE  ($((SECONDS - file_t0))s)"
            else
                n_fail=$((n_fail + 1))
                failed+=("$CONTAINER_SCRIPT")
                echo "<<<<< FAIL   line $LINE  exit $rc  ($((SECONDS - file_t0))s)  -- see log above"
            fi
        done

        n_done=$((n_ok + n_fail))
        echo ""
        echo "############################################################"
        echo "# CHUNK SUMMARY  global=$TASK"
        echo "#   attempted : $n_done"
        echo "#   ok        : $n_ok"
        echo "#   failed    : $n_fail"
        echo "#   walltime  : $((SECONDS - chunk_t0))s"
        if [ "$n_fail" -gt 0 ]; then
            echo "#   failed files:"
            for f in "${{failed[@]}}"; do
                echo "#     - $f"
            done
        fi
        echo "#   finished  : $(date)"
        echo "############################################################"

        # Non-zero exit if any file failed, so the task shows FAILED in sacct
        # (but only after every file was attempted).
        [ "$n_fail" -eq 0 ]
        """)

    def write_array_script(self) -> str:
        """Write container_scripts.list and the job-array SLURM script."""
        jobs_dir = self.config['jobs_dir']

        list_file = os.path.join(jobs_dir, 'container_scripts.list')
        with open(list_file, 'w') as f:
            f.write('\n'.join(self.generated_scripts['container']) + '\n')

        bindings = ' '.join([f'-B {d}:{d}' for d in self.config['bind_dirs']])
        content = self.get_default_array_template().format(
            slurm_account=self.config['slurm_account'],
            slurm_partition=self.config['slurm_partition'],
            slurm_time=self.config['slurm_time'],
            slurm_cpus_per_task=self.config['slurm_cpus_per_task'],
            slurm_mem_per_cpu=self.config['slurm_mem_per_cpu'],
            tmp_disk_line=("\n#SBATCH --gres=disk:" + self.config['slurm_tmp_disk'])
                          if self.config['slurm_tmp_disk'] else "",
            job_name=self.config['job_name'] or 'jobs',
            logs_dir=self.config['logs_dir'],
            output_dir=self.config['output_dir'],
            log_max_bytes=int(self.config['log_max_mb'] * 1024 * 1024),
            saved_logs_dir=self.config['saved_logs_dir'],
            list_file=list_file,
            bindings=bindings,
            container=self.config['container'],
            files_per_job=self.config['slurm_files_per_job'],
        )

        script_path = os.path.join(jobs_dir, 'array.slurm.sh')
        with open(script_path, 'w') as f:
            f.write(content)
        os.chmod(script_path, 0o755)
        return script_path

    def submit_guard_lines(self, n_tasks: int) -> List[str]:
        """Shell lines that stop a submission which would fill /farm_out.

        1. Write 1 MB to the log dir and the output dir; refuse if either fails.
           Warn (do not refuse) when the home directory is full.
        2. Worst-case log volume = tasks x files per task x 2 streams x cap.
           Refuse above farm_out_budget_gb unless FORCE_LOG_BUDGET=1.
        """
        cap_mb = self.config['log_max_mb']
        budget_gb = self.config['farm_out_budget_gb']
        files = n_tasks * self.config['slurm_files_per_job']
        lines = [
            "space_ok() {",
            "    local probe=\"$1/.space_probe_$$\"",
            "    mkdir -p \"$1\" 2>/dev/null || return 1",
            "    if dd if=/dev/zero of=\"$probe\" bs=1M count=1 status=none 2>/dev/null; then rm -f \"$probe\"; return 0; fi",
            "    rm -f \"$probe\"; return 1",
            "}",
            f"for d in \"{self.config['logs_dir']}\" \"{self.config['output_dir']}\"; do",
            "    if ! space_ok \"$d\"; then",
            "        echo \"REFUSING TO SUBMIT: cannot write 1 MB to $d (disk or quota full). Free space first.\" >&2",
            "        exit 2",
            "    fi",
            "done",
            "space_ok \"$HOME\" || echo \"WARNING: home directory $HOME is full (jobs do not need it, but the admins will ask)\" >&2",
        ]
        if cap_mb > 0 and budget_gb > 0:
            worst_gb = files * 2 * cap_mb / 1024
            lines += [
                f"# worst-case logs: {files} files x 2 streams x {cap_mb:g} MB cap = {worst_gb:.2f} GB "
                f"(budget farm_out_budget_gb = {budget_gb:g} GB)",
            ]
            if worst_gb > budget_gb:
                lines += [
                    "if [ \"${FORCE_LOG_BUDGET:-0}\" != 1 ]; then",
                    f"    echo \"REFUSING TO SUBMIT: worst-case logs {worst_gb:.2f} GB exceed the /farm_out budget "
                    f"of {budget_gb:g} GB. Lower slurm_log_max_mb, raise farm_out_budget_gb after checking the "
                    f"quota, or rerun with FORCE_LOG_BUDGET=1.\" >&2",
                    "    exit 2",
                    "fi",
                ]
        return lines + [""]

    def write_submit_all_script(self):
        """Write the submit script for THIS dataset's jobs (one energy/beam config).

        One sbatch call covers up to slurm_array_chunk tasks (vs one sbatch
        per file, which made submitting thousands of jobs as slow as running
        them). Per-file .slurm.sh scripts are still generated for reruns of
        individual files.

        Deliberately named `submit_jobs.sh`, NOT `submit_all_slurm_jobs.sh`:
        the only script that submits *all* datasets is the aggregate one that
        write_top_master_scripts() puts one level up. Two files with the same
        name at different levels made it easy to `cd` into the last dataset's
        jobs/ dir, run "submit all", and silently submit a single energy.
        """
        script_path = os.path.join(self.config['jobs_dir'], 'submit_jobs.sh')
        array_script = self.write_array_script()

        n_files = len(self.generated_scripts['container'])
        files_per_job = self.config['slurm_files_per_job']
        # Each array task processes files_per_job files, so we submit tasks
        # (chunks of files), not one task per file. Round up so the last,
        # possibly-partial chunk is covered.
        n_tasks = (n_files + files_per_job - 1) // files_per_job
        chunk = self.config['slurm_array_chunk']
        dataset = self.config['job_name'] or os.path.basename(self.config['output_dir'])

        script_lines = [
            "#!/bin/bash",
            "set -e",
            "",
            f"# Submits ONLY the '{dataset}' dataset: {n_files} files as {n_tasks} "
            f"SLURM array task(s), {files_per_job} file(s) per task "
            f"(MaxArraySize chunk {chunk}).",
            "# To submit every dataset, use submit_all_slurm_jobs.sh one level up.",
            "",
            f"echo \"Submitting dataset '{dataset}' ({n_files} files, {n_tasks} array tasks)\"",
            f"echo \"  output: {self.config['output_dir']}\"",
            f"echo \"  logs:   {self.config['logs_dir']}\"",
            "",
        ]
        script_lines += self.submit_guard_lines(n_tasks)
        throttle = self.config['slurm_array_throttle']
        throttle_spec = f"%{throttle}" if throttle else ""
        for offset in range(0, n_tasks, chunk):
            last = min(chunk, n_tasks - offset) - 1
            script_lines.append(
                f"sbatch --array=0-{last}{throttle_spec} --export=ALL,OFFSET={offset} {array_script}")

        script_lines.append("")
        script_lines.append(
            f"echo \"Submitted dataset '{dataset}': {n_files} files as "
            f"{n_tasks} SLURM array task(s).\"")

        with open(script_path, 'w') as f:
            f.write('\n'.join(script_lines))

        os.chmod(script_path, 0o755)
        return script_path
    
    def write_run_all_script(self):
        """Write script to run THIS dataset's jobs locally in sequence with timing.

        Named `run_local.sh` for the same reason as submit_jobs.sh: the
        all-datasets version is `run_all_local.sh` one level up.
        """
        script_path = os.path.join(self.config['jobs_dir'], 'run_local.sh')
        
        # Create bindings string
        bindings = ' '.join([f'-B {binddir}:{binddir}' for binddir in self.config['bind_dirs']])
        
        script_lines = [
            "#!/bin/bash",
            "set -e",
            "",
            "# Run all jobs locally in sequence",
            "",
            "START_TIME=$SECONDS",
            ""
        ]
        
        for i, container_script in enumerate(self.generated_scripts['container'], 1):
            basename = os.path.basename(container_script)
            total = len(self.generated_scripts['container'])
            
            script_lines.extend([
                f"echo \"[{i}/{total}] Running {basename}...\"",
                f"JOB_START=$SECONDS",
                f"singularity exec {bindings} "
                f"{self.config['container']} {container_script}",
                f"JOB_TIME=$((SECONDS - JOB_START))",
                f"echo \"    Completed in $JOB_TIME seconds\"",
                ""
            ])
        
        script_lines.extend([
            "TOTAL_TIME=$((SECONDS - START_TIME))",
            "echo \"=====================================\"",
            f"echo \"All {len(self.generated_scripts['container'])} jobs completed!\"",
            "echo \"Total execution time: $TOTAL_TIME seconds\"",
            "echo \"=====================================\""
        ])
        
        with open(script_path, 'w') as f:
            f.write('\n'.join(script_lines))
        
        os.chmod(script_path, 0o755)
        return script_path
    
    def process_file(self, input_file: str):
        """Process a single input file: create all necessary scripts."""
        print(f"Processing: {input_file}")
        
        # Create container script
        container_script = self.write_container_script(input_file)
        
        # Create SLURM script
        slurm_script = self.write_slurm_script(input_file, container_script)


    def run(self):
        """Main execution method."""
        if self.container_script_template is None:
            raise ValueError("container_job_template must be set before running")
        
        # Create directory structure
        self.create_directories()
        
        # Process each input file
        for input_file in self.config['input_files']:
            self.process_file(input_file)
        
        # Create master submission scripts
        submit_script = self.write_submit_all_script()
        run_script = self.write_run_all_script()
        self.submit_all_script = submit_script
        self.run_all_script = run_script

        # Print summary
        self.print_summary(submit_script, run_script)
        return self
    
    def print_config(self):
        """Pretty print the current configuration."""

        print(f"JobCreator v{self.config['script_version']}")
        print("\n" + "="*80)
        print("CONFIGURATION")
        print("="*80)
        
        # Group configuration items for better display
        print("Directories:")
        print(f"  Output:     {self.config['output_dir']}")
        print(f"  Jobs:       {self.config['jobs_dir']}")
        print(f"  Logs:       {self.config['logs_dir']}")

        print("\nJob Parameters:")
        print(f"  Events:     {self.config['events']}")
        print(f"  Time limit: {self.config['slurm_time']}")
        print(f"  CPUs/task:  {self.config['slurm_cpus_per_task']}")
        print(f"  Memory/CPU: {self.config['slurm_mem_per_cpu']}")
        print(f"  Account:    {self.config['slurm_account']}")
        print(f"  Partition:  {self.config['slurm_partition']}")
        print(f"  Files/job:  {self.config['slurm_files_per_job']} (files per SLURM array task)")
        
        print("\nContainer:")
        print(f"  Image:      {self.config['container']}")

        print(f"\nBind Additional Directories:")
        for binddir in self.config['bind_dirs']:
            print(f"               {binddir}")
        
        print("="*80 + "\n")

    def print_summary(self, submit_script: str, run_script: str):
        """Print summary of generated scripts."""
        print("\n" + "="*80)
        print("SUMMARY")
        print("="*80)
        print(f"Output directory: {self.config['output_dir']}")
        print(f"Jobs directory:   {self.config['jobs_dir']}")
        print(f"Logs directory:   {self.config['logs_dir']}")
        print(f"\nGenerated {len(self.config['input_files'])} job sets:")
        print(f"  - Container scripts: {len(self.generated_scripts['container'])}")
        print(f"  - SLURM scripts:     {len(self.generated_scripts['slurm'])}")
        dataset = self.config['job_name'] or os.path.basename(self.config['output_dir'])
        print(f"\nScripts for THIS dataset only ('{dataset}'):")
        print(f"  - Submit (SLURM): {submit_script}")
        print(f"  - Run (local):    {run_script}")
        print(f"\nTo submit ONLY '{dataset}' to SLURM:")
        print(f"  {submit_script}")
        print("(The all-datasets submit script is printed once at the very end.)")
        print("="*80)


def load_config(config_path):
    config = OmegaConf.load(config_path)
    return config


def load_config_for_energy(config_path, energy):
    """Expand configuration paths for a specific energy."""
    config = load_config(config_path)
    return OmegaConf.merge(config, {"energy": energy})


def find_input_files(source_dir, glob_pattern='*.hepmc'):
    """Find all 'glob_pattern' files in source directory."""

    search_path = os.path.join(source_dir, glob_pattern)
    files = glob(search_path)
    files.sort()

    if not files:
        print(f"\n  WARN! No 'glob_pattern' files found in '{source_dir}'")
        return None
    
    print(f"Found {len(files)} input files")

    return files


def find_inputs_or_skip(source_dir, glob_pattern, energy, output_dir=None):
    """Print a per-energy header, search source_dir for inputs, return them.

    Use as the first lines of a process_energy function:

        files = find_inputs_or_skip(config.dd4hep_input, '*.hepmc', energy,
                                    config.dd4hep_output)
        if files is None:
            return None

    Returns None if no inputs were found (caller should `return None`).
    """
    print("\n" + "=" * 60)
    print(f"PROCESSING ENERGY: {energy} GeV")
    print(f"Source: {source_dir}")
    if output_dir is not None:
        print(f"Output: {output_dir}")
    files = find_input_files(source_dir, glob_pattern)
    if files is None:
        print(f"Skipping energy {energy} GeV due to no input files.")
    return files


def run_pipeline(process_energy_fn, description="Generate jobs."):
    """Standard CLI entry point for the XX_create_*_jobs.py scripts.

    Parses --config, iterates over `config.energies`, calls
    `process_energy_fn(config, energy, config_path)` for each, then writes
    the top-level aggregated submit/run scripts.

    `process_energy_fn` must return the JobCreator it built (or None to skip
    that energy). The `config_path` argument is always passed; ignore it if
    your process_energy_fn doesn't need it.

    Authors who want different orchestration (e.g. extra CLI flags, custom
    energy filtering, multi-stage pipelines) should write main() by hand
    instead of calling this — it's intentionally a small convenience, not
    a framework.
    """
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('-c', '--config', required=True,
                        help="Path to config YAML file")
    args = parser.parse_args()

    base = load_config(args.config)
    energies = list(base.get('energies', []))
    print(f"Energies to process: {energies}")

    creators = []
    for energy in energies:
        config = load_config_for_energy(args.config, energy)
        creators.append(process_energy_fn(config, energy, args.config))

    write_top_master_scripts(creators)
    print("ALL ENERGIES PROCESSED SUCCESSFULLY")


def write_top_master_scripts(creators, top_dir=None):
    """Write top-level submit/run scripts that aggregate all per-energy creators.

    Produces two files at `top_dir`:
      - submit_all_slurm_jobs.sh : run every per-dataset submit script
                                   (each submits its jobs as SLURM arrays)
      - run_all_local.sh         : singularity exec every container script in sequence

    If `top_dir` is None, it is derived as the common parent of all
    creators' output_dirs (e.g. parent of `dd4hep_saveall/5x41`,
    `dd4hep_saveall/10x100`, ... -> `dd4hep_saveall`).
    """
    creators = [c for c in creators if c is not None]
    if not creators:
        print("write_top_master_scripts: no creators, nothing to aggregate.")
        return None, None

    if top_dir is None:
        top_dir = os.path.commonpath([c.config['output_dir'] for c in creators])
    os.makedirs(top_dir, exist_ok=True)

    # ---- submit_all_slurm_jobs.sh : chain the per-dataset submit scripts ----
    # Each per-dataset script submits its jobs as chunked SLURM job arrays
    # (a handful of sbatch calls per dataset instead of one per file).
    submit_lines = ["#!/bin/bash", "set -e", "",
                    "# Aggregate top-level submit script across all energies", ""]
    total_slurm = 0
    for c in creators:
        submit_lines.append(f"# === {os.path.basename(c.config['output_dir'])} ===")
        submit_lines.append(c.submit_all_script)
        total_slurm += len(c.generated_scripts['container'])
        submit_lines.append("")
    submit_lines.append(f'echo "Submitted {total_slurm} SLURM jobs across {len(creators)} energies!"')

    submit_path = os.path.join(top_dir, 'submit_all_slurm_jobs.sh')
    with open(submit_path, 'w') as f:
        f.write('\n'.join(submit_lines))
    os.chmod(submit_path, 0o755)

    # ---- run_all_local.sh : run each container script via singularity ----
    run_lines = ["#!/bin/bash", "set -e", "",
                 "# Aggregate top-level local-run script across all energies", "",
                 "START_TIME=$SECONDS", ""]

    # Flatten (creator, container_script) pairs to compute total/index
    pairs = []
    for c in creators:
        for cs in c.generated_scripts['container']:
            pairs.append((c, cs))
    total = len(pairs)

    for i, (c, cs) in enumerate(pairs, 1):
        bindings = ' '.join(f'-B {d}:{d}' for d in c.config['bind_dirs'])
        basename = os.path.basename(cs)
        run_lines.extend([
            f'echo "[{i}/{total}] Running {basename}..."',
            "JOB_START=$SECONDS",
            f"singularity exec {bindings} {c.config['container']} {cs}",
            "JOB_TIME=$((SECONDS - JOB_START))",
            'echo "    Completed in $JOB_TIME seconds"',
            "",
        ])
    run_lines.extend([
        "TOTAL_TIME=$((SECONDS - START_TIME))",
        'echo "====================================="',
        f'echo "All {total} jobs across {len(creators)} energies completed!"',
        'echo "Total execution time: $TOTAL_TIME seconds"',
        'echo "====================================="',
    ])

    run_path = os.path.join(top_dir, 'run_all_local.sh')
    with open(run_path, 'w') as f:
        f.write('\n'.join(run_lines))
    os.chmod(run_path, 0o755)

    print("\n" + "=" * 80)
    print("TOP-LEVEL MASTER SCRIPTS")
    print("=" * 80)
    print(f"  Top dir:          {top_dir}")
    print(f"  Energies covered: {len(creators)}")
    for c in creators:
        print(f"      {os.path.basename(c.config['output_dir']):<10} "
              f"{len(c.generated_scripts['container']):7d} jobs -> "
              f"{c.config['logs_dir']}")
    print(f"  Total SLURM jobs: {total_slurm}")
    print(f"  Run all locally:  {run_path}")
    print("")
    print("  >>> SUBMIT EVERYTHING WITH:")
    print(f"  >>>   {submit_path}")
    print("  (the submit_jobs.sh inside each <dataset>/jobs/ submits that "
          "dataset alone)")
    print("=" * 80)

    return submit_path, run_path


def log_guard_kwargs(config):
    """JobCreator kwargs for the log cap and the /farm_out budget, from the config.

    slurm_log_max_mb (default 10): per-file cap on stdout and on stderr. Normal
    logs are 0-2 MB; the 2026-11-07 runaway logs were 3.5 MB per frame.
    farm_out_budget_gb (default 20): submit_jobs.sh refuses a dataset whose
    worst-case log volume exceeds it.
    """
    return {
        "log_max_mb": float(config.get("slurm_log_max_mb", 10)),
        "farm_out_budget_gb": float(config.get("farm_out_budget_gb", 20)),
    }


def npsim_print_level(config, stage=None):
    """DD4hep print level for npsim (`--printLevel`).

    `<stage>.npsim_print_level`, else `npsim_print_level`, else WARNING. At
    INFO npsim prints one PrimaryHandler line per primary vertex and one
    createG4Primary line per rounded photon: 3.5 MB per merged 2 us frame
    (26,560 + 6,860 lines, measured 2026-11-07). WARNING keeps errors and the
    run summary.
    """
    stage_cfg = (config.get(stage) or {}) if stage else {}
    return str(stage_cfg.get("npsim_print_level", config.get("npsim_print_level", "WARNING")))


def exension_replacer(from_ext, to_ext):
    """Create a function to replace file extensions."""

    def replacer(input_file, output_dir):
        basename = os.path.basename(input_file)

        if not basename.endswith(from_ext):
            raise ValueError(f"Expected file with extension '{from_ext}', got: '{basename}'")
        
        output_name = basename.replace(from_ext, to_ext)
        return os.path.join(output_dir, output_name)
    
    return replacer


# ---------------------------------------------------------------------------
# Fan-out helpers: one input file -> several jobs (chunks)
# ---------------------------------------------------------------------------
# JobCreator makes one job per entry of input_files. A stage that wants N jobs
# per file (e.g. 40,000 frames from a 1M-event signal file, 500 frames per
# job) passes chunk tokens instead of plain paths and parses them back in its
# params updater. The token never reaches the shell; only the parsed path does.

CHUNK_SEP = "::chunk"


def chunk_token(path, index):
    """`/path/file.root::chunk0007` -- input path plus a 0-based chunk index."""
    return f"{path}{CHUNK_SEP}{int(index):04d}"


def parse_chunk_token(token):
    """Return (path, index) for a chunk token, or (path, None) for a plain path."""
    path, sep, idx = str(token).partition(CHUNK_SEP)
    return path, (int(idx) if sep else None)


def strip_known_extensions(name, extensions):
    """Drop the first matching extension from a file name (longest first)."""
    for ext in sorted(extensions, key=len, reverse=True):
        if name.endswith(ext):
            return name[: -len(ext)]
    return os.path.splitext(name)[0]


def chunk_basename_func(extensions):
    """basename_func for chunk tokens: `<stem>.c<NNNN>` (or `<stem>` if plain)."""
    def func(token):
        path, index = parse_chunk_token(token)
        stem = strip_known_extensions(os.path.basename(path), extensions)
        return stem if index is None else f"{stem}.c{index:04d}"
    return func


def chunk_output_func(extensions, to_ext):
    """output_file_name_func for chunk tokens: `<output_dir>/<stem>.c<NNNN><to_ext>`."""
    base = chunk_basename_func(extensions)
    def func(token, output_dir):
        return os.path.join(output_dir, base(token) + to_ext)
    return func


def detector_config(config):
    """Compact-file prefix for npsim and eicrecon: `$DETECTOR_PATH/<detector_config>_<beams>.xml`.

    Read from the top-level `detector_config` key, default `epic_craterlake`.
    Simulation and reconstruction of one campaign must use the same value,
    e.g. `epic_craterlake_no_zdc_lyso` (the detector without the ZDC LYSO
    crystal calorimeter; per-beam files exist in eicdev/eic-full images only).
    """
    return str(config.get("detector_config", "epic_craterlake"))
