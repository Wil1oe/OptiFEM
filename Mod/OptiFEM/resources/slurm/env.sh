# shellcheck shell=bash
# OptiFEM Slurm package @JOB_ID@: the paths on YOUR cluster. Edit them ONCE
# (or export the same variables before running the scripts), then follow
# slurm/README.md. Every script and job sources this file.
#
# NO CalculiX, gmsh or FreeCAD module is needed on the cluster: the toolchain
# folder below ships them. Only Apptainer (or Singularity) is needed.

# Big shared folder for the SIF and the toolchain (readable on every node).
OPTIFEM_HOME="${OPTIFEM_HOME:-$HOME/optifem}"
# The runner image as an Apptainer SIF (slurm/build_sif.sh builds it once).
OPTIFEM_SIF="${OPTIFEM_SIF:-$OPTIFEM_HOME/optifem-runner-@IMAGE_VERSION@.sif}"
# The toolchain folder (slurm/setup_toolchain.sh unpacks and verifies it once).
OPTIFEM_TOOLCHAIN="${OPTIFEM_TOOLCHAIN:-$OPTIFEM_HOME/toolchain/@TOOLCHAIN_ID@}"
# Work folder on the cluster's scratch, shared by all nodes; the job folder
# $OPTIFEM_WORK/@TOKEN@ is created inside it.
OPTIFEM_WORK="${OPTIFEM_WORK:-${SCRATCH:-$HOME/scratch}/optifem}"
# Container runtime: apptainer (or singularity). 'docker' is for testing only.
OPTIFEM_RUNTIME="${OPTIFEM_RUNTIME:-apptainer}"
# The Lmod/Environment module that provides apptainer. It is loaded by every
# job, build_sif.sh, setup_toolchain.sh and check_cluster.sh when the
# `module` command exists and apptainer is not already on PATH. "apptainer"
# is the module system's default version; pin one with e.g.
#   OPTIFEM_APPTAINER_MODULE="apptainer/1.4.5"
# Empty: never load a module. Any Apptainer >= 1.2 works.
OPTIFEM_APPTAINER_MODULE="${OPTIFEM_APPTAINER_MODULE-apptainer}"
# Testing only (OPTIFEM_RUNTIME=docker): the image tag.
OPTIFEM_IMAGE="${OPTIFEM_IMAGE:-@IMAGE_TAG@}"
