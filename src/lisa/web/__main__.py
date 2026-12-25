"""`python -m lisa.web`: the management UI on port 8080."""

import uvicorn

from lisa.common.config import load_config
from lisa.common.logging_utils import setup_logging
from lisa.web.app import create_app

PORT = 8080


def main() -> None:
    setup_logging()
    load_config()  # generates the file that the database containers wait for
    # No access log: the OAuth callback URL carries the authorization code.
    uvicorn.run(create_app(), host="0.0.0.0", port=PORT, access_log=False)


if __name__ == "__main__":
    main()
