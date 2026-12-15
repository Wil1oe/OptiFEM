# OptiFEM Slurm package @JOB_ID@ (@MODE@ mode)

Runs: @PLAN@. Study: @STUDY@. Token: @TOKEN@.

**No CalculiX, gmsh or FreeCAD module is needed on the cluster.** The
toolchain folder below ships ccx 2.21, gmsh 4.13.1 and FreeCAD 1.1.4. The
only software the cluster must provide is **Apptainer >= 1.2** (or
Singularity), on PATH or as a module (`slurm/env.sh`:
`OPTIFEM_APPTAINER_MODULE`, default `apptainer` = the module system's
default version).

## 0. Check the cluster (login node; changes nothing)

    unzip -q @PACKAGE@ -d optifem-slurm-@TOKEN@
    cd optifem-slurm-@TOKEN@
    bash slurm/check_cluster.sh
    srun --mem=1G --time=5 bash slurm/check_cluster.sh --in-job

Every line should say PASS. Fix the paths in `slurm/env.sh` first if the
free-space lines fail.

## 1. Once per cluster: copy the image and toolchain tars, build the SIF

The two tars are NOT in this zip (size). They are on the OptiFEM computer in
`<app data>/OptiFEM/offload/` (snap FreeCAD:
`~/snap/freecad/common/OptiFEM/offload/`):

- `optifem-runner-@IMAGE_VERSION@.tar.gz` and its `.sha256`
- `@TOOLCHAIN_NAME@.tar.gz` and its `.sha256`

Edit `slurm/env.sh` (OPTIFEM_HOME, OPTIFEM_SIF, OPTIFEM_TOOLCHAIN,
OPTIFEM_WORK on scratch, OPTIFEM_APPTAINER_MODULE), then copy the tars
next to the SIF and the toolchain folder (defaults: `$OPTIFEM_HOME` and
`$OPTIFEM_HOME/toolchain`) and run:

    bash slurm/build_sif.sh
    bash slurm/setup_toolchain.sh

`build_sif.sh` checks the tar's sha256 and runs
`apptainer build optifem-runner-@IMAGE_VERSION@.sif docker-archive://optifem-runner-@IMAGE_VERSION@.tar.gz`.
`setup_toolchain.sh` unpacks the toolchain into `<folder>.partial`, verifies
every file inside the runner image, then renames it atomically. Both are
no-ops once done; later packages of the same versions reuse them.

## 2. Submit

    bash slurm/submit.sh

It prints the job ids and appends them to `$OPTIFEM_WORK/@TOKEN@/slurm/submit.log`.
Job output: `$OPTIFEM_WORK/@TOKEN@/slurm/<job name>-<job id>.out`.

Requests (from the job's plan; edit the `#SBATCH` lines in the `.sbatch`
files to change them):

@README_RESOURCES@

Basis:

@README_BASIS@

The memory guard runs inside every job: it reads the job's cgroup memory
limit (`--mem`) and never overcommits. A job whose `--mem` is too small for
one run refuses with one line that says what it needs.
