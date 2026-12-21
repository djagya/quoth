"""The memory page: views and API, behind Cloudflare Access or on loopback. No env/credential discovery.

Typical install: ledger via the sidecar socket, behind an Access application:
``python -m quoth.control --host 0.0.0.0 --access-team-domain <team>.cloudflareaccess.com
--access-aud <tag> --quoth-socket … --nightly-receipts … --heartbeat …``. Without the Access
flags it serves loopback only (development).
"""
import argparse
from pathlib import Path
from .access import AccessVerifier
from .api import LOOPBACK_HOSTS, ControlApp, serve
from .memory import MemoryViews
from ..ledger.compile import CORE_BUDGET


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m quoth.control",
                                description="Read-only memory page and its API")
    access = p.add_argument_group("Cloudflare Access (both or neither; neither = loopback development only)")
    access.add_argument("--access-team-domain", help="<team>.cloudflareaccess.com")
    access.add_argument("--access-aud", help="the Access application's AUD tag")
    p.add_argument("--host", default="127.0.0.1", help="bind address; anything but 127.0.0.1 or localhost needs the Access flags")
    p.add_argument("--port", type=int, default=17889)
    memory = p.add_argument_group("read-only memory views (each optional; a missing one shows as unconfigured)")
    memory.add_argument("--ledger", type=Path,
                        help="development only: read ledger.db directly (mode=ro + query_only). Omit in an"
                             " install: with --quoth-socket alone, the sidecar serves the ledger and core views")
    memory.add_argument("--core-dir", type=Path,
                        help="development only, with --ledger: published core directory (core.md)")
    memory.add_argument("--core-budget", type=int, default=CORE_BUDGET, help="budget for the live core compile")
    memory.add_argument("--quoth-socket", type=Path,
                        help="Quoth sidecar Unix socket: health, Ask (evidence dry run) and what the assistant said")
    memory.add_argument("--nightly-receipts", type=Path, help="nightly refresh receipts directory; read only")
    memory.add_argument("--heartbeat", type=Path, help="heartbeat.json (default <nightly-receipts>/../heartbeat.json)")
    a = p.parse_args(argv)
    if not 1024 <= a.port <= 65535:
        p.error("invalid port")
    if (a.access_team_domain is None) != (a.access_aud is None):
        p.error("--access-team-domain and --access-aud go together")
    if a.access_team_domain is None and a.host not in LOOPBACK_HOSTS:
        p.error("a non-loopback --host needs --access-team-domain and --access-aud")
    verifier = None
    if a.access_team_domain is not None:
        try:
            verifier = AccessVerifier(a.access_team_domain, a.access_aud)
        except ValueError as exc:
            p.error(str(exc))
    service = ControlApp(access=verifier,
                         memory=MemoryViews(ledger_path=a.ledger, core_dir=a.core_dir,
                                            core_budget=a.core_budget, sidecar_socket=a.quoth_socket,
                                            nightly_receipts=a.nightly_receipts, heartbeat=a.heartbeat))
    serve(service, host=a.host, port=a.port)


if __name__ == "__main__":
    main()
