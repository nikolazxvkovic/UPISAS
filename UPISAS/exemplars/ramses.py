import platform

from UPISAS.exemplar import Exemplar

# The scenario image is published per architecture: arm64 (Apple Silicon) or amd64 (Intel/AMD).
# Pull it first, e.g. `docker pull giamburrasca/scenario1:arm64`.
ARCH = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"


class RAMSES(Exemplar):
    """
    RAMSES (SEFA food-ordering system) reached through interface/interface.py on port 50000.
    The container started here is the load-generating scenario; RAMSES itself is started
    separately with RUN_ALL.sh. RAMSES's own adaptation is disabled (ADAPT=0), so the
    UPISAS strategy is the only managing system.
    """

    def __init__(self, auto_start=False, container_name="simulation-scenario", environment=None):
        docker_config = {
            "name": container_name,
            "image": f"giamburrasca/scenario1:{ARCH}",
            "network": "ramses-sas-net",
            "environment": {
                "ADAPT": "0",
                # Scenario settings (failure injection etc.) can be passed in for local testing
                **(environment or {}),
            },
        }
        super().__init__("http://localhost:50000", docker_config, auto_start)

    def start_run(self):
        self.start_container()
