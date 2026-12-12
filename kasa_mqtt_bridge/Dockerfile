# Home Assistant's Python base image (Alpine), pinned. Since Supervisor
# 2026.04 no BUILD_FROM is passed, so the base is named here.
FROM ghcr.io/home-assistant/base-python:3.14-alpine3.24

# python-kasa from ZeliardM's feature/tpap branch (adds TPAP for HS200 FW 1.4.x),
# pinned to one commit. Unofficial fork - see python-kasa issue #1847 / PR #1592.
RUN pip install --no-cache-dir \
    "https://github.com/ZeliardM/python-kasa/archive/8aa83923ee875a3b7e71c50e614af4f4b1ef7ba8.zip" \
    aiomqtt==2.5.1 pyyaml==6.0.3

COPY bridge.py return_to_tplink.py families.py /
# Run the bridge directly, as before, instead of under the image's S6 init:
# S6 does not hand the container's environment (SUPERVISOR_TOKEN) to CMD.
ENTRYPOINT []
CMD ["python3", "-u", "/bridge.py"]
