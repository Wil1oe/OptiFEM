## Not tested by OptiFEM

These scripts were tested with a Slurm emulator (sbatch/scancel/squeue,
dependencies, array concurrency, --mem as a container memory limit) running
the same runner image with `OPTIFEM_RUNTIME=docker`. NOT tested: a real
Slurm scheduler, a real `apptainer build` / `apptainer exec`, and multi-node
shared filesystems. `slurm/check_cluster.sh` checks what it can on your
cluster before anything runs.
