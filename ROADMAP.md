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

| Bug | Effect |
| --- | --- |
| Report margin chart | The "constraint margins" figure in the report plots wrong values (the displacement margin is far too large). The tables and `results.csv` are correct. |
| Integer parameters without a step | An integer parameter saved from the GUI has no step, and sampling then stops with "list index out of range". Workaround: add `"step": 1` to that parameter in `study.json` (the sample study does this). |
| Weight loads | A weight load entered in kg is applied as that many newtons, not multiplied by g (5 kg gives 5 N instead of 49 N). Workaround: use a force load of mass × 9.81 N. |
| Offload result manifest | A result fetched from an offload host can name the wrong runner image version. Cosmetic; the results are not affected. |

