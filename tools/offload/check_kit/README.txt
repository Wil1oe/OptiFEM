OptiFEM offload check kit (resource plan, parity, end-to-end, Stop/Resume of the slim runner image with its toolchain folder).
Needs: Linux x86_64, Docker, ~16 GB free RAM, a large drive for DATA, and optifem-runner-<ver>.tar.gz + optifem-toolchain-<id>.tar.gz (+ .sha256) beside this kit (names in IMAGE / TOOLCHAIN_ID).
Run:   bash run_checks.sh /path/to/optifem-runner-<ver>.tar.gz /mnt/<big>/optifem-check [--toolchain /path/to/optifem-toolchain-<id>.tar.gz]   (15-40 min; --dry-run prints the commands only)
It loads the image, unpacks the toolchain once into DATA/toolchain/<id> (verified, mounted read-only), picks --memory/--cpus itself; every solve stays guarded; nothing else in Docker is touched.
Copy back the ONE file it prints at the end: <DATA>/optifem-check-results-<host>-<UTC>.zip
