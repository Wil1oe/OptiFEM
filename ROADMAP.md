# Roadmap: what is still to be done

Status as of December 2026. The full pipeline works end to end: parametric model →
meshing → CalculiX → DOE → surrogate / NSGA-II or direct selection → verify →
mesh convergence → export and report → Apply optimum. The items below are what is
left. They come from the project tracker.

## Features not yet complete

| Feature | What is left |
| --- | --- |
| Mesh convergence check | Built and tested headless. The Convergence mode in the Run tab still needs a hands-on check in the GUI. |
| Offload solving (Docker, SSH, Slurm) | Docker and SSH offload work. The Slurm package is built and tested locally, but no job has run on a real cluster yet. |
| Orthotropic materials | Orthotropic stiffness works in CalculiX 2.21, with a material axis per part. Left: a failure criterion for orthotropic materials (stress is still judged by von Mises against the longitudinal yield) and measured transverse/shear data for Moso bamboo (the shipped values are conservative defaults). |
| Bolt pretension | One bolt per study, as a solid bolt (cut shank with MPCs) or a beam bolt, validated against hand calculations. Left: bolts as optimizer variables, studies with several bolts, and a displacement-locked preload. The preload is force-controlled today, so the bolt force cannot rise under load and joint separation is not modelled. |

## Known bugs

None open. Four bugs found in December 2026 are fixed, each with a regression test:

- Weight loads entered in kg are now converted to newtons (× 9.81). Studies with a weight load get a new result signature, so old results are re-solved rather than reused.
- An integer parameter without a step now samples every whole number from min to max.
- The report's constraint-margin figure now shows each margin as a fraction of its limit.
- An offload result's manifest now names the runner image the job actually used.
