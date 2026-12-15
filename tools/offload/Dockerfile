# OptiFEM offload runner image, slim (F-04, T-241): Ubuntu 24.04 + the system
# libraries FreeCAD/gmsh/ccx load, tini, python3 + numpy, the optifem-job
# entry point, the freecadcmd wrapper and the OptiFEM addon. NO toolchain:
# FreeCAD 1.1.4, gmsh 4.13.1 and ccx 2.21 come from the folder
# optifem-toolchain-<id> (tools/offload/build_toolchain.sh), mounted
# read-only at /opt/toolchain:
#
#   docker run ... -v <big>/optifem/toolchain/<id>:/opt/toolchain:ro ...
#
# The image declares the toolchain it expects (label org.optifem.toolchain and
# /opt/optifem/expected-toolchain); optifem-job refuses a missing, foreign or
# damaged toolchain before any solve. Built by tools/offload/build_image.sh.
ARG BASE_IMAGE=ubuntu:24.04@sha256:73b999393d07f2bf65a40373778a44dc9a6d54ad7718d29247d8ff9413c4d6a8
FROM ${BASE_IMAGE}

ARG DEBIAN_FRONTEND=noninteractive
ARG IMAGE_TAG=optifem-runner:dev
ARG ADDON_SHA=unknown
ARG TOOLCHAIN_ID=unknown

# The 0.1.x apt layer without calculix-ccx (ccx and the libraries it needs
# that are not here ship in the toolchain folder): python3/numpy for the entry
# point; tini as PID 1 (signal forwarding, zombie reaping); X/GL client
# libraries that the official gmsh binary and FreeCADCmd load even headless.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-numpy tini ca-certificates \
      libglu1-mesa libgl1 libegl1 libopengl0 libxcursor1 libxft2 libxinerama1 \
      libxrender1 libxext6 libxfixes3 libx11-6 libx11-xcb1 libxkbcommon0 \
      libxkbcommon-x11-0 libfontconfig1 libfreetype6 libdbus-1-3 libglib2.0-0t64 \
      libxi6 libsm6 libice6 libxcb1 libxrandr2 libgomp1 zlib1g \
 && rm -rf /var/lib/apt/lists/*

COPY freecadcmd /usr/local/bin/freecadcmd
COPY optifem-job /usr/local/bin/optifem-job
COPY toolchain.py /opt/optifem/toolchain.py
COPY versions.sh /opt/optifem/versions.sh
COPY addon /opt/optifem/addon
RUN chmod 0755 /usr/local/bin/freecadcmd /usr/local/bin/optifem-job \
 && printf '%s\n' "${TOOLCHAIN_ID}" > /opt/optifem/expected-toolchain \
 && chmod -R a+rX /opt/optifem \
 && useradd --create-home --uid 10001 --shell /bin/bash optifem \
 && mkdir -p /data /job /opt/toolchain && chmod 1777 /data

LABEL org.optifem.toolchain="${TOOLCHAIN_ID}" \
      org.optifem.toolchain_mount="/opt/toolchain"

ENV PATH=/opt/toolchain/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    OPTIFEM_FREECAD=/usr/local/bin/freecadcmd \
    QT_QPA_PLATFORM=offscreen \
    OPTIFEM_RUNNER_IMAGE=${IMAGE_TAG} \
    OPTIFEM_IMAGE_ADDON_SHA=${ADDON_SHA} \
    OPTIFEM_TOOLCHAIN_ID=${TOOLCHAIN_ID} \
    OPTIFEM_VERSIONS_FILE=/opt/toolchain/versions.json \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    LANG=C.UTF-8

USER optifem
WORKDIR /data
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/optifem-job"]
CMD ["--help"]
